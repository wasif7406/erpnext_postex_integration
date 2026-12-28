"""Zero-value replacement orders, their stock leg, and their courier fee.

PostEx reports a free replacement as Delivered with zero COD, but still deducts
a fee.  A missing order is created as a submitted zero-value Sales Order plus a
stock-updating zero-value Sales Invoice; no Delivery Note is made.  Its courier
cost is the single expense:

    Dr Delivery Charges   fee + GST
    Cr Courier Finance    fee + GST

The workflow is explicit (not automatic booking or settlement) and never
commits: the caller wraps it in a savepoint.  A lock closes the race between
two Add clicks.  If anything fails, the caller rolls the whole savepoint back,
so there is no partial-order resume path.

Matched orders are verified only.  Their stock item, quantity, warehouse and
customer are derived from the submitted invoice and its actual Stock Ledger
Entry.  No selection fields are required, and the matched path writes nothing
except the missing fee and its two link fields.
"""

from __future__ import annotations

from contextlib import contextmanager
import re

import frappe
from frappe.utils import cint, flt, getdate, now_datetime

from .constants import PAYMENT_NOT_DUE, POSTEX_COURIER
from .exceptions import PostExError


MONEY_EPSILON = 0.005
QTY_EPSILON = 0.000001


class ReplacementError(PostExError):
	"""A replacement cannot be completed safely without a human decision."""


# ---------------------------------------------------------------------------
# Public workflow
# ---------------------------------------------------------------------------
def process_replacement(config, order, row, decision, dry_run=False):
	"""Create a missing replacement, or verify a matched one, and post its fee.

	Parameters
	---------
	config
		A resolved ``AccountConfig``.
	order
		The matched Sales Order dict (``name`` is required), or ``None`` when
		the settlement row has no Sales Order yet.
	row
		A parsed settlement-log row from ``settlement_log.parse_log``.
	decision
		For a missing order: a dict with ``customer``, ``item_code``, ``qty``
		and ``warehouse``.  The item must be an existing enabled, non-template
		stock Item and the warehouse must belong to the account's company.
		Ignored for a matched order (no selection fields are needed).
	dry_run
		Validate and report without writing.  An account whose own ``dry_run``
		flag is on is also treated as a dry run.

	Returns
	-------
	dict
		``sales_order``, ``invoice`` and ``fee_entry`` (document name strings),
		``fee_amount`` (incremental fee+GST posted, or the amount a dry run
		would post) and ``created`` (true only when this call created the
		Sales Order).

	Raises
	------
	ReplacementError
		For an invalid/missing selection, an already-used tracking number, a
		missing or inconsistent invoice/stock leg, or an existing fee that
		needs manual reclassification.

	The caller owns the transaction/savepoint.  This function never calls
	``frappe.db.commit``.
	"""
	dry = bool(dry_run) or bool(cint(getattr(config, "dry_run", 0)))
	from . import tracking_history

	tracking_history.assert_authorized(
		config, str(order.get("name") or "") if hasattr(order, "get") else None
	)
	ctx = _validated_context(config, row)

	selection = None
	if order is None:
		selection = _validated_selection(config, decision)

	with _replacement_lock(config, ctx["tracking"]):
		return _process_locked(config, order, ctx, selection, dry)


# ---------------------------------------------------------------------------
# Request validation
# ---------------------------------------------------------------------------
def _validate_config(config):
	for name in ("name", "company", "delivery_charges", "finance"):
		if not str(getattr(config, name, "") or "").strip():
			raise ReplacementError(f"PostEx account mapping is missing {name}.")
	if not hasattr(config, "cost_center"):
		raise ReplacementError("PostEx account mapping has no cost centre attribute.")


def _validated_context(config, row):
	_validate_config(config)
	if not hasattr(row, "get"):
		raise ReplacementError("The settlement row is missing.")

	tracking = _tracking_key(row.get("tracking"))
	if not tracking:
		raise ReplacementError("The settlement row has no tracking number.")
	ref = str(row.get("ref") or "").strip()
	status = str(row.get("status") or "").strip()
	if status.lower() != "delivered":
		raise ReplacementError(
			f"Replacement {tracking} is not a delivered parcel (status: {status or 'missing'})."
		)
	cod = flt(row.get("cod"))
	if abs(cod) > MONEY_EPSILON:
		raise ReplacementError(
			f"Replacement {tracking} has COD {cod:.2f}; only a zero-COD replacement can be added."
		)

	fee = flt(row.get("fee"))
	gst = flt(row.get("gst"))
	if fee < -MONEY_EPSILON or gst < -MONEY_EPSILON:
		raise ReplacementError(f"Replacement {tracking} has a negative fee or GST.")
	fee = 0.0 if abs(fee) <= MONEY_EPSILON else fee
	gst = 0.0 if abs(gst) <= MONEY_EPSILON else gst
	fee_total = flt(fee + gst, 2)

	doc_date, fee_date = _replacement_dates(row, tracking)
	return {
		"tracking": tracking,
		"ref": ref,
		"fee": fee,
		"gst": gst,
		"fee_total": fee_total,
		"doc_date": doc_date,
		"fee_date": fee_date,
	}


def _replacement_dates(row, tracking):
	delivered = _as_date(row.get("delivered_on"), tracking, "delivery date")
	cpr_date = _as_date(row.get("cpr_date"), tracking, "CPR date")
	if not delivered and not cpr_date:
		raise ReplacementError(f"Replacement {tracking} has no delivery or CPR date.")
	return (delivered or cpr_date), (cpr_date or delivered)


def _as_date(value, tracking, label):
	text = str(value or "").strip()
	if not text:
		return ""
	try:
		return getdate(text[:10]).isoformat()
	except Exception as exc:
		raise ReplacementError(
			f"Replacement {tracking} has an invalid {label}: {value!r}."
		) from exc


def _validated_selection(config, decision):
	if not hasattr(decision, "get"):
		raise ReplacementError("Select the customer, stock item, quantity and warehouse.")
	customer = str(decision.get("customer") or "").strip()
	item_code = str(decision.get("item_code") or "").strip()
	warehouse = str(decision.get("warehouse") or "").strip()
	qty = flt(decision.get("qty"))
	for label, value in (
		("customer", customer),
		("stock item", item_code),
		("warehouse", warehouse),
	):
		if not value:
			raise ReplacementError(f"Select a {label} for the replacement.")
	if qty <= 0:
		raise ReplacementError("Replacement quantity must be greater than zero.")
	reason = str(decision.get("replacement_reason") or "").strip()
	if not reason:
		raise ReplacementError("Enter a replacement reason before creating a replacement order.")
	source_name = str(decision.get("replacement_of") or "").strip()
	source = None
	if source_name:
		if not frappe.db.exists("Sales Order", source_name):
			raise ReplacementError(f"The selected original Sales Order {source_name} does not exist.")
		source = frappe.get_doc("Sales Order", source_name)
		if source.get("company") != config.company:
			raise ReplacementError(
				f"Original Sales Order {source_name} belongs to {source.get('company') or 'no company'}, "
				f"not {config.company}."
			)
		if cint(source.get("docstatus")) == 0:
			raise ReplacementError(f"Original Sales Order {source_name} is still a draft.")
		if source.get("custom_postex_account") and source.get("custom_postex_account") != config.name:
			raise ReplacementError(
				f"Original Sales Order {source_name} belongs to PostEx account "
				f"{source.get('custom_postex_account')}, not {config.name}."
			)

	customer_doc = _load_required("Customer", customer, "customer")
	if cint(customer_doc.get("disabled")):
		raise ReplacementError(f"Customer {customer} is disabled.")
	item_doc = _load_required("Item", item_code, "stock item")
	if not cint(item_doc.get("is_stock_item")):
		raise ReplacementError(
			f"Item {item_code} is not a stock item; select the actual stock item."
		)
	if cint(item_doc.get("disabled")):
		raise ReplacementError(f"Item {item_code} is disabled.")
	if cint(item_doc.get("has_variants")):
		raise ReplacementError(
			f"Item {item_code} is a template; select an actual variant/stock item."
		)
	uom = str(item_doc.get("stock_uom") or "").strip()
	if not uom:
		raise ReplacementError(f"Item {item_code} has no stock UOM.")
	warehouse_doc = _load_required("Warehouse", warehouse, "warehouse")
	warehouse_company = warehouse_doc.get("company")
	if warehouse_company != config.company:
		raise ReplacementError(
			f"Warehouse {warehouse} belongs to {warehouse_company or 'no company'}, "
			f"not {config.company}."
		)
	if cint(warehouse_doc.get("is_group")):
		raise ReplacementError(f"Warehouse {warehouse} is a group, not a stock warehouse.")

	return {
		"customer": customer,
		"customer_name": customer_doc.get("customer_name") or customer,
		"item_code": item_code,
		"item_name": item_doc.get("item_name") or item_code,
		"stock_uom": uom,
		"qty": flt(qty),
		"warehouse": warehouse,
		"replacement_reason": reason,
		"replacement_of": source_name,
		"source_tracking": _tracking_key(source.get("custom_postex_tracking_number")) if source else "",
	}


def _load_required(doctype, name, label):
	if not frappe.db.exists(doctype, name):
		raise ReplacementError(f"The selected {label} {name} does not exist.")
	return frappe.get_doc(doctype, name)


# ---------------------------------------------------------------------------
# Lock / document lookup
# ---------------------------------------------------------------------------
@contextmanager
def _replacement_lock(config, tracking):
	key = re.sub(r"[^A-Za-z0-9_.-]+", "_", f"{config.name}-{tracking}")
	from frappe.utils.synchronization import filelock
	try:
		from frappe.exceptions import LockTimeoutError
	except ImportError:
		from frappe.utils.synchronization import LockTimeoutError

	try:
		with filelock(f"postex-replacement-{key}", timeout=0):
			yield
	except LockTimeoutError as exc:
		raise ReplacementError(
			f"Replacement {tracking} is already being processed; retry shortly."
		) from exc


def _process_locked(config, order, ctx, selection, dry):
	if order is not None:
		return _process_matched(config, order, ctx, dry)

	from . import tracking_history

	try:
		tracking_history.assert_tracking_unused(config, ctx["tracking"])
	except tracking_history.TrackingHistoryError as exc:
		raise ReplacementError(str(exc)) from exc
	existing = _existing_tracking_orders(config, ctx["tracking"])
	if existing:
		names = ", ".join(str(row.get("name")) for row in existing)
		raise ReplacementError(
			f"Sales Order(s) already use tracking {ctx['tracking']}: {names}. "
			"The row is no longer missing; reload the settlement check and map it."
		)

	if dry:
		fee_entry, fee_amount = _plan_fee(
			config, ctx, so=None, invoice=None, order_name="", invoice_name="", dry=True
		)
		return _result("", "", fee_entry, fee_amount, False)

	so = _create_order(config, ctx, selection)
	invoice = _create_invoice(config, ctx, selection, so)
	if not _claim_link(
		"Sales Order", so.name, "custom_postex_sales_invoice", invoice.name, allow=None
	):
		actual = frappe.db.get_value("Sales Order", so.name, "custom_postex_sales_invoice")
		raise ReplacementError(
			f"Sales Order {so.name} could not be linked to its new invoice {invoice.name} "
			f"(actual: {actual or 'blank'})."
		)
	derived = _verify_invoice_and_stock(config, so, invoice, ctx["tracking"])
	_assert_same_selection(selection, derived)
	so = _load_order(so.name)
	_verify_order_delivered(so, selection)
	fee_entry, fee_amount = _plan_fee(
		config,
		ctx,
		so=so,
		invoice=invoice,
		order_name=so.name,
		invoice_name=invoice.name,
		dry=False,
	)
	_record_history(
		config,
		so,
		ctx,
		invoice=invoice.name,
		fee_entry=fee_entry,
		replacement_of=selection.get("replacement_of"),
		reason=selection.get("replacement_reason"),
		source_tracking=selection.get("source_tracking"),
	)
	return _result(so.name, invoice.name, fee_entry, fee_amount, True)


def _process_matched(config, order, ctx, dry):
	if not hasattr(order, "get"):
		raise ReplacementError("The matched Sales Order must be a document dict or None.")
	order_name = str(order.get("name") or "").strip()
	if not order_name:
		raise ReplacementError("The matched Sales Order has no name.")
	so = _load_order(order_name)
	_verify_order(config, so, ctx)
	invoice = _single_invoice(so)
	if invoice is None:
		raise ReplacementError(
			f"Matched Sales Order {so.name} has no submitted Sales Invoice; "
			"complete or correct it manually."
		)
	_verify_invoice_and_stock(config, so, invoice, ctx["tracking"])
	fee_entry, fee_amount = _plan_fee(
		config,
		ctx,
		so=so,
		invoice=invoice,
		order_name=so.name,
		invoice_name=invoice.name,
		dry=dry,
	)
	if not dry:
		_record_history(
			config,
			so,
			ctx,
			invoice=invoice.name,
			fee_entry=fee_entry,
		)
	return _result(so.name, invoice.name, fee_entry, fee_amount, False)


def _record_history(config, so, ctx, **evidence):
	from . import tracking_history

	try:
		tracking_history.record_replacement(
			config,
			so,
			ctx["tracking"],
			reference_number=ctx["ref"],
			fee=ctx["fee"],
			tax=ctx["gst"],
			**evidence,
		)
	except tracking_history.TrackingHistoryError as exc:
		raise ReplacementError(str(exc)) from exc


def _result(sales_order, invoice, fee_entry, fee_amount, created):
	return {
		"sales_order": sales_order or "",
		"invoice": invoice or "",
		"fee_entry": fee_entry or "",
		"fee_amount": flt(fee_amount, 2),
		"created": bool(created),
	}


def _existing_tracking_orders(config, tracking):
	rows = frappe.db.sql(
		"""
		select name, docstatus
		from `tabSales Order`
		where company = %(company)s
		  and replace(ifnull(custom_postex_tracking_number, ''), ' ', '') = %(tracking)s
		order by name
		""",
		{"company": config.company, "tracking": tracking},
		as_dict=True,
	)
	return list(rows or [])


def _load_order(name):
	return frappe.get_doc("Sales Order", name)


def _tracking_key(value):
	text = str(value or "").strip()
	return re.sub(r"\s+", "", text)


def _assert_same_selection(selected, derived):
	for field in ("customer", "item_code", "qty", "warehouse"):
		left, right = selected.get(field), derived.get(field)
		if field == "qty":
			same = abs(flt(left) - flt(right)) <= QTY_EPSILON
		else:
			same = str(left or "") == str(right or "")
		if not same:
			raise ReplacementError(
				f"Created replacement {field} {left!r} does not match the posted "
				f"document/SLE value {right!r}."
			)


# ---------------------------------------------------------------------------
# Verification of matched documents
# ---------------------------------------------------------------------------
def _verify_order(config, so, ctx):
	name = getattr(so, "name", None) or so.get("name")
	if cint(so.get("docstatus")) != 1:
		raise ReplacementError(f"Sales Order {name} is not submitted.")
	if so.get("company") != config.company:
		raise ReplacementError(
			f"Sales Order {name} belongs to {so.get('company')}, not {config.company}."
		)
	history_state = str(so.get("custom_shopify_state") or "").strip()
	if history_state:
		raise ReplacementError(
			f"Sales Order {name} is frozen imported history ({history_state}) and must not be changed."
		)
	if so.get("custom_courier") not in ("", None, POSTEX_COURIER):
		raise ReplacementError(
			f"Sales Order {name} uses courier {so.get('custom_courier')}, not PostEx."
		)
	account = so.get("custom_postex_account")
	if account and account != config.name:
		raise ReplacementError(
			f"Sales Order {name} belongs to PostEx account {account}, not {config.name}."
		)
	status = str(so.get("custom_postex_status") or "").strip()
	if status and status != "Delivered":
		raise ReplacementError(
			f"Sales Order {name} has courier status {status}; a replacement must be Delivered."
		)
	tracking = _tracking_key(so.get("custom_postex_tracking_number"))
	if tracking != ctx["tracking"]:
		raise ReplacementError(
			f"Sales Order {name} tracking {tracking or '(blank)'} does not match "
			f"{ctx['tracking']}."
		)
	if (
		abs(flt(so.get("net_total"))) > MONEY_EPSILON
		or abs(flt(so.get("grand_total"))) > MONEY_EPSILON
	):
		raise ReplacementError(
			f"Sales Order {name} is not zero-valued (net {so.get('net_total')}, "
			f"grand total {so.get('grand_total')})."
		)
	_single_item(so, "Sales Order", name)
	return so


def _single_item(doc, doctype, name):
	items = list(doc.get("items") or [])
	if len(items) != 1:
		raise ReplacementError(
			f"{doctype} {name} has {len(items)} items; a replacement must have exactly one."
		)
	item = items[0]
	if not str(item.get("item_code") or "").strip():
		raise ReplacementError(f"{doctype} {name} has no item code.")
	if flt(item.get("qty")) <= 0:
		raise ReplacementError(f"{doctype} {name} has a non-positive quantity.")
	return item


def _related_invoices(so):
	names = set()
	linked = str(so.get("custom_postex_sales_invoice") or "").strip()
	if linked:
		names.add(linked)
	for row in frappe.get_all(
		"Sales Invoice Item",
		filters={"sales_order": so.name},
		fields=["parent"],
		distinct=True,
		limit=100,
	):
		parent = row.get("parent") if hasattr(row, "get") else row[0]
		if parent:
			names.add(parent)
	docs = []
	for name in sorted(names):
		try:
			docs.append(frappe.get_doc("Sales Invoice", name))
		except Exception as exc:
			raise ReplacementError(
				f"Could not read Sales Invoice {name} linked to {so.name}: {exc}"
			) from exc
	return docs


def _single_invoice(so):
	active = [doc for doc in _related_invoices(so) if cint(doc.get("docstatus")) != 2]
	if any(cint(doc.get("docstatus")) == 0 for doc in active):
		raise ReplacementError(
			f"Sales Order {so.name} has a draft Sales Invoice; finish or remove it manually."
		)
	submitted = [doc for doc in active if cint(doc.get("docstatus")) == 1]
	if len(submitted) > 1:
		names = ", ".join(doc.name for doc in submitted)
		raise ReplacementError(
			f"Sales Order {so.name} has more than one submitted invoice: {names}."
		)
	if not submitted:
		return None
	if cint(submitted[0].get("is_return")):
		raise ReplacementError(
			f"Sales Order {so.name} has a credit note {submitted[0].name}; "
			"verify the return manually."
		)
	return submitted[0]


def _related_delivery_notes(so, invoice):
	names = set()
	linked = str(so.get("custom_postex_delivery_note") or "").strip()
	if linked:
		names.add(linked)
	for item in invoice.get("items") or []:
		delivery_note = str(item.get("delivery_note") or "").strip()
		if delivery_note:
			names.add(delivery_note)
	for row in frappe.get_all(
		"Delivery Note Item",
		filters={"against_sales_order": so.name},
		fields=["parent"],
		distinct=True,
		limit=100,
	):
		parent = row.get("parent") if hasattr(row, "get") else row[0]
		if parent:
			names.add(parent)
	out = []
	for name in sorted(names):
		try:
			doc = frappe.get_doc("Delivery Note", name)
		except Exception as exc:
			raise ReplacementError(
				f"Could not read Delivery Note {name} linked to {so.name}: {exc}"
			) from exc
		if cint(doc.get("docstatus")) != 2:
			out.append(doc)
	return out


def _verify_invoice_and_stock(config, so, invoice, tracking):
	"""Verify the zero invoice and derive (customer,item,qty,warehouse) from stock.

	Two valid stock shapes exist:

	* a stock-updating Sales Invoice (``update_stock = 1``): its own SLE is the
	  stock leg;
	* the normal PostEx chain, a submitted Delivery Note followed by an invoice
	  with ``update_stock = 0``: the single Delivery Note's SLE is the stock leg.

	Nothing is written here, so the same checks serve the matched and dry paths.
	"""
	name = invoice.name
	if cint(invoice.get("docstatus")) != 1:
		raise ReplacementError(f"Sales Invoice {name} is not submitted.")
	if cint(invoice.get("is_return")):
		raise ReplacementError(f"Sales Invoice {name} is a credit note, not a replacement sale.")
	if invoice.get("company") != config.company:
		raise ReplacementError(f"Sales Invoice {name} belongs to another company.")
	account = invoice.get("custom_postex_account")
	if account and account != config.name:
		raise ReplacementError(
			f"Sales Invoice {name} belongs to PostEx account {account}, not {config.name}."
		)
	invoice_tracking = _tracking_key(invoice.get("custom_postex_tracking_number"))
	if invoice_tracking and invoice_tracking != tracking:
		raise ReplacementError(
			f"Sales Invoice {name} tracking {invoice_tracking} does not match {tracking}."
		)
	if invoice.get("customer") != so.get("customer"):
		raise ReplacementError(
			f"Sales Invoice {name} customer differs from Sales Order {so.name}."
		)
	if (
		abs(flt(invoice.get("net_total"))) > MONEY_EPSILON
		or abs(flt(invoice.get("grand_total"))) > MONEY_EPSILON
	):
		raise ReplacementError(
			f"Sales Invoice {name} is not zero-valued (net {invoice.get('net_total')}, "
			f"grand total {invoice.get('grand_total')})."
		)
	if abs(flt(invoice.get("outstanding_amount"))) > MONEY_EPSILON:
		raise ReplacementError(f"Sales Invoice {name} has an outstanding amount.")
	so_item = _single_item(so, "Sales Order", so.name)
	si_item = _single_item(invoice, "Sales Invoice", name)
	if si_item.get("item_code") != so_item.get("item_code"):
		raise ReplacementError(
			f"Sales Invoice {name} item {si_item.get('item_code')} does not match "
			f"Sales Order {so.name} item {so_item.get('item_code')}."
		)
	if abs(flt(si_item.get("qty")) - flt(so_item.get("qty"))) > QTY_EPSILON:
		raise ReplacementError(
			f"Sales Invoice {name} quantity does not match Sales Order {so.name}."
		)
	if str(si_item.get("sales_order") or "") != so.name:
		raise ReplacementError(
			f"Sales Invoice {name} is not linked to Sales Order {so.name}."
		)

	notes = _related_delivery_notes(so, invoice)
	if any(cint(doc.get("docstatus")) == 0 for doc in notes):
		raise ReplacementError(f"Sales Order {so.name} has a draft Delivery Note.")
	if any(cint(doc.get("is_return")) for doc in notes):
		raise ReplacementError(
			f"Sales Order {so.name} already has a return Delivery Note; verify returns manually."
		)
	submitted_notes = [doc for doc in notes if cint(doc.get("docstatus")) == 1]
	if len(submitted_notes) > 1:
		raise ReplacementError(
			f"Sales Order {so.name} has more than one submitted Delivery Note."
		)

	item_code = str(si_item.get("item_code"))
	qty = flt(si_item.get("qty"))
	if cint(invoice.get("update_stock")) == 1:
		if submitted_notes:
			raise ReplacementError(
				f"Sales Invoice {name} updates stock directly and Sales Order {so.name} also "
				f"has Delivery Note {submitted_notes[0].name}; the stock leg is ambiguous."
			)
		voucher_type = "Sales Invoice"
		voucher_no = name
		doc_item = si_item
	else:
		voucher_type = "Delivery Note"
		if not submitted_notes:
			raise ReplacementError(
				f"Sales Invoice {name} does not update stock and Sales Order {so.name} has "
				"no submitted Delivery Note; the stock leg is missing."
			)
		note = submitted_notes[0]
		voucher_no = note.name
		doc_item = _verify_source_delivery_note(config, so, invoice, note, si_item)

	by_warehouse = _stock_by_warehouse(voucher_type, voucher_no, item_code)
	if not by_warehouse:
		raise ReplacementError(
			f"{voucher_type} {voucher_no} has no Stock Ledger Entry for {item_code}; "
			"the stock deduction is missing."
		)
	non_zero = {wh: value for wh, value in by_warehouse.items() if abs(value) > QTY_EPSILON}
	if len(non_zero) != 1:
		raise ReplacementError(
			f"{voucher_type} {voucher_no} moved stock across {len(non_zero)} warehouses "
			f"({', '.join(sorted(non_zero)) or 'none'}); cannot derive one replacement warehouse."
		)
	warehouse, moved = next(iter(non_zero.items()))
	if abs(moved + qty) > QTY_EPSILON:
		raise ReplacementError(
			f"{voucher_type} {voucher_no} moved {moved} at {warehouse}, expected {-qty}; "
			"verify stock manually."
		)
	item_warehouse = str(doc_item.get("warehouse") or "").strip()
	if item_warehouse and item_warehouse != warehouse:
		raise ReplacementError(
			f"{voucher_type} {voucher_no} item warehouse {item_warehouse} differs from its "
			f"Stock Ledger Entry warehouse {warehouse}."
		)
	return {
		"customer": so.get("customer"),
		"item_code": item_code,
		"qty": qty,
		"warehouse": warehouse,
	}


def _verify_source_delivery_note(config, so, invoice, note, si_item):
	name = note.name
	if cint(note.get("docstatus")) != 1:
		raise ReplacementError(f"Delivery Note {name} is not submitted.")
	if cint(note.get("is_return")):
		raise ReplacementError(f"Delivery Note {name} is a return note.")
	if note.get("company") != config.company:
		raise ReplacementError(f"Delivery Note {name} belongs to another company.")
	if note.get("customer") != so.get("customer"):
		raise ReplacementError(f"Delivery Note {name} customer differs from {so.name}.")
	if (
		abs(flt(note.get("net_total"))) > MONEY_EPSILON
		or abs(flt(note.get("grand_total"))) > MONEY_EPSILON
	):
		raise ReplacementError(f"Delivery Note {name} is not zero-valued.")
	if str(si_item.get("delivery_note") or "") != name:
		raise ReplacementError(
			f"Sales Invoice {invoice.name} was not raised from the single Delivery Note {name}."
		)
	dn_item = _single_item(note, "Delivery Note", name)
	if dn_item.get("item_code") != si_item.get("item_code"):
		raise ReplacementError(f"Delivery Note {name} item differs from the invoice.")
	if abs(flt(dn_item.get("qty")) - flt(si_item.get("qty"))) > QTY_EPSILON:
		raise ReplacementError(f"Delivery Note {name} quantity differs from the invoice.")
	if str(dn_item.get("against_sales_order") or "") != so.name:
		raise ReplacementError(f"Delivery Note {name} is not linked to {so.name}.")
	if str(si_item.get("dn_detail") or "") != str(dn_item.get("name") or ""):
		raise ReplacementError(f"Sales Invoice {invoice.name} dn_detail does not refer to {name}.")
	return dn_item


def _verify_order_delivered(so, selection):
	"""Require ERPNext's own submit controller to have advanced delivered qty.

	The replacement invoice updates stock without a Delivery Note.  We do not
	patch the Sales Order's delivery counters ourselves: if ERPNext did not
	advance them on submit, stop and let the caller roll the savepoint back.
	"""
	if flt(so.get("per_delivered")) < 100 - MONEY_EPSILON:
		raise ReplacementError(
			f"Sales Order {so.name} is only {flt(so.get('per_delivered'))}% delivered after "
			"the stock-updating invoice; ERPNext did not update its delivery status."
		)
	item = _single_item(so, "Sales Order", so.name)
	if abs(flt(item.get("delivered_qty")) - selection["qty"]) > QTY_EPSILON:
		raise ReplacementError(
			f"Sales Order {so.name} shows {item.get('delivered_qty')} delivered, "
			f"expected {selection['qty']}."
		)


def _stock_by_warehouse(voucher_type, voucher_no, item_code):
	rows = frappe.get_all(
		"Stock Ledger Entry",
		filters={
			"voucher_type": voucher_type,
			"voucher_no": voucher_no,
			"item_code": item_code,
			"is_cancelled": 0,
		},
		fields=["warehouse", "actual_qty"],
		limit=1000,
	)
	out = {}
	for row in rows or []:
		warehouse = row.get("warehouse") if hasattr(row, "get") else row[0]
		qty = row.get("actual_qty") if hasattr(row, "get") else row[1]
		out[warehouse] = out.get(warehouse, 0.0) + flt(qty)
	return out


# ---------------------------------------------------------------------------
# Creation of the missing order and stock-updating invoice
# ---------------------------------------------------------------------------
def _create_order(config, ctx, selection):
	currency = frappe.get_cached_value("Company", config.company, "default_currency")
	date = ctx["doc_date"]
	item = {
		"item_code": selection["item_code"],
		"item_name": selection["item_name"],
		"qty": selection["qty"],
		"uom": selection["stock_uom"],
		"stock_uom": selection["stock_uom"],
		"conversion_factor": 1,
		"rate": 0,
		"price_list_rate": 0,
		"discount_percentage": 100,
		"discount_amount": 0,
		"warehouse": selection["warehouse"],
		"delivery_date": date,
		"cost_center": config.cost_center,
	}
	so = frappe.get_doc(
		{
			"doctype": "Sales Order",
			"customer": selection["customer"],
			"customer_name": selection["customer_name"],
			"company": config.company,
			"currency": currency,
			"conversion_rate": 1,
			"plc_conversion_rate": 1,
			"transaction_date": date,
			"delivery_date": date,
			"ignore_pricing_rule": 1,
			"taxes": [],
			"po_no": ctx["ref"] or None,
			"custom_courier": POSTEX_COURIER,
			"custom_postex_account": config.name,
			"custom_postex_status": "Delivered",
			"custom_postex_status_changed_on": date,
			"custom_postex_delivered_on": date,
			"custom_postex_tracking_number": ctx["tracking"],
			"custom_postex_replacement_of": selection.get("replacement_of") or None,
			"custom_postex_replacement_reason": selection.get("replacement_reason"),
			"custom_postex_delivery_fee": ctx["fee"],
			"custom_postex_delivery_tax": ctx["gst"],
			"items": [item],
		}
	)
	so.flags.ignore_permissions = True
	so.insert(ignore_permissions=True)
	_assert_zero_document(so, "Sales Order")
	so.submit()
	return so


def _assert_zero_document(doc, doctype):
	if (
		abs(flt(doc.get("net_total"))) > MONEY_EPSILON
		or abs(flt(doc.get("grand_total"))) > MONEY_EPSILON
	):
		raise ReplacementError(
			f"Created {doctype} {doc.get('name') or '(unsaved)'} did not remain zero-valued "
			f"(net {doc.get('net_total')}, grand total {doc.get('grand_total')})."
		)


def _create_invoice(config, ctx, selection, so):
	so_item = _single_item(so, "Sales Order", so.name)
	date = ctx["doc_date"]
	item = {
		"item_code": selection["item_code"],
		"item_name": selection["item_name"],
		"description": selection["item_name"],
		"qty": selection["qty"],
		"uom": selection["stock_uom"],
		"stock_uom": selection["stock_uom"],
		"conversion_factor": 1,
		"rate": 0,
		"price_list_rate": 0,
		"discount_percentage": 100,
		"discount_amount": 0,
		"warehouse": selection["warehouse"],
		"sales_order": so.name,
		"so_detail": so_item.get("name"),
		"cost_center": config.cost_center,
	}
	income_account = so_item.get("income_account")
	if income_account:
		item["income_account"] = income_account
	si = frappe.get_doc(
		{
			"doctype": "Sales Invoice",
			"customer": selection["customer"],
			"customer_name": selection["customer_name"],
			"company": config.company,
			"currency": so.get("currency")
			or frappe.get_cached_value("Company", config.company, "default_currency"),
			"conversion_rate": 1,
			"posting_date": date,
			"due_date": date,
			"set_posting_time": 1,
			"update_stock": 1,
			"ignore_pricing_rule": 1,
			"taxes": [],
			"custom_courier": POSTEX_COURIER,
			"custom_postex_account": config.name,
			"custom_postex_status": "Delivered",
			"custom_postex_tracking_number": ctx["tracking"],
			"custom_postex_delivery_fee": ctx["fee"],
			"custom_postex_delivery_tax": ctx["gst"],
			"custom_courier_payment_status": PAYMENT_NOT_DUE,
			"items": [item],
		}
	)
	si.flags.ignore_permissions = True
	si.insert(ignore_permissions=True)
	_assert_zero_document(si, "Sales Invoice")
	si.submit()
	return si


# ---------------------------------------------------------------------------
# Courier fee: reconcile the ledger, post only the shortfall
# ---------------------------------------------------------------------------
def _plan_fee(config, ctx, so, invoice, order_name, invoice_name, dry):
	total = flt(ctx["fee_total"], 2)
	if total <= MONEY_EPSILON:
		return "", 0.0

	so_link = str(so.get("custom_postex_charges_entry") or "").strip() if so else ""
	invoice_link = (
		str(invoice.get("custom_postex_charges_entry") or "").strip() if invoice else ""
	)
	linked = [name for name in (so_link, invoice_link) if name]
	rows = _fee_ledger_rows(
		config,
		ctx,
		so=so,
		order_name=order_name,
		invoice_name=invoice_name,
		linked_entries=linked,
	)
	booked, entries = _summarise_fee_ledger(rows, config, total, linked_entries=linked)
	if booked > total + MONEY_EPSILON:
		raise ReplacementError(
			f"Replacement {ctx['tracking']} already has {booked:.2f} of courier fee in the "
			f"ledger against required {total:.2f}; over-booking needs manual review."
		)
	remaining = flt(total - booked, 2)
	if remaining <= MONEY_EPSILON:
		remaining = 0.0
	chosen = _preferred_entry(entries, [so_link, invoice_link])
	if dry or remaining <= 0:
		return chosen or "", remaining

	if not order_name or not invoice_name:
		raise ReplacementError("Cannot post a replacement fee without its order and invoice.")

	je = frappe.get_doc(
		{
			"doctype": "Journal Entry",
			"voucher_type": "Journal Entry",
			"company": config.company,
			"posting_date": ctx["fee_date"],
			"user_remark": _fee_remark(config, ctx, order_name, invoice_name),
			"accounts": [
				{
					"account": config.delivery_charges,
					"debit_in_account_currency": remaining,
					"cost_center": config.cost_center,
				},
				{
					"account": config.finance,
					"credit_in_account_currency": remaining,
					"cost_center": config.cost_center,
				},
			],
		}
	)
	je.flags.ignore_permissions = True
	je.insert(ignore_permissions=True)
	je.submit()

	# No commit here: link claims and the JE roll back together with the
	# caller's savepoint if either read-back fails.  A stale draft/cancelled
	# link can be replaced, never another submitted entry.
	if not _claim_link(
		"Sales Order",
		order_name,
		"custom_postex_charges_entry",
		je.name,
		allow=so_link or None,
	):
		actual = frappe.db.get_value("Sales Order", order_name, "custom_postex_charges_entry")
		raise ReplacementError(
			f"Sales Order {order_name} already links charges entry {actual}; "
			f"cannot link {je.name}."
		)
	if not _claim_link(
		"Sales Invoice",
		invoice_name,
		"custom_postex_charges_entry",
		je.name,
		allow=invoice_link or None,
	):
		actual = frappe.db.get_value("Sales Invoice", invoice_name, "custom_postex_charges_entry")
		raise ReplacementError(
			f"Sales Invoice {invoice_name} already links charges entry {actual}; "
			f"cannot link {je.name}."
		)
	return je.name, remaining


def _fee_remark(config, ctx, order_name, invoice_name):
	return (
		f"PostEx replacement courier fee {order_name} / {invoice_name} / "
		f"{ctx['ref'] or 'no reference'} / {ctx['tracking']} [{config.name}] "
		f"fee {ctx['fee']:.2f} + GST {ctx['gst']:.2f}"
	)


def _fee_ledger_rows(config, ctx, so, order_name, invoice_name, linked_entries):
	"""Submitted Journal Entry lines that can belong to this replacement.

	Manual fee entries have no app link, so candidates are found by document
	reference or by parcel identifiers in the remark.  Every line of a
	candidate entry is returned so its debit/credit classification is checked.
	"""
	params = {"company": config.company}
	parts = []
	for index, name in enumerate(linked_entries):
		key = f"linked{index}"
		params[key] = name
		parts.append(f"je.name = %({key})s")
	if order_name:
		params["order_name"] = order_name
		parts.append(
			"exists (select 1 from `tabJournal Entry Account` ref "
			"where ref.parent = je.name and ref.reference_type = 'Sales Order' "
			"and ref.reference_name = %(order_name)s)"
		)
	if invoice_name:
		params["invoice_name"] = invoice_name
		parts.append(
			"exists (select 1 from `tabJournal Entry Account` ref "
			"where ref.parent = je.name and ref.reference_type = 'Sales Invoice' "
			"and ref.reference_name = %(invoice_name)s)"
		)

	needles = []
	for value in (
		ctx["tracking"],
		ctx["ref"],
		order_name,
		invoice_name,
		so.get("po_no") if so else None,
		so.get("shopify_order_number") if so else None,
	):
		text = str(value or "").strip()
		if text and text not in needles:
			needles.append(text)
	for index, needle in enumerate(needles):
		key = f"needle{index}"
		params[key] = needle
		parts.append(f"instr(ifnull(je.user_remark, ''), %({key})s) > 0")

	if not parts:
		return []
	rows = list(
		frappe.db.sql(
			f"""
			select je.name as entry, jea.account as account,
			       jea.debit_in_account_currency as debit,
			       jea.credit_in_account_currency as credit,
			       jea.reference_type as reference_type,
			       jea.reference_name as reference_name,
			       je.user_remark as user_remark
			from `tabJournal Entry` je
			join `tabJournal Entry Account` jea on jea.parent = je.name
			where je.docstatus = 1 and je.company = %(company)s
			  and ({" or ".join(parts)})
			order by je.name, jea.idx
			""",
			params,
			as_dict=True,
		)
		or []
	)
	# SQL narrows candidates only. A shorter order reference embedded in a
	# different parcel's identifier must not suppress a genuine missing fee.
	matched = set(linked_entries)
	for row in rows:
		ref = row.get('reference_name')
		if ((order_name and row.get('reference_type') == 'Sales Order' and ref == order_name)
			or (invoice_name and row.get('reference_type') == 'Sales Invoice' and ref == invoice_name)
			or any(re.search(r'(?<![\w-])' + re.escape(token) + r'(?![\w-])',
			                 row.get('user_remark') or '', re.IGNORECASE) for token in needles)):
			matched.add(row.get('entry'))
	return [row for row in rows if row.get('entry') in matched]


def _summarise_fee_ledger(rows, config, required, linked_entries=()):
	"""Return (fee already booked, entries) or raise on a wrong classification.

	Only a Delivery Charges debit paired with an equal Courier Finance credit
	(account currency) counts.  A partial correct entry is allowed; its
	shortfall is posted later.  A manual fee against Unsettled COD is already
	an expense, so it is reported for reclassification and never booked again.
	"""
	grouped = {}
	order = []
	for row in rows or []:
		entry = str(row.get("entry") or "").strip()
		if not entry:
			continue
		if entry not in grouped:
			grouped[entry] = {
				"debit_charges": 0.0,
				"credit_charges": 0.0,
				"debit_finance": 0.0,
				"credit_finance": 0.0,
				"other_debit": 0.0,
				"other_credit": 0.0,
				"other_accounts": set(),
			}
			order.append(entry)
		bucket = grouped[entry]
		account = str(row.get("account") or "").strip()
		debit = flt(row.get("debit"))
		credit = flt(row.get("credit"))
		if account == config.delivery_charges:
			bucket["debit_charges"] += debit
			bucket["credit_charges"] += credit
		elif account == config.finance:
			bucket["debit_finance"] += debit
			bucket["credit_finance"] += credit
		else:
			bucket["other_debit"] += debit
			bucket["other_credit"] += credit
			if (debit > MONEY_EPSILON or credit > MONEY_EPSILON) and account:
				bucket["other_accounts"].add(account)

	linked = {str(name) for name in linked_entries if name}
	booked = 0.0
	entries = []
	for entry in order:
		bucket = grouped[entry]
		charges_debit = flt(bucket["debit_charges"], 2)
		charges_credit = flt(bucket["credit_charges"], 2)
		finance_credit = flt(bucket["credit_finance"], 2)
		finance_debit = flt(bucket["debit_finance"], 2)
		other_debit = flt(bucket["other_debit"], 2)
		other_credit = flt(bucket["other_credit"], 2)
		touches_charges = charges_debit > MONEY_EPSILON or charges_credit > MONEY_EPSILON
		if not touches_charges:
			if entry in linked:
				raise ReplacementError(
					f"Linked courier charges entry {entry} has no Delivery Charges debit; "
					"verify its accounts manually."
				)
			continue
		if charges_credit > MONEY_EPSILON:
			raise ReplacementError(
				f"Journal Entry {entry} credits Delivery Charges; verify the fee manually."
			)
		if (
			abs(finance_credit - charges_debit) > MONEY_EPSILON
			or finance_debit > MONEY_EPSILON
			or other_debit > MONEY_EPSILON
			or other_credit > MONEY_EPSILON
		):
			others = ", ".join(sorted(bucket["other_accounts"])) or "another account"
			raise ReplacementError(
				f"Journal Entry {entry} debits Delivery Charges {charges_debit:.2f} but "
				f"does not credit Courier Finance {charges_debit:.2f} alone "
				f"(other lines: {others}). It already carries the expense and needs "
				"manual reclassification; no second fee was posted."
			)
		booked += charges_debit
		entries.append(entry)
	booked = flt(booked, 2)
	if booked > required + MONEY_EPSILON:
		raise ReplacementError(
			f"Courier fee already booked {booked:.2f} exceeds the required {required:.2f}."
		)
	return booked, entries


def _preferred_entry(entries, linked_entries):
	if not entries:
		return ""
	for linked in linked_entries:
		if linked in entries:
			return linked
	return entries[0]


# ---------------------------------------------------------------------------
# Database CAS without commit (the caller owns the savepoint)
# ---------------------------------------------------------------------------
def _claim_link(doctype, name, fieldname, value, allow=None):
	"""Store a link only if empty (or equal to the permitted stale value).

	Unlike ``utils.claim_field`` this deliberately does not commit: replacement
	Add is one savepoint owned by its caller.  Read-back is the verification.
	"""
	if not fieldname.isidentifier():
		raise ValueError(f"unsafe fieldname: {fieldname!r}")
	condition = f"ifnull(`{fieldname}`, '') = ''"
	params = [value, now_datetime(), name]
	if allow:
		condition = f"({condition} or `{fieldname}` = %s)"
		params.append(allow)
	frappe.db.sql(
		f"""
		update `tab{doctype}`
		set `{fieldname}` = %s, `modified` = %s
		where `name` = %s
		  and {condition}
		""",
		tuple(params),
	)
	return frappe.db.get_value(doctype, name, fieldname) == value
