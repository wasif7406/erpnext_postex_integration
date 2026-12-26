"""Preview and confirm a PostEx account's already-accounted historical returns.

The settlement CSV is evidence for membership, not a posting instruction.  A
submitted lump Journal Entry can cover hundreds of return fees without naming
their parcels.  This module binds exactly one such entry to the returned parcels
in one merchant export up to a cutoff, records them as ``Historical`` in the
parcel store, and never posts or moves money.  Future uploads can then tell an
already-covered return from an unpaid one without relying on a guessed date.

When the old accounting evidence cannot be matched to parcel membership, the
account may instead be confirmed explicitly as an **unresolved cutoff**.  That
creates no historical records and deliberately leaves old returns blocked while
new, unaffected parcels continue through the normal workflow.
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import date, datetime

import frappe
from frappe import _
from frappe.utils import cint, flt, now_datetime

from . import parcel_store
from .config import AccountConfig, get_account
from .exceptions import PostExError
from .settlement_log import RETURNED, SettlementLogError, load_log
from .tasks import run_locked

WRITE_ROLES = ("System Manager", "Accounts Manager")
MODE_MATCHED = "Matched Journal Entry"
MODE_UNRESOLVED = "Unresolved cutoff"
MODE_NO_HISTORY = "No prior history"
HISTORY_MODES = (MODE_MATCHED, MODE_UNRESOLVED, MODE_NO_HISTORY)
HISTORY_INPUTS = (
	"historical_file",
	"historical_cutoff",
	"historical_journal_entry",
	"historical_baseline_method",
	"historical_acknowledge_unresolved",
)
HISTORY_METADATA = (
	"historical_status",
	"historical_parcel_count",
	"historical_amount",
	"historical_digest",
	"historical_summary",
	"historical_previewed_on",
	"historical_confirmed_on",
	"historical_confirmed_by",
)
LOCK_KIND = "settle"
JOURNAL_LOCK_KIND = "history-journal"
MONEY_EPSILON = 0.005


class HistorySetupError(PostExError):
	"""The historical baseline cannot be proved from the supplied evidence."""


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
@frappe.whitelist()
def preview(name):
	"""Validate the account's historical inputs and save a reviewable digest."""
	result = run_locked(LOCK_KIND, name, _preview_locked)
	if result.get("skipped"):
		frappe.throw(_("Historical setup is already being changed for this account."))
	return result


@frappe.whitelist()
def confirm(name, digest):
	"""Seed Historical parcel records and confirm the baseline atomically."""
	result = run_locked(LOCK_KIND, name, _confirm_locked, digest=digest)
	if result.get("skipped"):
		frappe.throw(_("Historical setup is already being changed for this account."))
	return result


def apply_blocker(account_doc, from_date=None):
	"""Return why an account is not ready for cutover-free settlement, or None.

	An explicit ``from_date`` is a user-chosen scope, so it is allowed even
	before historical setup.  Without one, the account needs a confirmed
	historical baseline.  A confirmed no-history baseline and an explicitly
	confirmed unresolved cutoff are valid; there is deliberately no blanket
	"allow full history" bypass.
	"""
	if str(from_date or "").strip():
		return None
	status = str(account_doc.get("historical_status") or "").strip()
	if status != "Confirmed":
		return (
			f"Historical coverage is not confirmed for PostEx Account {account_doc.get('name')}. "
			"Open the account, preview and confirm its historical Journal Entry, or set "
			"Reconcile From for an explicitly scoped settlement."
		)
	account_label = account_doc.get("name")
	cutoff = _normalized_date(account_doc.get("historical_cutoff"))
	if not cutoff:
		return f"PostEx Account {account_label} has no valid historical coverage cutoff. Preview it again."
	digest = str(account_doc.get("historical_digest") or "").strip()
	if len(digest) != 64:
		return f"PostEx Account {account_label} has no valid historical membership digest. Preview it again."
	if not account_doc.get("historical_previewed_on") or not account_doc.get("historical_confirmed_on"):
		return f"PostEx Account {account_label} has an incomplete historical preview/confirmation. Preview it again."
	if not str(account_doc.get("historical_confirmed_by") or "").strip():
		return f"PostEx Account {account_label} does not record who confirmed historical coverage."
	mode = str(account_doc.get("historical_baseline_method") or MODE_MATCHED).strip()
	if mode not in HISTORY_MODES:
		return f"PostEx Account {account_label} has an invalid historical baseline method. Preview it again."
	count = cint(account_doc.get("historical_parcel_count"))
	if count < 0:
		return f"PostEx Account {account_label} has an invalid historical parcel count."
	if mode in (MODE_UNRESOLVED, MODE_NO_HISTORY):
		if count or str(account_doc.get("historical_journal_entry") or "").strip():
			return f"PostEx Account {account_label} has inconsistent historical baseline metadata. Preview it again."
		if mode == MODE_UNRESOLVED and not cint(account_doc.get("historical_acknowledge_unresolved")):
			return f"PostEx Account {account_label} does not record the unresolved-cutoff acknowledgement."
		if mode == MODE_NO_HISTORY and (
			cint(account_doc.get("historical_acknowledge_unresolved"))
			or str(account_doc.get("historical_file") or "").strip()
		):
			return f"PostEx Account {account_label} has inconsistent no-history metadata. Preview it again."
		return None
	if count > 0:
		journal = str(account_doc.get("historical_journal_entry") or "").strip()
		if not journal:
			return f"PostEx Account {account_label} has historical parcels but no historical Journal Entry."
		if flt(account_doc.get("historical_amount")) <= 0:
			return f"PostEx Account {account_label} has historical parcels but no valid historical amount."
	return None


def row_issue(config, row):
	"""Return why one still-uncovered row has unresolved historical scope, or None.

	This is deliberately row-local and does not query the ledger: the caller has
	already checked coverage/evidence.  It runs before account readiness and must
	allow normal flows.  The only extra blocks are an unknowable date, an
	unconfirmed *known* historical period, and a return inside a confirmed
	period that has no Historical parcel record (the caller found no evidence).
	"""
	status = str(row.get("status") or "").strip()
	if not status:
		return "Row has no PostEx transaction status; cannot determine historical scope."
	is_return = status == RETURNED
	if is_return:
		when = _normalized_date(row.get("cpr_date"))
		if not when:
			return (
				"Return row has no valid CPR date; cannot determine whether its fee belongs to "
				"the historical period."
			)
	else:
		when = _normalized_date(row.get("cpr_date")) or _normalized_date(row.get("delivered_on"))
		if not when:
			return "Row has no valid CPR or delivery date; cannot determine historical scope."

	account_doc = getattr(config, "account", None)
	if account_doc is None:
		account_doc = config
	cutoff = (
		_normalized_date(account_doc.get("historical_cutoff"))
		if _has(account_doc, "historical_cutoff")
		else ""
	)
	state = (
		str(account_doc.get("historical_status") or "").strip()
		if _has(account_doc, "historical_status")
		else ""
	)

	if not is_return:
		return None
	# A zero-cost return has no expense that could be booked twice; it needs no
	# historical evidence record (historical setup likewise does not seed one).
	if flt(row.get("fee")) + flt(row.get("gst")) <= MONEY_EPSILON:
		return None
	if not cutoff:
		return None
	if when <= cutoff:
		if state == "Confirmed":
			return (
				f"Return on {when} is inside confirmed historical coverage through {cutoff}, but no "
				"Historical settlement record exists for this parcel. Review the historical "
				"baseline instead of posting its return fee again."
			)
		return (
			f"Return on {when} lies in the historical period through {cutoff}, but that historical "
			"coverage is not confirmed. Confirm it on the PostEx Account before applying."
		)
	return None


# ---------------------------------------------------------------------------
# Preview / confirmation internals
# ---------------------------------------------------------------------------
def _preview_locked(account_name):
	doc = _authorized_account(account_name)
	if _is_confirmed(doc):
		frappe.throw(_("Historical coverage is already confirmed and cannot be re-previewed."))
	plan = build_plan(doc)
	now = now_datetime()
	doc.historical_status = "Previewed"
	doc.historical_baseline_method = plan["mode"]
	doc.historical_parcel_count = plan["parcel_count"]
	doc.historical_amount = plan["amount"]
	doc.historical_digest = plan["digest"]
	doc.historical_summary = plan["summary"]
	doc.historical_previewed_on = now
	doc.historical_confirmed_on = None
	doc.historical_confirmed_by = None
	doc.flags.postex_history_setup = True
	try:
		doc.save(ignore_permissions=True)
		frappe.db.commit()
	except Exception:
		frappe.db.rollback()
		raise
	return _result(doc, plan)


def _confirm_locked(account_name, digest=None):
	doc, plan, existing = _prepare_confirmation(account_name, digest)
	if existing is not None:
		return existing
	if plan["journal_entry"]:
		key = hashlib.sha256(plan["journal_entry"].encode("utf-8")).hexdigest()[:32]
		result = run_locked(
			JOURNAL_LOCK_KIND,
			key,
			_apply_under_journal_lock,
			target=account_name,
			digest=digest,
		)
		if result.get("skipped"):
			frappe.throw(_("This historical Journal Entry is being confirmed by another account."))
		return result
	return _apply_confirmation(account_name, digest=digest)


def _apply_under_journal_lock(lock_key, target=None, digest=None):
	"""Adapt run_locked's positional lock name to the real account target."""
	return _apply_confirmation(target, digest=digest)


def _prepare_confirmation(account_name, digest):
	doc = _authorized_account(account_name)
	supplied = str(digest or "").strip()
	if _is_confirmed(doc):
		if supplied and supplied == str(doc.historical_digest or ""):
			return doc, None, _result(doc, None, already_confirmed=True)
		frappe.throw(_("Historical coverage is already confirmed; it cannot be replaced by this action."))
	if str(doc.historical_status or "") != "Previewed" or not str(doc.historical_digest or "").strip():
		frappe.throw(_("Preview the historical coverage before confirming it."))
	if not supplied or supplied != str(doc.historical_digest or "").strip():
		frappe.throw(_("The historical preview is stale or does not match. Preview again."))

	# Re-read the evidence rather than trusting the saved summary.  Anything that
	# changed since Preview (file, cutoff, mapping, Journal Entry) is refused.
	plan = build_plan(doc)
	if plan["digest"] != supplied or plan["digest"] != str(doc.historical_digest or ""):
		frappe.throw(_("The historical evidence changed after Preview. Preview again."))
	if cint(doc.historical_parcel_count) != plan["parcel_count"] or abs(
		flt(doc.historical_amount) - plan["amount"]
	) > MONEY_EPSILON:
		frappe.throw(_("The historical preview totals do not match the current evidence. Preview again."))
	return doc, plan, None


def _apply_confirmation(account_name, digest=None):
	# Called under the per-account and (when applicable) the per-Journal-Entry
	# lock.  Reload and rebuild so a change between Preview and this lock cannot
	# reuse an aggregate allocation.
	doc, plan, existing = _prepare_confirmation(account_name, digest)
	if existing is not None:
		return existing
	config = AccountConfig(doc)
	if plan["journal_entry"]:
		_ensure_journal_unused(config, plan["journal_entry"])

	reason = _historical_reason(doc, plan)
	claimed = []
	try:
		for row in plan["rows"]:
			tracking = row["tracking"]
			previous = parcel_store.claim(config, tracking, "Return")
			if previous is not None:
				raise HistorySetupError(
					f"Parcel {tracking} already has a settlement record "
					f"({previous.get('status') or 'existing'}, "
					f"{previous.get('source') or 'unknown source'}). "
					"Historical setup will not overwrite an existing record."
				)
			claimed.append(tracking)
			per_row_evidence = [
				{
					"document_type": "Journal Entry",
					"document_name": plan["journal_entry"],
					"kind": "return_cost",
					"amount": round(flt(row.get("fee")) + flt(row.get("gst")), 2),
				}
			]
			parcel_store.save(
				config,
				tracking,
				"Return",
				status="Historical",
				snapshot=dict(row),
				source="Historical",
				reason=reason,
				evidence=per_row_evidence,
			)
		doc.historical_status = "Confirmed"
		doc.historical_baseline_method = plan["mode"]
		doc.historical_confirmed_on = now_datetime()
		doc.historical_confirmed_by = (
			getattr(getattr(frappe, "session", None), "user", None) or "Administrator"
		)
		doc.flags.postex_history_setup = True
		doc.save(ignore_permissions=True)
		frappe.db.commit()
	except Exception:
		frappe.db.rollback()
		raise
	return _result(doc, plan, already_confirmed=False, claimed=len(claimed))


def build_plan(account_doc):
	"""Validate all historical evidence and return a digest-bound posting plan."""
	config = AccountConfig(account_doc)
	cutoff = _normalized_date(account_doc.get("historical_cutoff"))
	if not cutoff:
		raise HistorySetupError("Set a valid Covered Through date before previewing.")
	if cutoff > date.today().isoformat():
		raise HistorySetupError("Covered Through cannot be in the future.")

	mode = str(account_doc.get("historical_baseline_method") or MODE_MATCHED).strip()
	if mode not in HISTORY_MODES:
		raise HistorySetupError("Choose Matched Journal Entry or Unresolved cutoff as the baseline method.")
	journal_entry = str(account_doc.get("historical_journal_entry") or "").strip()

	if mode == MODE_UNRESOLVED:
		if not cint(account_doc.get("historical_acknowledge_unresolved")):
			raise HistorySetupError(
				"Tick the acknowledgement to confirm an unresolved historical cutoff. "
				"Old return fees through this date will not be posted automatically."
			)
		if journal_entry:
			raise HistorySetupError(
				"Clear the historical Journal Entry when confirming an unresolved cutoff; "
				"an unmatched entry does not prove parcel membership."
			)
		digest = _membership_digest(config, cutoff, journal_entry, [], mode)
		return {
			"account": config.name,
			"company": config.company,
			"mode": mode,
			"cutoff": cutoff,
			"journal_entry": "",
			"rows": [],
			"parcel_count": 0,
			"amount": 0.0,
			"ignored_zero_cost_returns": 0,
			"digest": digest,
			"summary": (
				f"Unresolved historical cutoff through {cutoff}: no historical parcel records "
				"will be registered. Old returns through this date cannot be posted automatically; "
				"new parcels after the cutoff remain unaffected."
			),
		}

	if mode == MODE_NO_HISTORY:
		if cint(account_doc.get("historical_acknowledge_unresolved")):
			raise HistorySetupError(
				"The unresolved-cutoff acknowledgement does not apply to a merchant with no prior history."
			)
		if journal_entry or str(account_doc.get("historical_file") or "").strip():
			raise HistorySetupError(
				"Clear the historical export and Journal Entry when confirming No prior history. "
				"Attach the export and choose Matched Journal Entry if this account has prior settlements."
			)
		digest = _membership_digest(config, cutoff, "", [], mode)
		return {
			"account": config.name,
			"company": config.company,
			"mode": mode,
			"cutoff": cutoff,
			"journal_entry": "",
			"rows": [],
			"parcel_count": 0,
			"amount": 0.0,
			"ignored_zero_cost_returns": 0,
			"digest": digest,
			"summary": (
				f"No prior PostEx history through {cutoff}. Confirming records an empty baseline; "
				"historical return fees are not registered and future parcels reconcile normally."
			),
		}

	if cint(account_doc.get("historical_acknowledge_unresolved")):
		raise HistorySetupError(
			"The unresolved-cutoff acknowledgement only applies to the Unresolved cutoff method."
		)

	file_path = _attached_path(account_doc.get("historical_file"))
	if not file_path:
		raise HistorySetupError(
			"Attach the historical settlement export, or explicitly choose No prior history for a new account. "
			"A matched baseline without its source export is not allowed."
		)
	rows = []
	ignored_zero = 0
	if file_path:
		try:
			parsed = load_log(file_path)
		except (SettlementLogError, FileNotFoundError, OSError, UnicodeError, ValueError) as exc:
			raise HistorySetupError(f"Could not read the historical settlement export: {exc}") from exc
		by_tracking = {}
		for raw in parsed:
			if str(raw.get("status") or "") != RETURNED:
				continue
			when = _normalized_date(raw.get("cpr_date"))
			if not when:
				raise HistorySetupError(
					f"Historical return row {raw.get('tracking') or raw.get('line')} has no valid "
					"CPR date; fix the evidence or choose an unresolved cutoff."
				)
			if when > cutoff:
				continue
			amount = round(flt(raw.get("fee")) + flt(raw.get("gst")), 2)
			if amount <= MONEY_EPSILON:
				ignored_zero += 1
				continue
			tracking = str(raw.get("tracking") or "").strip()
			if not tracking:
				raise HistorySetupError("A historical return row has no tracking number.")
			if tracking in by_tracking:
				raise HistorySetupError(
					f"Tracking {tracking} appears in more than one historical return row; "
					"the historical membership is ambiguous."
				)
			by_tracking[tracking] = dict(raw)
		rows = [by_tracking[key] for key in sorted(by_tracking)]
	elif journal_entry:
		raise HistorySetupError(
			"Attach the historical settlement export before comparing a historical Journal Entry. "
			"A lump entry without its parcel membership cannot be confirmed."
		)

	amount = round(sum(flt(row.get("fee")) + flt(row.get("gst")) for row in rows), 2)
	if rows:
		if not journal_entry:
			raise HistorySetupError(
				f"{len(rows)} historical return(s) total {amount:.2f}, but no historical Journal Entry is selected."
			)
		_validate_journal(config, journal_entry, amount)
		_ensure_journal_unused(config, journal_entry)
	elif journal_entry:
		raise HistorySetupError(
			"No historical return charges are in the attached export through Covered Through. "
			"Clear the Journal Entry if this account genuinely has no historical return coverage."
		)

	digest = _membership_digest(config, cutoff, journal_entry, rows, mode)
	summary = _summary(rows, amount, cutoff, journal_entry, ignored_zero)
	return {
		"account": config.name,
		"company": config.company,
		"mode": mode,
		"cutoff": cutoff,
		"journal_entry": journal_entry,
		"rows": rows,
		"parcel_count": len(rows),
		"amount": amount,
		"ignored_zero_cost_returns": ignored_zero,
		"digest": digest,
		"summary": summary,
	}


def _validate_journal(config, name, expected_total):
	try:
		doc = frappe.get_doc("Journal Entry", name)
	except Exception as exc:
		raise HistorySetupError(f"Historical Journal Entry {name} could not be loaded: {exc}") from exc
	if cint(doc.get("docstatus")) != 1:
		raise HistorySetupError(f"Historical Journal Entry {name} must be submitted.")
	try:
		doc.check_permission("read")
	except Exception as exc:
		raise HistorySetupError(
			f"Not permitted to read historical Journal Entry {name}: {exc}"
		) from exc
	if str(doc.get("company") or "") != config.company:
		raise HistorySetupError(
			f"Historical Journal Entry {name} belongs to {doc.get('company') or 'no company'}, "
			f"not {config.company}."
		)
	lines = list(doc.get("accounts") or [])
	if not lines:
		raise HistorySetupError(f"Historical Journal Entry {name} has no account lines.")
	debit_total = credit_total = 0.0
	delivery_debit = finance_credit = 0.0
	for line in lines:
		account = str(line.get("account") or "").strip()
		debit = _line_amount(line, "debit")
		credit = _line_amount(line, "credit")
		if debit <= MONEY_EPSILON and credit <= MONEY_EPSILON:
			continue
		if debit < -MONEY_EPSILON or credit < -MONEY_EPSILON:
			raise HistorySetupError(f"Historical Journal Entry {name} contains a negative allocation.")
		if debit > MONEY_EPSILON and credit > MONEY_EPSILON:
			raise HistorySetupError(f"Historical Journal Entry {name} has a line with both debit and credit.")
		if debit > MONEY_EPSILON:
			if account != config.delivery_charges:
				raise HistorySetupError(
					f"Historical Journal Entry {name} debits {account or 'an unknown account'}; "
					f"only {config.delivery_charges} may carry these historical return costs."
				)
			delivery_debit += debit
			debit_total += debit
		else:
			if account != config.finance:
				raise HistorySetupError(
					f"Historical Journal Entry {name} credits {account or 'an unknown account'}; "
					f"only {config.finance} may be the counterpart for these historical return costs."
				)
			finance_credit += credit
			credit_total += credit
	if abs(delivery_debit - expected_total) > 0.01:
		raise HistorySetupError(
			f"Historical Journal Entry {name} debits {config.delivery_charges} "
			f"{delivery_debit:.2f}, but the selected return rows total {expected_total:.2f}. "
			"The lump entry does not match the parcel membership; do not confirm a matched baseline. "
			"Choose Unresolved cutoff to leave these old returns unresolved."
		)
	if abs(finance_credit - expected_total) > 0.01:
		raise HistorySetupError(
			f"Historical Journal Entry {name} credits {config.finance} {finance_credit:.2f}, "
			f"but the selected return rows total {expected_total:.2f}. "
			"The lump entry does not match the parcel membership; do not confirm a matched baseline."
		)
	if abs(debit_total - credit_total) > 0.01:
		raise HistorySetupError(f"Historical Journal Entry {name} is not balanced.")
	if abs(flt(doc.get("total_debit")) - debit_total) > 0.01 or abs(
		flt(doc.get("total_credit")) - credit_total
	) > 0.01:
		raise HistorySetupError(f"Historical Journal Entry {name} totals do not match its account lines.")


def _ensure_journal_unused(config, name):
	"""Refuse an aggregate Journal Entry already bound to parcel evidence.

	The evidence table is append-only.  Reusing one lump entry for another
	account's baseline (or a second allocation in the same account) would count
	the same accounting amount twice.
	"""
	rows = frappe.db.sql(
		"""
		select distinct rec.name as record, rec.account, rec.company, rec.tracking
		from `tabPostEx Settlement Evidence` ev
		join `tabPostEx Settlement Record` rec on rec.name = ev.parent
		where ev.document_type = 'Journal Entry'
		  and ev.document_name = %(entry)s
		limit 5
		""",
		{"entry": name},
		as_dict=True,
	)
	rows = list(rows or [])
	if not rows:
		return
	first = rows[0]
	if str(first.get("account") or "") != config.name or str(first.get("company") or "") != config.company:
		raise HistorySetupError(
			f"Journal Entry {name} is already used as settlement evidence for account "
			f"{first.get('account') or '(unknown)'} ({first.get('company') or 'unknown company'}). "
			"It cannot be allocated again to account {config.name}."
		)
	raise HistorySetupError(
		f"Journal Entry {name} is already used as settlement evidence "
		f"({first.get('record') or 'existing record'}, {first.get('tracking') or 'a parcel'}). "
		"It cannot be allocated a second time."
	)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _authorized_account(name):
	if not name:
		raise HistorySetupError("A PostEx Account is required.")
	frappe.only_for(WRITE_ROLES)
	doc = get_account(name)
	doc.check_permission("write")
	return doc


def _is_confirmed(doc):
	return str(doc.get("historical_status") or "").strip() == "Confirmed"


def _attached_path(value):
	value = str(value or "").strip()
	if not value:
		return ""
	if value.startswith("/private/files/") or value.startswith("/files/"):
		file_name = frappe.db.get_value("File", {"file_url": value}, "name")
	else:
		file_name = value
	if not file_name:
		raise HistorySetupError(f"Could not find the attached historical export {value}.")
	try:
		file_doc = frappe.get_doc("File", file_name)
		file_doc.check_permission("read")
		path = file_doc.get_full_path()
	except Exception as exc:
		raise HistorySetupError(f"Could not load the attached historical export {value}: {exc}") from exc
	if not path or not os.path.exists(path):
		raise HistorySetupError(f"The attached historical export is not on this server ({value}). Re-upload it.")
	return path


def _membership_digest(config, cutoff, journal_entry, rows, mode):
	members = []
	for row in sorted(rows, key=lambda item: str(item.get("tracking") or "")):
		members.append(
			[
				str(row.get("tracking") or ""),
				str(row.get("ref") or ""),
				str(row.get("cpr") or ""),
				str(row.get("cpr_date") or ""),
				str(row.get("delivered_on") or ""),
				round(flt(row.get("fee")), 2),
				round(flt(row.get("gst")), 2),
			]
		)
	payload = {
		"version": 1,
		"account": config.name,
		"company": config.company,
		"delivery_charges": config.delivery_charges,
		"finance": config.finance,
		"cutoff": cutoff,
		"journal_entry": journal_entry,
		"mode": mode,
		"members": members,
	}
	return hashlib.sha256(
		json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
	).hexdigest()


def _summary(rows, amount, cutoff, journal_entry, ignored_zero):
	if not rows:
		return f"No historical return charges through {cutoff}. Confirming records a zero-parcel baseline."
	journal = f" · Journal Entry {journal_entry}" if journal_entry else ""
	extra = f" · {ignored_zero} zero-cost return(s) ignored" if ignored_zero else ""
	return (
		f"{len(rows)} historical return parcel(s) · {amount:,.2f} total return fees · "
		f"covered through {cutoff}{journal}{extra}"
	)


def _historical_reason(doc, plan):
	return (
		f"Historical return fee included in approved coverage through {plan['cutoff']}"
		f" with Journal Entry {plan['journal_entry']} (account {plan['account']})."
	)


def _line_amount(line, kind):
	for fieldname in (f"{kind}_in_account_currency", kind):
		value = line.get(fieldname)
		if value not in (None, ""):
			return flt(value)
	return 0.0


def _normalized_date(value):
	if not value:
		return ""
	if isinstance(value, datetime):
		return value.date().isoformat()
	if isinstance(value, date):
		return value.isoformat()
	text = str(value).strip()
	if not text:
		return ""
	try:
		return datetime.fromisoformat(text.replace("Z", "+00:00")).date().isoformat()
	except ValueError:
		return ""


def _has(obj, fieldname):
	return fieldname in obj if isinstance(obj, dict) else hasattr(obj, fieldname)


def _result(doc, plan=None, already_confirmed=False, claimed=None):
	out = {
		"name": doc.name,
		"status": doc.get("historical_status"),
		"mode": doc.get("historical_baseline_method") or MODE_MATCHED,
		"digest": doc.get("historical_digest"),
		"parcel_count": cint(doc.get("historical_parcel_count")),
		"amount": flt(doc.get("historical_amount")),
		"cutoff": doc.get("historical_cutoff"),
		"journal_entry": doc.get("historical_journal_entry"),
		"summary": doc.get("historical_summary"),
		"previewed_on": str(doc.get("historical_previewed_on") or ""),
		"confirmed_on": str(doc.get("historical_confirmed_on") or ""),
		"confirmed_by": doc.get("historical_confirmed_by"),
		"already_confirmed": bool(already_confirmed),
	}
	if plan is not None:
		out["ignored_zero_cost_returns"] = plan["ignored_zero_cost_returns"]
	if claimed is not None:
		out["claimed"] = claimed
	return out
