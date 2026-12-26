"""Stock line pricing regressions for partial deliveries and zero net lines.

No site is needed: documents and the database commit are faked, while the
actual stock helpers build the Delivery Note / Sales Invoice rows.
"""

import types
import unittest
from unittest.mock import patch

from postex_integration import stock
from postex_integration.tests.test_stock_revision_frappe import Row


class FakeDb:
	def commit(self):
		pass


class FakeDoc:
	def __init__(self, data=None):
		self.data = dict(data or {})
		self.doctype = self.data.get("doctype")
		self.flags = types.SimpleNamespace()
		for key, value in self.data.items():
			if key != "items":
				setattr(self, key, value)
		self.items = []
		self.appended = []
		self.inserted = False
		self.submitted = False
		self.docstatus = 0

	def get(self, key, default=None):
		return self.data.get(key, default)

	def append(self, fieldname, values):
		self.appended.append((fieldname, values))
		if fieldname == "items":
			self.items.append(Row(values))

	def insert(self, **kwargs):
		self.inserted = True
		if not self.data.get("name"):
			self.name = "DN-1" if self.doctype == "Delivery Note" else "SINV-1"
		if self.doctype in ("Delivery Note", "Sales Invoice"):
			self.net_total = sum(
				float(row.get("qty") or 0) * float(row.get("rate") or 0)
				for row in self.items
			)
			self.grand_total = self.net_total

	def submit(self):
		self.submitted = True
		self.docstatus = 1


class TestLineNetRate(unittest.TestCase):
	def test_partial_delivery_keeps_the_original_unit_rate(self):
		row = Row(qty=2, delivered_qty=1, net_amount=4000, amount=4000)
		self.assertEqual(stock._line_net_rate(row), 2000)

	def test_a_zero_net_line_is_not_replaced_with_the_gross_amount(self):
		row = Row(qty=1, net_amount=0, amount=500)
		self.assertEqual(stock._line_net_rate(row), 0)

	def test_missing_net_amount_falls_back_to_amount(self):
		row = Row(qty=2, amount=2500)
		self.assertEqual(stock._line_net_rate(row), 1250)


class TestStockRevisionLines(unittest.TestCase):
	def setUp(self):
		self.config = types.SimpleNamespace(
			name="ACC-1",
			in_transit_warehouse="PostEx In Transit - AN",
			stores_warehouse="Stores - AN",
			cost_center="Cost Center - AN",
		)

	def _run_delivery_note(self, items):
		so = Row(
			name="SO-1",
			customer="CUST-1",
			customer_name="Customer",
			company="Company",
			items=items,
		)
		created = []

		def get_doc(*args):
			if isinstance(args[0], dict):
				doc = FakeDoc(args[0])
				created.append(doc)
				return doc
			if args == ("Sales Order", "SO-1"):
				return so
			raise AssertionError(f"unexpected get_doc{args}")

		def fake_submit(doc):
			doc.insert(ignore_permissions=True)
			doc.submit()
			return doc

		result = {"delivery_notes": [], "failed": [], "skipped": 0}
		order = Row(
			name="SO-1",
			custom_postex_pickup_entry="SE-1",
			per_delivered=0,
			custom_postex_tracking_number="TRK-1",
		)
		with (
			patch.object(stock, "_waiting_orders", return_value=[order]),
			patch.object(stock, "_pickup_submitted", return_value=True),
			patch.object(stock, "_skip_order", return_value=False),
			patch.object(stock, "_existing_invoice", return_value=None),
			patch.object(stock, "_delivery_posting_date", return_value="2026-12-26"),
			patch.object(stock, "_copy_charges"),
			patch.object(stock, "submit", side_effect=fake_submit),
			patch.object(stock, "_claim_field", return_value=True),
			patch.object(stock, "clear_failures"),
			patch.object(stock.frappe, "get_doc", side_effect=get_doc),
			patch.object(stock.frappe, "db", FakeDb()),
		):
			stock._create_delivery_notes(self.config, result, 50)
		self.assertEqual(len(created), 1)
		self.assertEqual(result["delivery_notes"], ["SO-1=DN-1"])
		return created[0]

	def test_delivery_note_prices_only_the_pending_qty_at_the_original_rate(self):
		item = Row(
			name="SO-ITEM-1",
			item_code="ITEM-1",
			item_name="Item",
			description="",
			qty=2,
			delivered_qty=1,
			net_amount=4000,
			amount=4000,
			uom="Nos",
			stock_uom="Nos",
			cost_center=None,
		)
		dn = self._run_delivery_note([item])
		self.assertEqual(len(dn.items), 1)
		row = dn.items[0]
		self.assertEqual(row["qty"], 1)
		self.assertEqual(row["rate"], 2000)
		self.assertEqual(row["price_list_rate"], 2000)

	def test_delivery_note_keeps_a_zero_net_item_free(self):
		item = Row(
			name="SO-ITEM-1",
			item_code="ITEM-1",
			item_name="Item",
			description="",
			qty=1,
			delivered_qty=0,
			net_amount=0,
			amount=500,
			uom="Nos",
			stock_uom="Nos",
			cost_center=None,
		)
		dn = self._run_delivery_note([item])
		row = dn.items[0]
		self.assertEqual(row["rate"], 0)
		self.assertEqual(row["price_list_rate"], 0)

	def test_invoice_keeps_a_zero_net_delivery_line_free(self):
		so = Row(
			name="SO-1",
			customer="CUST-1",
			customer_name="Customer",
			company="Company",
			currency="PKR",
			items=[Row(name="SO-ITEM-1", income_account="Sales - AN")],
		)
		dn = Row(
			name="DN-1",
			docstatus=1,
			posting_date="2026-12-26",
			net_total=0,
			grand_total=0,
			items=[
				Row(
					name="DNI-1",
					item_code="ITEM-1",
					item_name="Item",
					description="",
					qty=2,
					net_amount=0,
					amount=1000,
					uom="Nos",
					stock_uom="Nos",
					conversion_factor=1,
					so_detail="SO-ITEM-1",
					cost_center=None,
					income_account=None,
				)
			],
		)
		created = []

		def get_doc(*args):
			if isinstance(args[0], dict):
				doc = FakeDoc(args[0])
				created.append(doc)
				return doc
			if args == ("Sales Order", "SO-1"):
				return so
			if args == ("Delivery Note", "DN-1"):
				return dn
			raise AssertionError(f"unexpected get_doc{args}")

		result = {"invoices": [], "failed": [], "skipped": 0}
		order = Row(
			name="SO-1",
			custom_postex_delivery_note="DN-1",
			custom_postex_tracking_number="TRK-1",
		)
		with (
			patch.object(stock, "_waiting_orders", return_value=[order]),
			patch.object(stock, "_skip_order", return_value=False),
			patch.object(stock, "_existing_invoice", return_value=None),
			patch.object(stock, "_copy_charges"),
			patch.object(stock, "_claim_field", return_value=True),
			patch.object(stock, "clear_failures"),
			patch.object(stock.frappe, "get_doc", side_effect=get_doc),
			patch.object(stock.frappe, "db", FakeDb()),
		):
			stock._create_invoices(self.config, result, 50)

		self.assertEqual(len(created), 1)
		self.assertEqual(created[0].items[0]["rate"], 0)
		self.assertEqual(created[0].items[0]["price_list_rate"], 0)


if __name__ == "__main__":
	unittest.main()
