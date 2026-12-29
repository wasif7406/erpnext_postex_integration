"""Regression tests for account isolation and the opt-in booking sweep.

The pure/Frappe-facing helpers are tested with a tiny Frappe stand-in when the
suite is run outside a bench; inside a bench the real module and its mocks are
used. No site data is needed and no booking request is ever sent.
"""

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from postex_integration import booking, config, hooks, tasks, tracking_history
from postex_integration.exceptions import PostExConfigError


class FakeDoc(dict):
	def __init__(self, **values):
		super().__init__(**values)
		self.doctype = "Sales Order"
		self.name = values.get("name", "SAL-ORD-2026-0001")
		self.company = values.get("company", "Aqreno Nova")
		for key, value in values.items():
			setattr(self, key, value)


class FakeRow(SimpleNamespace):
	def get(self, key, default=None):
		return getattr(self, key, default)


class TestAccountOwnership(unittest.TestCase):
	def setUp(self):
		self.accounts = {
			"PEX-A": SimpleNamespace(name="PEX-A", company="Aqreno Nova"),
			"PEX-B": SimpleNamespace(name="PEX-B", company="Aqreno Nova"),
		}

	def resolve(self, doc, account=None):
		with patch.object(config, "get_account", side_effect=lambda name: self.accounts[name]):
			return config.account_for_document(doc, account=account)

	def test_document_account_wins_over_a_default_or_other_account_argument(self):
		doc = FakeDoc(custom_postex_account="PEX-A")
		with patch.object(config, "default_account") as default:
			self.assertEqual(self.resolve(doc).name, "PEX-A")
			default.assert_not_called()

	def test_conflicting_explicit_account_is_refused(self):
		doc = FakeDoc(custom_postex_account="PEX-A")
		with self.assertRaises(PostExConfigError) as ctx:
			self.resolve(doc, account="PEX-B")
		self.assertIn("assigned to PostEx Account PEX-A", str(ctx.exception))
		self.assertIn("refusing to use PEX-B", str(ctx.exception))

	def test_explicit_account_only_fills_an_unassigned_document(self):
		doc = FakeDoc()
		self.assertEqual(self.resolve(doc, account="PEX-B").name, "PEX-B")

	def test_company_mismatch_is_still_refused(self):
		doc = FakeDoc(custom_postex_account="PEX-A")
		self.accounts["PEX-A"].company = "Another Company"
		with self.assertRaises(PostExConfigError):
			self.resolve(doc)

	def test_default_account_uses_resolved_company_default_not_just_is_default(self):
		with (
			patch.object(config, "get_account", return_value=self.accounts["PEX-A"]),
			patch.object(config, "default_account", return_value=self.accounts["PEX-A"]),
		):
			self.assertTrue(config.account_is_default("PEX-A"))

	def test_non_default_account_cannot_claim_unassigned_orders(self):
		with (
			patch.object(config, "get_account", return_value=self.accounts["PEX-A"]),
			patch.object(config, "default_account", return_value=self.accounts["PEX-B"]),
		):
			self.assertFalse(config.account_is_default("PEX-A"))

	def test_ambiguous_default_resolution_returns_false_instead_of_picking_one(self):
		with (
			patch.object(config, "get_account", return_value=self.accounts["PEX-A"]),
			patch.object(
				config,
				"default_account",
				side_effect=PostExConfigError("several accounts, none default"),
			),
		):
			self.assertFalse(config.account_is_default("PEX-A"))


class TestBookingSweepScope(unittest.TestCase):
	def test_default_account_sweep_selects_company_default_and_unassigned_orders(self):
		conditions, params = booking._booking_sweep_conditions(
			account="PEX-A", has_shopify_state=True, include_unassigned=True
		)
		sql = " and ".join(conditions)
		self.assertEqual(params, {"account": "PEX-A"})
		self.assertIn("custom_postex_account", sql)
		self.assertIn("in ('', %(account)s)", sql)
		self.assertIn(
			"company = (select company from `tabPostEx Account` where name = %(account)s)", sql
		)
		self.assertIn("ifnull(custom_shopify_state, '') = ''", sql)
		self.assertIn("ifnull(custom_postex_booking_doubt, 0) = 0", sql)

	def test_non_default_account_sweep_excludes_unassigned_orders(self):
		conditions, params = booking._booking_sweep_conditions(
			account="PEX-A", include_unassigned=False
		)
		sql = " and ".join(conditions)
		self.assertEqual(params, {"account": "PEX-A"})
		self.assertIn("ifnull(custom_postex_account, '') = %(account)s", sql)
		self.assertNotIn("in ('', %(account)s)", sql)

	def test_company_wide_manual_sweep_keeps_its_old_scope(self):
		conditions, params = booking._booking_sweep_conditions(account=None)
		self.assertEqual(params, {})
		self.assertNotIn("custom_postex_account", " and ".join(conditions))

	def test_sweep_sql_passes_the_account_and_limit_params(self):
		meta = MagicMock()
		meta.has_field.return_value = False
		db = MagicMock()
		db.sql.return_value = []
		with (
			patch.object(booking.frappe, "get_meta", create=True, return_value=meta),
			patch.object(booking.frappe, "db", create=True, new=db),
			patch.object(booking, "account_is_default", return_value=False),
		):
			result = booking.booking_sweep(account="PEX-A", limit=25)
		self.assertEqual(result, {"checked": 0, "booked": [], "failed": []})
		query, params = db.sql.call_args.args
		self.assertIn("custom_postex_account", query)
		self.assertNotIn("in ('', %(account)s)", query)
		self.assertEqual(params, {"account": "PEX-A", "limit": 25})

	def test_non_default_account_sweep_never_claims_unassigned_orders(self):
		meta = MagicMock()
		meta.has_field.return_value = False
		db = MagicMock()
		db.sql.return_value = []
		with (
			patch.object(booking.frappe, "get_meta", create=True, return_value=meta),
			patch.object(booking.frappe, "db", create=True, new=db),
			patch.object(booking, "account_is_default", return_value=False),
		):
			booking.booking_sweep(account="PEX-B")
		query = db.sql.call_args.args[0]
		self.assertIn("ifnull(custom_postex_account, '') = %(account)s", query)
		self.assertNotIn("in ('', %(account)s)", query)


class TestBookingSweepWrapper(unittest.TestCase):
	@staticmethod
	def recovery_enabled():
		return patch.object(
			tasks.frappe, "conf", {"postex_enable_booking_recovery": 1}, create=True
		)

	def test_wrapper_does_nothing_by_default_when_site_flag_is_unset(self):
		rows = [FakeRow(name="PEX-A", enable_auto_booking=1, dry_run=0)]
		with (
			patch.object(tasks.frappe, "conf", {}, create=True),
			patch.object(tasks, "_enabled_accounts", return_value=rows),
			patch.object(tasks, "run_locked") as locked,
		):
			tasks.booking_sweep()
		locked.assert_not_called()

	def test_wrapper_calls_locked_sweep_positionally_without_the_duplicate_account(self):
		rows = [FakeRow(name="PEX-A", enable_auto_booking=1, dry_run=0)]
		with (
			self.recovery_enabled(),
			patch.object(tasks, "_enabled_accounts", return_value=rows),
			patch.object(tasks, "run_locked") as locked,
		):
			tasks.booking_sweep()
		locked.assert_called_once_with("sweep", "PEX-A", booking.booking_sweep)

	def test_wrapper_with_site_flag_skips_accounts_that_did_not_opt_in(self):
		rows = [
			FakeRow(name="OFF", enable_auto_booking=0, dry_run=0),
			FakeRow(name="DRY", enable_auto_booking=1, dry_run=1),
			FakeRow(name="ON", enable_auto_booking=1, dry_run=0),
		]
		with (
			self.recovery_enabled(),
			patch.object(tasks, "_enabled_accounts", return_value=rows),
			patch.object(tasks, "run_locked") as locked,
		):
			tasks.booking_sweep()
		locked.assert_called_once_with("sweep", "ON", booking.booking_sweep)

	def test_booking_sweep_is_registered_for_the_scheduler(self):
		calls = [name for names in hooks.scheduler_events["cron"].values() for name in names]
		self.assertIn("postex_integration.tasks.booking_sweep", calls)


class TestAmbiguousBooking(unittest.TestCase):
	def test_ambiguous_booking_is_never_retried_by_a_sweep(self):
		so = FakeDoc(
			docstatus=1,
			custom_courier="",
			custom_postex_booking_cancelled=0,
			custom_postex_booking_doubt=1,
		)
		result = {"ok": 0, "so": so.name, "account": None, "source": "sweep"}
		with (
			patch.object(booking, "account_for_document", return_value=SimpleNamespace(name="PEX-A")),
			patch.object(booking, "PostExClient") as client,
		):
			out = booking._book_order(so, "PEX-A", "sweep", result)
		client.assert_not_called()
		self.assertEqual(out["ok"], 0)
		self.assertIn("unconfirmed", out["error"])

	def test_sweep_rechecks_doubt_in_case_it_was_set_after_the_query(self):
		so = FakeDoc(docstatus=1, custom_postex_booking_doubt=1)
		meta = MagicMock()
		meta.has_field.return_value = False
		db = MagicMock()
		db.sql.return_value = [{"name": so.name}]
		with (
			patch.object(booking.frappe, "get_meta", create=True, return_value=meta),
			patch.object(booking.frappe, "db", create=True, new=db),
			patch.object(booking.frappe, "get_doc", create=True, return_value=so),
			patch.object(booking, "account_is_default", return_value=False),
			patch.object(booking, "book_order") as book,
		):
			result = booking.booking_sweep(account="PEX-A")
		book.assert_not_called()
		self.assertEqual(result["checked"], 0)


class TestTrackingConflict(unittest.TestCase):
	def _so(self):
		so = FakeDoc(
			name="SAL-ORD-2026-0001",
			company="Aqreno Nova",
			docstatus=1,
			custom_courier="",
			custom_postex_tracking_number="",
			custom_postex_booking_cancelled=0,
			custom_postex_booking_doubt=0,
		)
		so.add_comment = MagicMock()
		return so

	def _run_success(self, so, db, log):
		account = FakeRow(name="PEX-A", enabled=1)
		client = MagicMock()
		client.add_order.return_value = {
			"trackingNumber": "28651110009999",
			"transactionStatus": "Booked",
		}
		result = {"ok": 0, "so": so.name, "account": None, "source": "manual"}
		with (
			patch.object(booking, "account_for_document", return_value=account),
			patch.object(booking, "_successful_booking", return_value=None),
			patch.object(booking, "config_for_document", return_value=SimpleNamespace(dry_run=0)),
			patch.object(booking, "build_payload", return_value=({}, "REF-1")),
			patch.object(booking, "PostExClient", return_value=client),
			patch.object(booking, "_tracking_owner", return_value="SAL-ORD-2026-0002"),
			patch.object(booking, "_log", side_effect=log),
			patch.object(booking.frappe, "db", db, create=True),
			patch.object(booking, "_confirm_booking") as confirm,
		):
			out = booking._book_order(so, "PEX-A", "manual", result)
		confirm.assert_not_called()
		return out

	def test_successful_response_with_another_orders_tracking_is_parked_not_retried(self):
		so = self._so()
		db = MagicMock()
		log = MagicMock()
		out = self._run_success(so, db, log)
		db.set_value.assert_called_once()
		self.assertEqual(db.set_value.call_args.args[0:2], ("Sales Order", so.name))
		fields = db.set_value.call_args.args[2]
		self.assertEqual(fields["custom_postex_booking_doubt"], 1)
		self.assertEqual(fields["custom_postex_account"], "PEX-A")
		self.assertEqual(fields["custom_courier"], "PostEx")
		self.assertEqual(out["doubt"], 1)
		self.assertEqual(out["ok"], 0)
		self.assertIn("28651110009999", out["error"])
		self.assertIn("SAL-ORD-2026-0002", out["error"])
		self.assertIn("NOT be retried", out["error"])
		self.assertNotIn("custom_postex_tracking_number", fields)
		# The Booking Log records it as unconfirmed (no Success, no retryable Failed).
		self.assertEqual(log.call_args.args[3], "Unconfirmed")
		self.assertEqual(log.call_args.kwargs["tracking"], "28651110009999")

	def test_conflicted_order_is_skipped_by_a_later_sweep(self):
		so = self._so()
		so["custom_postex_booking_doubt"] = 1
		result = {"ok": 0, "so": so.name, "account": None, "source": "sweep"}
		with (
			patch.object(booking, "account_for_document", return_value=SimpleNamespace(name="PEX-A")),
			patch.object(booking, "PostExClient") as client,
		):
			out = booking._book_order(so, "PEX-A", "sweep", result)
		client.assert_not_called()
		self.assertEqual(out["ok"], 0)
		self.assertIn("unconfirmed", out["error"].lower())

	def _run_ambiguous(self, so, db, log, found):
		exc = booking.PostExAPIError("timeout")
		exc.ambiguous = True
		account = SimpleNamespace(name="PEX-A")
		result = {"ok": 0, "so": so.name, "account": "PEX-A", "source": "sweep", "reference": "REF-1"}
		with (
			patch.object(booking, "_find_existing_booking", return_value=found),
			patch.object(booking, "_tracking_owner", return_value="SAL-ORD-2026-0002"),
			patch.object(booking, "_log", side_effect=log),
			patch.object(booking, "_confirm_booking") as confirm,
			patch.object(booking.frappe, "db", db, create=True),
		):
			out = booking._handle_post_failure(so, account, MagicMock(), {}, "REF-1", exc, "sweep", result)
		confirm.assert_not_called()
		return out

	def test_ambiguous_recovery_with_another_orders_tracking_is_parked_not_adopted(self):
		so = self._so()
		db = MagicMock()
		log = MagicMock()
		found = {"trackingNumber": "28651110009999", "transactionStatus": "Booked"}
		out = self._run_ambiguous(so, db, log, found)
		db.set_value.assert_called_once()
		fields = db.set_value.call_args.args[2]
		self.assertEqual(fields["custom_postex_booking_doubt"], 1)
		self.assertNotIn("custom_postex_tracking_number", fields)
		self.assertEqual(out["doubt"], 1)
		self.assertIn("SAL-ORD-2026-0002", out["error"])
		self.assertIn("NOT be retried", out["error"])
		self.assertEqual(log.call_args.args[3], "Unconfirmed")

	def test_ambiguous_recovery_without_tracking_stays_unconfirmed(self):
		so = self._so()
		db = MagicMock()
		log = MagicMock()
		found = {"trackingNumber": "", "transactionStatus": "Booked"}
		out = self._run_ambiguous(so, db, log, found)
		db.set_value.assert_called_once()
		self.assertEqual(db.set_value.call_args.args[2]["custom_postex_booking_doubt"], 1)
		self.assertEqual(out["doubt"], 1)
		self.assertNotIn("custom_postex_tracking_number", db.set_value.call_args.args[2])
		self.assertEqual(log.call_args.args[3], "Unconfirmed")


class TestStaleReview(unittest.TestCase):
	def test_clear_review_clears_the_review_field(self):
		db = MagicMock()
		with patch.object(booking.frappe, "db", create=True, new=db):
			booking.clear_review("SAL-ORD-2026-0001")
		db.set_value.assert_called_once_with(
			"Sales Order",
			"SAL-ORD-2026-0001",
			booking.REVIEW_FIELD,
			None,
			update_modified=False,
		)

	def test_successful_booking_clears_a_previous_review_reason(self):
		so = FakeDoc()
		account = SimpleNamespace(name="PEX-A")
		db = MagicMock()
		with (
			patch.object(booking.frappe, "db", create=True, new=db),
			patch.object(booking, "now_datetime", return_value="2026-12-26 00:00:00"),
			patch.object(booking, "clear_review") as clear,
			patch.object(tracking_history, "record_booking") as history,
		):
			booking._write_booking(so, account, "28651110002635", "Booked")
		clear.assert_called_once_with(so.name)
		history.assert_called_once()
		fields = db.set_value.call_args.args[2]
		self.assertEqual(fields["custom_postex_tracking_number"], "28651110002635")
		self.assertEqual(fields["custom_postex_account"], "PEX-A")


if __name__ == "__main__":
	unittest.main()
