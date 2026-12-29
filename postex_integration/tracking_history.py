"""Durable history of PostEx tracking numbers and their commercial evidence.

A Sales Order carries only its *current* courier tracking number, and a
cancellation deliberately clears it before the order is rebooked.  That is the
right operational state, but it must not erase which parcel was previously
booked, why it was replaced, what the customer was expected to pay, or which
existing accounting documents prove the stock and courier cost.

This module records that evidence in ``PostEx Tracking Record``.  It is an
append-oriented audit trail, not a second accounting path:

* one deterministic record per (account, company, tracking number);
* an active or cancelled tracking number is never reused for a new booking;
* replacement source/reason and the previous tracking number are immutable;
* booking, cancellation and settlement evidence only fill or append fields;
* amounts and document links come from the existing booking payload, the
  already-verified zero-value replacement invoice and the posted fee entry;
* nothing is posted and nothing is committed here.  The posting caller owns the
  transaction/savepoint, so history rolls back with the accounting documents.

The accounting ledgers remain the source of truth.  ``verified_collection`` is
the COD amount evidenced by a courier/settlement row, not proof that cash reached
a bank account.  ``sales_invoice`` and ``fee_entry`` point to the documents that
already record the stock/sales and courier-cost consequences.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import date, datetime
from decimal import Decimal

import frappe
from frappe.utils import now_datetime

from .exceptions import PostExError

DOCTYPE = "PostEx Tracking Record"

LIFECYCLES = ("Booked", "Cancelled", "Delivered", "Returned", "Superseded", "Unknown")
ROLES = ("Initial", "Rebooking", "Replacement", "Observed")

# A cancelled identifier is history, never a fresh booking.  Delivered parcels
# may still return, but no terminal/live identifier is allowed to go backwards.
TRANSITIONS = {
	"Booked": {"Booked", "Cancelled", "Delivered", "Returned", "Superseded", "Unknown"},
	"Cancelled": {"Cancelled", "Superseded"},
	"Delivered": {"Delivered", "Returned", "Superseded"},
	"Returned": {"Returned", "Superseded"},
	"Superseded": {"Superseded"},
	"Unknown": {"Unknown", "Cancelled", "Delivered", "Returned", "Superseded"},
}

MONEY_FIELDS = (
	"expected_collection",
	"verified_collection",
	"delivery_fee",
	"delivery_tax",
	"return_fee",
	"return_tax",
)
LINK_FIELDS = ("sales_invoice", "fee_entry", "settlement_record", "booking_log")
TEXT_FIELDS = ("collection_evidence", "cost_evidence")
REASON_FIELDS = ("replacement_reason", "rebooking_reason", "cancellation_reason")
REPLACEABLE_LIFECYCLES = ("Cancelled", "Superseded")
IMMUTABLE_FIELDS = (
	"sales_order",
	"source_sales_order",
	"role",
	"origin",
	"reference_number",
	"replaces_tracking",
)


class TrackingHistoryError(PostExError):
	"""The tracking identity conflicts with already recorded evidence."""


# ---------------------------------------------------------------------------
# Public operations
# ---------------------------------------------------------------------------
def record_booking(
	config,
	sales_order,
	tracking,
	*,
	reference_number=None,
	source=None,
	expected_collection=None,
	lifecycle="Booked",
	booking_log=None,
	replaces_tracking=None,
):
	"""Record a confirmed booking or a tracking number adopted from PostEx.

	An exact repeat is idempotent.  Reusing a cancelled identifier, moving an
	identifier to another Sales Order, or changing what the customer was expected
	to pay is refused.  The caller must not commit: a later failure rolls this
	back together with the Sales Order update.
	"""
	account, company, so_name = _identity(config, sales_order)
	assert_authorized(config, so_name)
	number = _tracking(tracking)
	if not so_name:
		raise TrackingHistoryError("A Sales Order is required for tracking history.")
	if lifecycle not in LIFECYCLES:
		raise TrackingHistoryError(f"Unknown tracking lifecycle: {lifecycle!r}.")

	key = key_for(config, number)
	record = _load(key)
	if record:
		_assert_owner(record, so_name)
		updates = _planned_updates(
			record,
			{
				"lifecycle": lifecycle,
				"reference_number": reference_number,
				"origin": source,
				"expected_collection": expected_collection,
				"booking_log": booking_log,
			},
		)
		return _write(key, updates, record)

	if (sales_order.get("custom_postex_tracking_number") or "").strip() and _tracking(
		sales_order.get("custom_postex_tracking_number")
	) != number:
		# The caller writes the new tracking immediately after this call.  A
		# different old number must already be in history; never silently drop it.
		_assert_previous_is_replaceable(config, so_name, number)

	if replaces_tracking:
		previous = _tracking(replaces_tracking)
		if previous == number:
			raise TrackingHistoryError("A tracking number cannot replace itself.")
		prior = _load(key_for(config, previous))
		if not prior:
			raise TrackingHistoryError(
				f"The previous tracking {previous} has no history; capture it before replacing it."
			)
		if _text(prior.get("sales_order")) != so_name:
			raise TrackingHistoryError(
				f"Previous tracking {previous} belongs to Sales Order {prior.get('sales_order')}, not {so_name}."
			)
		if _text(prior.get("lifecycle")) not in REPLACEABLE_LIFECYCLES:
			raise TrackingHistoryError(
				f"Previous tracking {previous} is {prior.get('lifecycle') or 'Unknown'}; "
				"only a cancelled or superseded tracking can be replaced."
			)
		role, replaces = "Rebooking", previous
		reason, rebooking_reason = _text(sales_order.get("custom_postex_replacement_reason")), _text(
			prior.get("cancellation_reason")
		) or f"Tracking changed from {previous} in {source or 'PostEx sync'}"
	else:
		role, replaces, reason, rebooking_reason = _relationship(config, sales_order, number)
	values = {
		"lifecycle": lifecycle,
		"role": role,
		"origin": source or "booking",
		"reference_number": _text(reference_number),
		"sales_order": so_name,
		"source_sales_order": _text(sales_order.get("custom_postex_replacement_of"))
		or (so_name if role == "Rebooking" else ""),
		"replaces_tracking": replaces,
		"replacement_reason": reason,
		"rebooking_reason": rebooking_reason,
		"expected_collection": expected_collection,
		"booking_log": booking_log,
	}
	return _insert(key, number, account, company, values)


def record_adoption(
	config,
	sales_order,
	tracking,
	*,
	reference_number=None,
	source="sync",
	lifecycle="Booked",
	expected_collection=None,
):
	"""Record a feed or manual adoption of the order's current tracking.

	The identifier is added once, with the first expected collection where
	available.  An existing record for this same Sales Order is accepted only
	while it is still attached to the order: a cancelled/superseded number is
	never revived, and a finished number cannot be reattached after it was
	removed.  An identifier owned by another order is always refused.
	"""
	account, company, so_name = _identity(config, sales_order)
	assert_authorized(config, so_name)
	number = _tracking(tracking)
	if not number:
		raise TrackingHistoryError("A tracking number is required.")
	key = key_for(config, number)
	record = _load(key)
	current = _tracking(sales_order.get("custom_postex_tracking_number"))
	if current and current != number:
		raise TrackingHistoryError(
			f"Sales Order {so_name} currently carries tracking {current}; use record_switch to preserve it before adopting {number}."
		)
	if record:
		_assert_owner(record, so_name)
		state = _text(record.get("lifecycle")) or "Unknown"
		if state in REPLACEABLE_LIFECYCLES:
			# Repeating a terminal cancellation is idempotent while the order
			# still carries that exact identifier.  Any attempt to reactivate
			# it, or adopt it after the order field was cleared, is refused.
			if state == "Cancelled" and current == number and lifecycle == "Cancelled":
				return key
			raise TrackingHistoryError(
				f"Tracking {number} is {state} in history; a cancelled or superseded identifier cannot be adopted again. "
				"Use a new booking or a separate replacement order."
			)
		if current != number and state != "Booked":
			raise TrackingHistoryError(
				f"Tracking {number} is already recorded for Sales Order {so_name} as {state}; "
				"a finished tracking number cannot be reattached. Review the booking history."
			)
		if lifecycle != state:
			# Advance the lifecycle only; the first origin/reference are immutable
			# evidence of how the identifier entered tracking history.
			return record_booking(
				config,
				sales_order,
				number,
				source=None,
				lifecycle=lifecycle,
			)
		return key
	return record_booking(
		config,
		sales_order,
		number,
		reference_number=reference_number,
		source=source,
		lifecycle=lifecycle,
		expected_collection=expected_collection,
	)


def _plan_previous_superseded(
	previous, old, old_key, so_name, number, source, reference_number
):
	"""Preflight preserving the old identifier before the new one is written."""
	note = f"Courier feed replaced tracking {previous} with {number}"
	if not old:
		return (
			"insert",
			old_key,
			{
				"lifecycle": "Superseded",
				"role": "Initial",
				"origin": source or "sync",
				"reference_number": _text(reference_number),
				"sales_order": so_name,
				"cost_evidence": note,
			},
		)
	_assert_owner(old, so_name)
	state = _text(old.get("lifecycle")) or "Unknown"
	if state in REPLACEABLE_LIFECYCLES:
		return "keep", old_key, None
	if state not in ("Booked", "Unknown"):
		raise TrackingHistoryError(
			f"Tracking {previous} is {state}; a delivered or returned tracking number "
			"cannot be silently replaced by the feed. Review the parcel history first."
		)
	return (
		"update",
		old_key,
		_planned_updates(old, {"lifecycle": "Superseded", "cost_evidence": note}),
	)


def _apply_previous_plan(plan, previous, account, company, old):
	kind, old_key, updates = plan
	if kind == "insert":
		_insert(old_key, previous, account, company, updates)
	elif kind == "update":
		_write(old_key, updates, old)
	return old_key


def record_switch(
	config,
	sales_order,
	previous_tracking,
	tracking,
	*,
	reference_number=None,
	source="sync",
	lifecycle="Booked",
	expected_collection=None,
):
	"""Preserve an old identifier when PostEx itself reports a different one.

	The previous number is retained as Superseded (or left Cancelled), and the
	new number explicitly replaces it.  A target that already exists is accepted
	only as the exact same switch being replayed (same owner and previous link);
	a cancelled/superseded or unrelated identifier is never adopted again.
	"""
	account, company, so_name = _identity(config, sales_order)
	assert_authorized(config, so_name)
	previous = _tracking(previous_tracking)
	number = _tracking(tracking)
	if not number:
		raise TrackingHistoryError("A tracking number is required.")
	if not previous or previous == number:
		return record_adoption(
			config,
			sales_order,
			number,
			reference_number=reference_number,
			source=source,
			lifecycle=lifecycle,
			expected_collection=expected_collection,
		)

	old_key = key_for(config, previous)
	old = _load(old_key)
	new_key = key_for(config, number)
	existing = _load(new_key)
	if existing:
		_assert_owner(existing, so_name)
		state = _text(existing.get("lifecycle")) or "Unknown"
		if state in REPLACEABLE_LIFECYCLES:
			raise TrackingHistoryError(
				f"Tracking {number} is {state} in history; a cancelled or superseded identifier cannot replace {previous}."
			)
		if (
			_text(existing.get("replaces_tracking")) != previous
			or state not in ("Booked", "Delivered", "Returned")
		):
			raise TrackingHistoryError(
				f"Tracking {number} is already recorded for Sales Order {so_name} "
				"without being the same tracking switch. Review the booking history instead of reusing it."
			)
		plan = _plan_previous_superseded(
			previous, old, old_key, so_name, number, source, reference_number
		)
		_apply_previous_plan(plan, previous, account, company, old)
		return new_key

	# The order's latest history entry may only be the current previous number
	# (which this switch supersedes).  Another live/terminal entry would make
	# the switch ambiguous and must fail before any history write.
	latest = _latest_record(config, so_name, exclude=number)
	if latest and _tracking(latest.get("tracking")) != previous and _text(
		latest.get("lifecycle")
	) not in REPLACEABLE_LIFECYCLES:
		raise TrackingHistoryError(
			f"Sales Order {so_name} still has tracking {latest.get('tracking')} "
			f"in state {latest.get('lifecycle')}; review before switching to {number}."
		)
	plan = _plan_previous_superseded(
		previous, old, old_key, so_name, number, source, reference_number
	)
	# _plan_previous_superseded has already validated ownership and lifecycle.
	# A key/DB conflict on the new record still belongs to the caller's transaction.
	_apply_previous_plan(plan, previous, account, company, old)
	return record_booking(
		config,
		sales_order,
		number,
		reference_number=reference_number,
		source=source,
		lifecycle=lifecycle,
		replaces_tracking=previous,
		expected_collection=expected_collection,
	)


def record_replacement(
	config,
	sales_order,
	tracking,
	*,
	invoice=None,
	fee_entry=None,
	fee=None,
	tax=None,
	reference_number=None,
	replacement_of=None,
	reason=None,
	source_tracking=None,
	origin="settlement",
):
	"""Record the evidence of an explicitly reviewed zero-COD replacement.

	``replacement_of`` is supplied by the reviewer (or already stored on a new
	Sales Order).  If omitted it is intentionally left blank; no fuzzy/phone/
	amount matching is performed.  The already-verified invoice and posted fee
	entry are stored as links, never re-posted.
	"""
	account, company, so_name = _identity(config, sales_order)
	assert_authorized(config, so_name)
	number = _tracking(tracking)
	if not so_name:
		raise TrackingHistoryError("A Sales Order is required for replacement history.")
	if not number:
		raise TrackingHistoryError("A tracking number is required.")

	key = key_for(config, number)
	record = _load(key)
	if record:
		_assert_owner(record, so_name)
		updates = _planned_updates(
			record,
			{
				"lifecycle": "Delivered",
				"sales_invoice": invoice,
				"fee_entry": fee_entry,
				"delivery_fee": fee,
				"delivery_tax": tax,
				"verified_collection": 0,
				"reference_number": reference_number,
				"replacement_reason": reason or sales_order.get("custom_postex_replacement_reason"),
				"source_sales_order": replacement_of or sales_order.get("custom_postex_replacement_of"),
				"replaces_tracking": source_tracking,
				"collection_evidence": _collection_text(
					reference_number, number, 0, "zero-COD replacement verified"
				),
				"cost_evidence": _cost_text(reference_number, number, fee, tax, fee_entry),
			},
		)
		return _write(key, updates, record)

	prior = _latest_record(config, so_name, exclude=number)
	if prior:
		if prior.get("lifecycle") != "Cancelled":
			raise TrackingHistoryError(
				f"Sales Order {so_name} already has tracking {prior.get('tracking')} "
				f"in state {prior.get('lifecycle')}; a new parcel needs a new replacement order."
			)
		role = "Rebooking"
		replaces = prior.get("tracking")
		rebooking_reason = _text(prior.get("cancellation_reason")) or "Rebooked after a cancelled replacement shipment"
	else:
		linked_source = _text(replacement_of or sales_order.get("custom_postex_replacement_of"))
		why = _text(reason or sales_order.get("custom_postex_replacement_reason"))
		role = "Replacement" if linked_source or why else "Observed"
		replaces = _text(source_tracking) if role == "Replacement" else ""
		rebooking_reason = ""
		if not replaces and linked_source:
			replaces = _latest_tracking_for_order(config, linked_source)

	values = {
		"lifecycle": "Delivered",
		"role": role,
		"origin": origin,
		"reference_number": _text(reference_number),
		"sales_order": so_name,
		"source_sales_order": _text(replacement_of or sales_order.get("custom_postex_replacement_of"))
		or (so_name if role == "Rebooking" else ""),
		"replaces_tracking": replaces,
		"replacement_reason": _text(reason or sales_order.get("custom_postex_replacement_reason")),
		"rebooking_reason": rebooking_reason,
		"expected_collection": 0,
		"verified_collection": 0,
		"delivery_fee": fee,
		"delivery_tax": tax,
		"sales_invoice": invoice,
		"fee_entry": fee_entry,
		"collection_evidence": _collection_text(
			reference_number, number, 0, "zero-COD replacement verified"
		),
		"cost_evidence": _cost_text(reference_number, number, fee, tax, fee_entry),
	}
	return _insert(key, number, account, company, values)


def record_cancellation(config, sales_order, tracking, *, reason=None, source=None):
	"""Keep the identifier and its reason before the Sales Order clears it.

	This is called in the same transaction as the successful PostEx cancellation.
	It never creates accounting entries.  If the identifier was never recorded,
	it is captured now, together with any earlier tracking already in history.
	"""
	account, company, so_name = _identity(config, sales_order)
	assert_authorized(config, so_name)
	number = _tracking(tracking)
	if not so_name or not number:
		raise TrackingHistoryError("A Sales Order and tracking number are required.")
	key = key_for(config, number)
	record = _load(key)
	why = _text(reason)
	if record:
		_assert_owner(record, so_name)
		updates = _planned_updates(
			record,
			{
				"lifecycle": "Cancelled",
				"cancellation_reason": why,
			},
		)
		return _write(key, updates, record)

	role, replaces, replacement_reason, rebooking_reason = _relationship(config, sales_order, number)
	values = {
		"lifecycle": "Cancelled",
		"role": role,
		"origin": source or "cancellation",
		"sales_order": so_name,
		"source_sales_order": _text(sales_order.get("custom_postex_replacement_of"))
		or (so_name if role == "Rebooking" else ""),
		"replaces_tracking": replaces,
		"replacement_reason": replacement_reason,
		"rebooking_reason": rebooking_reason,
		"cancellation_reason": why,
	}
	return _insert(key, number, account, company, values)


def record_settlement(
	config,
	tracking,
	*,
	sales_order=None,
	settlement_record=None,
	event="Delivery",
	collection=None,
	fee=None,
	tax=None,
	invoice=None,
	fee_entry=None,
	source="settlement",
):
	"""Attach already-posted settlement evidence to an existing tracking record.

	This never creates or changes a financial document and never invents a
	tracking record for an unrelated legacy order: it returns ``None`` when no
	history row exists.  ``event`` is the existing parcel event (Delivery,
	Return or Replacement); it decides which cost fields are evidence.
	"""
	account, company, _ = _identity_from_config(config)
	assert_authorized(config, _text(sales_order))
	number = _tracking(tracking)
	if not number:
		raise TrackingHistoryError("A tracking number is required.")
	key = key_for(config, number)
	record = _load(key)
	if not record:
		return None
	if sales_order:
		_assert_owner(record, _text(sales_order))
	if event not in ("Delivery", "Return", "Replacement"):
		raise TrackingHistoryError(f"Unknown settlement event: {event!r}.")

	lifecycle = "Delivered" if event in ("Delivery", "Replacement") else "Returned"
	values = {
		"lifecycle": lifecycle,
		"sales_invoice": invoice,
		"fee_entry": fee_entry,
		"settlement_record": settlement_record,
	}
	if event == "Return":
		values.update({"return_fee": fee, "return_tax": tax, "verified_collection": 0})
	else:
		values.update({"delivery_fee": fee, "delivery_tax": tax, "verified_collection": collection})
	values["collection_evidence"] = _collection_text(
		record.get("reference_number"), number, collection if event != "Return" else 0, event
	)
	values["cost_evidence"] = _cost_text(
		record.get("reference_number") or "",
		number,
		fee,
		tax,
		fee_entry,
		label=f"{event} settlement fee",
	)
	updates = _planned_updates(record, values)
	return _write(key, updates, record)


# ---------------------------------------------------------------------------
# Stable identity and relationship rules
# ---------------------------------------------------------------------------
def assert_tracking_unused(config, tracking):
	"""Refuse a new replacement before creating any order or invoice for a used ID."""
	number = _tracking(tracking)
	if not number:
		raise TrackingHistoryError("A tracking number is required.")
	record = _load(key_for(config, number))
	if record:
		raise TrackingHistoryError(
			f"Tracking {number} is already present in tracking history for Sales Order "
			f"{record.get('sales_order') or 'an earlier order'} "
			f"(state: {record.get('lifecycle') or 'unknown'}). "
			"A cancelled or delivered identifier cannot be reused for a new replacement."
		)
	return True


def key_for(config, tracking):
	account, company, _ = _identity_from_config(config)
	number = _tracking(tracking)
	if not number:
		raise TrackingHistoryError("A tracking number is required.")
	raw = json.dumps([account, company, number], separators=(",", ":"))
	return "PXTR-" + hashlib.sha256(raw.encode()).hexdigest()


def assert_authorized(config, sales_order=None):
	account = _text(_value(config, "name"))
	if not account or not frappe.has_permission("PostEx Account", "read", doc=account):
		raise frappe.PermissionError("Not permitted to record this PostEx tracking history.")
	if sales_order and not frappe.has_permission("Sales Order", "read", doc=sales_order):
		raise frappe.PermissionError("Not permitted to record history for this Sales Order.")


def _identity(config, sales_order):
	account, company, _ = _identity_from_config(config)
	name = _so_name(sales_order)
	if not name:
		raise TrackingHistoryError("A Sales Order is required.")
	return account, company, name


def _identity_from_config(config):
	account = _text(_value(config, "name"))
	company = _text(_value(config, "company"))
	if not account or not company:
		raise TrackingHistoryError("A PostEx account and company are required.")
	return account, company, account


def _relationship(config, sales_order, tracking, allow_active=False):
	so_name = _so_name(sales_order)
	source = _text(sales_order.get("custom_postex_replacement_of"))
	reason = _text(sales_order.get("custom_postex_replacement_reason"))
	if source and source == so_name:
		raise TrackingHistoryError(f"Sales Order {so_name} cannot replace itself.")
	if source:
		return "Replacement", _latest_tracking_for_order(config, source), reason, ""

	prior = _latest_record(config, so_name, exclude=tracking)
	if prior:
		if not allow_active and prior.get("lifecycle") not in REPLACEABLE_LIFECYCLES:
			raise TrackingHistoryError(
				f"Sales Order {so_name} already has tracking {prior.get('tracking')} "
				f"in state {prior.get('lifecycle')}; use a new replacement order to book another parcel."
			)
		return (
			"Rebooking",
			prior.get("tracking"),
			reason,
			_text(prior.get("cancellation_reason")) or "Rebooked after a cancelled shipment",
		)
	return "Initial", "", reason, ""


def _assert_previous_is_replaceable(config, sales_order, current_tracking):
	record = _latest_record(config, sales_order, exclude=current_tracking)
	if record and record.get("lifecycle") not in REPLACEABLE_LIFECYCLES:
		raise TrackingHistoryError(
			f"Sales Order {sales_order} still has tracking {record.get('tracking')} "
			f"in state {record.get('lifecycle')}; it cannot be replaced implicitly."
		)


def _latest_tracking_for_order(config, sales_order):
	record = _latest_record(config, sales_order)
	return _text(record.get("tracking")) if record else ""


def _latest_record(config, sales_order, exclude=None):
	account, company, _ = _identity_from_config(config)
	rows = frappe.get_all(
		DOCTYPE,
		filters={
			"company": company,
			"postex_account": account,
			"sales_order": sales_order,
		},
		fields=[
			"name",
			"tracking",
			"lifecycle",
			"cancellation_reason",
			"first_seen_on",
		],
		order_by="first_seen_on desc, name desc",
		limit=20,
	) or []
	for row in rows:
		record = row if hasattr(row, "get") else {field: row[i] for i, field in enumerate(("name", "tracking", "lifecycle", "cancellation_reason", "first_seen_on"))}
		if exclude and _tracking(record.get("tracking")) == _tracking(exclude):
			continue
		return record
	return None


# ---------------------------------------------------------------------------
# Store internals: insert once, then only fill/append guarded evidence
# ---------------------------------------------------------------------------
def _insert(record_key, tracking, account, company, values):
	now = now_datetime()
	data = {
		"doctype": DOCTYPE,
		"record_key": record_key,
		"tracking": tracking,
		"postex_account": account,
		"company": company,
		"first_seen_on": now,
		"last_seen_on": now,
	}
	data.update({field: value for field, value in values.items() if value not in (None, "")})
	data["known_amounts"] = ",".join(field for field in MONEY_FIELDS if field in data)
	doc = frappe.get_doc(data)
	doc.flags.postex_tracking_store = True
	try:
		doc.insert(ignore_permissions=True)
	except Exception as exc:
		if not _is_duplicate(exc):
			raise
		record = _load(record_key)
		if not record:
			raise TrackingHistoryError(
				"Another booking wrote this tracking record; reload before retrying."
			) from exc
		_assert_owner(record, _text(data.get("sales_order")))
		updates = _planned_updates(record, values)
		return _write(record_key, updates, record)
	# Read-back is cheap and makes a silent naming/normalisation mismatch fail the
	# caller's transaction instead of leaving accounting links unproven.
	if not frappe.db.get_value(DOCTYPE, record_key, "name"):
		raise TrackingHistoryError(f"Tracking record {record_key} could not be read back.")
	return record_key


def _load(record_key):
	exists = frappe.db.get_value(DOCTYPE, record_key, "name")
	if not exists:
		return None
	doc = frappe.get_doc(DOCTYPE, record_key)
	if not doc:
		return None
	if _text(doc.get("record_key")) and _text(doc.get("record_key")) != record_key:
		raise TrackingHistoryError("Tracking record key does not match its stored identity.")
	return doc


def _planned_updates(record, supplied):
	updates = {}
	existing_lifecycle = _text(record.get("lifecycle")) or "Unknown"
	new_lifecycle = _text(supplied.get("lifecycle"))
	if new_lifecycle:
		if new_lifecycle not in LIFECYCLES:
			raise TrackingHistoryError(f"Unknown tracking lifecycle: {new_lifecycle!r}.")
		if new_lifecycle != existing_lifecycle:
			if new_lifecycle not in TRANSITIONS.get(existing_lifecycle, set()):
				raise TrackingHistoryError(
					f"Tracking record is {existing_lifecycle}; it cannot become {new_lifecycle}. "
					"Cancelled tracking numbers are never reopened; use a new tracking number."
				)
			updates["lifecycle"] = new_lifecycle

	for field in IMMUTABLE_FIELDS:
		if field not in supplied:
			continue
		new = supplied.get(field)
		if new in (None, ""):
			continue
		old = record.get(field)
		if old in (None, ""):
			updates[field] = new
		elif _text(old) != _text(new):
			raise TrackingHistoryError(
				f"Tracking record {record.get('name')} already fixes {field} as "
				f"{old!r}; refusing to replace it with {new!r}."
			)

	for field in REASON_FIELDS:
		if field not in supplied:
			continue
		new = _text(supplied.get(field))
		if not new:
			continue
		old = _text(record.get(field))
		if old and old != new:
			raise TrackingHistoryError(
				f"Tracking record {record.get('name')} already has a {field.replace('_', ' ')}."
			)
		if not old:
			updates[field] = new

	# Frappe Currency fields may reload unset amounts as zero.  ``known_amounts``
	# records which money fields carried real evidence at insert time; records
	# written before it existed keep the previous behaviour.
	known_raw = record.get("known_amounts")
	known = set(filter(None, (known_raw or "").split(",")))
	for field in MONEY_FIELDS:
		if field not in supplied:
			continue
		new = _money(supplied.get(field), field)
		if new is None:
			continue
		old_raw = record.get(field)
		if old_raw in (None, "") or (known_raw is not None and field not in known):
			known.add(field)
			updates["known_amounts"] = ",".join(sorted(known))
			updates[field] = new
			continue
		old = _money(old_raw, field)
		if abs(old - new) > 0.005:
			if field == "expected_collection":
				raise TrackingHistoryError(
					f"Tracking record {record.get('name')} already records expected collection "
					f"{old:.2f}; a later booking says {new:.2f}. Review the conflicting booking."
				)
			# The first evidence stays visible; a later statement/sync correction is
			# appended as a conflict note.  Never block the authoritative posting or
			# silently overwrite which figure was seen first.
			text_field = "collection_evidence" if field == "verified_collection" else "cost_evidence"
			note = f"Evidence changed: {field.replace('_', ' ')} was {old:.2f}, later evidence {new:.2f}"
			updates[text_field] = _append_text(updates.get(text_field) or record.get(text_field), note)

	for field in LINK_FIELDS:
		if field not in supplied:
			continue
		new = _text(supplied.get(field))
		if not new:
			continue
		old = _text(record.get(field))
		if not old:
			updates[field] = new
		elif old != new:
			# Multiple settlement/fee documents can legitimately touch one
			# tracking number.  Keep the first link and retain the new name in the
			# evidence text instead of silently replacing the old proof.
			if field in ("settlement_record", "fee_entry", "sales_invoice"):
				text_field = "collection_evidence" if field == "settlement_record" else "cost_evidence"
				addition = f"{field.replace('_', ' ').title()}: {new}"
				updates[text_field] = _append_text(updates.get(text_field) or record.get(text_field), addition)
			elif field == "booking_log":
				raise TrackingHistoryError(
					f"Tracking record {record.get('name')} already links booking log {old}."
				)

	for field in TEXT_FIELDS:
		if field not in supplied:
			continue
		new = _text(supplied.get(field))
		if not new:
			continue
		base = updates.get(field) or record.get(field)
		merged = _append_text(base, new)
		if merged != _text(base):
			updates[field] = merged

	updates["last_seen_on"] = now_datetime()
	return updates


def _write(record_key, updates, record):
	if not updates:
		return record_key
	frappe.db.set_value(DOCTYPE, record_key, updates, update_modified=True)
	return record_key


def _assert_owner(record, sales_order):
	old = _text(record.get("sales_order"))
	if old and old != sales_order:
		raise TrackingHistoryError(
			f"Tracking {record.get('tracking')} is already recorded for Sales Order {old}; "
			f"it cannot be attached to {sales_order}."
		)


# ---------------------------------------------------------------------------
# Small pure helpers
# ---------------------------------------------------------------------------
def _so_name(sales_order):
	if sales_order is None:
		return ""
	return _text(sales_order.get("name")) if hasattr(sales_order, "get") else _text(sales_order)


def _value(config, field):
	return config.get(field) if hasattr(config, "get") else getattr(config, field, None)


def _tracking(value):
	return re.sub(r"\s+", "", _text(value))


def _text(value):
	if value is None:
		return ""
	if isinstance(value, (datetime, date)):
		return value.isoformat()
	return str(value).strip()


def _money(value, field):
	if value in (None, ""):
		return None
	try:
		number = float(Decimal(str(value)))
	except Exception as exc:
		raise TrackingHistoryError(f"{field} is not a number: {value!r}.") from exc
	if not math.isfinite(number):
		raise TrackingHistoryError(f"{field} must be finite.")
	return number


def _append_text(existing, addition):
	old = _text(existing)
	new = _text(addition)
	if not new:
		return old
	if not old:
		return new
	if new in old.splitlines():
		return old
	return old + "\n" + new


def _collection_text(reference, tracking, amount, label):
	money = _money(amount, "verified collection")
	shown = "0.00" if money is None else f"{money:.2f}"
	return f"{label}: {reference or 'no reference'} / {tracking} / verified COD {shown}"


def _cost_text(reference, tracking, fee, tax, fee_entry, label="Courier cost"):
	parts = []
	if fee not in (None, ""):
		parts.append(f"fee {float(Decimal(str(fee))):.2f}")
	if tax not in (None, ""):
		parts.append(f"GST {float(Decimal(str(tax))):.2f}")
	amount = ", ".join(parts) or "no fee recorded"
	return f"{label}: {reference or 'no reference'} / {tracking} / {amount} / entry {fee_entry or 'not required'}"


def _is_duplicate(exc):
	if exc.__class__.__name__ in ("DuplicateEntryError", "IntegrityError"):
		return True
	first = exc.args[0] if getattr(exc, "args", ()) else None
	if first in (1062, 1586):
		return True
	return "Duplicate entry" in str(exc) or "duplicate key" in str(exc).lower()
