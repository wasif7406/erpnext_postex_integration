"""Regression tests for sync run honesty, frozen history and backup safety.

Run standalone from the app repository::

    python -B -m pytest -p no:cacheprovider postex_integration/tests/test_sync_revision.py

The shared test-only Frappe stub is installed only when Frappe is absent; inside
a bench the real package is used.  No site records are touched.
"""

import unittest
from types import SimpleNamespace
from unittest.mock import patch


from postex_integration import backfill, sync, webhook


class TestSyncHelperStatus(unittest.TestCase):
	def test_clean_run_is_success(self):
		self.assertEqual(sync._run_status({"orders_seen": 1, "run_helpers": {"pickup": {"created": []}}}), "Success")

	def test_dry_run_helper_skip_is_not_a_failure(self):
		self.assertEqual(
			sync._run_status({"run_helpers": {"skipped": "dry run: no documents created"}}), "Success"
		)

	def test_invalid_mapping_makes_run_partial(self):
		result = {"run_helpers": {"error": "mapping invalid: missing role"}}
		self.assertEqual(sync._run_status(result), "Partial")
		failures = sync._collect_failures(result)
		self.assertEqual(len(failures), 1)
		self.assertEqual(failures[0]["step"], "helpers")
		self.assertIn("mapping invalid", failures[0]["error"])

	def test_raised_helpers_make_run_partial_and_are_recorded(self):
		for flag, step in (
			("pickup_error", "pickup"),
			("delivery_error", "delivery"),
			("backlog_error", "backlog"),
		):
			with self.subTest(flag=flag):
				result = {"run_helpers": {flag: True}}
				self.assertEqual(sync._run_status(result), "Partial")
				failures = sync._collect_failures(result)
				self.assertEqual(failures[0]["step"], step)
				self.assertIn("raised", failures[0]["error"])

	def test_helper_failed_rows_make_run_partial(self):
		result = {
			"run_helpers": {
				"delivery": {
					"failed": [
						{"sales_order": "SO-1", "step": "invoice", "error": "missing tax account"}
					]
				}
			}
		}
		self.assertEqual(sync._run_status(result), "Partial")
		failures = sync._collect_failures(result)
		self.assertEqual(failures[0]["sales_order"], "SO-1")
		self.assertEqual(failures[0]["step"], "invoice")


class TestBackfillHistoryFilter(unittest.TestCase):
	def test_history_is_excluded_from_every_mode(self):
		with patch.object(backfill, "field_exists", return_value=True):
			for mode in ("without", "with", "other_courier", "any"):
				with self.subTest(mode=mode):
					where, _params = backfill._where("Company A", mode)
					self.assertIn("ifnull(custom_shopify_state, '') = ''", where)

	def test_missing_history_field_keeps_old_install_compatible(self):
		with patch.object(backfill, "field_exists", return_value=False):
			where, _params = backfill._where("Company A", "without")
		self.assertNotIn("custom_shopify_state", where)


class FakeDB:
	def __init__(self, rows):
		self.rows = rows
		self.writes = []
		self.commits = 0

	def get_value(self, doctype, filters, fieldname=None, as_dict=False):
		if isinstance(filters, str):
			filters = {"name": filters}
		row = next((row for row in self.rows if self._matches(row, filters)), None)
		if not row:
			return None
		if as_dict:
			fields = fieldname if isinstance(fieldname, list) else [fieldname]
			return SimpleNamespace(**{field: row.get(field) for field in fields})
		if isinstance(fieldname, list):
			return {field: row.get(field) for field in fieldname}
		return row.get(fieldname)

	def set_value(self, doctype, name, fieldname, value=None, **kwargs):
		self.writes.append((name, fieldname, value))
		row = next(row for row in self.rows if row["name"] == name)
		if isinstance(fieldname, dict):
			row.update(fieldname)
		else:
			row[fieldname] = value

	def commit(self):
		self.commits += 1

	@staticmethod
	def _matches(row, filters):
		for field, wanted in filters.items():
			actual = row.get(field)
			if isinstance(wanted, tuple) and wanted[0] == "is" and wanted[1] == "not set":
				if str(actual or "").strip():
					return False
			elif actual != wanted:
				return False
		return True


def order(**overrides):
	row = {
		"name": "SO-1",
		"company": "Company A",
		"custom_postex_account": "PEX-A",
		"custom_postex_tracking_number": "TRACK-1",
		"custom_postex_status": "Booked",
		"custom_courier": "PostEx",
		"custom_postex_booking_cancelled": 0,
		"custom_shopify_state": "",
	}
	row.update(overrides)
	return row


class TestWebhookHistoryFilter(unittest.TestCase):
	def setUp(self):
		self.account = SimpleNamespace(name="PEX-A", company="Company A")

	def run_apply(self, rows, mapped="Delivered"):
		db = FakeDB(rows)
		with patch.object(webhook, "frappe", SimpleNamespace(db=db)), patch.object(
			webhook, "field_exists", return_value=True
		):
			result = webhook._apply(self.account, "TRACK-1", mapped)
		return result, db

	def test_owned_historical_order_is_not_updated(self):
		(result_order, message), db = self.run_apply([order(custom_shopify_state="Imported")])
		self.assertEqual(result_order, "SO-1")
		self.assertIn("historical import", message)
		self.assertEqual(db.writes, [])

	def test_unassigned_historical_order_is_not_claimed(self):
		row = order(custom_postex_account="", custom_shopify_state="Imported")
		(result_order, message), db = self.run_apply([row])
		self.assertEqual(result_order, "SO-1")
		self.assertIn("historical import", message)
		self.assertEqual(db.writes, [])
		self.assertEqual(row["custom_postex_account"], "")

	def test_unassigned_normal_order_is_claimed(self):
		row = order(custom_postex_account="")
		(result_order, message), db = self.run_apply([row])
		self.assertEqual(result_order, "SO-1")
		self.assertIn("updated: Delivered", message)
		self.assertEqual(row["custom_postex_account"], "PEX-A")
		self.assertIn(("SO-1", "custom_postex_account", "PEX-A"), db.writes)


if __name__ == "__main__":
	unittest.main()
