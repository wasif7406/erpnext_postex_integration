"""Caller-owned transactions for settlement and automatic return charges."""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from postex_integration import settlement, stock, utils


class Doc(dict):
	__getattr__ = dict.get
	__setattr__ = dict.__setitem__


class DB:
	def __init__(self):
		self.commits = self.rollbacks = 0

	def commit(self):
		self.commits += 1

	def rollback(self):
		self.rollbacks += 1

	def sql(self, *args, **kwargs):
		return 0

	def get_value(self, *args, **kwargs):
		return None


class Guard:
	covered = False

	def __init__(self):
		self.finished = 0

	def __enter__(self):
		return self

	def __exit__(self, *args):
		return False

	def finish(self):
		self.finished += 1


class TestClaimTransactions(unittest.TestCase):
	def test_commit_flag_is_opt_in(self):
		db = DB()
		frappe = SimpleNamespace(db=db)
		with patch.object(utils, "frappe", frappe):
			utils.claim_field("Sales Order", "SO", "field", "JE", commit=False)
			self.assertEqual(db.commits, 0)
			utils.claim_field("Sales Order", "SO", "field", "JE")
			self.assertEqual(db.commits, 1)


class TestReturnChargeTransaction(unittest.TestCase):
	def config(self):
		return SimpleNamespace(name="PX", company="Company", in_transit_warehouse="Transit",
		                       stores_warehouse="Stores", cost_center="Main")

	def so(self):
		return Doc(
			name="SO-1", company="Company", po_no="REF-1", shopify_order_number="SH-1",
			custom_postex_tracking_number="T1",
			custom_postex_delivery_fee=100, custom_postex_delivery_tax=18,
			custom_postex_reversal_fee=20, custom_postex_reversal_tax=3.6,
			custom_postex_delivered_on="2026-12-01",
		)

	def test_success_finishes_event_without_committing(self):
		guard, db = Guard(), DB()
		with patch.object(stock, "frappe", SimpleNamespace(db=db)), patch(
			"postex_integration.parcel_events.posting", return_value=guard
		) as posting, patch.object(stock, "_book_courier_cost") as cost:
			stock._book_return_charges(self.config(), self.so(), {})
		row = posting.call_args.args[2]
		self.assertEqual((row["fee"], row["gst"], row["cod"], row["ref"]), (120, 21.6, None, "REF-1"))
		self.assertEqual(row["delivered_on"], "2026-12-01")
		cost.assert_called_once()
		self.assertEqual(guard.finished, 1)
		self.assertEqual(db.commits, 0)

	def test_covered_return_posts_nothing(self):
		guard, db = Guard(), DB()
		guard.covered = True
		result = {}
		with patch.object(stock, "frappe", SimpleNamespace(db=db)), patch(
			"postex_integration.parcel_events.posting", return_value=guard
		), patch.object(stock, "_book_courier_cost") as cost:
			stock._book_return_charges(self.config(), self.so(), result)
		cost.assert_not_called()
		self.assertEqual(result, {})
		self.assertEqual(db.commits, 0)

	def test_failure_removes_partial_result_links(self):
		guard, db = Guard(), DB()
		result = {"return_charges": ["KEEP"]}
		def fail(*args):
			result["return_charges"].append("NEW")
			result["failed"] = [{"error": "bad"}]
			raise RuntimeError("posting failed")
		with patch.object(stock, "frappe", SimpleNamespace(db=db)), patch(
			"postex_integration.parcel_events.posting", return_value=guard
		), patch.object(stock, "_book_courier_cost", side_effect=fail):
			with self.assertRaisesRegex(RuntimeError, "posting failed"):
				stock._book_return_charges(self.config(), self.so(), result)
		self.assertEqual(result["return_charges"], ["KEEP"])
		self.assertEqual(result["failed"], [])
		self.assertEqual(db.commits, 0)

	def test_return_stock_claim_does_not_commit_before_event(self):
		item = SimpleNamespace(item_code="I1", item_name="Item", description="Item",
		                       stock_uom="Nos", uom="Nos")
		doc = SimpleNamespace(name="SE-1")
		fake = SimpleNamespace(get_doc=lambda values: doc)
		with patch.object(stock, "frappe", fake), patch.object(stock, "submit") as submit, patch.object(
			stock, "_claim_field", return_value=True
		) as claim:
			stock._move_return_stock(self.config(), self.so(), {"returns": []}, pending=[(item, 1)])
		submit.assert_called_once_with(doc)
		claim.assert_called_once_with(
			"Sales Order", "SO-1", "custom_postex_return_entry", "SE-1", commit=False
		)


if __name__ == "__main__":
	unittest.main()
