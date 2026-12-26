"""Permanent parcel-level settlement evidence.

The accounting ledgers remain the source of truth. This store remembers which
parcel event was already reconciled, which evidence proved it, and why it was
covered or excluded. Functions never commit: callers own the transaction so a
claim, accounting document and evidence record roll back together.

Records are named from a hash of (account, company, tracking, event). The
primary key therefore enforces one record per parcel event, atomically, even
when two workers reconcile overlapping exports at once.
"""

from __future__ import annotations

import hashlib
import json
import re
from decimal import Decimal, InvalidOperation

import frappe

DOCTYPE = "PostEx Settlement Record"
EVIDENCE_DOCTYPE = "PostEx Settlement Evidence"
EVENTS = ("Delivery", "Return", "Replacement")
STATUSES = ("Unresolved", "Posted", "Historical", "Excluded")
WRITE_FIELDS = {
	"status",
	"sales_order",
	"invoice",
	"source",
	"upload",
	"snapshot",
	"evidence",
	"reason",
}


class ParcelStoreError(ValueError):
	"""The record cannot be read or written without risking a false duplicate."""


def _identity(config, tracking, event):
	if event not in EVENTS:
		raise ParcelStoreError(f"Unknown settlement event: {event!r}.")
	account = str(_value(config, "name") or "").strip()
	company = str(_value(config, "company") or "").strip()
	if not account or not company:
		raise ParcelStoreError("A PostEx account and company are required.")
	number = re.sub(r"\s+", "", str(tracking or ""))
	if not number:
		raise ParcelStoreError("A tracking number is required.")
	return account, company, number, event


def key(config, tracking, event) -> str:
	"""Stable primary key for one company's account, parcel and event."""
	account, company, number, name = _identity(config, tracking, event)
	raw = json.dumps([account, company, number, name], separators=(",", ":"))
	return "PXSR-" + hashlib.sha256(raw.encode()).hexdigest()


def get(config, tracking, event, lock=False) -> dict | None:
	"""Read one record; ``lock`` requires write permission and locks the row."""
	account, company, number, name = _identity(config, tracking, event)
	_require_account_access(config)
	_require_permission("write" if lock else "read")
	record = _load(config, number, name, lock=lock)
	if record:
		_require_permission("write" if lock else "read", record["name"])
	return _decode_record(record) if record else None


def prefetch(config, pairs) -> dict:
	"""Read many records without committing, keyed by raw (tracking, event)."""
	_require_account_access(config)
	_require_permission("read")
	normalized = []
	raw_keys = {}
	for pair in pairs or ():
		try:
			tracking, event = pair
		except (TypeError, ValueError) as exc:
			raise ParcelStoreError("Each prefetch entry must be (tracking, event).") from exc
		_, _, number, name = _identity(config, tracking, event)
		record_key = key(config, number, name)
		normalized.append(record_key)
		raw_keys[record_key] = (number, name)
	if not normalized:
		return {}
	names = tuple(sorted(set(normalized)))
	# Standard list permissions apply role rights and Company User Permissions in
	# one query. A per-document has_permission() loop would load every record
	# again and does not scale to a full settlement export.
	rows = frappe.get_list(
		DOCTYPE,
		filters={"name": ["in", list(names)]},
		fields=[
			"name", "record_key", "tracking", "event", "account", "company",
			"status", "cpr", "upfront_cpr", "last_verified", "sales_order", "invoice",
			"source", "upload", "snapshot", "reason", "previous_status",
			"previous_reason", "excluded_at", "excluded_by",
		],
		limit_page_length=len(names),
		order_by="name asc",
	)
	records = {}
	for row in rows or []:
		record = _decode_record(row)
		if record["account"] != _value(config, "name"):
			continue
		if record["company"] != _value(config, "company"):
			continue
		records[record["name"]] = record
	_attach_evidence(records, tuple(records))
	return {raw_keys[name]: record for name, record in records.items()}


def claim(config, tracking, event) -> dict | None:
	"""Atomically reserve one parcel event, without committing.

	Returns ``None`` when this call inserted a fresh Unresolved record. If the
	record already exists, its row is locked and the previous state returned.
	The caller must commit the surrounding transaction to keep the new claim.
	"""
	account, company, number, name = _identity(config, tracking, event)
	_require_account_access(config)
	_require_permission("create")
	record = _load(config, number, name, lock=True)
	if record:
		_require_permission("write", record["name"])
		return _decode_record(record)

	record_key = key(config, number, name)
	now = _now()
	user = _user()
	try:
		frappe.db.sql(
			f"""
			insert into `tab{DOCTYPE}`
			(name, creation, modified, modified_by, owner, docstatus, idx,
			 record_key, tracking, `event`, account, company, status, snapshot)
			values (%s, %s, %s, %s, %s, 0, 0, %s, %s, %s, %s, %s, 'Unresolved', '{{}}')
			""",
			(record_key, now, now, user, user, record_key, number, name, account, company),
		)
	except Exception as exc:
		if not _is_duplicate(exc):
			raise
		# Another transaction inserted first. In MariaDB the failed statement
		# does not abort the caller's transaction; FOR UPDATE waits for that
		# transaction to finish and returns its committed state.
		record = _load(config, number, name, lock=True)
		if not record:
			raise
		_require_permission("write", record["name"])
		return _decode_record(record)
	return None


def save(config, tracking, event, **values) -> str:
	"""Update an already claimed record; no commit and no evidence deletion.

	``source`` and ``upload`` are first-write immutable. Evidence is appended
	and never replaced, so old accounting proof survives later reconciliation.
	"""
	unknown = set(values) - WRITE_FIELDS
	if unknown:
		raise ParcelStoreError("Unsupported settlement record field(s): " + ", ".join(sorted(unknown)))
	if "status" in values and values["status"] not in STATUSES:
		raise ParcelStoreError(f"Unknown settlement status: {values['status']!r}.")

	account, company, number, event_name = _identity(config, tracking, event)
	_require_account_access(config)
	_require_permission("write")
	record = _load(config, number, event_name, lock=True)
	if not record:
		raise ParcelStoreError("Claim the settlement record before saving it.")
	record_name = record["name"]
	_require_permission("write", record_name)
	record = _decode_record(record)

	now = _now()
	user = _user()
	updates = {}

	for field in ("sales_order", "invoice"):
		if field in values:
			updates[field] = (str(values[field]).strip() or None) if values[field] is not None else None

	for field in ("source", "upload"):
		if field not in values:
			continue
		new = str(values[field]).strip() if values[field] is not None else ""
		current = str(record.get(field) or "").strip()
		if current:
			if new and new != current:
				raise ParcelStoreError(
					f"{field.title()} is fixed to the first reconciliation and cannot change."
				)
			continue
		if new:
			updates[field] = new

	if "snapshot" in values:
		snapshot = values["snapshot"]
		updates["snapshot"] = _encode_snapshot(snapshot)
		if isinstance(snapshot, dict):
			for field in ("cpr", "upfront_cpr"):
				if field in snapshot:
					value = snapshot.get(field)
					updates[field] = str(value).strip() if value not in (None, "") else None
	# A successful save records that this parcel's evidence was checked now.
	updates["last_verified"] = now

	reason_supplied = "reason" in values
	if reason_supplied:
		reason = values["reason"]
		updates["reason"] = None if reason in (None, "") else str(reason)[:1000]

	old_status = record["status"]
	new_status = values.get("status", old_status)
	if new_status == "Excluded" and event_name != "Replacement":
		raise ParcelStoreError("Only a Replacement event may be excluded.")
	if old_status == "Historical" and new_status not in ("Historical", "Excluded"):
		raise ParcelStoreError("A Historical settlement cannot be changed into a new posting.")
	if "status" in values:
		if new_status == "Excluded" and old_status != "Excluded":
			updates["status"] = "Excluded"
			updates["previous_status"] = old_status
			updates["previous_reason"] = record.get("reason")
			updates["excluded_at"] = now
			updates["excluded_by"] = user
			if not reason_supplied:
				updates["reason"] = record.get("reason") or "Excluded by reviewer"
		elif new_status != "Excluded" and old_status == "Excluded":
			updates["status"] = new_status
			updates["previous_status"] = None
			updates["previous_reason"] = None
			updates["excluded_at"] = None
			updates["excluded_by"] = None
			if not reason_supplied:
				updates["reason"] = record.get("previous_reason")
		else:
			updates["status"] = new_status

	if updates or "evidence" in values:
		columns = ", ".join([f"`{field}` = %s" for field in updates])
		if columns:
			columns += ", "
		params = list(updates.values()) + [now, user, record_name]
		frappe.db.sql(
			f"""
			update `tab{DOCTYPE}`
			set {columns}modified = %s, modified_by = %s
			where name = %s
			""",
			tuple(params),
		)

	if "evidence" in values:
		_append_evidence(record, record_name, values["evidence"], now, user)
	return record_name


def exclude(config, tracking, event, reason=None) -> str:
	"""Exclude a replacement event without deleting its first source or evidence."""
	account, company, number, event_name = _identity(config, tracking, event)
	if event_name != "Replacement":
		raise ParcelStoreError("Only a Replacement event may be excluded.")
	_require_account_access(config)
	_require_permission("write")
	record = _load(config, number, event_name, lock=True)
	if not record:
		raise ParcelStoreError("Cannot exclude an event that has no settlement record.")
	record_name = record["name"]
	_require_permission("write", record_name)
	if record["status"] == "Excluded":
		if reason is not None:
			return save(config, number, event_name, reason=reason)
		return record_name
	return save(
		config,
		number,
		event_name,
		status="Excluded",
		reason=reason if reason is not None else "Excluded by reviewer",
	)


def restore(config, tracking, event) -> str:
	"""Reverse an exclusion into Unresolved so evidence must verify again."""
	account, company, number, event_name = _identity(config, tracking, event)
	if event_name != "Replacement":
		raise ParcelStoreError("Only a Replacement event may be restored.")
	_require_account_access(config)
	_require_permission("write")
	record = _load(config, number, event_name, lock=True)
	if not record:
		raise ParcelStoreError("Cannot restore an event that has no settlement record.")
	_require_permission("write", record["name"])
	if record["status"] != "Excluded":
		raise ParcelStoreError("Only an Excluded settlement record can be restored.")
	# Never reactivate a posting from a stored label: Unresolved makes the next
	# reconciliation re-verify the accounting evidence before it can be Posted.
	return save(config, number, event_name, status="Unresolved")


# ---------------------------------------------------------------------------
# Persistence helpers
# ---------------------------------------------------------------------------
def _value(config, field):
	if isinstance(config, dict):
		return config.get(field)
	return getattr(config, field, None)


def _load(config, tracking, event, lock=False):
	name = key(config, tracking, event)
	query = f"""
		select name, record_key, tracking, `event`, account, company, status,
		       cpr, upfront_cpr, last_verified, sales_order, invoice, source,
		       upload, snapshot, reason, previous_status, previous_reason,
		       excluded_at, excluded_by
		from `tab{DOCTYPE}` where name = %s
	"""
	if lock:
		query += " for update"
	rows = frappe.db.sql(query, (name,), as_dict=True)
	if not rows:
		return None
	row = rows[0]
	if row.get("account") != _value(config, "name") or row.get("company") != _value(config, "company"):
		raise ParcelStoreError("Settlement record ownership does not match the account and company.")
	row = dict(row)
	if lock:
		# Attach inside the same caller-held transaction, after the parent lock.
		attached = _attach_evidence([row], (name,))
		row = attached[0] if isinstance(attached, list) else _attach_single(row)
	else:
		row = _attach_single(row)
	return row


def _attach_evidence(records, names):
	# Accept either a list (from _load) or a dict keyed by name (prefetch).
	is_mapping = isinstance(records, dict)
	rows = list(records.values()) if is_mapping else list(records)
	if not rows:
		return {} if is_mapping else []
	placeholders = ", ".join(["%s"] * len(names))
	evidence = frappe.db.sql(
		f"""
		select name, parent, document_type, document_name, kind, amount, idx
		from `tab{EVIDENCE_DOCTYPE}`
		where parent in ({placeholders})
		order by parent, idx, name
		""",
		tuple(names),
		as_dict=True,
	)
	grouped = {}
	for item in evidence or []:
		grouped.setdefault(item.get("parent"), []).append(
			{
				"document_type": item.get("document_type"),
				"document_name": item.get("document_name"),
				"amount": float(item.get("amount") or 0),
				"kind": item.get("kind"),
			}
		)
	for row in rows:
		row["evidence"] = list(grouped.get(row.get("name"), []))
	if is_mapping:
		return {row["name"]: row for row in rows}
	return rows


def _attach_single(row):
	row["evidence"] = _attach_evidence([row], (row["name"],))[0]["evidence"]
	return row


def _append_evidence(record, record_name, items, now, user):
	if not isinstance(items, (list, tuple)):
		raise ParcelStoreError("Evidence must be a list of document records.")
	existing = list(record.get("evidence") or [])
	seen = {}
	for item in existing:
		identity = (item.get("document_type"), item.get("document_name"), item.get("kind"))
		seen[identity] = round(float(item.get("amount") or 0), 2)
	additions = []
	for raw in items:
		if not isinstance(raw, dict):
			raise ParcelStoreError("Each evidence entry must be a document record.")
		document_type = str(raw.get("document_type") or "").strip()
		document_name = str(raw.get("document_name") or "").strip()
		kind = str(raw.get("kind") or "").strip()
		if not document_type or not document_name or not kind:
			raise ParcelStoreError("Evidence needs document_type, document_name, kind and amount.")
		amount = _money(raw.get("amount"))
		identity = (document_type, document_name, kind)
		if identity in seen:
			if abs(seen[identity] - amount) > 0.005:
				raise ParcelStoreError(
					f"Evidence {document_type} {document_name} ({kind}) already records {seen[identity]:.2f}, "
					f"not {amount:.2f}."
				)
			continue
		seen[identity] = amount
		additions.append((document_type, document_name, kind, amount))

	next_idx = len(existing)
	for document_type, document_name, kind, amount in additions:
		next_idx += 1
		evidence_name = "PXSE-" + hashlib.sha256(
			f"{record_name}\x1f{document_type}\x1f{document_name}\x1f{kind}".encode()
		).hexdigest()[:32]
		frappe.db.sql(
			f"""
			insert into `tab{EVIDENCE_DOCTYPE}`
			(name, creation, modified, modified_by, owner, docstatus, idx,
			 parent, parenttype, parentfield, document_type, document_name, kind, amount)
			values (%s, %s, %s, %s, %s, 0, %s, %s, %s, 'evidence', %s, %s, %s, %s)
			""",
			(
				evidence_name,
				now,
				now,
				user,
				user,
				next_idx,
				record_name,
				DOCTYPE,
				document_type,
				document_name,
				kind,
				amount,
			),
		)
		existing.append(
			{
				"document_type": document_type,
				"document_name": document_name,
				"amount": amount,
				"kind": kind,
			}
		)


def _decode_record(row):
	if row is None:
		return None
	record = dict(row)
	raw = record.get("snapshot")
	if raw in (None, ""):
		record["snapshot"] = {}
	elif isinstance(raw, dict):
		record["snapshot"] = raw
	else:
		try:
			value = json.loads(raw)
		except (TypeError, ValueError) as exc:
			raise ParcelStoreError(f"Settlement record {record.get('name')} has invalid snapshot JSON.") from exc
		if not isinstance(value, dict):
			raise ParcelStoreError(f"Settlement record {record.get('name')} snapshot is not an object.")
		record["snapshot"] = value
	record["evidence"] = list(record.get("evidence") or [])
	return record


def _encode_snapshot(value):
	if value is None:
		value = {}
	if not isinstance(value, dict):
		raise ParcelStoreError("Snapshot must be a JSON object (dict).")
	try:
		return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
	except (TypeError, ValueError) as exc:
		raise ParcelStoreError(f"Snapshot is not JSON serialisable: {exc}") from exc


def _money(value):
	try:
		number = Decimal(str(value))
	except (InvalidOperation, ValueError, TypeError) as exc:
		raise ParcelStoreError(f"Evidence amount is not a number: {value!r}.") from exc
	if not number.is_finite():
		raise ParcelStoreError("Evidence amount must be finite.")
	return float(round(number, 2))


def _is_duplicate(exc):
	if exc.__class__.__name__ in ("DuplicateEntryError", "IntegrityError"):
		return True
	first = exc.args[0] if getattr(exc, "args", ()) else None
	if first in (1062, 1586):
		return True
	return "Duplicate entry" in str(exc) or "duplicate key" in str(exc).lower()


def _now():
	return frappe.utils.now_datetime()


def _user():
	return getattr(getattr(frappe, "session", None), "user", None) or "Administrator"


def _require_account_access(config):
	"""Apply Company User Permissions even when the record does not exist yet."""
	account = _value(config, "name")
	if not frappe.has_permission("PostEx Account", "read", doc=account):
		raise frappe.PermissionError("Not permitted to reconcile this PostEx account.")


def _require_permission(ptype, name=None):
	if not _allowed(ptype, name):
		if ptype == "create":
			role = "create"
		else:
			role = ptype
		raise frappe.PermissionError(f"Not permitted to {role} PostEx settlement records.")


def _allowed(ptype, name=None):
	kwargs = {"doc": name} if name else {}
	return bool(frappe.has_permission(DOCTYPE, ptype, **kwargs))
