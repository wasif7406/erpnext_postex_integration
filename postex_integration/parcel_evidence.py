"""Read-only accounting evidence for one PostEx parcel event.

The ledgers and submitted documents, not a label or coverage status, establish
whether a Delivery, Return or Replacement is already accounted for.  ``verify``
never writes, commits or logs through Frappe.

Returned states:

* ``covered``: the complete event is proved by valid submitted evidence;
* ``new``: nothing conflicts and any work left is provably a safe shortfall;
* ``review``: evidence is missing, ambiguous, malformed, unallocated or
  conflicts with the account/company, so automation must stop.

``missing_fee`` is the remaining Delivery Charges debit (fee + GST), and
``missing_tax`` the remaining tax-withheld debit.  ``outstanding`` is the
invoice's current outstanding amount.  Values are ``None`` when unavailable.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation

import frappe
from frappe.utils import cint, flt, nowdate

from . import replacements
from .constants import POSTEX_COURIER

EVENTS = ("Delivery", "Return", "Replacement")
RECORD_STATUSES = ("Posted", "Historical", "Excluded", "Unresolved")

EVIDENCE_DOCTYPES = {
	"sales_order": "Sales Order",
	"sales_invoice": "Sales Invoice",
	"delivery_note": "Delivery Note",
	"delivery_charges": "Journal Entry",
	"tax_withheld": "Journal Entry",
	"payment": "Payment Entry",
	"return_cost": "Journal Entry",
	"replacement_fee": "Journal Entry",
}
EVENT_KINDS = {
	"Delivery": {"sales_order", "sales_invoice", "delivery_charges", "tax_withheld", "payment"},
	"Return": {"sales_order", "return_cost"},
	"Replacement": {"sales_order", "sales_invoice", "delivery_note", "replacement_fee"},
}

MONEY_EPSILON = 0.005
QTY_EPSILON = 0.000001


class EvidenceError(ValueError):
	"""The available evidence cannot authorize automation."""


# ---------------------------------------------------------------------------
# Small value/read helpers
# ---------------------------------------------------------------------------
def _get(obj, key, default=None):
	if obj is None:
		return default
	if isinstance(obj, Mapping):
		return obj.get(key, default)
	# Frappe Document.get(key, filters=None) is not a mapping lookup for a
	# default value; read attributes first for non-dict documents.
	try:
		return getattr(obj, key)
	except AttributeError:
		getter = getattr(obj, "get", None)
		if callable(getter):
			try:
				value = getter(key)
			except (AttributeError, KeyError, TypeError):
				return default
			return default if value is None else value
		return default


def _text(value):
	return str(value or "").strip()


def _normalize_tracking(value):
	return re.sub(r"\s+", "", _text(value))


def _known_number(obj, key):
	"""Return (is_known, value). Absent/blank is unknown; zero is known."""
	if obj is None:
		return False, 0.0
	raw = _get(obj, key)
	if raw is None or (isinstance(raw, str) and not raw.strip()):
		return False, 0.0
	try:
		number = Decimal(str(raw).strip())
	except (InvalidOperation, ValueError):
		raise EvidenceError(f"{key} is not a valid amount ({raw!r})")
	if not number.is_finite():
		raise EvidenceError(f"{key} must be finite")
	if number < 0:
		raise EvidenceError(f"{key} cannot be negative")
	money = number.quantize(Decimal("0.01"))
	return True, float(money)


def _money(value):
	return round(flt(value), 2)


def _eq(left, right, epsilon=MONEY_EPSILON):
	return abs(flt(left) - flt(right)) <= epsilon


def _doc_name(doc, fallback=None):
	return _text(_get(doc, "name")) or _text(fallback)


def _try_doc(doctype, name):
	name = _text(name)
	if not name:
		return None
	try:
		return frappe.get_doc(doctype, name)
	except Exception as exc:
		# A failed read is never evidence that a document does not exist.  Read
		# errors must stop verification instead of allowing a duplicate posting.
		raise EvidenceError(f"Could not load {doctype} {name}: {exc}")


def _require_doc(doctype, name, context="evidence"):
	doc = _try_doc(doctype, name)
	if doc is None:
		raise EvidenceError(f"Could not load {doctype} {name or '(blank)'} for {context}.")
	return doc


def _check_common(config, doc, doctype, name=None):
	name = _doc_name(doc, name)
	if _text(_get(doc, "company")) != _text(config.company):
		raise EvidenceError(
			f"{doctype} {name} belongs to company {_text(_get(doc, 'company')) or '(blank)'}, "
			f"not {config.company}."
		)
	# Sales Order / Sales Invoice carry custom_postex_account.  Historical rows
	# are allowed to have it blank; a different populated owner is never ours.
	if doctype in ("Sales Order", "Sales Invoice"):
		owner = _text(_get(doc, "custom_postex_account"))
		if owner and owner != _text(config.name):
			raise EvidenceError(
				f"{doctype} {name} belongs to PostEx account {owner}, not {config.name}."
			)


def _submitted(config, doc, doctype, name=None):
	_check_common(config, doc, doctype, name)
	if cint(_get(doc, "docstatus", 0)) != 1:
		raise EvidenceError(
			f"{doctype} {_doc_name(doc, name)} is not submitted (docstatus {_get(doc, 'docstatus')})."
		)


def _add_evidence(result, document_type, document_name, kind, amount):
	document_type = _text(document_type)
	document_name = _text(document_name)
	kind = _text(kind)
	if not document_type or not document_name or not kind:
		raise EvidenceError("Evidence needs document_type, document_name and kind.")
	amount = _money(amount)
	identity = (document_type, document_name, kind)
	for existing in result["evidence"]:
		if (
			existing["document_type"],
			existing["document_name"],
			existing["kind"],
		) == identity:
			if not _eq(existing["amount"], amount):
				raise EvidenceError(
					f"Conflicting evidence amounts for {document_type} {document_name} ({kind})."
				)
			return
	result["evidence"].append(
		{
			"document_type": document_type,
			"document_name": document_name,
			"kind": kind,
			"amount": amount,
		}
	)


def _child_rows(doc, field, doctype):
	rows = _get(doc, field)
	if rows is not None:
		return list(rows)
	name = _doc_name(doc)
	if not name:
		return []
	try:
		return list(
			frappe.get_all(
				doctype,
				filters={"parent": name},
				fields=["*"],
				limit=1000,
			)
			or []
		)
	except Exception as exc:
		raise EvidenceError(f"Could not read {doctype} rows of {name}: {exc}")


def _line_values(row):
	"""Debit and credit amount for one Journal Entry Account row."""
	def pick(long, short):
		value = _get(row, long)
		if value is None:
			value = _get(row, short, 0)
		return flt(value)

	debit = pick("debit_in_account_currency", "debit")
	credit = pick("credit_in_account_currency", "credit")
	if debit < -MONEY_EPSILON or credit < -MONEY_EPSILON:
		raise EvidenceError("Journal Entry has a negative debit or credit line.")
	if debit > MONEY_EPSILON and credit > MONEY_EPSILON:
		raise EvidenceError("Journal Entry line has both debit and credit.")
	return debit, credit


# ---------------------------------------------------------------------------
# Remarks: exact parcel tokens, never a bare substring
# ---------------------------------------------------------------------------
def _remark_mentions(remark, needles):
	remark = str(remark or "")
	for needle in needles or ():
		needle = _text(needle)
		if not needle:
			continue
		# Identifiers contain hyphens/underscores; never match inside a longer
		# identifier or inside a decimal amount.
		pattern = r"(?<![A-Za-z0-9_-])(?<!\d\.)" + re.escape(needle) + r"(?![A-Za-z0-9_-])(?!\.\d)"
		if re.search(pattern, remark, re.IGNORECASE):
			return True
	return False


def _remark_journal_names(config, needles):
	needles = sorted({_text(value) for value in needles or () if _text(value)})
	if not needles:
		return set()
	params = [config.company]
	likes = []
	for needle in needles[:24]:
		likes.append("user_remark like %s")
		params.append(f"%{needle}%")
	try:
		rows = frappe.db.sql(
			f"""
			select name, user_remark
			from `tabJournal Entry`
			where company = %s
			  and docstatus = 1
			  and ({" or ".join(likes)})
			""",
			tuple(params),
			as_dict=True,
		)
	except Exception as exc:
		raise EvidenceError(f"Could not search Journal Entry remarks: {exc}")
	names = set()
	for row in rows or []:
		name = _text(_get(row, "name"))
		if name and _remark_mentions(_get(row, "user_remark"), needles):
			names.add(name)
	return names


def _journal_names_referencing(doctype, name):
	name = _text(name)
	if not name:
		return set()
	try:
		rows = frappe.get_all(
			"Journal Entry Account",
			filters={"reference_type": doctype, "reference_name": name},
			fields=["parent"],
		)
	except Exception as exc:
		raise EvidenceError(f"Could not read Journal Entry references to {doctype} {name}: {exc}")
	return {_text(_get(row, "parent")) for row in rows or [] if _text(_get(row, "parent"))}


# ---------------------------------------------------------------------------
# Record identity/evidence
# ---------------------------------------------------------------------------
def _record_identity(config, row, event, order, record):
	status = _text(_get(record, "status"))
	if status not in RECORD_STATUSES:
		raise EvidenceError(f"Settlement record has unknown status {status or '(blank)'}.")
	tracking = _normalize_tracking(_get(row, "tracking"))
	if _normalize_tracking(_get(record, "tracking")) != tracking:
		raise EvidenceError("Settlement record tracking does not match this log row.")
	if _text(_get(record, "event")) != event:
		raise EvidenceError(
			f"Settlement record event {_text(_get(record, 'event')) or '(blank)'} is not {event}."
		)
	if _text(_get(record, "account")) != _text(config.name):
		raise EvidenceError("Settlement record belongs to another PostEx account.")
	if _text(_get(record, "company")) != _text(config.company):
		raise EvidenceError("Settlement record belongs to another company.")

	order_name = _text(_get(order, "name"))
	record_order = _text(_get(record, "sales_order"))
	if record_order and record_order != order_name:
		raise EvidenceError(
			f"Settlement record belongs to Sales Order {record_order}, not {order_name or '(none)'}."
		)
	return status, _text(_get(record, "invoice"))


def _record_evidence_items(record, event):
	raw = _get(record, "evidence")
	if not isinstance(raw, (list, tuple)) or not raw:
		raise EvidenceError("Settlement record has no verified evidence; status alone is insufficient.")
	allowed = EVENT_KINDS.get(event, set())
	items = []
	seen = set()
	for index, item in enumerate(raw, 1):
		if not hasattr(item, "get") and not hasattr(item, "__getitem__"):
			raise EvidenceError(f"Settlement record evidence row {index} is malformed.")
		document_type = _text(_get(item, "document_type"))
		document_name = _text(_get(item, "document_name"))
		kind = _text(_get(item, "kind"))
		if not document_type or not document_name or not kind:
			raise EvidenceError(f"Settlement record evidence row {index} is incomplete.")
		if kind not in allowed:
			raise EvidenceError(
				f"Settlement record evidence kind {kind!r} is not valid for {event}."
			)
		if document_type != EVIDENCE_DOCTYPES[kind]:
			raise EvidenceError(
				f"Settlement record evidence {kind} must name a {EVIDENCE_DOCTYPES[kind]}, "
				f"not a {document_type}."
			)
		known, amount = _known_number(item, "amount")
		if not known:
			raise EvidenceError(
				f"Settlement record evidence {document_type} {document_name} ({kind}) has no amount."
			)
		identity = (document_type, document_name, kind)
		if identity in seen:
			raise EvidenceError(
				f"Settlement record repeats evidence {document_type} {document_name} ({kind})."
			)
		seen.add(identity)
		items.append(
			{
				"document_type": document_type,
				"document_name": document_name,
				"kind": kind,
				"amount": amount,
			}
		)
	return items


def _record_items_by_kind(items, kinds):
	names = set()
	for item in items:
		if item["kind"] in kinds:
			names.add(item["document_name"])
	return names


def _check_record_evidence_subset(items, result):
	index = {
		(item["document_type"], item["document_name"], item["kind"]): item["amount"]
		for item in result["evidence"]
	}
	for item in items:
		identity = (item["document_type"], item["document_name"], item["kind"])
		if identity not in index:
			raise EvidenceError(
				f"Settlement record claims {item['document_type']} {item['document_name']} "
				f"({item['kind']}), which is not proved by the submitted accounting evidence."
			)
		if not _eq(index[identity], item["amount"]):
			raise EvidenceError(
				f"Settlement record evidence amount for {item['document_name']} ({item['kind']}) "
				f"is {item['amount']:.2f}, ledger evidence is {index[identity]:.2f}."
			)


# ---------------------------------------------------------------------------
# Order / invoice identity
# ---------------------------------------------------------------------------
def _load_order(config, order, row, tracking):
	order_name = _text(_get(order, "name"))
	if not order_name:
		raise EvidenceError("No submitted Sales Order matched this parcel.")
	so = _require_doc("Sales Order", order_name, "the matched parcel")
	_check_common(config, so, "Sales Order", order_name)
	if cint(_get(so, "docstatus", 0)) != 1:
		raise EvidenceError(f"Sales Order {order_name} is not submitted.")
	courier = _text(_get(so, "custom_courier"))
	if courier and courier != POSTEX_COURIER:
		raise EvidenceError(f"Sales Order {order_name} uses courier {courier}, not {POSTEX_COURIER}.")
	stored_tracking = _normalize_tracking(_get(so, "custom_postex_tracking_number"))
	if stored_tracking and stored_tracking != tracking:
		raise EvidenceError(
			f"Sales Order {order_name} tracking {stored_tracking} does not match {tracking}."
		)
	if not stored_tracking:
		ref = _text(_get(row, "ref"))
		refs = {_text(_get(so, "po_no")), _text(_get(so, "shopify_order_number"))}
		if not ref or ref not in refs:
			raise EvidenceError(
				f"Sales Order {order_name} has no matching tracking or order reference for {tracking}."
			)
	return so


def _resolve_invoice(config, so, tracking, event):
	try:
		invoice = replacements._single_invoice(so)
	except Exception as exc:
		raise EvidenceError(f"Sales Invoice resolution failed for {so.get('name')}: {exc}")
	if invoice is None:
		raise EvidenceError(f"Sales Order {so.get('name')} has no submitted Sales Invoice.")
	invoice_name = _doc_name(invoice)
	_submitted(config, invoice, "Sales Invoice", invoice_name)
	if cint(_get(invoice, "is_return")):
		raise EvidenceError(f"Sales Invoice {invoice_name} is a credit note, not a delivery invoice.")
	if _text(_get(invoice, "customer")) != _text(_get(so, "customer")):
		raise EvidenceError(
			f"Sales Invoice {invoice_name} customer differs from Sales Order {so.get('name')}."
		)
	invoice_tracking = _normalize_tracking(_get(invoice, "custom_postex_tracking_number"))
	if invoice_tracking and invoice_tracking != tracking:
		raise EvidenceError(
			f"Sales Invoice {invoice_name} tracking {invoice_tracking} does not match {tracking}."
		)

	_, grand_total = _known_number(invoice, "grand_total")
	_known, _outstanding = _known_number(invoice, "outstanding_amount")
	if not _known:
		raise EvidenceError(f"Sales Invoice {invoice_name} has no outstanding amount.")

	if event == "Delivery":
		items = _child_rows(invoice, "items", "Sales Invoice Item")
		if not items:
			raise EvidenceError(f"Sales Invoice {invoice_name} has no items to prove ownership.")
		for item in items:
			linked = _text(_get(item, "sales_order"))
			if linked != _text(_get(so, "name")):
				raise EvidenceError(
					f"Sales Invoice {invoice_name} contains an item not linked to Sales Order "
					f"{so.get('name')}."
				)
		if flt(grand_total) <= MONEY_EPSILON:
			raise EvidenceError(f"Sales Invoice {invoice_name} is zero-valued for a COD delivery.")
	return invoice


# ---------------------------------------------------------------------------
# Delivery: charges + payout
# ---------------------------------------------------------------------------
def _invoice_charge_je_names(config, so, invoice, row, extra_names):
	linked = set()
	for value in (
		_get(so, "custom_postex_charges_entry"),
		_get(invoice, "custom_postex_charges_entry"),
	):
		if _text(value):
			linked.add(_text(value))
	referenced = _journal_names_referencing("Sales Invoice", _doc_name(invoice))
	referenced |= _journal_names_referencing("Sales Order", _doc_name(so))
	needles = [
		_normalize_tracking(_get(row, "tracking")),
		_text(_get(row, "ref")),
		_doc_name(so),
		_doc_name(invoice),
		_text(_get(so, "po_no")),
		_text(_get(so, "shopify_order_number")),
	]
	remarked = _remark_journal_names(config, needles)
	return linked, referenced | remarked, set(extra_names)


def _je_charges_shape(config, so, invoice, je):
	"""Validate a settlement-charge JE and return its debit/credit split."""
	name = _doc_name(je)
	_submitted(config, je, "Journal Entry", name)
	accounts = _child_rows(je, "accounts", "Journal Entry Account")
	if not accounts:
		raise EvidenceError(f"Journal Entry {name} has no account lines.")

	delivery_debit = delivery_credit = 0.0
	tax_debit = tax_credit = 0.0
	debtors_credit = debtors_debit = 0.0
	finance_credit = finance_debit = 0.0
	unsettled_credit = unsettled_debit = 0.0
	other_accounts = set()
	total_debit = total_credit = 0.0
	invoice_referenced = False

	for line in accounts:
		account = _text(_get(line, "account"))
		debit, credit = _line_values(line)
		total_debit += debit
		total_credit += credit
		if account == _text(config.delivery_charges):
			delivery_debit += debit
			delivery_credit += credit
		elif account == _text(config.tax_withheld):
			tax_debit += debit
			tax_credit += credit
		elif account == _text(config.debtors):
			if debit > MONEY_EPSILON:
				debtors_debit += debit
			if credit > MONEY_EPSILON:
				valid = (
					_text(_get(line, "party_type")) == "Customer"
					and _text(_get(line, "party")) == _text(_get(so, "customer"))
					and _text(_get(line, "reference_type")) == "Sales Invoice"
					and _text(_get(line, "reference_name")) == _doc_name(invoice)
				)
				if not valid:
					raise EvidenceError(
						f"Journal Entry {name} credits Debtors without allocating it to "
						f"Sales Invoice {_doc_name(invoice)} and its customer."
					)
				debtors_credit += credit
		elif account == _text(config.finance):
			finance_debit += debit
			finance_credit += credit
		elif account == _text(config.unsettled_cod):
			unsettled_debit += debit
			unsettled_credit += credit
		else:
			if debit > MONEY_EPSILON or credit > MONEY_EPSILON:
				other_accounts.add(account or "(blank)")

		if (
			_text(_get(line, "reference_type")) == "Sales Invoice"
			and _text(_get(line, "reference_name")) == _doc_name(invoice)
		):
			invoice_referenced = True

	if other_accounts:
		raise EvidenceError(
			f"Journal Entry {name} uses unexpected account(s): {', '.join(sorted(other_accounts))}."
		)
	if delivery_credit > MONEY_EPSILON or tax_credit > MONEY_EPSILON:
		raise EvidenceError(f"Journal Entry {name} credits a charge/tax account.")
	if debtors_debit > MONEY_EPSILON or finance_debit > MONEY_EPSILON or unsettled_debit > MONEY_EPSILON:
		raise EvidenceError(f"Journal Entry {name} has a reverse debit on a settlement account.")
	if not _eq(total_debit, total_credit):
		raise EvidenceError(f"Journal Entry {name} is not balanced.")
	if delivery_debit + tax_debit <= MONEY_EPSILON:
		raise EvidenceError(f"Journal Entry {name} debits neither Delivery Charges nor Tax Withheld.")

	remark = _text(_get(je, "user_remark")) or _text(_get(je, "remark"))
	if not invoice_referenced and not _remark_mentions(remark, [_doc_name(invoice)]):
		raise EvidenceError(f"Journal Entry {name} does not identify Sales Invoice {_doc_name(invoice)}.")

	if debtors_credit + finance_credit + unsettled_credit <= MONEY_EPSILON:
		raise EvidenceError(f"Journal Entry {name} has no settlement credit line.")
	if not _eq(
		debtors_credit + finance_credit + unsettled_credit,
		delivery_debit + tax_debit,
	):
		raise EvidenceError(f"Journal Entry {name} credits do not equal its charge and tax debits.")

	return {
		"name": name,
		"fee": _money(delivery_debit),
		"tax": _money(tax_debit),
		"debtors_credit": _money(debtors_credit),
		"finance_credit": _money(finance_credit),
		"unsettled_credit": _money(unsettled_credit),
	}


def _collect_charge_entries(config, so, invoice, row, extra_names):
	linked, other, required = _invoice_charge_je_names(config, so, invoice, row, extra_names)
	entries = []
	for name in sorted(linked | other | required):
		je = _try_doc("Journal Entry", name)
		is_required = name in required
		is_linked = name in linked
		if je is None:
			if is_required:
				raise EvidenceError(f"Recorded settlement charges entry {name} could not be loaded.")
			continue
		docstatus = cint(_get(je, "docstatus", 0))
		if docstatus != 1:
			if is_required:
				raise EvidenceError(f"Recorded settlement charges entry {name} is not submitted.")
			# A cancelled/draft link is stale and proves no accounting.
			continue
		if _text(_get(je, "company")) != _text(config.company):
			if is_required or is_linked:
				raise EvidenceError(f"Journal Entry {name} belongs to another company.")
			continue
		if not (is_required or is_linked):
			lines = _child_rows(je, "accounts", "Journal Entry Account")
			has_charge_debit = False
			related_invoice = False
			remark = _text(_get(je, "user_remark")) or _text(_get(je, "remark"))
			for line in lines:
				account = _text(_get(line, "account"))
				debit, _credit = _line_values(line)
				if debit > MONEY_EPSILON and account in (
					_text(config.delivery_charges),
					_text(config.tax_withheld),
				):
					has_charge_debit = True
				if (
					_text(_get(line, "reference_type")) == "Sales Invoice"
					and _text(_get(line, "reference_name")) == _doc_name(invoice)
				):
					related_invoice = True
			related_invoice = related_invoice or _remark_mentions(remark, [_doc_name(invoice)])
			if not has_charge_debit or not related_invoice:
				continue
		entries.append(_je_charges_shape(config, so, invoice, je))
	return entries


def _invoice_payment_entries(config, so, invoice, row, extra_names):
	linked = set()
	for value in (
		_get(so, "custom_postex_payout_entry"),
		_get(invoice, "custom_postex_payout_entry"),
	):
		if _text(value):
			linked.add(_text(value))
	referenced = set()
	try:
		rows = frappe.get_all(
			"Payment Entry Reference",
			filters={"reference_doctype": "Sales Invoice", "reference_name": _doc_name(invoice)},
			fields=["parent"],
		)
	except Exception as exc:
		raise EvidenceError(
			f"Could not read Payment Entry allocations to invoice {_doc_name(invoice)}: {exc}"
		)
	for row_value in rows or []:
		if _text(_get(row_value, "parent")):
			referenced.add(_text(_get(row_value, "parent")))
	required = set(extra_names)
	return linked, referenced, required


def _collect_payment_entries(config, so, invoice, row, extra_names):
	linked, referenced, required = _invoice_payment_entries(config, so, invoice, row, extra_names)
	entries = []
	seen = set()
	for name in sorted(linked | referenced | required):
		if name in seen:
			continue
		seen.add(name)
		pe = _try_doc("Payment Entry", name)
		is_required = name in required
		is_linked = name in linked
		if pe is None:
			if is_required:
				raise EvidenceError(f"Recorded Payment Entry {name} could not be loaded.")
			continue
		if cint(_get(pe, "docstatus", 0)) != 1:
			if is_required:
				raise EvidenceError(f"Recorded Payment Entry {name} is not submitted.")
			continue
		if _text(_get(pe, "company")) != _text(config.company):
			raise EvidenceError(f"Payment Entry {name} belongs to another company.")
		if _text(_get(pe, "payment_type")) != "Receive":
			raise EvidenceError(f"Payment Entry {name} is not a Receive payment.")
		if _text(_get(pe, "paid_from")) != _text(config.debtors):
			raise EvidenceError(f"Payment Entry {name} does not pay from Debtors {config.debtors}.")
		if _text(_get(pe, "paid_to")) != _text(config.finance):
			raise EvidenceError(f"Payment Entry {name} does not pay into Courier Finance {config.finance}.")
		if _text(_get(pe, "party_type")) != "Customer" or _text(_get(pe, "party")) != _text(
			_get(so, "customer")
		):
			raise EvidenceError(f"Payment Entry {name} party does not match Sales Order {_doc_name(so)}.")

		references = _child_rows(pe, "references", "Payment Entry Reference")
		allocated_invoice = 0.0
		allocated_total = 0.0
		for reference in references or []:
			allocated_known, allocated = _known_number(reference, "allocated_amount")
			if not allocated_known:
				allocated = 0.0
			if allocated < MONEY_EPSILON:
				if allocated > -MONEY_EPSILON:
					continue
				raise EvidenceError(f"Payment Entry {name} has a negative allocation.")
			ref_doctype = _text(_get(reference, "reference_doctype"))
			if ref_doctype != "Sales Invoice":
				raise EvidenceError(
					f"Payment Entry {name} allocates to a non-invoice reference "
					f"({ref_doctype or '(blank)'}); verify this payout manually."
				)
			allocated_total += allocated
			if _text(_get(reference, "reference_name")) == _doc_name(invoice):
				allocated_invoice += allocated
		if allocated_invoice <= MONEY_EPSILON:
			if is_required or is_linked:
				raise EvidenceError(
					f"Payment Entry {name} has no allocation to Sales Invoice {_doc_name(invoice)}."
				)
			continue
		paid_known, paid_amount = _known_number(pe, "paid_amount")
		if not paid_known:
			raise EvidenceError(f"Payment Entry {name} has no paid amount.")
		if not _eq(allocated_total, paid_amount):
			raise EvidenceError(
				f"Payment Entry {name} allocates {allocated_total:.2f} across its references, "
				f"which does not match its paid amount {paid_amount:.2f}."
			)
		entries.append(
			{
				"name": name,
				"allocated": _money(allocated_invoice),
				"paid_amount": _money(paid_amount),
			}
		)
	return entries


def _expected_delivery_amounts(config, so, row):
	fee_known, fee = _known_number(row, "fee")
	known_gst, gst = _known_number(row, "gst")
	if fee_known != known_gst:
		raise EvidenceError("Log row has only one of FEE / GST; expected courier cost is unknown.")
	if fee_known:
		expected_fee = _money(fee + gst)
	else:
		doc_fee_known, doc_fee = _known_number(so, "custom_postex_delivery_fee")
		doc_gst_known, doc_gst = _known_number(so, "custom_postex_delivery_tax")
		if not (doc_fee_known and doc_gst_known):
			raise EvidenceError("Courier fee/GST is unknown in both the row and the Sales Order.")
		expected_fee = _money(doc_fee + doc_gst)

	cod_known, cod = _known_number(row, "cod")
	order_total_known, order_total = _known_number(so, "grand_total")
	if cod_known and order_total_known and not _eq(cod, order_total):
		raise EvidenceError(
			f"Log COD {cod:.2f} does not match Sales Order {so.get('name')} total {order_total:.2f}."
		)
	withholding_code = cod if cod_known else order_total
	if not cod_known and not order_total_known:
		raise EvidenceError("COD is unavailable to verify withheld tax.")

	itwh_known, itwh = _known_number(row, "itwh")
	stwh_known, stwh = _known_number(row, "stwh")
	if itwh_known != stwh_known:
		raise EvidenceError("Log row has only one of ITWH / STWH; withheld tax is unknown.")
	if itwh_known:
		expected_tax = _money(itwh + stwh)
	else:
		expected_tax = _money(flt(withholding_code) * flt(config.withholding_percent) / 100.0)
	return expected_fee, expected_tax


def _verify_delivery(config, order, row, tracking, result, record_status, record_items):
	so = _load_order(config, order, row, tracking)
	result["sales_order"] = _doc_name(so)
	# The automatic feed synthesizes COD from grand_total. A captured
	# Shopify advance is not a courier payout and must not be posted twice.
	if _get(so, 'custom_shopify_store') and _get(so, 'shopify_order_id'):
		try:
			if frappe.db.exists('DocType', 'Shopify Order Sync Record'):
				payment = frappe.db.get_value('Shopify Order Sync Record', {
					'store': _get(so, 'custom_shopify_store'), 'shopify_order_id': str(_get(so, 'shopify_order_id')),
				}, ['payment_type', 'cod_amount', 'status', 'sales_order'], as_dict=True)
				if payment and (_get(payment, 'status') != 'Verified' or _get(payment, 'sales_order') != _doc_name(so)):
					raise EvidenceError('Shopify collection is on hold or linked to another order. Verify before settlement.')
				if payment and (_get(payment, 'payment_type') != 'COD' or not _eq(_get(payment, 'cod_amount'), _get(so, 'grand_total'))):
					raise EvidenceError('Non-full Shopify COD: reconcile Shopify receipts and courier collection manually.')
		except EvidenceError:
			raise
		except Exception as exc:
			raise EvidenceError('Cannot verify Shopify collection type.') from exc
	invoice = _resolve_invoice(config, so, tracking, "Delivery")
	result["invoice"] = _doc_name(invoice)
	cod_known, row_cod = _known_number(row, "cod")
	if cod_known and row_cod <= MONEY_EPSILON:
		raise EvidenceError(
			"Delivered zero-COD row belongs to Replacement review, not Delivery settlement."
		)

	expected_fee, expected_tax = _expected_delivery_amounts(config, so, row)
	outstanding_known, outstanding = _known_number(invoice, "outstanding_amount")
	if not outstanding_known:
		raise EvidenceError(f"Sales Invoice {_doc_name(invoice)} outstanding amount is unknown.")
	if outstanding < -MONEY_EPSILON:
		raise EvidenceError(f"Sales Invoice {_doc_name(invoice)} has negative outstanding {outstanding:.2f}.")
	grand_known, grand_total = _known_number(invoice, "grand_total")
	if not grand_known:
		raise EvidenceError(f"Sales Invoice {_doc_name(invoice)} has no grand total.")
	order_total_known, order_total = _known_number(so, "grand_total")
	if not order_total_known:
		raise EvidenceError(f"Sales Order {_doc_name(so)} has no grand total.")
	if not _eq(grand_total, order_total):
		raise EvidenceError(
			f"Sales Invoice {_doc_name(invoice)} total {grand_total:.2f} does not match "
			f"Sales Order {_doc_name(so)} total {order_total:.2f}."
		)
	if _known_number(row, "cod")[0]:
		_, csv_cod = _known_number(row, "cod")
		if not _eq(grand_total, csv_cod):
			raise EvidenceError(
				f"Sales Invoice {_doc_name(invoice)} total {grand_total:.2f} does not match "
				f"log COD {csv_cod:.2f}."
			)

	result["outstanding"] = _money(outstanding)

	extra_jes = _record_items_by_kind(record_items or [], {"delivery_charges", "tax_withheld"})
	extra_pes = _record_items_by_kind(record_items or [], {"payment"})
	charge_entries = _collect_charge_entries(config, so, invoice, row, extra_jes)
	payment_entries = _collect_payment_entries(config, so, invoice, row, extra_pes)

	booked_fee = _money(sum(item["fee"] for item in charge_entries))
	booked_tax = _money(sum(item["tax"] for item in charge_entries))
	if booked_fee > expected_fee + MONEY_EPSILON:
		raise EvidenceError(
			f"Delivery Charges already booked {booked_fee:.2f} exceed the expected {expected_fee:.2f}."
		)
	if booked_tax > expected_tax + MONEY_EPSILON:
		raise EvidenceError(
			f"Tax withheld already booked {booked_tax:.2f} exceeds the expected {expected_tax:.2f}."
		)

	missing_fee = 0.0 if _eq(booked_fee, expected_fee) else _money(max(expected_fee - booked_fee, 0.0))
	missing_tax = 0.0 if _eq(booked_tax, expected_tax) else _money(max(expected_tax - booked_tax, 0.0))
	missing_total = _money(missing_fee + missing_tax)
	result["missing_fee"] = missing_fee
	result["missing_tax"] = missing_tax

	_add_evidence(result, "Sales Order", _doc_name(so), "sales_order", flt(_get(so, "grand_total")))
	_add_evidence(result, "Sales Invoice", _doc_name(invoice), "sales_invoice", grand_total)
	for item in charge_entries:
		if item["fee"] > MONEY_EPSILON:
			_add_evidence(result, "Journal Entry", item["name"], "delivery_charges", item["fee"])
		if item["tax"] > MONEY_EPSILON:
			_add_evidence(result, "Journal Entry", item["name"], "tax_withheld", item["tax"])
	for item in payment_entries:
		_add_evidence(result, "Payment Entry", item["name"], "payment", item["allocated"])

	booked_charge_debit = _money(booked_fee + booked_tax)
	charge_debtors_credit = _money(sum(item["debtors_credit"] for item in charge_entries))
	payment_total = _money(sum(item["allocated"] for item in payment_entries))
	expected_payment = _money(max(grand_total - (expected_fee + expected_tax), 0.0))

	if payment_total > MONEY_EPSILON and not _eq(payment_total, expected_payment):
		raise EvidenceError(
			f"Submitted payout allocation {payment_total:.2f} does not match expected net payout "
			f"{expected_payment:.2f} (partial, excess or missing allocation)."
		)

	if missing_total <= MONEY_EPSILON:
		if outstanding <= MONEY_EPSILON:
			if payment_total > MONEY_EPSILON:
				if not _eq(charge_debtors_credit + payment_total, grand_total):
					raise EvidenceError(
						f"Invoice {_doc_name(invoice)} is paid, but charge allocation "
						f"{charge_debtors_credit:.2f} plus payouts {payment_total:.2f} does not "
						f"equal its total {grand_total:.2f}."
					)
			elif expected_payment <= MONEY_EPSILON and _eq(charge_debtors_credit, grand_total):
				# Charges alone clear the receivable (fee+tax >= invoice total); no
				# courier payout is expected for this invoice.
				pass
			else:
				raise EvidenceError(
					f"Sales Invoice {_doc_name(invoice)} has no outstanding amount but no "
					f"submitted payout or full charge allocation proves how it was closed "
					f"(expected net payout {expected_payment:.2f})."
				)
			result["state"] = "covered"
			result["reason"] = "Delivery charges, withholding tax and invoice settlement are verified."
			return
		# Charges are complete but the invoice still has an outstanding amount.
		if payment_total > MONEY_EPSILON:
			raise EvidenceError(
				f"Submitted payout {payment_total:.2f} already exists but Sales Invoice "
				f"{_doc_name(invoice)} still has {outstanding:.2f} outstanding."
			)
		if expected_payment <= MONEY_EPSILON:
			raise EvidenceError(
				f"Charges exceed or equal Sales Invoice {_doc_name(invoice)} total, but it still "
				f"has {outstanding:.2f} outstanding."
			)
		if not _eq(charge_debtors_credit, booked_charge_debit):
			raise EvidenceError(
				f"Booked charges {booked_charge_debit:.2f} credited only "
				f"{charge_debtors_credit:.2f} to Debtors while the invoice remains outstanding."
			)
		if not _eq(charge_debtors_credit + outstanding, grand_total):
			raise EvidenceError(
				f"Sales Invoice {_doc_name(invoice)} outstanding {outstanding:.2f} is inconsistent "
				f"with its {grand_total:.2f} total and booked credits."
			)
		if not _eq(outstanding, expected_payment):
			raise EvidenceError(
				f"Sales Invoice {_doc_name(invoice)} outstanding {outstanding:.2f} does not match "
				f"the expected net payout {expected_payment:.2f}."
			)
		result["state"] = "new"
		result["reason"] = f"Charges are booked; expected net payout {outstanding:.2f} is missing."
		return

	# Some charges or withholding tax are still missing.
	if payment_total > MONEY_EPSILON:
		if outstanding > MONEY_EPSILON:
			# A payout already reduced the invoice.  The missing charge posting must
			# be the only thing left before the invoice clears to zero.
			if not _eq(charge_debtors_credit, booked_charge_debit):
				raise EvidenceError(
					f"Booked partial charges {booked_charge_debit:.2f} credited only "
					f"{charge_debtors_credit:.2f} to Debtors while {outstanding:.2f} remains."
				)
			if not _eq(charge_debtors_credit + payment_total + outstanding, grand_total):
				raise EvidenceError(
					f"Sales Invoice {_doc_name(invoice)} outstanding {outstanding:.2f} does not "
					f"agree with charges {charge_debtors_credit:.2f} and payouts {payment_total:.2f}."
				)
			if outstanding > missing_total + MONEY_EPSILON:
				raise EvidenceError(
					f"Submitted payout {payment_total:.2f} and invoice outstanding {outstanding:.2f} "
					f"would remain after the {missing_total:.2f} missing charges; partial payout "
					"requires review."
				)
			result["state"] = "new"
			result["reason"] = (
				f"Payout is fully allocated; {missing_total:.2f} missing charges will clear the "
				f"remaining {outstanding:.2f} invoice balance."
			)
			return
		# A payout is allocated while the invoice is already zero, but charges are
		# still missing.  Identity proves whether those charges can be posted
		# without double-paying.
		if not _eq(charge_debtors_credit + payment_total, grand_total):
			raise EvidenceError(
				f"Sales Invoice {_doc_name(invoice)} is closed, but charge allocation "
				f"{charge_debtors_credit:.2f} plus payouts {payment_total:.2f} does not equal "
				f"its total {grand_total:.2f}."
			)
		raise EvidenceError(
			f"Sales Invoice {_doc_name(invoice)} is already closed while {missing_total:.2f} "
			"of charges remain; verify the partial accounting manually."
		)

	# No payout exists yet.  Existing charges must be internally consistent.
	if outstanding <= MONEY_EPSILON:
		raise EvidenceError(
			f"Invoice {_doc_name(invoice)} is already closed while {missing_total:.2f} of "
			"charges/withholding remain; verify how it was paid before reposting charges."
		)
	if not _eq(charge_debtors_credit, booked_charge_debit):
		raise EvidenceError(
			f"Booked partial charges {booked_charge_debit:.2f} credited only "
			f"{charge_debtors_credit:.2f} to Debtors while {outstanding:.2f} remains."
		)
	if not _eq(charge_debtors_credit + outstanding, grand_total):
		raise EvidenceError(
			f"Sales Invoice {_doc_name(invoice)} outstanding {outstanding:.2f} is inconsistent "
			f"with its {grand_total:.2f} total and booked credits {charge_debtors_credit:.2f}."
		)
	# After the remaining charges land, either charges clear the invoice (when
	# the expected fee equals or exceeds its total) or the net payout remains.
	result["state"] = "new"
	result["reason"] = (
		f"{missing_total:.2f} of charges/withholding remain; then the net payout for the "
		"remaining invoice balance is posted."
	)

# ---------------------------------------------------------------------------
# Return: one courier cost, never an invoice payment
# ---------------------------------------------------------------------------
def _expected_return_cost(config, so, row):
	fee_known, fee = _known_number(row, "fee")
	gst_known, gst = _known_number(row, "gst")
	if fee_known or gst_known:
		if not (fee_known and gst_known):
			raise EvidenceError("Log row has only one of FEE / GST; return cost is unknown.")
		return _money(fee + gst)
	if so is not None:
		values = []
		for field in (
			"custom_postex_delivery_fee",
			"custom_postex_delivery_tax",
			"custom_postex_reversal_fee",
			"custom_postex_reversal_tax",
		):
			known, value = _known_number(so, field)
			if not known:
				values = []
				break
			values.append(value)
		if values:
			return _money(sum(values))
	raise EvidenceError("Return courier cost is unknown in the log row and Sales Order.")


def _return_cost_shape(config, je, allow_historical_credit=False):
	"""Return debit total for a valid Dr Delivery Charges / Cr Finance (or
	historical suspense) return-cost Journal Entry; raise otherwise."""
	name = _doc_name(je)
	_submitted(config, je, "Journal Entry", name)
	accounts = _child_rows(je, "accounts", "Journal Entry Account")
	if not accounts:
		raise EvidenceError(f"Journal Entry {name} has no account lines.")
	allowed_credits = {_text(config.finance)}
	if allow_historical_credit and _text(_get(config, "unaccounted")):
		allowed_credits.add(_text(_get(config, "unaccounted")))
	delivery_debit = 0.0
	allowed_credit = 0.0
	total_debit = total_credit = 0.0
	for line in accounts:
		account = _text(_get(line, "account"))
		debit, credit = _line_values(line)
		total_debit += debit
		total_credit += credit
		if account == _text(config.delivery_charges):
			delivery_debit += debit
			if credit > MONEY_EPSILON:
				raise EvidenceError(f"Journal Entry {name} credits Delivery Charges.")
		elif account in allowed_credits:
			if debit > MONEY_EPSILON:
				raise EvidenceError(f"Journal Entry {name} debits settlement/wallet credit account {account}.")
			allowed_credit += credit
		elif debit > MONEY_EPSILON or credit > MONEY_EPSILON:
			raise EvidenceError(
				f"Journal Entry {name} touches unexpected account {account or '(blank)'}; "
				"not a return-cost entry."
			)
	if delivery_debit <= MONEY_EPSILON:
		raise EvidenceError(f"Journal Entry {name} debits no Delivery Charges.")
	if allowed_credit <= MONEY_EPSILON:
		raise EvidenceError(f"Journal Entry {name} credits no allowed courier wallet account.")
	if not _eq(total_debit, total_credit):
		raise EvidenceError(f"Journal Entry {name} is not balanced.")
	if not _eq(delivery_debit, allowed_credit):
		raise EvidenceError(
			f"Journal Entry {name} Delivery Charges debit {delivery_debit:.2f} does not equal "
			f"its wallet credit {allowed_credit:.2f}."
		)
	return _money(delivery_debit)


def _return_candidate_is_delivery_charge(config, so, je):
	"""True for a clearly-delivery settlement entry that must not count as return."""
	name = _doc_name(je)
	charge_links = {_text(_get(so, "custom_postex_charges_entry"))}
	invoice_name = _text(_get(so, "custom_postex_sales_invoice"))
	remark = _text(_get(je, "user_remark")) or _text(_get(je, "remark"))
	if name in charge_links:
		return True
	if invoice_name and _remark_mentions(remark, [invoice_name]):
		return True
	for line in _child_rows(je, "accounts", "Journal Entry Account"):
		account = _text(_get(line, "account"))
		debit, credit = _line_values(line)
		if account == _text(config.debtors) and (debit > MONEY_EPSILON or credit > MONEY_EPSILON):
			return True
		if (
			invoice_name
			and _text(_get(line, "reference_type")) == "Sales Invoice"
			and _text(_get(line, "reference_name")) == invoice_name
		):
			return True
	return False


def _collect_return_entries(config, so, row, extra_names):
	linked = set()
	value = _text(_get(so, "custom_postex_return_charges_entry"))
	if value:
		linked.add(value)
	referenced = _journal_names_referencing("Sales Order", _doc_name(so))
	needles = [
		_normalize_tracking(_get(row, "tracking")),
		_text(_get(row, "ref")),
		_doc_name(so),
		_text(_get(so, "po_no")),
		_text(_get(so, "shopify_order_number")),
	]
	remarked = _remark_journal_names(config, needles)
	required = set(extra_names)
	found = []
	for name in sorted(linked | referenced | remarked | required):
		je = _try_doc("Journal Entry", name)
		is_required = name in required
		is_linked = name in linked
		if je is None:
			if is_required:
				raise EvidenceError(f"Recorded return-cost Journal Entry {name} could not be loaded.")
			continue
		if cint(_get(je, "docstatus", 0)) != 1:
			if is_required:
				raise EvidenceError(f"Recorded return-cost Journal Entry {name} is not submitted.")
			continue
		if _text(_get(je, "company")) != _text(config.company):
			if is_required or is_linked:
				raise EvidenceError(f"Journal Entry {name} belongs to another company.")
			continue
		if not (is_required or is_linked):
			if _return_candidate_is_delivery_charge(config, so, je):
				continue
			# Ignore unrelated JEs that do not debit Delivery Charges at all.
			has_charge_debit = False
			for line in _child_rows(je, "accounts", "Journal Entry Account"):
				debit, _credit = _line_values(line)
				if _text(_get(line, "account")) == _text(config.delivery_charges) and debit > MONEY_EPSILON:
					has_charge_debit = True
					break
			if not has_charge_debit:
				continue
		found.append(
			{
				"name": name,
				"doc": je,
				"amount": _return_cost_shape(config, je, allow_historical_credit=False),
			}
		)
	return found


def _verify_historical_return(config, so, row, tracking, result, record, record_items):
	if so is not None:
		result["sales_order"] = _doc_name(so)
		_add_evidence(result, "Sales Order", _doc_name(so), "sales_order", flt(_get(so, "grand_total")))
	expected = _expected_return_cost(config, so, row)
	result["missing_fee"] = expected
	result["missing_tax"] = 0.0
	result["outstanding"] = None
	if not record_items:
		raise EvidenceError("Historical return has no recorded allocation evidence.")
	return_items = [item for item in record_items if item["kind"] == "return_cost"]
	if not return_items:
		raise EvidenceError("Historical return has no return-cost allocation evidence.")
	allocated = 0.0
	seen_entries = set()
	for item in record_items:
		if item["kind"] == "sales_order":
			if so is None:
				raise EvidenceError(
					f"Historical return evidence names Sales Order {item['document_name']} but none was resolved."
				)
			if item["document_name"] != _doc_name(so):
				raise EvidenceError("Historical return evidence names another Sales Order.")
			if not _eq(item["amount"], _money(flt(_get(so, "grand_total")))):
				raise EvidenceError("Historical return Sales Order evidence amount does not match the order.")
			continue
		if item["kind"] != "return_cost":
			raise EvidenceError(f"Historical return cannot be proved by evidence kind {item['kind']}.")
		if item["document_name"] in seen_entries:
			raise EvidenceError(f"Historical return repeats allocation on Journal Entry {item['document_name']}.")
		seen_entries.add(item["document_name"])
		amount = item["amount"]
		if amount <= MONEY_EPSILON:
			raise EvidenceError("Historical return allocation amount must be greater than zero.")
		je = _require_doc("Journal Entry", item["document_name"], "historical return allocation")
		pool = _return_cost_shape(config, je, allow_historical_credit=True)
		if amount > pool + MONEY_EPSILON:
			raise EvidenceError(
				f"Historical return allocation {amount:.2f} exceeds Journal Entry "
				f"{item['document_name']} courier-cost pool {pool:.2f}."
			)
		allocated += amount
		_add_evidence(result, "Journal Entry", item["document_name"], "return_cost", amount)
	if not _eq(allocated, expected):
		raise EvidenceError(
			f"Historical return allocation {allocated:.2f} does not cover expected courier cost {expected:.2f}."
		)
	result["missing_fee"] = 0.0
	result["state"] = "covered"
	result["reason"] = (
		f"Historical return cost {expected:.2f} is covered by verified Journal Entry allocation "
		"evidence."
	)


def _verify_return(config, order, row, tracking, result, record, record_status, record_items):
	# Historical records may cover a return without a resolved Sales Order, but
	# only through a submitted historical cost entry and an explicit allocation.
	if record_status == "Historical":
		so = None
		if _text(_get(order, "name")):
			so = _load_order(config, order, row, tracking)
		return _verify_historical_return(config, so, row, tracking, result, record, record_items)

	if not _text(_get(order, "name")):
		raise EvidenceError("No submitted Sales Order matched this return.")
	so = _load_order(config, order, row, tracking)
	result["sales_order"] = _doc_name(so)
	expected = _expected_return_cost(config, so, row)
	result["missing_fee"] = expected
	result["missing_tax"] = 0.0
	result["outstanding"] = None
	extra_jes = _record_items_by_kind(record_items or [], {"return_cost"})
	entries = _collect_return_entries(config, so, row, extra_jes)
	booked = _money(sum(item["amount"] for item in entries))
	if booked > expected + MONEY_EPSILON:
		raise EvidenceError(
			f"Return courier cost already booked {booked:.2f} exceeds expected {expected:.2f}."
		)
	_add_evidence(result, "Sales Order", _doc_name(so), "sales_order", flt(_get(so, "grand_total")))
	for item in entries:
		_add_evidence(result, "Journal Entry", item["name"], "return_cost", item["amount"])
	missing = _money(max(expected - booked, 0.0)) if not _eq(booked, expected) else 0.0
	result["missing_fee"] = missing
	if _eq(booked, expected):
		result["state"] = "covered"
		result["reason"] = "Return courier cost is fully booked."
	else:
		result["state"] = "new"
		result["reason"] = f"Return courier cost {missing:.2f} remains to be booked."


# ---------------------------------------------------------------------------
# Replacement: existing zero order/invoice, stock and fee
# ---------------------------------------------------------------------------
def _replacement_expected_fee(config, so, row):
	fee_known, fee = _known_number(row, "fee")
	gst_known, gst = _known_number(row, "gst")
	if fee_known or gst_known:
		if not (fee_known and gst_known):
			raise EvidenceError("Log row has only one of FEE / GST; replacement fee is unknown.")
		return _money(fee + gst)
	if so is not None:
		doc_fee_known, doc_fee = _known_number(so, "custom_postex_delivery_fee")
		doc_gst_known, doc_gst = _known_number(so, "custom_postex_delivery_tax")
		if doc_fee_known and doc_gst_known:
			return _money(doc_fee + doc_gst)
	raise EvidenceError("Replacement courier fee/GST is unknown in the row and Sales Order.")


def _replacement_ctx(config, so, row, tracking, fee_total):
	fee_known, fee = _known_number(row, "fee")
	gst_known, gst = _known_number(row, "gst")
	if not (fee_known and gst_known):
		if so is not None:
			dfk, df = _known_number(so, "custom_postex_delivery_fee")
			gk, dg = _known_number(so, "custom_postex_delivery_tax")
			if dfk and gk:
				fee, gst = df, dg
			else:
				fee = gst = 0.0
		else:
			fee = gst = 0.0
	return {
		"tracking": tracking,
		"ref": _text(_get(row, "ref")),
		"fee": fee,
		"gst": gst,
		"fee_total": fee_total,
		"fee_date": _text(_get(row, "cpr_date")) or _text(_get(so, "custom_postex_delivered_on")) or nowdate(),
		"doc_date": _text(_get(so, "custom_postex_delivered_on")) or _text(_get(row, "delivered_on")) or nowdate(),
	}


def _verify_replacement(config, order, row, tracking, result, record_status, record_items):
	cod_known, row_cod = _known_number(row, "cod")
	if cod_known and abs(row_cod) > MONEY_EPSILON:
		raise EvidenceError(
			f"Replacement event requires a zero-COD row, not COD {row_cod:.2f}."
		)
	if not _text(_get(order, "name")):
		# No Sales Order exists yet: replacement Add may create one.  A posted or
		# historical record without the order cannot be proved from live docs.
		if record_status in ("Posted", "Historical"):
			raise EvidenceError("Replacement record exists but no Sales Order is present to verify it.")
		# A replacement is delivered with zero COD; any known row fee is the
		# proposed expense.  Unknown remains None, never treated as zero.
		try:
			fee = _replacement_expected_fee(config, None, row)
			missing_fee = fee
		except EvidenceError:
			missing_fee = None
		result["missing_fee"] = missing_fee
		result["missing_tax"] = 0.0
		result["outstanding"] = None
		result["state"] = "new"
		result["reason"] = "No Sales Order exists yet; a replacement order may be created explicitly."
		return

	so = _load_order(config, order, row, tracking)
	result["sales_order"] = _doc_name(so)
	# replacements verifies zero-valued order, single item, company/account,
	# Delivered/tracking, invoice chain, posted stock and actual stock ledger.
	ctx = _replacement_ctx(config, so, row, tracking, 0.0)
	try:
		replacements._verify_order(config, so, ctx)
		invoice = replacements._single_invoice(so)
		if invoice is None:
			raise EvidenceError(f"Replacement order {_doc_name(so)} has no submitted Sales Invoice.")
		result["invoice"] = _doc_name(invoice)
		replacements._verify_invoice_and_stock(config, so, invoice, tracking)
	except EvidenceError:
		raise
	except Exception as exc:
		raise EvidenceError(f"Replacement order/stock verification failed: {exc}")

	invoice_name = _doc_name(invoice)
	grand_known, invoice_total = _known_number(invoice, "grand_total")
	outstanding_known, outstanding = _known_number(invoice, "outstanding_amount")
	if not (grand_known and outstanding_known):
		raise EvidenceError(f"Sales Invoice {invoice_name} totals are unavailable.")
	result["outstanding"] = _money(outstanding)
	fee_total = _replacement_expected_fee(config, so, row)
	ctx = _replacement_ctx(config, so, row, tracking, fee_total)

	record_fee_names = _record_items_by_kind(record_items or [], {"replacement_fee"})
	link_fields = [
		value
		for value in (
			_text(_get(so, "custom_postex_charges_entry")),
			_text(_get(invoice, "custom_postex_charges_entry")),
		)
		if value
	]
	linked_names = list(dict.fromkeys(link_fields + sorted(record_fee_names)))
	try:
		rows = replacements._fee_ledger_rows(
			config, ctx, so, _doc_name(so), invoice_name, linked_names
		)
		booked, entries = replacements._summarise_fee_ledger(
			rows, config, fee_total, linked_entries=linked_names
		)
	except EvidenceError:
		raise
	except Exception as exc:
		raise EvidenceError(f"Replacement fee ledger verification failed: {exc}")
	booked = _money(booked)
	if booked > fee_total + MONEY_EPSILON:
		raise EvidenceError(
			f"Replacement courier fee already booked {booked:.2f} exceeds required {fee_total:.2f}."
		)

	fee_by_entry = {}
	for item in rows or []:
		name = _text(_get(item, "entry"))
		if name in entries and _text(_get(item, "account")) == _text(config.delivery_charges):
			fee_by_entry[name] = _money(fee_by_entry.get(name, 0.0) + flt(_get(item, "debit")))
	result["missing_fee"] = _money(max(fee_total - booked, 0.0))
	result["missing_tax"] = 0.0

	_add_evidence(result, "Sales Order", _doc_name(so), "sales_order", flt(_get(so, "grand_total")))
	_add_evidence(result, "Sales Invoice", invoice_name, "sales_invoice", invoice_total)
	if cint(_get(invoice, "update_stock")) != 1:
		# A normal single-Delivery-Note chain is stock-verified by replacements.
		dn_name = ""
		for item in _child_rows(invoice, "items", "Sales Invoice Item"):
			dn_name = _text(_get(item, "delivery_note"))
			if dn_name:
				break
		dn_name = dn_name or _text(_get(so, "custom_postex_delivery_note"))
		if dn_name:
			dn = _try_doc("Delivery Note", dn_name)
			if dn is None:
				raise EvidenceError(f"Replacement Delivery Note {dn_name} could not be loaded.")
			_submitted(config, dn, "Delivery Note", dn_name)
			_add_evidence(
				result, "Delivery Note", dn_name, "delivery_note", flt(_get(dn, "grand_total"))
			)
	for name in entries:
		amount = _money(fee_by_entry.get(name, 0.0))
		if amount > MONEY_EPSILON:
			_add_evidence(result, "Journal Entry", name, "replacement_fee", amount)

	if _eq(booked, fee_total):
		result["state"] = "covered"
		result["reason"] = "Replacement order, stock leg and courier fee are fully verified."
	else:
		result["state"] = "new"
		result["reason"] = (
			f"Replacement order and stock are verified; {_money(fee_total - booked):.2f} fee remains."
		)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------
def _base_result(order_name):
	return {
		"state": "review",
		"reason": "Verification did not complete.",
		"sales_order": _text(order_name),
		"invoice": "",
		"evidence": [],
		"outstanding": None,
		"missing_fee": None,
		"missing_tax": None,
	}


def verify(config, order, row, event, record=None):
	"""Read-only verification of one parcel event.

	``config`` is an AccountConfig; ``order`` is a Sales Order mapping or None;
	``row`` is a parsed settlement row (missing amounts stay unknown); ``event``
	is Delivery, Return or Replacement; optional ``record`` comes from
	``parcel_store`` and is revalidated against submitted accounting documents.
	The return value has state/reason/sales_order/invoice/evidence plus
	outstanding, missing_fee and missing_tax where determinable.
	"""
	result = _base_result(_get(order, "name"))
	try:
		if event not in EVENTS:
			raise EvidenceError(f"Unknown settlement event: {event!r}.")
		if not hasattr(row, "get") and not hasattr(row, "__getitem__"):
			raise EvidenceError("A settlement row mapping is required.")
		tracking = _normalize_tracking(_get(row, "tracking"))
		if not tracking:
			raise EvidenceError("Settlement row has no tracking number.")
		if not _text(_get(config, "name")) or not _text(_get(config, "company")):
			raise EvidenceError("PostEx account configuration is incomplete.")
		row_status = _text(_get(row, "status"))
		if row_status:
			expected_status = "Return" if event == "Return" else "Delivered"
			if row_status != expected_status:
				raise EvidenceError(
					f"Settlement row status {row_status} is not {expected_status} for a {event}."
				)
		cod_known, row_cod = _known_number(row, "cod")
		if event == "Delivery" and cod_known and row_cod <= MONEY_EPSILON:
			raise EvidenceError(
				"Delivered zero-COD row belongs to Replacement review, not Delivery settlement."
			)
		if event == "Replacement" and cod_known and row_cod > MONEY_EPSILON:
			raise EvidenceError(
				f"Replacement event requires a zero-COD row, not COD {row_cod:.2f}."
			)

		record_status = None
		record_invoice = ""
		if record is not None:
			record_status, record_invoice = _record_identity(config, row, event, order, record)
			if record_status == "Unresolved":
				raw_evidence = _get(record, "evidence")
				# An Excluded record restored by parcel_store goes back to its previous
				# Unresolved state with no evidence.  A Replacement can be checked
				# afresh against live accounting in that case.  Any other unresolved
				# claim remains blocked.
				if not (event == "Replacement" and not raw_evidence):
					raise EvidenceError(
						"Settlement record is unresolved; finish or review the prior claim before posting."
					)
			if record_status == "Excluded":
				if _text(_get(order, "name")) and record_invoice:
					so = _load_order(config, order, row, tracking)
					try:
						invoice = replacements._single_invoice(so)
					except Exception as exc:
						raise EvidenceError(
							f"Excluded record invoice {record_invoice} could not be verified: {exc}"
						)
					if invoice is None or _doc_name(invoice) != record_invoice:
						raise EvidenceError(
							f"Excluded record names invoice {record_invoice}, which is not the "
							f"submitted invoice of Sales Order {_doc_name(so)}."
						)
					_submitted(config, invoice, "Sales Invoice", _doc_name(invoice))
				elif record_invoice:
					raise EvidenceError(
						f"Excluded record names invoice {record_invoice} but no Sales Order was matched."
					)
				result["state"] = "covered"
				result["sales_order"] = _text(_get(order, "name"))
				result["invoice"] = record_invoice
				result["reason"] = "Excluded: " + (
					_text(_get(record, "reason")) or "explicitly excluded by reviewer"
				)
				return result

		record_items = None
		if record_status in ("Posted", "Historical"):
			record_items = _record_evidence_items(record, event)

		if event == "Delivery":
			_verify_delivery(config, order, row, tracking, result, record_status, record_items)
		elif event == "Return":
			_verify_return(
				config, order, row, tracking, result, record, record_status, record_items
			)
		else:
			_verify_replacement(
				config, order, row, tracking, result, record_status, record_items
			)

		if record is not None and record_status != "Excluded" and record_invoice:
			if record_invoice != result["invoice"]:
				raise EvidenceError(
					f"Settlement record names invoice {record_invoice}, but the verified invoice is "
					f"{result['invoice'] or '(none)'}."
				)
		if record_status in ("Posted", "Historical"):
			if result["state"] != "covered":
				raise EvidenceError(
					f"Settlement record is {record_status} but live accounting is {result['state']}: "
					f"{result['reason']}"
				)
			_check_record_evidence_subset(record_items, result)
		return result
	except EvidenceError as exc:
		result["state"] = "review"
		result["reason"] = str(exc)[:1000]
		return result
	except Exception as exc:
		# Accounting reads can fail (deleted child rows, database error).  No
		# status may become success from a failed read.
		result["state"] = "review"
		result["reason"] = f"Evidence verification failed: {exc}"[:1000]
		return result
