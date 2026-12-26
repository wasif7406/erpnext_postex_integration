"""Regression tests for the settlement-log hardening.

These tests are pure/local: Frappe is stubbed only when it is not installed.
"""

import os
import tempfile
import unittest
from unittest.mock import patch

import frappe

from postex_integration import settlement_log
from postex_integration.constants import (
	PAYMENT_APPROX,
	PAYMENT_NOT_DUE,
	PAYMENT_PAID,
)


def passthrough(config, order, row, result, dry_run, process):
	"""Legacy-path test handler: run the accounting closure and return its outcome."""
	return process()

HEADER = [
	"ORDER_REF_NUMBER",
	"TRACKING_NUMBER",
	"CUSTOMER_NAME",
	"COD_AMOUNT",
	"TRANSACTION_STATUS",
	"UPFRONT_CPR_NUMBER",
	"UPFRONT_PAYMENT",
	"UPFRONT_CPR_DATE",
	"RESERVE_CPR_NUMBER",
	"RESERVE_PAYMENT",
	"RESERVE_CPR_DATE",
	"ORDER_PICKUP_DATE",
	"ORDER_DELIVERY_DATE",
	"BALANCE_PAYMENT",
	"FEE",
	"GST",
	"ITWH (2%)",
	"STWH (2%)",
]


class Doc(dict):
	def __getattr__(self, key):
		try:
			return self[key]
		except KeyError as exc:
			raise AttributeError(key) from exc

	def __setattr__(self, key, value):
		self[key] = value


class FakeDB:
	def __init__(self):
		self.commits = 0
		self.rollbacks = 0
		self.values = {}

	def commit(self):
		self.commits += 1

	def rollback(self):
		self.rollbacks += 1

	def set_value(self, doctype, name, fieldname, value=None, **kwargs):
		if isinstance(fieldname, dict):
			for key, val in fieldname.items():
				self.values[(doctype, name, key)] = val
		else:
			self.values[(doctype, name, fieldname)] = value

	def get_value(self, doctype, name, fieldname, **kwargs):
		return self.values.get((doctype, name, fieldname))


class Config:
	name = "PEX-ACC-1"
	company = "Test Co"
	dry_run = False
	delivery_charges = "Delivery Charges - T"
	finance = "Courier Finance - T"
	debtors = "Debtors - T"
	withholding_percent = 4


def write_csv(lines, header=None):
	import csv

	fh = tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False, encoding="utf-8-sig", newline="")
	writer = csv.writer(fh)
	writer.writerow(header or HEADER)
	for line in lines:
		writer.writerow(line)
	fh.close()
	return fh.name


def csv_row(ref="VM1", tracking="111", status="Delivered", cod="100", reserve="100", **overrides):
	values = {
		"ORDER_REF_NUMBER": ref,
		"TRACKING_NUMBER": tracking,
		"CUSTOMER_NAME": "Customer",
		"COD_AMOUNT": cod,
		"TRANSACTION_STATUS": status,
		"UPFRONT_CPR_NUMBER": "",
		"UPFRONT_PAYMENT": "0",
		"UPFRONT_CPR_DATE": "",
		"RESERVE_CPR_NUMBER": "CPR-1",
		"RESERVE_PAYMENT": reserve,
		"RESERVE_CPR_DATE": "2026-12-01 10:00:00",
		"ORDER_PICKUP_DATE": "",
		"ORDER_DELIVERY_DATE": "2026-11-30 10:00:00",
		"BALANCE_PAYMENT": "0",
		"FEE": "10",
		"GST": "2",
		"ITWH (2%)": "2",
		"STWH (2%)": "2",
	}
	values.update(overrides)
	return [values[key] for key in HEADER]


def parsed_row(ref="VM1", tracking="111", status="Delivered", cod=100, reserve=100, **kw):
	row = {
		"line": 2,
		"ref": ref,
		"tracking": tracking,
		"customer": "Customer",
		"status": status,
		"cod": float(cod),
		"upfront": 0.0,
		"reserve": float(reserve),
		"balance": 0.0,
		"fee": 10.0,
		"gst": 2.0,
		"itwh": 2.0,
		"stwh": 2.0,
		"upfront_cpr": "",
		"reserve_cpr": "CPR-1",
		"cpr": "CPR-1",
		"upfront_cpr_date": "",
		"cpr_date": "2026-12-01",
		"delivered_on": "2026-11-30",
	}
	row.update(kw)
	return row


def order(name="SO-1", invoice="SI-1", tracking="111", ref="VM1", **kw):
	data = {
		"name": name,
		"customer": "CUST-1",
		"company": "Test Co",
		"grand_total": 100.0,
		"po_no": ref,
		"shopify_order_number": ref,
		"custom_postex_account": "PEX-ACC-1",
		"custom_postex_tracking_number": tracking,
		"custom_postex_sales_invoice": invoice,
		"custom_postex_return_charges_entry": "",
		"custom_postex_charges_entry": "",
	}
	data.update(kw)
	return Doc(data)


def invoice(name="SI-1", **kw):
	data = {
		"name": name,
		"docstatus": 1,
		"custom_courier_payment_status": "",
		"custom_postex_payout_entry": None,
		"outstanding_amount": 100.0,
	}
	data.update(kw)
	return Doc(data)


class ReconcileBase(unittest.TestCase):
	def setUp(self):
		self.db = FakeDB()
		self.config = Config()
		self.patches = [
			patch.object(settlement_log, "get_account", return_value=object()),
			patch.object(settlement_log, "AccountConfig", return_value=self.config),
			patch.object(settlement_log.frappe, "db", self.db),
			patch.object(settlement_log, "log_error", lambda *args, **kwargs: None),
		]
		for item in self.patches:
			item.start()

	def tearDown(self):
		for item in reversed(self.patches):
			item.stop()

	def reconcile(self, rows, **kwargs):
		kwargs.setdefault("parcel_handler", passthrough)
		with patch.object(settlement_log, "_resolve_order", return_value={"order": None, "ambiguous": False, "reason": "", "candidates": []}) as resolve, patch.object(
			settlement_log, "tracking_conflict", return_value=None
		):
			result = settlement_log.reconcile(
				"PEX-ACC-1", parsed_rows=rows, dry_run=False, **kwargs
			)
		return result, resolve


class TestCsvValidation(unittest.TestCase):
	def tearDown(self):
		for path in getattr(self, "paths", []):
			if os.path.exists(path):
				os.unlink(path)

	def path(self, lines, header=None):
		path = write_csv(lines, header=header)
		self.paths = getattr(self, "paths", []) + [path]
		return path

	def test_conflicting_columns_fail_closed(self):
		path = self.path([csv_row()], header=HEADER + ["TRACKING_NUMBER"])
		with self.assertRaises(settlement_log.SettlementLogError) as ctx:
			settlement_log.load_log(path)
		self.assertIn("duplicate column", str(ctx.exception))

	def test_missing_required_column_fails(self):
		path = self.path([csv_row()], header=[h for h in HEADER if h != "FEE"])
		with self.assertRaises(settlement_log.SettlementLogError):
			settlement_log.load_log(path)

	def test_bad_number_and_bad_date_fail_whole_file(self):
		path = self.path([csv_row(FEE="abc", **{"ORDER_DELIVERY_DATE": "not-a-date"})])
		with self.assertRaises(settlement_log.SettlementLogError) as ctx:
			settlement_log.load_log(path)
		self.assertGreaterEqual(len(ctx.exception.errors), 2)

	def test_wrong_field_count_fails(self):
		path = self.path([csv_row()[:-1]])
		with self.assertRaises(settlement_log.SettlementLogError) as ctx:
			settlement_log.load_log(path)
		self.assertIn("expected", str(ctx.exception))

	def test_blank_tracking_strict_rejects_while_legacy_parse_skips(self):
		path = self.path([csv_row(tracking="")])
		self.assertEqual(settlement_log.parse_log(path), [])
		with self.assertRaises(settlement_log.SettlementLogError):
			settlement_log.parse_log(path, strict=True)

	def test_strict_parser_preserves_line_numbers(self):
		path = self.path([csv_row(tracking="111")])
		[item] = settlement_log.load_log(path)
		self.assertEqual(item["line"], 2)
		self.assertEqual(item["tracking"], "111")

	def test_empty_document_is_rejected_strictly(self):
		path = self.path([])
		with self.assertRaises(settlement_log.SettlementLogError):
			settlement_log.load_log(path)


class TestReconcileOutcomes(ReconcileBase):
	def test_snapshot_is_used_without_rereading_file(self):
		row = parsed_row()
		with patch.object(settlement_log, "load_log", side_effect=AssertionError("must not read")) as load, patch.object(
			settlement_log, "_resolve_order", return_value={"order": order(), "ambiguous": False, "reason": "", "candidates": []}
		), patch.object(settlement_log, "tracking_conflict", return_value=None), patch.object(
			settlement_log, "_invoice_doc", return_value=invoice()
		), patch.object(settlement_log, "_settle_verified", return_value="settled") as settle:
			result = settlement_log.reconcile("PEX-ACC-1", parsed_rows=[row], dry_run=True)
		load.assert_not_called()
		self.assertEqual(settle.call_count, 1)
		self.assertEqual(result["rows"], 1)
		self.assertEqual(result["outcomes"]["settled"], 1)
		self.assertEqual(result["outcome_total"], 1)
		self.assertEqual(result["unaccounted_rows"], 0)

	def test_zero_unmatched_without_handler_goes_to_review_not_nothing_due(self):
		result, _ = self.reconcile([parsed_row(cod=0, reserve=0)])
		self.assertEqual(result["outcomes"]["zero_review"], 1)
		self.assertEqual(result["zero_review"][0]["unmatched"], True)
		self.assertEqual(result["nothing_due"], 0)
		self.assertEqual(result["unmatched"], [])
		self.assertEqual(result["outcome_total"], 1)
		self.assertEqual(result["unaccounted_rows"], 0)

	def test_zero_handler_contract_commits_verified_success(self):
		def handler(config, matched, row, result, dry_run):
			result["nothing_due"] += 1
			return "nothing_due"

		resolved = {"order": order(), "ambiguous": False, "reason": "", "candidates": []}
		with patch.object(settlement_log, "_resolve_order", return_value=resolved), patch.object(
			settlement_log, "tracking_conflict", return_value=None
		):
			result = settlement_log.reconcile(
				"PEX-ACC-1",
				parsed_rows=[parsed_row(cod=0, reserve=0)],
				dry_run=False, parcel_handler=passthrough,
				zero_handler=handler,
			)
		self.assertEqual(result["outcomes"]["nothing_due"], 1)
		self.assertEqual(result["nothing_due"], 1)
		self.assertEqual(result["zero_review"], [])
		self.assertEqual(result["failed"], [])
		# The parcel handler owns the transaction boundary.
		self.assertEqual(self.db.commits, 0)
		self.assertEqual(self.db.rollbacks, 0)

	def test_zero_handler_exception_is_visible_and_records_one_failure(self):
		def handler(config, matched, row, result, dry_run):
			result["nothing_due"] += 1
			raise RuntimeError("replacement stock mapping missing")

		with patch.object(settlement_log, "_resolve_order", return_value={"order": None, "ambiguous": False, "reason": "", "candidates": []}):
			result = settlement_log.reconcile(
				"PEX-ACC-1",
				parsed_rows=[parsed_row(cod=0, reserve=0)],
				dry_run=False, parcel_handler=passthrough,
				zero_handler=handler,
			)
		self.assertEqual(result["outcomes"]["failed"], 1)
		self.assertEqual(result["nothing_due"], 0)
		self.assertEqual(len(result["failed"]), 1)
		self.assertEqual(result["failed"][0]["step"], "zero_handler")
		# process() suppression leaves rollback/commit to the parcel handler.
		self.assertEqual(self.db.rollbacks, 0)
		self.assertEqual(self.db.commits, 0)

	def test_zero_handler_own_failure_not_duplicated(self):
		def handler(config, matched, row, result, dry_run):
			result["failed"].append({"step": "zero_handler", "error": "already recorded"})
			raise RuntimeError("boom")

		with patch.object(settlement_log, "_resolve_order", return_value={"order": None, "ambiguous": False, "reason": "", "candidates": []}):
			result = settlement_log.reconcile(
				"PEX-ACC-1", parsed_rows=[parsed_row(cod=0, reserve=0)], dry_run=False, parcel_handler=passthrough, zero_handler=handler
			)
		self.assertEqual(len(result["failed"]), 1)
		self.assertEqual(result["outcomes"]["failed"], 1)

	def test_zero_callback_gets_effective_config_dry_run(self):
		seen = []

		def handler(config, matched, row, result, dry_run):
			seen.append(dry_run)
			result["nothing_due"] += 1
			return "nothing_due"

		self.config.dry_run = True
		with patch.object(settlement_log, "_resolve_order", return_value={"order": None, "ambiguous": False, "reason": "", "candidates": []}):
			result = settlement_log.reconcile(
				"PEX-ACC-1", parsed_rows=[parsed_row(cod=0, reserve=0)], dry_run=False, parcel_handler=passthrough, zero_handler=handler
			)
		self.assertEqual(seen, [True])
		self.assertTrue(result["dry_run"])
		self.assertTrue(result["config_dry_run"])

	def test_duplicate_input_rows_are_exclusive(self):
		rows = [
			parsed_row(ref="A", tracking="111"),
			parsed_row(ref="A", tracking="111"),
			parsed_row(ref="B", tracking="222", status="Unknown"),
		]
		result, resolve = self.reconcile(rows)
		resolve.assert_not_called()
		self.assertEqual(result["outcomes"]["duplicate_row"], 2)
		self.assertEqual(result["outcomes"]["unsupported_status"], 1)
		self.assertEqual(result["outcome_total"], 3)
		self.assertEqual(result["unaccounted_rows"], 0)
		self.assertEqual(
			[row["outcome"] for row in result["parcel_rows"]],
			["duplicate_row", "duplicate_row", "unsupported_status"],
		)

	def test_ambiguous_match_never_books_first_candidate(self):
		ambiguous = {
			"order": None,
			"ambiguous": True,
			"reason": "2 Sales Orders use tracking 111",
			"candidates": [{"sales_order": "SO-1"}, {"sales_order": "SO-2"}],
		}
		with patch.object(settlement_log, "_resolve_order", return_value=ambiguous), patch.object(
			settlement_log, "_settle_verified", side_effect=AssertionError("must not book")
		):
			result = settlement_log.reconcile("PEX-ACC-1", parsed_rows=[parsed_row()], dry_run=False, parcel_handler=passthrough)
		self.assertEqual(result["outcomes"]["ambiguous"], 1)
		self.assertEqual(len(result["ambiguous_matches"]), 1)
		self.assertEqual(result["settled"], 0)

	def test_posting_failure_is_not_counted_as_settled(self):
		matched = order()
		inv = invoice()
		with patch.object(settlement_log, "_resolve_order", return_value={"order": matched, "ambiguous": False, "reason": "", "candidates": []}), patch.object(
			settlement_log, "tracking_conflict", return_value=None
		), patch.object(settlement_log, "_invoice_doc", return_value=inv), patch.object(
			settlement_log,
			"settle_order",
			side_effect=RuntimeError("charges failed"),
		):
			result = settlement_log.reconcile("PEX-ACC-1", parsed_rows=[parsed_row()], dry_run=False, parcel_handler=passthrough)
		self.assertEqual(result["outcomes"]["failed"], 1)
		self.assertEqual(result["settled"], 0)
		self.assertEqual(len(result["failed"]), 1)
		self.assertEqual(result["payments"], [])
		# The parcel handler owns the transaction; process() suppresses both
		# legacy commit and rollback while it runs.
		self.assertEqual(self.db.rollbacks, 0)
		self.assertEqual(self.db.commits, 0)

	def test_posting_verification_exception_wins_over_partial_payments_list(self):
		matched = order()
		inv = invoice()

		def fail_after_payment(*args, **kwargs):
			kwargs["result"].setdefault("payments", []).append("PE-COMMITTED")
			raise RuntimeError("read-back verification failed")

		with patch.object(settlement_log, "_resolve_order", return_value={"order": matched, "ambiguous": False, "reason": "", "candidates": []}), patch.object(
			settlement_log, "tracking_conflict", return_value=None
		), patch.object(settlement_log, "_invoice_doc", return_value=inv), patch.object(
			settlement_log, "settle_order", side_effect=fail_after_payment
		):
			result = settlement_log.reconcile("PEX-ACC-1", parsed_rows=[parsed_row()], dry_run=False, parcel_handler=passthrough)
		self.assertEqual(result["outcomes"]["failed"], 1)
		self.assertEqual(result["settled"], 0)
		self.assertEqual(result["payments"], [])
		self.assertEqual(len(result["failed"]), 1)

	def test_zero_callback_never_runs_for_ambiguous_order(self):
		ambiguous = {
			"order": None,
			"ambiguous": True,
			"reason": "2 Sales Orders use tracking 111",
			"candidates": [{"sales_order": "SO-1"}, {"sales_order": "SO-2"}],
		}
		with patch.object(settlement_log, "_resolve_order", return_value=ambiguous), patch.object(
			settlement_log, "settle_order", side_effect=AssertionError("must not post")
		):
			result = settlement_log.reconcile(
				"PEX-ACC-1",
				parsed_rows=[parsed_row(cod=0, reserve=0)],
				dry_run=False, parcel_handler=passthrough,
				zero_handler=lambda *a: (_ for _ in ()).throw(AssertionError("must not call callback")),
			)
		self.assertEqual(result["outcomes"]["ambiguous"], 1)
		self.assertEqual(result["nothing_due"], 0)
		self.assertEqual(result["zero_review"], [])
		self.assertEqual(len(result["ambiguous_matches"]), 1)

	def test_verified_settlement_updates_counters_once(self):
		matched = order()
		inv = invoice()

		def fake_settle(config, so, si, **kwargs):
			sub = kwargs["result"]
			sub.setdefault("payments", []).append("PE-1")
			sub.setdefault("charges_entries", []).append("JE-1")
			si["custom_courier_payment_status"] = PAYMENT_PAID
			si["custom_postex_payout_entry"] = "PE-1"
			si["outstanding_amount"] = 0
			return si

		with patch.object(settlement_log, "_resolve_order", return_value={"order": matched, "ambiguous": False, "reason": "", "candidates": []}), patch.object(
			settlement_log, "tracking_conflict", return_value=None
		), patch.object(settlement_log, "_invoice_doc", return_value=inv), patch.object(
			settlement_log, "settle_order", side_effect=fake_settle
		):
			result = settlement_log.reconcile("PEX-ACC-1", parsed_rows=[parsed_row()], dry_run=False, parcel_handler=passthrough)
		self.assertEqual(result["outcomes"]["settled"], 1)
		self.assertEqual(result["settled"], 1)
		self.assertEqual(result["payments"], ["PE-1"])
		self.assertEqual(result["failed"], [])
		self.assertEqual(result["outcome_total"], 1)

	def test_account_dry_run_blocks_apply_writes(self):
		matched = order()
		inv = invoice()
		self.config.dry_run = True
		with patch.object(settlement_log, "_resolve_order", return_value={"order": matched, "ambiguous": False, "reason": "", "candidates": []}), patch.object(
			settlement_log, "tracking_conflict", return_value=None
		), patch.object(settlement_log, "_invoice_doc", return_value=inv), patch.object(
			settlement_log, "settle_order", side_effect=AssertionError("must not write")
		):
			result = settlement_log.reconcile("PEX-ACC-1", parsed_rows=[parsed_row()], dry_run=False, parcel_handler=passthrough)
		self.assertTrue(result["dry_run"])
		self.assertTrue(result["config_dry_run"])
		self.assertEqual(result["outcomes"]["settled"], 1)
		self.assertEqual(result["settled"], 1)
		self.assertEqual(self.db.commits, 0)

	def test_invalid_return_je_link_is_not_counted_as_booked(self):
		matched = order(custom_postex_return_charges_entry="JE-CANCELLED")
		row = parsed_row(status="Return", reserve=0, cpr="CPR-R", reserve_cpr="CPR-R")
		with patch.object(settlement_log, "_resolve_order", return_value={"order": matched, "ambiguous": False, "reason": "", "candidates": []}), patch.object(
			settlement_log, "tracking_conflict", return_value=None
		), patch.object(settlement_log, "booked_return_cost", return_value=(0.0, None)), patch.object(
			settlement_log, "_return_entry_issue", return_value="journal entry is not submitted"
		):
			result = settlement_log.reconcile("PEX-ACC-1", parsed_rows=[row], dry_run=False, parcel_handler=passthrough)
		self.assertEqual(result["outcomes"]["failed"], 1)
		self.assertEqual(result["return_already_booked"], 0)
		self.assertEqual(result["return_charges"], 0)
		self.assertEqual(len(result["return_link_issues"]), 1)
		self.assertEqual(len(result["failed"]), 1)


class TestParcelHandler(ReconcileBase):
	def test_apply_without_handler_is_refused_but_dry_preview_works(self):
		with self.assertRaisesRegex(ValueError, "parcel_handler"):
			settlement_log.reconcile(
				"PEX-ACC-1", parsed_rows=[parsed_row()], dry_run=False
			)
		with patch.object(
			settlement_log,
			"_resolve_order",
			return_value={"order": None, "ambiguous": False, "reason": "", "candidates": []},
		):
			preview = settlement_log.reconcile(
				"PEX-ACC-1", parsed_rows=[parsed_row()], dry_run=True
			)
		self.assertEqual(preview["outcomes"]["unmatched"], 1)
		self.assertEqual(preview["unaccounted_rows"], 0)

	def test_prepare_receives_in_scope_and_every_row_is_audited(self):
		seen = {"prepared": None, "called": []}

		class Handler:
			def prepare(self, config, in_scope):
				seen["prepared"] = [row["tracking"] for row in in_scope]

			def __call__(self, config, order, row, result, dry_run, process):
				seen["called"].append(row["tracking"])
				return process()

		rows = [
			parsed_row(
				ref="OLD",
				tracking="100",
				cpr="CPR-OLD",
				reserve_cpr="CPR-OLD",
				cpr_date="2026-10-01",
				delivered_on="2026-09-30",
			),
			parsed_row(
				ref="NEW",
				tracking="200",
				cpr="CPR-NEW",
				reserve_cpr="CPR-NEW",
				cpr_date="2026-12-01",
			),
		]
		result, _ = self.reconcile(
			rows, from_date="2026-11-20", parcel_handler=Handler()
		)
		self.assertEqual(seen["prepared"], ["200"])
		self.assertEqual(seen["called"], ["200"])
		self.assertEqual(len(result["parcel_rows"]), 2)
		self.assertEqual(
			{row["tracking"]: row["outcome"] for row in result["parcel_rows"]},
			{"100": "skipped_before_cutover", "200": "unmatched"},
		)
		for row in result["parcel_rows"]:
			self.assertEqual(
				set(row), {"line", "tracking", "order_ref", "outcome", "reason"}
			)
			self.assertTrue(row["reason"])

	def test_handler_skip_outcomes_have_counters_and_only_review_flags_cpr(self):
		for outcome in sorted(settlement_log.HANDLER_SKIP_OUTCOMES):
			with self.subTest(outcome=outcome):
				def handler(config, order, row, result, dry_run, process, outcome=outcome):
					return outcome

				with patch.object(
					settlement_log, "_process_row", side_effect=AssertionError("must not run")
				):
					result, _ = self.reconcile(
						[parsed_row()], parcel_handler=handler
					)
				self.assertEqual(result["outcomes"][outcome], 1)
				self.assertEqual(result[outcome], 1)
				self.assertEqual(result["outcome_total"], 1)
				self.assertEqual(result["unaccounted_rows"], 0)
				self.assertEqual(result["parcel_rows"][0]["outcome"], outcome)
				flags = result["cpr_breakdown"]["CPR-1"]["flags"]
				if outcome == "needs_review":
					self.assertIn("needs_review", flags)
					self.assertEqual(len(result["needs_review_rows"]), 1)
				else:
					self.assertNotIn(outcome, flags)
					self.assertNotIn("needs_review", flags)

	def test_handler_can_downgrade_process_success_to_needs_review(self):
		matched = order()
		inv = invoice()

		def fake_settle(config, so, si, row, result, dry_run):
			result["settled"] += 1
			result["charges_entries"].append("JE-1")
			result["payments"].append("PE-1")
			return "settled"

		def handler(config, order, row, result, dry_run, process):
			self.assertEqual(process(), "settled")
			result["needs_review_rows"].append(
				{"tracking": row["tracking"], "reason": "commit verification failed"}
			)
			return "needs_review"

		with patch.object(settlement_log, "_resolve_order", return_value={"order": matched, "ambiguous": False, "reason": "", "candidates": []}), patch.object(
			settlement_log, "tracking_conflict", return_value=None
		), patch.object(settlement_log, "_invoice_doc", return_value=inv), patch.object(
			settlement_log, "_settle_verified", side_effect=fake_settle
		):
			result = settlement_log.reconcile(
				"PEX-ACC-1",
				parsed_rows=[parsed_row()],
				dry_run=False,
				parcel_handler=handler,
			)
		self.assertEqual(result["outcomes"]["needs_review"], 1)
		self.assertEqual(result["settled"], 0)
		self.assertEqual(result["charges_entries"], [])
		self.assertEqual(result["payments"], [])
		self.assertEqual(result["needs_review"], 1)
		self.assertEqual(result["needs_review_rows"][0]["reason"], "commit verification failed")
		self.assertEqual(result["parcel_rows"][0]["outcome"], "needs_review")

	def test_handler_downgrade_to_failed_restores_success_and_adds_failure(self):
		matched = order()
		inv = invoice()

		def fake_settle(config, so, si, row, result, dry_run):
			result["settled"] += 1
			result["payments"].append("PE-1")
			return "settled"

		def handler(config, order, row, result, dry_run, process):
			self.assertEqual(process(), "settled")
			return "failed"

		with patch.object(settlement_log, "_resolve_order", return_value={"order": matched, "ambiguous": False, "reason": "", "candidates": []}), patch.object(
			settlement_log, "tracking_conflict", return_value=None
		), patch.object(settlement_log, "_invoice_doc", return_value=inv), patch.object(
			settlement_log, "_settle_verified", side_effect=fake_settle
		):
			result = settlement_log.reconcile(
				"PEX-ACC-1",
				parsed_rows=[parsed_row()],
				dry_run=False,
				parcel_handler=handler,
			)
		self.assertEqual(result["outcomes"]["failed"], 1)
		self.assertEqual(result["settled"], 0)
		self.assertEqual(result["payments"], [])
		self.assertEqual(len(result["failed"]), 1)
		self.assertEqual(result["failed"][0]["step"], "parcel_handler")
		self.assertEqual(result["parcel_rows"][0]["outcome"], "failed")

	def test_handler_can_fail_before_process_on_db_error(self):
		# No-process handler that records its own failure, as for a prefetch DB error.
		def failed_handler(config, order, row, result, dry_run, process):
			result["failed"].append(
				{"tracking": row["tracking"], "step": "coverage_lookup", "error": "DB unavailable"}
			)
			return "failed"

		result, _ = self.reconcile([parsed_row()], parcel_handler=failed_handler)
		self.assertEqual(result["outcomes"]["failed"], 1)
		self.assertEqual(len(result["failed"]), 1)
		self.assertEqual(result["failed"][0]["step"], "coverage_lookup")
		self.assertEqual(result["parcel_rows"][0]["reason"], "DB unavailable")

	def test_process_exception_is_visible_to_handler(self):
		matched = order()
		inv = invoice()
		seen = []

		def boom(*args, **kwargs):
			raise RuntimeError("db unavailable")

		def handler(config, order, row, result, dry_run, process):
			try:
				process()
			except RuntimeError as exc:
				seen.append(str(exc))
				result["needs_review_rows"].append(
					{"tracking": row["tracking"], "reason": "posting interrupted: db unavailable"}
				)
				return "needs_review"
			return "settled"

		with patch.object(settlement_log, "_resolve_order", return_value={"order": matched, "ambiguous": False, "reason": "", "candidates": []}), patch.object(
			settlement_log, "tracking_conflict", return_value=None
		), patch.object(settlement_log, "_invoice_doc", return_value=inv), patch.object(
			settlement_log, "_settle_verified", side_effect=boom
		):
			result = settlement_log.reconcile(
				"PEX-ACC-1",
				parsed_rows=[parsed_row()],
				dry_run=False,
				parcel_handler=handler,
			)
		self.assertEqual(seen, ["db unavailable"])
		self.assertEqual(result["outcomes"]["needs_review"], 1)
		self.assertEqual(result["needs_review"], 1)
		self.assertEqual(
			result["needs_review_rows"][0]["reason"],
			"posting interrupted: db unavailable",
		)

	def test_handler_contract_rejects_claimed_success_without_process(self):
		def handler(config, order, row, result, dry_run, process):
			return "settled"

		with self.assertRaisesRegex(ValueError, "without calling process"):
			self.reconcile([parsed_row()], parcel_handler=handler)

	def test_double_process_call_is_refused(self):
		seen = []

		def handler(config, order, row, result, dry_run, process):
			process()
			try:
				process()
			except RuntimeError as exc:
				seen.append(str(exc))
			return "unmatched"

		self.reconcile([parsed_row()], parcel_handler=handler)
		self.assertIn("only once", seen[0])


class TestPaymentStatusGuard(ReconcileBase):
	def process_invoice(self, inv):
		matched = order()
		with patch.object(settlement_log, "_resolve_order", return_value={"order": matched, "ambiguous": False, "reason": "", "candidates": []}), patch.object(
			settlement_log, "tracking_conflict", return_value=None
		), patch.object(settlement_log, "_invoice_doc", return_value=inv), patch.object(
			settlement_log,
			"_settle_verified",
			side_effect=AssertionError("must not settle a closed or inconsistent invoice"),
		):
			return settlement_log.reconcile(
				"PEX-ACC-1",
				parsed_rows=[parsed_row()],
				dry_run=False,
				parcel_handler=passthrough,
			)

	def test_paid_flag_with_outstanding_is_review_not_already_paid(self):
		result = self.process_invoice(
			invoice(custom_courier_payment_status=PAYMENT_PAID, outstanding_amount=100)
		)
		self.assertEqual(result["outcomes"]["needs_review"], 1)
		self.assertEqual(result["already_paid"], 0)
		self.assertIn("still has outstanding", result["needs_review_rows"][0]["reason"])
		self.assertIn("still has outstanding", result["parcel_rows"][0]["reason"])
		self.assertIn("needs_review", result["cpr_breakdown"]["CPR-1"]["flags"])

	def test_paid_flag_with_zero_outstanding_is_already_paid(self):
		result = self.process_invoice(
			invoice(custom_courier_payment_status=PAYMENT_PAID, outstanding_amount=0)
		)
		self.assertEqual(result["outcomes"]["already_paid"], 1)
		self.assertEqual(result["already_paid"], 1)
		self.assertEqual(result["needs_review"], 0)

	def test_known_nonopen_statuses_require_consistency(self):
		approx = self.process_invoice(
			invoice(
				custom_courier_payment_status=PAYMENT_APPROX,
				outstanding_amount=0,
			)
		)
		self.assertEqual(approx["outcomes"]["already_paid"], 1)
		not_due_nonzero = self.process_invoice(
			invoice(
				custom_courier_payment_status=PAYMENT_NOT_DUE,
				outstanding_amount=0,
				grand_total=100,
			)
		)
		self.assertEqual(not_due_nonzero["outcomes"]["needs_review"], 1)
		self.assertIn("non-zero invoice", not_due_nonzero["needs_review_rows"][0]["reason"])
		not_due_zero = self.process_invoice(
			invoice(
				custom_courier_payment_status=PAYMENT_NOT_DUE,
				outstanding_amount=0,
				grand_total=0,
			)
		)
		self.assertEqual(not_due_zero["outcomes"]["already_paid"], 1)

	def test_unknown_status_is_review_even_with_zero_outstanding(self):
		result = self.process_invoice(
			invoice(custom_courier_payment_status="Something Paid", outstanding_amount=0)
		)
		self.assertEqual(result["outcomes"]["needs_review"], 1)
		self.assertIn("unrecognized", result["needs_review_rows"][0]["reason"])


class TestOrderResolution(unittest.TestCase):
	def resolve_with(self, sql_rows, row=None):
		class DB:
			def __init__(self):
				self.calls = []

			def sql(self, query, params, as_dict=False):
				self.calls.append((query, params, as_dict))
				return sql_rows

		db = DB()
		with patch.object(settlement_log.frappe, "db", db):
			resolved = settlement_log._resolve_order("Test Co", row or parsed_row(), account="PEX-ACC-1")
		return resolved, db

	def test_ref_fallback_rejected_when_stored_tracking_differs(self):
		stored = frappe._dict(
			name="SO-OLD",
			po_no="VM1",
			custom_postex_tracking_number="999",
			shopify_order_number="VM1",
		)
		resolved, db = self.resolve_with([stored])
		self.assertIsNone(resolved["order"])
		self.assertTrue(resolved["ambiguous"])
		self.assertIn("stored tracking 999 differs", resolved["reason"])
		self.assertTrue(db.calls[0][2])  # as_dict=True -> frappe._dict rows

	def test_ref_fallback_allowed_when_stored_tracking_is_blank(self):
		stored = frappe._dict(
			name="SO-NEW",
			po_no="VM1",
			custom_postex_tracking_number="",
			shopify_order_number="VM1",
		)
		resolved, _ = self.resolve_with([stored])
		self.assertFalse(resolved["ambiguous"])
		self.assertEqual(resolved["order"]["name"], "SO-NEW")

	def test_tracking_match_still_wins_over_different_reference(self):
		matched = frappe._dict(
			name="SO-1",
			po_no="OTHER",
			custom_postex_tracking_number="111",
		)
		resolved, _ = self.resolve_with([matched])
		self.assertFalse(resolved["ambiguous"])
		self.assertEqual(resolved["order"]["name"], "SO-1")


class TestReturnEntryValidation(unittest.TestCase):
	def valid_entry(self):
		return Doc(
			docstatus=1,
			company="Test Co",
			user_remark="PostEx return charges VM1 / 111 / SO-1 [PEX-ACC-1]",
			accounts=[
				{"account": "Delivery Charges - T", "debit_in_account_currency": 12},
				{"account": "Courier Finance - T", "credit_in_account_currency": 12},
			],
		)

	def test_valid_return_entry_passes(self):
		self.assertIsNone(
			settlement_log.validate_return_entry(self.valid_entry(), Config(), ("111", "VM1"), 12)
		)

	def test_cancelled_entry_is_invalid(self):
		entry = self.valid_entry()
		entry["docstatus"] = 2
		self.assertIn("not submitted", settlement_log.validate_return_entry(entry, Config(), ("111",), 12))

	def test_wrong_company_or_remark_is_invalid(self):
		entry = self.valid_entry()
		entry["company"] = "Other Co"
		self.assertIn("belongs to", settlement_log.validate_return_entry(entry, Config(), ("111",), 12))
		entry = self.valid_entry()
		entry["user_remark"] = "unrelated journal"
		self.assertIn("identify", settlement_log.validate_return_entry(entry, Config(), ("111",), 12))

	def test_debtors_or_wrong_amount_is_invalid(self):
		entry = self.valid_entry()
		entry["accounts"].append({"account": "Debtors - T", "debit_in_account_currency": 1})
		self.assertIn("Debtors", settlement_log.validate_return_entry(entry, Config(), ("111",), 12))
		entry = self.valid_entry()
		entry["accounts"][0]["debit_in_account_currency"] = 20
		entry["accounts"][1]["credit_in_account_currency"] = 20
		self.assertIn("exceeds", settlement_log.validate_return_entry(entry, Config(), ("111",), 12))


class TestCprBreakdown(unittest.TestCase):
	def test_split_flags_and_expected_net_breakdown(self):
		result = settlement_log._base_result("ACC", "x.csv", "2026-11-20", True)
		row = parsed_row(
			cod=2000,
			upfront=1000,
			reserve=1000,
			upfront_cpr="CPR-A",
			upfront_cpr_date="2026-11-25",
			reserve_cpr="CPR-B",
			cpr="CPR-B",
			cpr_date="2026-12-01",
			fee=100,
			gst=18,
			itwh=40,
			stwh=40,
		)
		settlement_log._record_cpr_row(result, row)
		settlement_log._finalize_cpr(result, set())
		self.assertEqual(set(result["cpr_breakdown"]), {"CPR-A", "CPR-B"})
		a = result["cpr_breakdown"]["CPR-A"]
		b = result["cpr_breakdown"]["CPR-B"]
		self.assertIn("incomplete_split", a["flags"])
		self.assertIn("incomplete_split", b["flags"])
		self.assertEqual(a["payment_legs"]["total"], 1000)
		self.assertEqual(b["payment_legs"]["total"], 1000)
		self.assertEqual(b["deductions_total"], 198.0)
		self.assertEqual(round(a["expected_net"] + b["expected_net"], 2), 1802.0)
		self.assertIn("expected_net", b)

	def test_timing_flag_and_cutover_flag(self):
		result = settlement_log._base_result("ACC", "x.csv", "2026-11-20", True)
		row = parsed_row(cod=100, reserve=0, cpr="CPR-T", reserve_cpr="CPR-T")
		settlement_log._record_cpr_row(result, row)
		settlement_log._flag_for_outcome(result, row, "unpaid")
		settlement_log._finalize_cpr(result, {"CPR-T"})
		entry = result["cpr_breakdown"]["CPR-T"]
		self.assertIn("timing", entry["flags"])
		self.assertIn("incomplete_cutover", entry["flags"])
		self.assertEqual(entry["expected_net"], -16.0)
		self.assertTrue(result["cpr_issues"])

	def test_missing_leg_cpr_is_not_silently_attributed(self):
		result = settlement_log._base_result("ACC", "x.csv", None, True)
		row = parsed_row(cod=100, upfront=40, reserve=60, upfront_cpr="", reserve_cpr="CPR-B")
		settlement_log._record_cpr_row(result, row)
		settlement_log._finalize_cpr(result, set())
		self.assertIn(settlement_log.UNASSIGNED_CPR, result["cpr_breakdown"])
		self.assertIn("incomplete_split", result["cpr_breakdown"]["CPR-B"]["flags"])
		self.assertIn("missing_cpr", result["cpr_breakdown"][settlement_log.UNASSIGNED_CPR]["flags"])
		self.assertEqual(result["cpr_breakdown"]["CPR-B"]["payment_legs"]["total"], 60.0)
		self.assertEqual(result["cpr_breakdown"][settlement_log.UNASSIGNED_CPR]["payment_legs"]["total"], 40.0)


if __name__ == "__main__":
	unittest.main()
