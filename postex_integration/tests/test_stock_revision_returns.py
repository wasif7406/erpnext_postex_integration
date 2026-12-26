"""Return stock regressions: a submitted DN without an invoice must be reversed.

Safety regressions covered:
* shared/mismatched Delivery Notes must never be reversed wholesale;
* a draft or partial return Delivery Note must block closing;
* a complete existing return DN must not trigger a duplicate transit transfer
  after ERPNext restores the Sales Order's delivered quantity.
"""

import sys
import types
import unittest
from unittest.mock import patch

from postex_integration import stock
from postex_integration.tests.test_stock_revision_frappe import Row


class FakeDb:
	def __init__(
		self,
		original_items=None,
		return_docs=None,
		returned_items=None,
		linked_names=None,
	):
		self.original_items = original_items or {}
		self.return_docs = return_docs or {}
		self.returned_items = returned_items or {}
		self.linked_names = linked_names or []
		self.set_calls = []
		self.sql_calls = []

	def commit(self):
		pass

	def sql(self, query, params=None, as_dict=False):
		self.sql_calls.append((query, params, as_dict))
		params = params or {}
		if "sum(rdi.qty)" in query:
			return list(self.returned_items.get(params.get("delivery_note"), []))
		if "select name, docstatus" in query:
			return list(self.return_docs.get(params.get("delivery_note"), []))
		if "where parent = %(delivery_note)s" in query:
			return list(self.original_items.get(params.get("delivery_note"), []))
		if "select distinct dn.name" in query:
			return [{"name": name} for name in self.linked_names]
		raise AssertionError(f"unexpected SQL in fake: {query}")

	def get_value(self, doctype, filters=None, fieldname=None):
		return None

	def set_value(self, doctype, name, field, value=None, **kwargs):
		self.set_calls.append((doctype, name, field, value, kwargs))


class FakeReturnDoc:
	def __init__(self, name):
		self.name = name
		self.items = [
			Row(warehouse="PostEx In Transit - AN", cost_center=None),
			Row(warehouse="PostEx In Transit - AN", cost_center="Existing CC"),
		]
		self.update_stock = 0
		self.instructions = ""
		self.flags = types.SimpleNamespace()
		self.inserted = False
		self.submitted = False

	def insert(self, **kwargs):
		self.inserted = True
		self.insert_kwargs = kwargs

	def submit(self):
		self.submitted = True


def fake_erpnext(make_return_doc):
	erpnext = types.ModuleType("erpnext")
	erpnext.__path__ = []
	controllers = types.ModuleType("erpnext.controllers")
	controllers.__path__ = []
	sales_return = types.ModuleType("erpnext.controllers.sales_and_purchase_return")
	sales_return.make_return_doc = make_return_doc
	erpnext.controllers = controllers
	controllers.sales_and_purchase_return = sales_return
	return {
		"erpnext": erpnext,
		"erpnext.controllers": controllers,
		"erpnext.controllers.sales_and_purchase_return": sales_return,
	}


class TestStockRevisionReturns(unittest.TestCase):
	def setUp(self):
		self.config = types.SimpleNamespace(
			name="ACC-1",
			stores_warehouse="Stores - AN",
			in_transit_warehouse="PostEx In Transit - AN",
			cost_center="Cost Center - AN",
		)
		self.so = Row(
			name="SO-1",
			shopify_order_number="ORD-1",
			custom_postex_status="Returned",
			custom_postex_delivery_note="DN-1",
			items=[
				Row(
					name="SO-ITEM-1",
					item_code="ITEM-1",
					qty=2,
					delivered_qty=0,
				)
			],
		)
		self.result = {"return_delivery_notes": [], "failed": []}
		self.original_items = {
			"DN-1": [
				{
					"item_code": "ITEM-1",
					"qty": 2,
					"against_sales_order": "SO-1",
					"so_detail": "SO-ITEM-1",
				}
			]
		}

	def test_submitted_delivery_notes_are_found_by_order_or_link(self):
		db = FakeDb(linked_names=["DN-1", "DN-2"])
		with patch.object(stock.frappe, "db", db):
			names = stock._submitted_delivery_notes(self.so)
		self.assertEqual(names, {"DN-1", "DN-2"})
		self.assertEqual(len(db.sql_calls), 1)
		query, params, as_dict = db.sql_calls[0]
		self.assertTrue(as_dict)
		self.assertEqual(params, {"sales_order": "SO-1", "linked": "DN-1"})
		self.assertIn("docstatus = 1", query)
		self.assertIn("is_return", query)

	def test_transit_rows_use_original_dn_quantity_not_restored_delivered_qty(self):
		# A return DN may restore delivered_qty to 0; only the part never issued
		# by the original DN is still in transit.
		db = FakeDb(
			original_items={
				"DN-1": [
					{
						"item_code": "ITEM-1",
						"qty": 1,
						"against_sales_order": "SO-1",
						"so_detail": "SO-ITEM-1",
					}
				]
			}
		)
		with patch.object(stock.frappe, "db", db):
			pending = stock._delivery_note_transit_rows(self.so, {"DN-1"})
		self.assertEqual(len(pending), 1)
		item, qty = pending[0]
		self.assertEqual(item.name, "SO-ITEM-1")
		self.assertEqual(qty, 1)

	def test_returned_dn_without_invoice_uses_return_delivery_note(self):
		with (
			patch.object(stock, "_billed_invoice", return_value=None),
			patch.object(stock, "_submitted_delivery_notes", return_value={"DN-1"}),
			patch.object(stock, "_delivery_note_transit_rows", return_value=[]),
			patch.object(stock, "_ensure_return_stock") as ensure_stock,
			patch.object(stock, "_create_return_delivery_notes") as return_dn,
			patch.object(stock, "_book_return_charges") as charges,
			patch.object(stock, "_close_sales_order") as close,
		):
			stock._handle_terminal(self.config, self.so, self.result)

		ensure_stock.assert_not_called()
		return_dn.assert_called_once_with(self.config, self.so, None, {"DN-1"}, self.result)
		charges.assert_called_once_with(self.config, self.so, self.result)
		close.assert_called_once_with(self.so, "Returned", self.result)

	def test_draft_existing_return_dn_blocks_before_transfer_and_close(self):
		db = FakeDb(
			original_items=self.original_items,
			return_docs={"DN-1": [{"name": "RET-DRAFT-1", "docstatus": 0}]},
		)
		with (
			patch.object(stock, "_billed_invoice", return_value=None),
			patch.object(stock, "_submitted_delivery_notes", return_value={"DN-1"}),
			patch.object(stock, "_ensure_return_stock") as ensure_stock,
			patch.object(stock, "_create_return_delivery_notes") as return_dn,
			patch.object(stock, "_book_return_charges") as charges,
			patch.object(stock, "_close_sales_order") as close,
			patch.object(stock.frappe, "db", db),
		):
			with self.assertRaisesRegex(ValueError, "still a draft"):
				stock._handle_terminal(self.config, self.so, self.result)

		ensure_stock.assert_not_called()
		return_dn.assert_not_called()
		charges.assert_not_called()
		close.assert_not_called()

	def test_partial_existing_return_dn_blocks_until_fully_reversed(self):
		db = FakeDb(
			original_items=self.original_items,
			return_docs={"DN-1": [{"name": "RET-PART-1", "docstatus": 1}]},
			returned_items={"DN-1": [{"item_code": "ITEM-1", "qty": 1}]},
		)
		with (
			patch.object(stock, "_billed_invoice", return_value=None),
			patch.object(stock, "_submitted_delivery_notes", return_value={"DN-1"}),
			patch.object(stock, "_ensure_return_stock") as ensure_stock,
			patch.object(stock, "_create_return_delivery_notes") as return_dn,
			patch.object(stock, "_book_return_charges") as charges,
			patch.object(stock, "_close_sales_order") as close,
			patch.object(stock.frappe, "db", db),
		):
			with self.assertRaisesRegex(ValueError, "only partially reverses"):
				stock._handle_terminal(self.config, self.so, self.result)

		ensure_stock.assert_not_called()
		return_dn.assert_not_called()
		charges.assert_not_called()
		close.assert_not_called()

	def test_over_returned_existing_return_dn_blocks_instead_of_closing(self):
		db = FakeDb(
			original_items=self.original_items,
			return_docs={"DN-1": [{"name": "RET-OVER-1", "docstatus": 1}]},
			returned_items={"DN-1": [{"item_code": "ITEM-1", "qty": 3}]},
		)
		with (
			patch.object(stock, "_billed_invoice", return_value=None),
			patch.object(stock, "_submitted_delivery_notes", return_value={"DN-1"}),
			patch.object(stock, "_ensure_return_stock") as ensure_stock,
			patch.object(stock, "_create_return_delivery_notes") as return_dn,
			patch.object(stock, "_book_return_charges") as charges,
			patch.object(stock, "_close_sales_order") as close,
			patch.object(stock.frappe, "db", db),
		):
			with self.assertRaisesRegex(ValueError, "does not match"):
				stock._handle_terminal(self.config, self.so, self.result)

		ensure_stock.assert_not_called()
		return_dn.assert_not_called()
		charges.assert_not_called()
		close.assert_not_called()

	def test_shared_or_mismatched_dn_blocks_before_reversing_any_stock(self):
		db = FakeDb(
			original_items={
				"DN-1": [
					{
						"item_code": "ITEM-1",
						"qty": 2,
						"against_sales_order": "SO-1",
						"so_detail": "SO-ITEM-1",
					},
					{
						"item_code": "ITEM-2",
						"qty": 1,
						"against_sales_order": "SO-2",
						"so_detail": "SO-ITEM-2",
					},
				]
			}
		)
		with (
			patch.object(stock, "_billed_invoice", return_value=None),
			patch.object(stock, "_submitted_delivery_notes", return_value={"DN-1"}),
			patch.object(stock, "_ensure_return_stock") as ensure_stock,
			patch.object(stock, "_create_return_delivery_notes") as return_dn,
			patch.object(stock, "_book_return_charges") as charges,
			patch.object(stock, "_close_sales_order") as close,
			patch.object(stock.frappe, "db", db),
		):
			with self.assertRaisesRegex(ValueError, "shared or mismatched"):
				stock._handle_terminal(self.config, self.so, self.result)

		ensure_stock.assert_not_called()
		return_dn.assert_not_called()
		charges.assert_not_called()
		close.assert_not_called()

	def test_complete_existing_return_dn_does_not_transfer_restored_pending_qty(self):
		db = FakeDb(
			original_items=self.original_items,
			return_docs={"DN-1": [{"name": "RET-DN-1", "docstatus": 1}]},
			returned_items={"DN-1": [{"item_code": "ITEM-1", "qty": -2}]},
		)
		# delivered_qty has been restored by the submitted return DN; the old
		# _pending_rows would see 2 units and move them out of transit again.
		self.so.items[0]["delivered_qty"] = 0
		with (
			patch.object(stock, "_billed_invoice", return_value=None),
			patch.object(stock, "_submitted_delivery_notes", return_value={"DN-1"}),
			patch.object(stock, "_ensure_return_stock") as ensure_stock,
			patch.object(stock, "_create_return_delivery_notes") as return_dn,
			patch.object(stock, "_book_return_charges") as charges,
			patch.object(stock, "_close_sales_order") as close,
			patch.object(stock.frappe, "db", db),
		):
			stock._handle_terminal(self.config, self.so, self.result)

		ensure_stock.assert_not_called()
		return_dn.assert_called_once_with(self.config, self.so, None, {"DN-1"}, self.result)
		charges.assert_called_once_with(self.config, self.so, self.result)
		close.assert_called_once_with(self.so, "Returned", self.result)

	def test_failed_return_dn_does_not_book_charges_or_close_order(self):
		with (
			patch.object(stock, "_billed_invoice", return_value=None),
			patch.object(stock, "_submitted_delivery_notes", return_value={"DN-1"}),
			patch.object(stock, "_delivery_note_transit_rows", return_value=[]),
			patch.object(stock, "_ensure_return_stock"),
			patch.object(
				stock, "_create_return_delivery_notes", side_effect=RuntimeError("return DN failed")
			),
			patch.object(stock, "_book_return_charges") as charges,
			patch.object(stock, "_close_sales_order") as close,
		):
			with self.assertRaises(RuntimeError):
				stock._handle_terminal(self.config, self.so, self.result)

		charges.assert_not_called()
		close.assert_not_called()

	def test_returned_order_without_dn_keeps_transfer_path(self):
		with (
			patch.object(stock, "_billed_invoice", return_value=None),
			patch.object(stock, "_submitted_delivery_notes", return_value=set()),
			patch.object(stock, "_ensure_return_stock") as ensure_stock,
			patch.object(stock, "_create_return_delivery_notes") as return_dn,
			patch.object(stock, "_book_return_charges") as charges,
			patch.object(stock, "_close_sales_order") as close,
		):
			stock._handle_terminal(self.config, self.so, self.result)

		ensure_stock.assert_called_once_with(self.config, self.so, self.result)
		return_dn.assert_not_called()
		charges.assert_called_once_with(self.config, self.so, self.result)
		close.assert_called_once_with(self.so, "Returned", self.result)

	def test_returned_order_with_invoice_still_uses_credit_note_path(self):
		invoice = Row(name="SINV-1")
		with (
			patch.object(stock, "_billed_invoice", return_value=invoice),
			patch.object(stock, "_late_return") as late_return,
			patch.object(stock, "_create_return_delivery_notes") as return_dn,
		):
			stock._handle_terminal(self.config, self.so, self.result)

		late_return.assert_called_once_with(self.config, self.so, invoice, self.result)
		return_dn.assert_not_called()

	def test_create_return_delivery_notes_submits_the_reversal_and_claims_it(self):
		created = []
		docs = []

		def make_return_doc(doctype, name):
			created.append((doctype, name))
			doc = FakeReturnDoc("RET-DN-1")
			docs.append(doc)
			return doc

		db = FakeDb(original_items=self.original_items)
		with (
			patch.dict(sys.modules, fake_erpnext(make_return_doc)),
			patch.object(stock.frappe, "db", db),
		):
			stock._create_return_delivery_notes(self.config, self.so, None, {"DN-1"}, self.result)

		self.assertEqual(created, [("Delivery Note", "DN-1")])
		self.assertEqual(self.result["return_delivery_notes"], ["SO-1=RET-DN-1"])
		self.assertIn(
			("Sales Order", "SO-1", "custom_postex_return_entry", "RET-DN-1", {"update_modified": False}),
			db.set_calls,
		)
		ret_dn = docs[0]
		self.assertEqual(ret_dn.update_stock, 1)
		self.assertTrue(ret_dn.inserted)
		self.assertTrue(ret_dn.submitted)
		self.assertTrue(ret_dn.flags.ignore_permissions)
		self.assertIn("DN-1", ret_dn.instructions)
		self.assertEqual(
			[row.warehouse for row in ret_dn.items],
			[self.config.stores_warehouse, self.config.stores_warehouse],
		)
		self.assertEqual(
			[row.cost_center for row in ret_dn.items],
			[self.config.cost_center, "Existing CC"],
		)

	def test_create_return_delivery_notes_skips_complete_existing_return(self):
		called = []

		def make_return_doc(doctype, name):
			called.append((doctype, name))
			return FakeReturnDoc("SHOULD-NOT-BE-USED")

		db = FakeDb(
			original_items=self.original_items,
			return_docs={"DN-1": [{"name": "RET-DN-OLD", "docstatus": 1}]},
			returned_items={"DN-1": [{"item_code": "ITEM-1", "qty": -2}]},
		)
		with (
			patch.dict(sys.modules, fake_erpnext(make_return_doc)),
			patch.object(stock.frappe, "db", db),
		):
			stock._create_return_delivery_notes(self.config, self.so, None, {"DN-1"}, self.result)

		self.assertEqual(called, [])
		self.assertEqual(
			db.set_calls,
			[
				(
					"Sales Order",
					"SO-1",
					"custom_postex_return_entry",
					"RET-DN-OLD",
					{"update_modified": False},
				)
			],
		)

	def test_create_return_delivery_notes_refuses_draft_return_before_make_return(self):
		called = []

		def make_return_doc(doctype, name):
			called.append((doctype, name))
			return FakeReturnDoc("SHOULD-NOT-BE-USED")

		db = FakeDb(
			original_items=self.original_items,
			return_docs={"DN-1": [{"name": "RET-DRAFT-1", "docstatus": 0}]},
		)
		with (
			patch.dict(sys.modules, fake_erpnext(make_return_doc)),
			patch.object(stock.frappe, "db", db),
		):
			with self.assertRaisesRegex(ValueError, "still a draft"):
				stock._create_return_delivery_notes(self.config, self.so, None, {"DN-1"}, self.result)

		self.assertEqual(called, [])
		self.assertEqual(db.set_calls, [])

	def test_create_return_delivery_notes_refuses_shared_dn_before_make_return(self):
		called = []

		def make_return_doc(doctype, name):
			called.append((doctype, name))
			return FakeReturnDoc("SHOULD-NOT-BE-USED")

		db = FakeDb(
			original_items={
				"DN-1": [
					{
						"item_code": "ITEM-2",
						"qty": 1,
						"against_sales_order": "SO-2",
						"so_detail": "SO-ITEM-2",
					}
				]
			}
		)
		with (
			patch.dict(sys.modules, fake_erpnext(make_return_doc)),
			patch.object(stock.frappe, "db", db),
		):
			with self.assertRaisesRegex(ValueError, "shared or mismatched"):
				stock._create_return_delivery_notes(self.config, self.so, None, {"DN-1"}, self.result)

		self.assertEqual(called, [])
		self.assertEqual(db.set_calls, [])


if __name__ == "__main__":
	unittest.main()
