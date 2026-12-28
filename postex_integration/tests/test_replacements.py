"""Replacement Add workflow: zero order/invoice, stock once, fee once.

Uses an in-memory Frappe stand-in, so it runs under the shared test conftest or
a bench.  Pinned rules:

* missing orders require an explicit actual-stock selection and create a
  submitted zero SO plus a stock-updating zero SI (free-line discount 100%);
* matched orders need no selection fields - item, qty, warehouse and customer
  come from the invoice and its real Stock Ledger Entry;
* matched orders receive no writes except the missing fee and its card links;
* dry run writes nothing;
* only the shortfall of Dr Delivery Charges / Cr Courier Finance is posted;
* an existing fee against another credit account is never posted twice.
"""

from __future__ import annotations

import contextlib
import re
import types
import unittest
from unittest.mock import patch

from postex_integration import replacements, tracking_history

import frappe
from postex_integration.replacements import ReplacementError


# ---------------------------------------------------------------------------
# In-memory Frappe
# ---------------------------------------------------------------------------
class AttrRow(dict):
	def __getattr__(self, key):
		try:
			return self[key]
		except KeyError as exc:
			raise AttributeError(key) from exc


def _row(data):
	return AttrRow(data or {})


class FakeDoc(AttrRow):
	def __init__(self, db, doctype, data=None):
		super().__init__(data or {})
		object.__setattr__(self, "_db", db)
		object.__setattr__(self, "doctype", doctype)
		object.__setattr__(self, "flags", types.SimpleNamespace())

	def insert(self, ignore_permissions=False):
		self._db._insert(self)
		return self

	def submit(self):
		self._db._submit(self)
		return self

	def __getattr__(self, key):
		if key in ("flags", "doctype"):
			return object.__getattribute__(self, key)
		return super().__getattr__(key)


class FakeDB:
	def __init__(self):
		self.docs = {}
		self.sles = []
		self.counters = {}
		self.child_counters = {}
		self.update_calls = 0
		self.set_calls = 0

	def _next(self, doctype, prefix):
		value = self.counters.get(doctype, 0) + 1
		self.counters[doctype] = value
		return f"{prefix}-{value}"

	def _child_name(self, doctype, prefix):
		value = self.child_counters.get(doctype, 0) + 1
		self.child_counters[doctype] = value
		return f"{prefix}-{value}"

	def _prepare_children(self, doc):
		prefix = {"Sales Order": "SOITEM", "Sales Invoice": "SIITEM", "Journal Entry": "JEACC"}.get(
			doc.doctype
		)
		if not prefix:
			return
		field = "items" if doc.doctype in ("Sales Order", "Sales Invoice") else "accounts"
		out = []
		for child in list(doc.get(field) or []):
			if not isinstance(child, AttrRow):
				child = _row(child)
			if not child.get("name"):
				child["name"] = self._child_name(f"{doc.doctype} Child", prefix)
			out.append(child)
		if field in doc:
			doc[field] = out

	def add_existing(self, doctype, data):
		doc = FakeDoc(self, doctype, data)
		doc.setdefault("docstatus", 1)
		if not doc.get("name"):
			doc["name"] = self._next(
				doctype,
				{"Sales Order": "SAL-ORD-FIX", "Sales Invoice": "ACC-SINV-FIX", "Journal Entry": "ACC-JV-FIX"}.get(
					doctype, doctype
				),
			)
		self._prepare_children(doc)
		self.docs.setdefault(doctype, {})[doc["name"]] = doc
		return doc

	def _insert(self, doc):
		if not doc.get("name"):
			if doc.doctype == "PostEx Tracking Record":
				doc["name"] = doc.get("record_key")
			else:
				prefix = {
					"Sales Order": "SAL-ORD-NEW",
					"Sales Invoice": "ACC-SINV-NEW",
					"Journal Entry": "ACC-JV-NEW",
				}.get(doc.doctype, doc.doctype.upper())
				doc["name"] = self._next(doc.doctype, prefix)
		doc["docstatus"] = 0
		self._prepare_children(doc)
		if doc.doctype in ("Sales Order", "Sales Invoice"):
			items = list(doc.get("items") or [])
			net = round(
				sum(replacements.flt(i.get("qty")) * replacements.flt(i.get("rate")) for i in items), 2
			)
			doc["net_total"] = net
			doc["grand_total"] = net
			if doc.doctype == "Sales Invoice":
				doc["outstanding_amount"] = net
			else:
				doc["per_delivered"] = 0.0
				doc["per_billed"] = 0.0
				for item in items:
					item.setdefault("delivered_qty", 0.0)
		self.docs.setdefault(doc.doctype, {})[doc["name"]] = doc

	def _submit(self, doc):
		if replacements.cint(doc.get("docstatus")) != 0:
			raise AssertionError("submitting a non-draft fake document")
		doc["docstatus"] = 1
		if doc.doctype == "Sales Invoice" and replacements.cint(doc.get("update_stock")):
			for item in doc.get("items") or []:
				self.sles.append(
					{
						"voucher_type": "Sales Invoice",
						"voucher_no": doc["name"],
						"item_code": item.get("item_code"),
						"warehouse": item.get("warehouse"),
						"actual_qty": -replacements.flt(item.get("qty")),
						"is_cancelled": 0,
					}
				)
				# Model ERPNext's own Sales Invoice controller advancing the
				# linked Sales Order's delivered qty (we never set this in code).
				so_name = item.get("sales_order")
				so = (self.docs.get("Sales Order") or {}).get(so_name)
				if so:
					for so_item in so.get("items") or []:
						if so_item.get("name") == item.get("so_detail"):
							so_item["delivered_qty"] = replacements.flt(so_item.get("delivered_qty")) + replacements.flt(item.get("qty"))
					so["per_delivered"] = 100.0

	# -- database stand-in -------------------------------------------------
	def sql(self, query, params=None, as_dict=False):
		text = " ".join(str(query).split())
		if text.startswith("update `tab"):
			return self._claim_update(text, params or ())
		if "from `tabSales Order`" in text and "replace(ifnull(custom_postex_tracking_number" in text:
			params = params or {}
			out = []
			for doc in (self.docs.get("Sales Order") or {}).values():
				if doc.get("company") != params.get("company"):
					continue
				track = re.sub(r"\s+", "", str(doc.get("custom_postex_tracking_number") or ""))
				if track == params.get("tracking"):
					out.append(
						{
							"name": doc.get("name"),
							"docstatus": replacements.cint(doc.get("docstatus")),
						}
					)
			return sorted(out, key=lambda row: row["name"])
		if "from `tabJournal Entry` je" in text:
			return self._ledger_rows(params or {})
		raise AssertionError(f"unexpected fake SQL: {text}")

	def _claim_update(self, text, params):
		match = re.match(
			r"update `tab(?P<doctype>[^`]+)` set `(?P<field>[^`]+)` = %s, `modified` = %s "
			r"where `name` = %s and (?P<condition>.*)$",
			text,
		)
		if not match:
			raise AssertionError(f"unexpected claim SQL: {text}")
		value, modified, name = params[:3]
		allow = params[3] if " or " in match.group("condition") and len(params) >= 4 else None
		doc = self._find_doc(match.group("doctype"), name)
		if doc is None:
			return 0
		field = match.group("field")
		current = doc.get(field) or ""
		if not current or (allow is not None and current == allow):
			doc[field] = value
			doc["modified"] = modified
			self.update_calls += 1
			return 1
		return 0

	def _ledger_rows(self, params):
		linked = {value for key, value in params.items() if key.startswith("linked")}
		needles = [value for key, value in params.items() if key.startswith("needle") and value]
		order_name = params.get("order_name")
		invoice_name = params.get("invoice_name")
		out = []
		for name in sorted(self.docs.get("Journal Entry") or {}):
			je = self.docs["Journal Entry"][name]
			if replacements.cint(je.get("docstatus")) != 1:
				continue
			accounts = list(je.get("accounts") or [])
			remark = je.get("user_remark") or ""
			matched = name in linked
			if not matched and any(
				(
					order_name
					and acc.get("reference_type") == "Sales Order"
					and acc.get("reference_name") == order_name
				)
				or (
					invoice_name
					and acc.get("reference_type") == "Sales Invoice"
					and acc.get("reference_name") == invoice_name
				)
				for acc in accounts
			):
				matched = True
			if not matched and any(str(needle) in str(remark) for needle in needles):
				matched = True
			if not matched:
				continue
			for acc in accounts:
				out.append(
					{
						"entry": name,
						"account": acc.get("account"),
						"debit": replacements.flt(acc.get("debit_in_account_currency")),
						"credit": replacements.flt(acc.get("credit_in_account_currency")),
						"reference_type": acc.get("reference_type"),
						"reference_name": acc.get("reference_name"),
						"user_remark": remark,
					}
				)
		return out

	def _find_doc(self, doctype, name):
		if doctype == "Sales Order Item":
			for so in (self.docs.get("Sales Order") or {}).values():
				for item in so.get("items") or []:
					if item.get("name") == name:
						return item
			return None
		if doctype == "Sales Invoice Item":
			for si in (self.docs.get("Sales Invoice") or {}).values():
				for item in si.get("items") or []:
					if item.get("name") == name:
						return item
			return None
		return (self.docs.get(doctype) or {}).get(name)

	def get_value(self, doctype, name, fieldname):
		doc = self._find_doc(doctype, name)
		return None if doc is None else doc.get(fieldname)

	def set_value(self, doctype, name, values, update_modified=False):
		doc = self._find_doc(doctype, name)
		if doc is None:
			raise AssertionError(f"set_value on missing {doctype} {name}")
		if not isinstance(values, dict):
			values = {values: update_modified}
		doc.update(values)
		self.set_calls += 1

	def exists(self, doctype, name):
		return self._find_doc(doctype, name) is not None

	def commit(self):
		raise AssertionError("replacements must not commit; the caller owns the savepoint")


class FakeFrappe:
	PermissionError = PermissionError

	def __init__(self, db):
		self.db = db
		self.allow_permission = True

	def get_doc(self, arg, name=None):
		if isinstance(arg, str):
			doc = self.db._find_doc(arg, name)
			if doc is None:
				raise KeyError(f"missing {arg} {name}")
			return doc
		return FakeDoc(self.db, arg.get("doctype"), dict(arg))

	def get_all(self, doctype, filters=None, fields=None, distinct=False, limit=None, **kwargs):
		filters = filters or {}
		if doctype in ("Sales Invoice Item", "Delivery Note Item"):
			parent_dt = "Sales Invoice" if doctype == "Sales Invoice Item" else "Delivery Note"
			link_field = "sales_order" if doctype == "Sales Invoice Item" else "against_sales_order"
			out = []
			for doc in (self.db.docs.get(parent_dt) or {}).values():
				for item in doc.get("items") or []:
					if item.get(link_field) == filters.get(link_field):
						row = {"parent": doc.get("name")}
						if row not in out:
							out.append(row)
			return out
		if doctype == "Stock Ledger Entry":
			out = []
			for row in self.db.sles:
				if all(row.get(field) == value for field, value in filters.items()):
					out.append({field: row.get(field) for field in (fields or row.keys())})
			return out
		if doctype == "PostEx Tracking Record":
			out = []
			for doc in (self.db.docs.get(doctype) or {}).values():
				if all(doc.get(field) == value for field, value in filters.items()):
					out.append({field: doc.get(field) for field in (fields or doc.keys())})
			out.sort(key=lambda r: (str(r.get("first_seen_on") or ""), str(r.get("name") or "")), reverse=True)
			return out[:int(kwargs.get("limit") or len(out))]
		raise AssertionError(f"unexpected get_all {doctype}")

	def has_permission(self, doctype, ptype="read", doc=None, **kwargs):
		return self.allow_permission

	def get_cached_value(self, doctype, name, fieldname):
		if doctype == "Company" and fieldname == "default_currency":
			return "PKR"
		return None


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------
class Config:
	def __init__(self, dry_run=0):
		self.name = "PEX-ACC-0054"
		self.company = "Aqreno Nova"
		self.delivery_charges = "Delivery Charges - AN"
		self.finance = "Postex Finance - AN"
		self.cost_center = "Main - AN"
		self.dry_run = dry_run


ITEM = "8797590814808"
CUSTOMER = "Rabia Saqib"
WAREHOUSE = "Stores - AN"
TRACKING = "28651110002635"
REF = "ORD-261112-9GDF"


def row(**overrides):
	data = {
		"ref": REF,
		"tracking": TRACKING,
		"status": "Delivered",
		"cod": 0,
		"fee": 156.0,
		"gst": 23.4,
		"delivered_on": "2026-11-23",
		"cpr_date": "2026-11-30",
	}
	data.update(overrides)
	return data


def decision(**overrides):
	data = {
		"customer": CUSTOMER,
		"item_code": ITEM,
		"qty": 1,
		"warehouse": WAREHOUSE,
		"replacement_reason": "Damaged item reshipped at no charge",
		"replacement_of": "",
	}
	data.update(overrides)
	return data


def seed_stock_master(db):
	db.add_existing("Customer", {"name": CUSTOMER, "customer_name": CUSTOMER, "disabled": 0})
	db.add_existing(
		"Item",
		{
			"name": ITEM,
			"item_name": "Replacement Stock Item",
			"is_stock_item": 1,
			"disabled": 0,
			"has_variants": 0,
			"stock_uom": "Nos",
		},
	)
	db.add_existing("Warehouse", {"name": WAREHOUSE, "company": "Aqreno Nova", "is_group": 0})


def add_matched(
	db,
	*,
	invoice=True,
	stock=True,
	customer=CUSTOMER,
	item_code=ITEM,
	qty=1,
	warehouse=WAREHOUSE,
	name="SAL-ORD-OLD",
	invoice_name="ACC-SINV-OLD",
):
	so = db.add_existing(
		"Sales Order",
		{
			"name": name,
			"docstatus": 1,
			"company": "Aqreno Nova",
			"customer": customer,
			"customer_name": customer,
			"currency": "PKR",
			"grand_total": 0,
			"net_total": 0,
			"custom_courier": "PostEx",
			"custom_postex_account": "PEX-ACC-0054",
			"custom_postex_status": "Delivered",
			"custom_postex_tracking_number": TRACKING,
			"custom_postex_delivery_fee": 156.0,
			"custom_postex_delivery_tax": 23.4,
			"per_delivered": 100.0,
			"per_billed": 100.0,
			"custom_postex_sales_invoice": invoice_name if invoice else "",
			"items": [
				{
					"name": f"{name}-ITEM",
					"item_code": item_code,
					"item_name": "Replacement Stock Item",
					"qty": qty,
					"rate": 0,
					"warehouse": warehouse,
					"delivered_qty": qty,
					"uom": "Nos",
					"stock_uom": "Nos",
					"conversion_factor": 1,
				}
			],
		},
	)
	si = None
	if invoice:
		si = db.add_existing(
			"Sales Invoice",
			{
				"name": invoice_name,
				"docstatus": 1,
				"company": "Aqreno Nova",
				"customer": customer,
				"customer_name": customer,
				"currency": "PKR",
				"grand_total": 0,
				"net_total": 0,
				"outstanding_amount": 0,
				"update_stock": 1,
				"is_return": 0,
				"custom_courier": "PostEx",
				"custom_postex_account": "PEX-ACC-0054",
				"custom_postex_status": "Delivered",
				"custom_postex_tracking_number": TRACKING,
				"custom_courier_payment_status": "No Payment Due",
				"items": [
					{
						"name": f"{invoice_name}-ITEM",
						"item_code": item_code,
						"item_name": "Replacement Stock Item",
						"qty": qty,
						"rate": 0,
						"warehouse": warehouse,
						"sales_order": name,
						"so_detail": f"{name}-ITEM",
						"uom": "Nos",
						"stock_uom": "Nos",
						"conversion_factor": 1,
					}
				],
			},
		)
		if stock:
			db.sles.append(
				{
					"voucher_type": "Sales Invoice",
					"voucher_no": invoice_name,
					"item_code": item_code,
					"warehouse": warehouse,
					"actual_qty": -qty,
					"is_cancelled": 0,
				}
			)
	return so, si


def add_matched_delivery_note(db, stock=True, warehouse="PostEx In Transit - AN"):
	"""Normal app chain: one stock-moving DN and its zero invoice (update_stock=0)."""
	so, _ = add_matched(db, invoice=False)
	so["custom_postex_delivery_note"] = "MAT-DN-OLD"
	dn = db.add_existing(
		"Delivery Note",
		{
			"name": "MAT-DN-OLD",
			"docstatus": 1,
			"company": "Aqreno Nova",
			"customer": CUSTOMER,
			"grand_total": 0,
			"net_total": 0,
			"is_return": 0,
			"items": [
				{
					"name": "MAT-DN-OLD-ITEM",
					"item_code": ITEM,
					"qty": 1,
					"rate": 0,
					"warehouse": warehouse,
					"against_sales_order": so["name"],
					"so_detail": f"{so['name']}-ITEM",
					"uom": "Nos",
					"stock_uom": "Nos",
					"conversion_factor": 1,
				}
			],
		},
	)
	si = db.add_existing(
		"Sales Invoice",
		{
			"name": "ACC-SINV-FROM-DN",
			"docstatus": 1,
			"company": "Aqreno Nova",
			"customer": CUSTOMER,
			"currency": "PKR",
			"grand_total": 0,
			"net_total": 0,
			"outstanding_amount": 0,
			"update_stock": 0,
			"is_return": 0,
			"custom_courier": "PostEx",
			"custom_postex_account": "PEX-ACC-0054",
			"custom_postex_status": "Delivered",
			"custom_postex_tracking_number": TRACKING,
			"items": [
				{
					"name": "ACC-SINV-FROM-DN-ITEM",
					"item_code": ITEM,
					"qty": 1,
					"rate": 0,
					"warehouse": warehouse,
					"delivery_note": dn["name"],
					"dn_detail": "MAT-DN-OLD-ITEM",
					"sales_order": so["name"],
					"so_detail": f"{so['name']}-ITEM",
				}
			],
		},
	)
	so["custom_postex_sales_invoice"] = si["name"]
	if stock:
		db.sles.append(
			{
				"voucher_type": "Delivery Note",
				"voucher_no": dn["name"],
				"item_code": ITEM,
				"warehouse": warehouse,
				"actual_qty": -1,
				"is_cancelled": 0,
			}
		)
	return so, dn, si


class ReplacementCase(unittest.TestCase):
	def setUp(self):
		self.db = FakeDB()
		seed_stock_master(self.db)
		self.frappe = FakeFrappe(self.db)
		self.config = Config()
		self._frappe_patch = patch.object(replacements, "frappe", self.frappe)
		self._history_frappe_patch = patch.object(tracking_history, "frappe", self.frappe)
		self._history_frappe_patch.start()
		self._lock_patch = patch.object(
			replacements, "_replacement_lock", lambda cfg, tracking: contextlib.nullcontext()
		)
		self._frappe_patch.start()
		self._lock_patch.start()

	def tearDown(self):
		self._lock_patch.stop()
		self._history_frappe_patch.stop()
		self._frappe_patch.stop()

	def process(self, order=None, row_data=None, decision_data=None, dry_run=False):
		if row_data is None:
			row_data = row()
		if decision_data is None:
			decision_data = decision() if order is None else {}
		return replacements.process_replacement(
			self.config, order, row_data, decision_data, dry_run=dry_run
		)

	def doc(self, doctype, name):
		return self.db.docs[doctype][name]

	def docs(self, doctype):
		return list((self.db.docs.get(doctype) or {}).values())


# ---------------------------------------------------------------------------
# Missing order -> create once
# ---------------------------------------------------------------------------
class TestMissingReplacement(ReplacementCase):
	def test_creates_zero_order_invoice_stock_and_fee(self):
		result = self.process()

		self.assertTrue(result["created"])
		self.assertEqual(result["fee_amount"], 179.40)
		so = self.doc("Sales Order", result["sales_order"])
		si = self.doc("Sales Invoice", result["invoice"])
		je = self.doc("Journal Entry", result["fee_entry"])

		self.assertEqual(so["docstatus"], 1)
		self.assertEqual(so["grand_total"], 0)
		self.assertEqual(so["net_total"], 0)
		self.assertEqual(so["transaction_date"], "2026-11-23")
		self.assertEqual(so["delivery_date"], "2026-11-23")
		self.assertEqual(so["custom_postex_tracking_number"], TRACKING)
		self.assertEqual(so["custom_postex_account"], "PEX-ACC-0054")
		self.assertEqual(so["custom_postex_status"], "Delivered")
		self.assertEqual(so["custom_postex_delivered_on"], "2026-11-23")
		self.assertEqual(so["custom_postex_delivery_fee"], 156.0)
		self.assertEqual(so["custom_postex_delivery_tax"], 23.4)
		self.assertNotIn("custom_shopify_state", so)
		self.assertEqual(so["po_no"], REF)
		self.assertNotIn("remarks", so)
		self.assertEqual(so["per_delivered"], 100.0)
		self.assertEqual(so["items"][0]["delivered_qty"], 1)
		self.assertEqual(so["custom_postex_sales_invoice"], si["name"])
		self.assertEqual(so["custom_postex_charges_entry"], je["name"])
		line = so["items"][0]
		self.assertEqual(line["item_code"], ITEM)
		self.assertEqual(line["qty"], 1)
		self.assertEqual(line["rate"], 0)
		self.assertEqual(line["price_list_rate"], 0)
		self.assertEqual(line["discount_percentage"], 100)
		self.assertEqual(line["warehouse"], WAREHOUSE)

		self.assertEqual(si["docstatus"], 1)
		self.assertEqual(si["update_stock"], 1)
		self.assertEqual(si["set_posting_time"], 1)
		self.assertEqual(si["grand_total"], 0)
		self.assertEqual(si["outstanding_amount"], 0)
		self.assertEqual(si["posting_date"], "2026-11-23")
		self.assertEqual(si["custom_courier_payment_status"], "No Payment Due")
		self.assertEqual(si["custom_postex_charges_entry"], je["name"])
		self.assertNotIn("remarks", si)
		line = si["items"][0]
		self.assertEqual(line["item_code"], ITEM)
		self.assertEqual(line["qty"], 1)
		self.assertEqual(line["rate"], 0)
		self.assertEqual(line["price_list_rate"], 0)
		self.assertEqual(line["discount_percentage"], 100)
		self.assertEqual(line["warehouse"], WAREHOUSE)
		self.assertEqual(line["sales_order"], so["name"])
		self.assertEqual(line["so_detail"], so["items"][0]["name"])

		stock = [s for s in self.db.sles if s["voucher_no"] == si["name"]]
		self.assertEqual(len(stock), 1)
		self.assertEqual(stock[0]["warehouse"], WAREHOUSE)
		self.assertEqual(stock[0]["actual_qty"], -1)

		self.assertEqual(je["docstatus"], 1)
		self.assertEqual(je["posting_date"], "2026-11-30")
		lines = {line["account"]: line for line in je["accounts"]}
		self.assertEqual(lines["Delivery Charges - AN"]["debit_in_account_currency"], 179.40)
		self.assertEqual(lines["Postex Finance - AN"]["credit_in_account_currency"], 179.40)
		self.assertEqual(len(je["accounts"]), 2)
		self.assertIn(TRACKING, je["user_remark"])
		self.assertIn(REF, je["user_remark"])
		self.assertIn(si["name"], je["user_remark"])
		self.assertEqual(len(self.docs("Sales Order")), 1)
		self.assertEqual(len(self.docs("Sales Invoice")), 1)
		self.assertEqual(len(self.docs("Journal Entry")), 1)
		# No direct writes to delivery status: the fake ERPNext controller advanced it.
		self.assertEqual(self.db.set_calls, 0)

	def test_dry_run_writes_nothing(self):
		result = self.process(dry_run=True)
		self.assertEqual(
			result,
			{
				"sales_order": "",
				"invoice": "",
				"fee_entry": "",
				"fee_amount": 179.40,
				"created": False,
			},
		)
		self.assertEqual(self.docs("Sales Order"), [])
		self.assertEqual(self.docs("Sales Invoice"), [])
		self.assertEqual(self.docs("Journal Entry"), [])
		self.assertEqual(self.db.sles, [])
		self.assertEqual(self.db.update_calls, 0)
		self.assertEqual(self.db.set_calls, 0)

	def test_account_dry_run_flag_also_prevents_writes(self):
		self.config.dry_run = 1
		result = self.process(dry_run=False)
		self.assertFalse(result["created"])
		self.assertEqual(result["fee_amount"], 179.40)
		self.assertEqual(self.docs("Sales Order"), [])

	def test_retry_after_success_refuses_to_create_a_duplicate(self):
		first = self.process()
		with self.assertRaisesRegex(ReplacementError, "already present in tracking history"):
			self.process(order=None)
		self.assertEqual(len(self.docs("Sales Order")), 1)
		self.assertEqual(len(self.docs("Sales Invoice")), 1)
		self.assertEqual(len(self.docs("Journal Entry")), 1)
		self.assertEqual(len(self.db.sles), 1)
		# A reloaded matched row verifies and does not post the fee again.
		again = self.process(order={"name": first["sales_order"]})
		self.assertFalse(again["created"])
		self.assertEqual(again["fee_amount"], 0.0)
		self.assertEqual(again["fee_entry"], first["fee_entry"])
		self.assertEqual(len(self.docs("Journal Entry")), 1)

	def test_not_delivered_or_nonzero_cod_rows_are_refused(self):
		with self.assertRaisesRegex(ReplacementError, "delivered parcel"):
			self.process(row_data=row(status="Returned"))
		with self.assertRaisesRegex(ReplacementError, "zero-COD"):
			self.process(row_data=row(cod=100))
		self.assertEqual(self.docs("Sales Order"), [])

	def test_selection_must_be_an_existing_enabled_stock_item_customer_and_warehouse(self):
		self.db.add_existing(
			"Item",
			{"name": "NONSTOCK", "item_name": "Non Stock", "is_stock_item": 0, "disabled": 0, "stock_uom": "Nos"},
		)
		with self.assertRaisesRegex(ReplacementError, "not a stock item"):
			self.process(decision_data=decision(item_code="NONSTOCK"))
		self.db.add_existing(
			"Item",
			{
				"name": "TEMPLATE",
				"item_name": "Template",
				"is_stock_item": 1,
				"disabled": 0,
				"has_variants": 1,
				"stock_uom": "Nos",
			},
		)
		with self.assertRaisesRegex(ReplacementError, "template"):
			self.process(decision_data=decision(item_code="TEMPLATE"))
		with self.assertRaisesRegex(ReplacementError, "does not exist"):
			self.process(decision_data=decision(item_code="MISSING"))
		with self.assertRaisesRegex(ReplacementError, "does not exist"):
			self.process(decision_data=decision(customer="MISSING"))
		self.db.add_existing("Warehouse", {"name": "Other WH", "company": "Other Co", "is_group": 0})
		with self.assertRaisesRegex(ReplacementError, "belongs to Other Co"):
			self.process(decision_data=decision(warehouse="Other WH"))
		with self.assertRaisesRegex(ReplacementError, "greater than zero"):
			self.process(decision_data=decision(qty=0))
		with self.assertRaisesRegex(ReplacementError, "Select a customer"):
			self.process(decision_data={})
		self.assertEqual(self.docs("Sales Order"), [])


# ---------------------------------------------------------------------------
# Matched order -> verify only, no selection fields
# ---------------------------------------------------------------------------
class TestMatchedReplacement(ReplacementCase):
	def test_matched_order_derives_selection_and_writes_only_fee_and_links(self):
		so, si = add_matched(self.db)
		before_si = dict(si)
		result = self.process(order={"name": so["name"]}, decision_data={})

		self.assertFalse(result["created"])
		self.assertEqual(result["sales_order"], so["name"])
		self.assertEqual(result["invoice"], si["name"])
		self.assertEqual(result["fee_amount"], 179.40)
		self.assertEqual(len(self.docs("Sales Order")), 1)
		self.assertEqual(len(self.docs("Sales Invoice")), 1)
		self.assertEqual(len(self.db.sles), 1)
		self.assertEqual(len(self.docs("Journal Entry")), 1)
		so_now = self.doc("Sales Order", so["name"])
		si_now = self.doc("Sales Invoice", si["name"])
		self.assertEqual(so_now["custom_postex_charges_entry"], result["fee_entry"])
		self.assertEqual(si_now["custom_postex_charges_entry"], result["fee_entry"])
		# Matched orders: no account/sales-invoice-link/delivery-status writes.
		self.assertEqual(so_now.get("custom_postex_sales_invoice"), si["name"])
		self.assertNotIn("delivered_qty", so_now)
		self.assertEqual(self.db.update_calls, 2)  # the two fee links only
		self.assertEqual(self.db.set_calls, 0)
		for key in ("update_stock", "grand_total", "outstanding_amount", "items"):
			self.assertEqual(si[key], before_si[key])

	def test_matched_order_ignores_invalid_decision_fields(self):
		so, _ = add_matched(self.db)
		result = self.process(
			order={"name": so["name"]},
			decision_data={"customer": "Who?", "item_code": "NOPE", "qty": 0, "warehouse": "Nowhere"},
		)
		self.assertEqual(result["fee_amount"], 179.40)
		self.assertEqual(result["sales_order"], so["name"])

	def test_matched_dry_run_verifies_but_writes_nothing(self):
		so, si = add_matched(self.db)
		result = self.process(order={"name": so["name"]}, dry_run=True)
		self.assertEqual(result["sales_order"], so["name"])
		self.assertEqual(result["invoice"], si["name"])
		self.assertEqual(result["fee_entry"], "")
		self.assertEqual(result["fee_amount"], 179.40)
		self.assertFalse(result["created"])
		self.assertEqual(self.docs("Journal Entry"), [])
		self.assertEqual(self.db.update_calls, 0)
		self.assertEqual(self.db.set_calls, 0)
		self.assertNotIn("custom_postex_charges_entry", so)
		self.assertNotIn("custom_postex_charges_entry", si)

	def test_matched_invoice_account_and_tracking_must_agree(self):
		so, si = add_matched(self.db)
		si["custom_postex_account"] = "OTHER-ACCOUNT"
		with self.assertRaisesRegex(ReplacementError, "belongs to PostEx account OTHER-ACCOUNT"):
			self.process(order={"name": so["name"]})
		si["custom_postex_account"] = "PEX-ACC-0054"
		si["custom_postex_tracking_number"] = "99999999999999"
		with self.assertRaisesRegex(ReplacementError, "tracking .* does not match"):
			self.process(order={"name": so["name"]})
		self.assertEqual(self.docs("Journal Entry"), [])

	def test_matched_order_without_invoice_raises_without_creating_one(self):
		so, _ = add_matched(self.db, invoice=False)
		with self.assertRaisesRegex(ReplacementError, "no submitted Sales Invoice"):
			self.process(order={"name": so["name"]})
		self.assertEqual(self.docs("Sales Invoice"), [])
		self.assertEqual(self.docs("Journal Entry"), [])
		self.assertEqual(self.db.update_calls, 0)

	def test_normal_single_delivery_note_chain_verifies_dn_stock_and_posts_fee_only(self):
		so, dn, si = add_matched_delivery_note(self.db)
		result = self.process(order={"name": so["name"]}, decision_data={})
		self.assertFalse(result["created"])
		self.assertEqual(result["sales_order"], so["name"])
		self.assertEqual(result["invoice"], si["name"])
		self.assertEqual(result["fee_amount"], 179.40)
		self.assertEqual(len(self.docs("Journal Entry")), 1)
		self.assertEqual(self.db.update_calls, 2)  # fee links only
		self.assertEqual(self.db.set_calls, 0)
		self.assertEqual(si["update_stock"], 0)
		self.assertEqual(so["custom_postex_delivery_note"], dn["name"])
		self.assertEqual(len(self.db.sles), 1)

	def test_delivery_note_chain_without_dn_stock_ledger_raises(self):
		so, _, _ = add_matched_delivery_note(self.db, stock=False)
		with self.assertRaisesRegex(ReplacementError, "Delivery Note .* no Stock Ledger Entry"):
			self.process(order={"name": so["name"]})
		self.assertEqual(self.docs("Journal Entry"), [])
		self.assertEqual(self.db.update_calls, 0)

	def test_delivery_note_chain_rejects_a_second_submitted_dn(self):
		so, _, si = add_matched_delivery_note(self.db)
		si["items"][0]["delivery_note"] = "OTHER-DN"
		self.db.add_existing(
			"Delivery Note",
			{
				"name": "OTHER-DN",
				"docstatus": 1,
				"company": "Aqreno Nova",
				"customer": CUSTOMER,
				"items": [{"item_code": ITEM, "qty": 1, "against_sales_order": so["name"]}],
			},
		)
		with self.assertRaisesRegex(ReplacementError, "more than one submitted Delivery Note"):
			self.process(order={"name": so["name"]})

	def test_matched_frozen_history_order_is_refused_before_any_write(self):
		so, _ = add_matched(self.db)
		so["custom_shopify_state"] = "CLOSE"
		with self.assertRaisesRegex(ReplacementError, "frozen imported history"):
			self.process(order={"name": so["name"]})
		self.assertEqual(self.docs("Journal Entry"), [])
		self.assertEqual(self.db.update_calls, 0)
		self.assertEqual(self.db.set_calls, 0)

	def test_matched_invoice_without_stock_ledger_raises_and_books_no_fee(self):
		so, _ = add_matched(self.db, stock=False)
		with self.assertRaisesRegex(ReplacementError, "no Stock Ledger Entry"):
			self.process(order={"name": so["name"]})
		self.assertEqual(self.docs("Journal Entry"), [])
		self.assertEqual(len(self.docs("Sales Invoice")), 1)
		self.assertEqual(self.db.update_calls, 0)

	def test_matched_stock_at_a_second_warehouse_is_ambiguous(self):
		so, _ = add_matched(self.db)
		self.db.sles.append(
			{
				"voucher_type": "Sales Invoice",
				"voucher_no": "ACC-SINV-OLD",
				"item_code": ITEM,
				"warehouse": "PostEx In Transit - AN",
				"actual_qty": -1,
				"is_cancelled": 0,
			}
		)
		with self.assertRaisesRegex(ReplacementError, "across 2 warehouses"):
			self.process(order={"name": so["name"]})
		self.assertEqual(self.docs("Journal Entry"), [])

	def test_matched_stock_warehouse_must_match_invoice_item_warehouse(self):
		so, _ = add_matched(self.db)
		self.db.add_existing("Warehouse", {"name": "Second WH", "company": "Aqreno Nova", "is_group": 0})
		self.db.sles[0]["warehouse"] = "Second WH"
		with self.assertRaisesRegex(ReplacementError, "differs from its Stock Ledger Entry warehouse"):
			self.process(order={"name": so["name"]})

	def test_matched_invoice_item_and_quantity_must_match_the_order(self):
		so, si = add_matched(self.db)
		so["items"][0]["item_code"] = "OTHER"
		with self.assertRaisesRegex(ReplacementError, "does not match Sales Order"):
			self.process(order={"name": so["name"]})
		so["items"][0]["item_code"] = ITEM
		so["items"][0]["qty"] = 2
		with self.assertRaisesRegex(ReplacementError, "quantity does not match"):
			self.process(order={"name": so["name"]})

	def test_matched_invoice_customer_must_match_order(self):
		so, si = add_matched(self.db)
		si["customer"] = "Someone Else"
		with self.assertRaisesRegex(ReplacementError, "customer differs"):
			self.process(order={"name": so["name"]})

	def test_matched_order_must_not_have_a_delivery_note_too(self):
		so, _ = add_matched(self.db)
		self.db.add_existing(
			"Delivery Note",
			{
				"name": "DN-OLD",
				"docstatus": 1,
				"customer": CUSTOMER,
				"items": [{"item_code": ITEM, "qty": 1, "against_sales_order": so["name"]}],
			},
		)
		with self.assertRaisesRegex(ReplacementError, "stock leg is ambiguous"):
			self.process(order={"name": so["name"]})

	def test_not_delivered_matched_order_is_refused(self):
		so, _ = add_matched(self.db)
		so["custom_postex_status"] = "Returned"
		with self.assertRaisesRegex(ReplacementError, "replacement must be Delivered"):
			self.process(order={"name": so["name"]})

	def test_same_tracking_on_existing_order_is_never_created_again(self):
		add_matched(self.db)
		with self.assertRaisesRegex(ReplacementError, "already use tracking"):
			self.process(order=None)
		self.assertEqual(len(self.docs("Sales Order")), 1)
		self.assertEqual(len(self.docs("Sales Invoice")), 1)
		self.assertEqual(self.docs("Journal Entry"), [])


# ---------------------------------------------------------------------------
# Fee ledger reconciliation
# ---------------------------------------------------------------------------
class TestFeeLedger(ReplacementCase):
	def add_fee(self, name, charge_debit, credit_account, credit, remark="", docstatus=1):
		accounts = [
			{
				"account": "Delivery Charges - AN",
				"debit_in_account_currency": charge_debit,
				"credit_in_account_currency": 0,
				"reference_type": "",
				"reference_name": "",
			}
		]
		if credit:
			accounts.append(
				{
					"account": credit_account,
					"debit_in_account_currency": 0,
					"credit_in_account_currency": credit,
					"reference_type": "",
					"reference_name": "",
				}
			)
		return self.db.add_existing(
			"Journal Entry",
			{
				"name": name,
				"docstatus": docstatus,
				"company": "Aqreno Nova",
				"posting_date": "2026-11-30",
				"user_remark": remark,
				"accounts": accounts,
			},
		)

	def test_manual_correct_linked_fee_means_no_writes_at_all(self):
		so, si = add_matched(self.db)
		so["custom_postex_charges_entry"] = "ACC-JV-MANUAL"
		si["custom_postex_charges_entry"] = "ACC-JV-MANUAL"
		self.add_fee(
			"ACC-JV-MANUAL",
			179.40,
			"Postex Finance - AN",
			179.40,
			remark=f"manual {TRACKING} / {si['name']}",
		)
		result = self.process(order={"name": so["name"]})
		self.assertEqual(result["fee_amount"], 0.0)
		self.assertEqual(result["fee_entry"], "ACC-JV-MANUAL")
		self.assertEqual(len(self.docs("Journal Entry")), 1)
		self.assertEqual(len(self.db.sles), 1)
		self.assertEqual(self.db.update_calls, 0)
		self.assertEqual(self.db.set_calls, 0)

	def test_manual_fee_against_unsettled_cod_is_not_posted_again(self):
		so, si = add_matched(self.db)
		self.add_fee(
			"ACC-JV-OLD",
			179.40,
			"PostEx Unsettled COD - AN",
			179.40,
			remark=f"PostEx delivery charges {REF} / {TRACKING} / {si['name']}",
		)
		with self.assertRaisesRegex(ReplacementError, "manual reclassification"):
			self.process(order={"name": so["name"]})
		self.assertEqual(len(self.docs("Journal Entry")), 1)
		self.assertNotIn("custom_postex_charges_entry", self.doc("Sales Order", so["name"]))
		self.assertNotIn("custom_postex_charges_entry", self.doc("Sales Invoice", si["name"]))
		self.assertEqual(self.db.update_calls, 0)

	def test_partial_fee_posts_only_the_shortfall_then_is_idempotent(self):
		so, _ = add_matched(self.db)
		self.add_fee(
			"ACC-JV-PART",
			100.0,
			"Postex Finance - AN",
			100.0,
			remark=f"manual partial fee {TRACKING}",
		)
		result = self.process(order={"name": so["name"]})
		self.assertEqual(result["fee_amount"], 79.40)
		self.assertNotEqual(result["fee_entry"], "ACC-JV-PART")
		new_je = self.doc("Journal Entry", result["fee_entry"])
		lines = {line["account"]: line for line in new_je["accounts"]}
		self.assertEqual(lines["Delivery Charges - AN"]["debit_in_account_currency"], 79.40)
		self.assertEqual(lines["Postex Finance - AN"]["credit_in_account_currency"], 79.40)
		self.assertEqual(len(self.docs("Journal Entry")), 2)
		again = self.process(order={"name": so["name"]})
		self.assertEqual(again["fee_amount"], 0.0)
		self.assertEqual(len(self.docs("Journal Entry")), 2)

	def test_existing_correct_fee_before_the_order_prevents_new_fee(self):
		self.add_fee(
			"ACC-JV-REF", 179.40, "Postex Finance - AN", 179.40, remark=f"manual fee for {REF}"
		)
		result = self.process(order=None)
		self.assertTrue(result["created"])
		self.assertEqual(result["fee_amount"], 0.0)
		self.assertEqual(result["fee_entry"], "ACC-JV-REF")
		self.assertEqual(len(self.docs("Journal Entry")), 1)

	def test_existing_wrong_fee_before_the_order_is_not_duplicated(self):
		self.add_fee(
			"ACC-JV-WRONG",
			179.40,
			"PostEx Unsettled COD - AN",
			179.40,
			remark=f"manual fee for {REF}",
		)
		with self.assertRaisesRegex(ReplacementError, "manual reclassification"):
			self.process(order=None)
		self.assertEqual(len(self.docs("Journal Entry")), 1)


# ---------------------------------------------------------------------------
# Explicit replacement relation and durable tracking history
# ---------------------------------------------------------------------------
class TestReplacementHistory(ReplacementCase):
	def source_order(self, **overrides):
		data = {
			"name": "SAL-ORD-ORIGINAL",
			"docstatus": 1,
			"company": "Aqreno Nova",
			"customer": CUSTOMER,
			"custom_courier": "PostEx",
			"custom_postex_account": "PEX-ACC-0054",
			"custom_postex_tracking_number": "ORIGINAL-TRACK",
			"custom_postex_status": "Delivered",
		}
		data.update(overrides)
		return self.db.add_existing("Sales Order", data)

	def test_new_replacement_stores_explicit_source_reason_and_existing_evidence(self):
		source = self.source_order()
		result = self.process(
			decision_data=decision(
				replacement_of=source["name"],
				replacement_reason="Damaged bulb reshipped at no charge",
			)
		)
		so = self.doc("Sales Order", result["sales_order"])
		self.assertEqual(so["custom_postex_replacement_of"], source["name"])
		self.assertEqual(so["custom_postex_replacement_reason"], "Damaged bulb reshipped at no charge")
		records = self.docs("PostEx Tracking Record")
		self.assertEqual(len(records), 1)
		record = records[0]
		self.assertEqual(record["tracking"], TRACKING)
		self.assertEqual(record["sales_order"], result["sales_order"])
		self.assertEqual(record["source_sales_order"], source["name"])
		self.assertEqual(record["replaces_tracking"], "ORIGINAL-TRACK")
		self.assertEqual(record["role"], "Replacement")
		self.assertEqual(record["lifecycle"], "Delivered")
		self.assertEqual(record["replacement_reason"], "Damaged bulb reshipped at no charge")
		self.assertEqual(record["expected_collection"], 0)
		self.assertEqual(record["verified_collection"], 0)
		self.assertEqual(record["delivery_fee"], 156.0)
		self.assertEqual(record["delivery_tax"], 23.4)
		self.assertEqual(record["sales_invoice"], result["invoice"])
		self.assertEqual(record["fee_entry"], result["fee_entry"])
		self.assertIn("verified COD 0.00", record["collection_evidence"])
		self.assertIn(result["fee_entry"], record["cost_evidence"])

	def test_missing_replacement_reason_is_refused_before_creating_documents(self):
		with self.assertRaisesRegex(ReplacementError, "replacement reason"):
			self.process(decision_data=decision(replacement_reason="   "))
		self.assertEqual(self.docs("Sales Order"), [])
		self.assertEqual(self.docs("Sales Invoice"), [])
		self.assertEqual(self.docs("Journal Entry"), [])

	def test_source_order_must_exist_match_company_account_and_be_submitted(self):
		source = self.source_order()
		for bad, regex in (
			({"name": "MISSING", "replacement_of": "NO-SUCH-ORDER"}, "does not exist"),
			({"name": "OTHER-CO", "company": "Other Co"}, "belongs to Other Co"),
			({"name": "OTHER-ACC", "custom_postex_account": "PEX-OTHER"}, "belongs to PostEx account"),
			({"name": "DRAFT", "docstatus": 0}, "still a draft"),
		):
			data = decision(replacement_of=bad["name"])
			if bad.get("name") == "MISSING":
				data["replacement_of"] = bad["replacement_of"]
			else:
				self.source_order(**bad)
			with self.assertRaisesRegex(ReplacementError, regex):
				self.process(decision_data=data)
		self.assertNotIn("SAL-ORD-NEW-1", self.db.docs["Sales Order"])
		self.assertEqual(self.docs("Sales Invoice"), [])
		self.assertEqual(self.docs("Journal Entry"), [])

	def test_existing_zero_cod_order_is_observed_not_called_an_explicit_replacement(self):
		so, _ = add_matched(self.db)
		self.process(order={"name": so["name"]}, decision_data={})
		record = self.docs("PostEx Tracking Record")[0]
		self.assertEqual(record["role"], "Observed")
		self.assertEqual(record["verified_collection"], 0)
		self.assertEqual(record["sales_invoice"], "ACC-SINV-OLD")

	def test_unauthorised_reviewer_cannot_create_replacement_or_history(self):
		self.frappe.allow_permission = False
		with self.assertRaises(frappe.PermissionError):
			self.process()
		self.assertEqual(self.docs("Sales Order"), [])
		self.assertEqual(self.docs("PostEx Tracking Record"), [])
		self.assertEqual(self.docs("Journal Entry"), [])

	def test_existing_history_blocks_reusing_a_cancelled_tracking_before_any_documents(self):
		so = self.source_order(name="SAL-ORD-OLD", custom_postex_tracking_number=TRACKING)
		self.db.docs["Sales Order"][TRACKING] = self.db.add_existing(
			"Sales Order", {"name": TRACKING, "company": "Aqreno Nova"}
		)
		self.db.add_existing(
			"PostEx Tracking Record",
			{
				"name": tracking_history.key_for(self.config, TRACKING),
				"record_key": tracking_history.key_for(self.config, TRACKING),
				"tracking": TRACKING,
				"company": "Aqreno Nova",
				"postex_account": "PEX-ACC-0054",
				"sales_order": TRACKING,
				"lifecycle": "Cancelled",
				"role": "Initial",
			},
		)
		with self.assertRaisesRegex(ReplacementError, "already present in tracking history"):
			self.process(order=None)
		self.assertEqual(len(self.docs("Sales Order")), 2)
		self.assertEqual(self.docs("Sales Invoice"), [])
		self.assertEqual(self.docs("Journal Entry"), [])

	def test_settlement_evidence_links_without_new_postings_or_overwriting_first_amount(self):
		result = self.process(decision_data=decision(replacement_reason="Damaged item reshipped"))
		before = {dt: len(self.docs(dt)) for dt in ("Sales Order", "Sales Invoice", "Journal Entry")}
		tracking_history.record_settlement(
			self.config,
			TRACKING,
			sales_order=result["sales_order"],
			settlement_record="PXSR-EVIDENCE",
			event="Replacement",
			collection=0,
			fee=156.0,
			tax=23.4,
			invoice=result["invoice"],
			fee_entry=result["fee_entry"],
		)
		record = self.docs("PostEx Tracking Record")[0]
		self.assertEqual(record["settlement_record"], "PXSR-EVIDENCE")
		self.assertEqual(record["delivery_fee"], 156.0)
		tracking_history.record_settlement(
			self.config,
			TRACKING,
			sales_order=result["sales_order"],
			settlement_record="PXSR-CORRECTED",
			event="Replacement",
			collection=0,
			fee=160.0,
			tax=23.4,
		)
		record = self.docs("PostEx Tracking Record")[0]
		self.assertEqual(record["delivery_fee"], 156.0)
		self.assertEqual(record["settlement_record"], "PXSR-EVIDENCE")
		self.assertIn("PXSR-CORRECTED", record["collection_evidence"])
		self.assertIn("was 156.00, later evidence 160.00", record["cost_evidence"])
		self.assertEqual(
			{dt: len(self.docs(dt)) for dt in before}, before
		)


class TestTrackingHistoryLifecycle(ReplacementCase):
	def order(self, name="SAL-ORD-BOOK", **values):
		data = {
			"name": name,
			"docstatus": 1,
			"company": "Aqreno Nova",
			"customer": CUSTOMER,
			"custom_courier": "PostEx",
			"custom_postex_account": "PEX-ACC-0054",
			"custom_postex_tracking_number": "",
		}
		data.update(values)
		return self.db.add_existing("Sales Order", data)

	def test_booking_cancellation_and_rebooking_preserve_both_tracking_numbers(self):
		so = self.order()
		tracking_history.record_booking(
			self.config, so, "FIRST-TRACK", reference_number="REF-1",
			source="manual", expected_collection=4500,
		)
		first = self.docs("PostEx Tracking Record")[0]
		self.assertEqual(first["role"], "Initial")
		self.assertEqual(first["expected_collection"], 4500)
		self.assertEqual(first["lifecycle"], "Booked")
		tracking_history.record_cancellation(
			self.config, so, "FIRST-TRACK", reason="Customer cancelled", source="manual"
		)
		first = self.docs("PostEx Tracking Record")[0]
		self.assertEqual(first["lifecycle"], "Cancelled")
		self.assertEqual(first["cancellation_reason"], "Customer cancelled")
		so["custom_postex_tracking_number"] = None
		tracking_history.record_booking(
			self.config, so, "SECOND-TRACK", reference_number="REF-1",
			source="manual", expected_collection=4500,
		)
		first = self.db.docs["PostEx Tracking Record"][tracking_history.key_for(self.config, "FIRST-TRACK")]
		second = self.db.docs["PostEx Tracking Record"][tracking_history.key_for(self.config, "SECOND-TRACK")]
		self.assertEqual(first["lifecycle"], "Cancelled")
		self.assertEqual(first["tracking"], "FIRST-TRACK")
		self.assertEqual(second["role"], "Rebooking")
		self.assertEqual(second["replaces_tracking"], "FIRST-TRACK")
		self.assertEqual(second["sales_order"], so["name"])
		with self.assertRaisesRegex(tracking_history.TrackingHistoryError, "Cancelled"):
			tracking_history.record_booking(self.config, so, "FIRST-TRACK", source="manual")
		with self.assertRaisesRegex(tracking_history.TrackingHistoryError, "already records expected collection"):
			tracking_history.record_booking(
				self.config, so, "SECOND-TRACK", source="manual", expected_collection=1,
			)

	def test_tracking_identity_cannot_move_to_another_order_or_be_silently_replaced(self):
		first = self.order("SAL-ORD-A")
		second = self.order("SAL-ORD-B")
		tracking_history.record_booking(self.config, first, "SHARED-TRACK", source="manual")
		with self.assertRaisesRegex(tracking_history.TrackingHistoryError, "already recorded for Sales Order"):
			tracking_history.record_booking(self.config, second, "SHARED-TRACK", source="manual")
		self.assertEqual(len(self.docs("PostEx Tracking Record")), 1)

	def test_new_record_requires_account_permission(self):
		so = self.order()
		self.frappe.allow_permission = False
		with self.assertRaises(frappe.PermissionError):
			tracking_history.record_booking(self.config, so, "NO-PERMISSION", source="manual")
		self.assertEqual(self.docs("PostEx Tracking Record"), [])

	def test_history_store_never_commits_or_posts_documents(self):
		source = open(tracking_history.__file__, encoding="utf-8").read()
		self.assertNotRegex(source, r"frappe\.db\.commit\s*\(")
		self.assertNotIn("Payment Entry", source)
		self.assertNotIn("Journal Entry", source.replace("fee_entry", ""))


class TestSafetyContract(unittest.TestCase):
	def test_module_never_commits_and_uses_nonblocking_per_parcel_lock(self):
		source = open(replacements.__file__, encoding="utf-8").read()
		self.assertNotRegex(source, r"frappe\.db\.commit\s*\(")
		self.assertIn("def _claim_link", source)
		self.assertIn("timeout=0", source)
		self.assertIn("postex-replacement-", source)


if __name__ == "__main__":
	unittest.main()
