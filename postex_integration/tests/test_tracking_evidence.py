"""PostEx tracking evidence must follow every successful settlement path.

These tests use mocked Frappe IO. They pin the connection points only: the
tracking-history store itself has its own tests for lifecycle/immutability.
"""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from postex_integration import (
	parcel_events,
	parcel_upload,
	settlement,
	tracking_history,
)
from postex_integration.tests.test_posting_revision import (
	Config,
	FakeAccount,
	Guard,
	PollingFrappe,
	invoice,
	order,
)


class UploadGuard:
	def __init__(
		self,
		*,
		covered=True,
		excluded=False,
		historical=False,
		name="PXSR-1",
		proof=None,
		record=None,
	):
		self.tracking = "TRK-1"
		self.event = "Delivery"
		self.order = {"name": "SO-1"}
		self.name = name
		self.covered = covered
		self.excluded = excluded
		self.historical = historical
		self.proof = proof if proof is not None else {
			"state": "covered" if covered else "new",
			"sales_order": "SO-1",
			"invoice": "SI-1",
			"outstanding": None,
			"missing_fee": None,
			"missing_tax": None,
		}
		self.record = record if record is not None else {"name": name, "sales_order": "SO-1"}
		self.claimed = self.inspected = self.finished = False

	def claim(self):
		self.claimed = True
		return self

	def inspect(self, previous):
		self.inspected = True
		return self

	def finish(self, sales_order=None):
		self.finished = True


def upload_result():
	return {
		"nothing_due": 0,
		"return_charges": 0,
		"settled": 0,
		"return_already_booked": 0,
		"payments": [],
		"charges_entries": [],
		"return_costs": [],
		"already_settled": [],
		"failed": [],
	}


def upload_row(**values):
	row = {
		"line": 1,
		"tracking": "TRK-1",
		"status": "Delivered",
		"cod": 1000.0,
		"fee": 156.0,
		"gst": 24.96,
		"itwh": 0.0,
		"stwh": 0.0,
		"ref": "REF-1",
		"cpr": "CPR-1",
		"cpr_date": "2026-12-01",
		"delivered_on": "2026-12-01",
	}
	row.update(values)
	return row


def self_never_called():
	raise AssertionError("posting must not run for a covered parcel")


class TestTrackingEvidenceHelper(unittest.TestCase):
	def test_delivery_evidence_uses_proof_and_caller_links(self):
		guard = SimpleNamespace(
			tracking="TRK-1", name="PXSR-1", record={"name": "PXSR-1"},
			proof={"sales_order": "SO-1", "invoice": "SI-1"},
		)
		row = {"tracking": "TRK-1", "cod": 1000.0, "fee": 156.0, "gst": 24.96}
		with patch.object(tracking_history, "record_settlement", return_value="PXTR-1") as recorded:
			result = parcel_events.record_tracking_evidence(
				Config(), guard, {"name": "SO-1"}, row, "Delivery", fee_entry="JE-1"
			)
		self.assertEqual(result, "PXTR-1")
		recorded.assert_called_once()
		args, kwargs = recorded.call_args
		self.assertEqual(args[1], "TRK-1")
		self.assertEqual(kwargs, {
			"sales_order": "SO-1",
			"settlement_record": "PXSR-1",
			"event": "Delivery",
			"collection": 1000.0,
			"fee": 156.0,
			"tax": 24.96,
			"invoice": "SI-1",
			"fee_entry": "JE-1",
		})

	def test_return_evidence_records_zero_collection(self):
		guard = SimpleNamespace(
			tracking="TRK-1", name="PXSR-1", record={"name": "PXSR-1"},
			proof={"sales_order": "SO-1"},
		)
		row = {"tracking": "TRK-1", "cod": 1000.0, "fee": 156.0, "gst": 24.96}
		with patch.object(tracking_history, "record_settlement", return_value=None) as recorded:
			result = parcel_events.record_tracking_evidence(
				Config(), guard, {"name": "SO-1"}, row, "Return", fee_entry="JE-RET"
			)
		self.assertIsNone(result)
		self.assertEqual(recorded.call_args.kwargs["collection"], 0)
		self.assertEqual(recorded.call_args.kwargs["event"], "Return")
		self.assertEqual(recorded.call_args.kwargs["fee_entry"], "JE-RET")
		self.assertEqual(recorded.call_args.kwargs["invoice"], None)

	def test_missing_tracking_never_calls_the_store(self):
		guard = SimpleNamespace(tracking="", name=None, record={}, proof={})
		with patch.object(tracking_history, "record_settlement") as recorded:
			self.assertIsNone(
				parcel_events.record_tracking_evidence(
					Config(), guard, {}, {"tracking": ""}, "Delivery"
				)
			)
		recorded.assert_not_called()


class TestCoveredUploadEvidence(unittest.TestCase):
	def test_verified_covered_parcel_attaches_evidence_after_finish_before_commit(self):
		guard = UploadGuard(covered=True)
		order_doc = {
			"name": "SO-1",
			"custom_postex_sales_invoice": "SI-1",
			"custom_postex_charges_entry": "JE-OLD",
		}
		parcel = parcel_upload.ParcelUpload(
			doc=SimpleNamespace(name="UP-1"),
			review=SimpleNamespace(rows=[], created=[]),
		)
		parcel.records = {("TRK-1", "Delivery"): {"name": "PXSR-1"}}
		result = upload_result()
		commit = Mock()
		cfg = Config()
		with patch.object(parcel_upload, "Event", return_value=guard), patch.object(
			parcel_upload.frappe, "db", Mock(commit=commit, rollback=Mock())
		), patch.object(tracking_history, "record_settlement", return_value="PXTR-1") as recorded:
			outcome = parcel(
				cfg, order_doc, upload_row(), result, False,
				lambda: self_never_called(),
			)
		self.assertEqual(outcome, "verified_covered")
		self.assertTrue(guard.finished)
		recorded.assert_called_once()
		args, kwargs = recorded.call_args
		self.assertIs(args[0], cfg)
		self.assertEqual(args[1], "TRK-1")
		self.assertEqual(kwargs["sales_order"], "SO-1")
		self.assertEqual(kwargs["settlement_record"], "PXSR-1")
		self.assertEqual(kwargs["event"], "Delivery")
		self.assertEqual(kwargs["collection"], 1000.0)
		self.assertEqual(kwargs["fee"], 156.0)
		self.assertEqual(kwargs["tax"], 24.96)
		self.assertEqual(kwargs["invoice"], "SI-1")
		self.assertEqual(kwargs["fee_entry"], "JE-OLD")
		commit.assert_called_once()

	def test_historical_covered_parcel_also_attaches_evidence_when_record_exists(self):
		guard = UploadGuard(covered=True, historical=True)
		parcel = parcel_upload.ParcelUpload(
			doc=SimpleNamespace(name="UP-1"), review=SimpleNamespace(rows=[], created=[])
		)
		parcel.records = {("TRK-1", "Delivery"): {"name": "PXSR-1"}}
		result = upload_result()
		with patch.object(parcel_upload, "Event", return_value=guard), patch.object(
			parcel_upload.frappe, "db", Mock(commit=Mock(), rollback=Mock())
		), patch.object(tracking_history, "record_settlement", return_value=None) as recorded:
			outcome = parcel(
				Config(),
				{"name": "SO-1", "custom_postex_sales_invoice": "SI-1", "custom_postex_charges_entry": "JE-1"},
				upload_row(), result, False, lambda: self_never_called(),
			)
		self.assertEqual(outcome, "historical_covered")
		recorded.assert_called_once()

	def test_covered_exclusion_records_no_tracking_evidence(self):
		guard = UploadGuard(covered=True, excluded=True)
		parcel = parcel_upload.ParcelUpload(
			doc=SimpleNamespace(name="UP-1"), review=SimpleNamespace(rows=[], created=[])
		)
		parcel.records = {("TRK-1", "Delivery"): {"name": "PXSR-1"}}
		result = upload_result()
		commit = Mock()
		with patch.object(parcel_upload, "Event", return_value=guard), patch.object(
			parcel_upload.frappe, "db", Mock(commit=commit, rollback=Mock())
		), patch.object(tracking_history, "record_settlement") as recorded:
			outcome = parcel(
				Config(), {"name": "SO-1"}, upload_row(), result, False,
				lambda: self_never_called(),
			)
		self.assertEqual(outcome, "excluded")
		recorded.assert_not_called()
		commit.assert_called_once()

	def test_dry_run_covered_does_not_write_evidence_or_commit(self):
		guard = UploadGuard(covered=True)
		parcel = parcel_upload.ParcelUpload(
			doc=SimpleNamespace(name="UP-1"), review=SimpleNamespace(rows=[], created=[])
		)
		parcel.records = {("TRK-1", "Delivery"): {"name": "PXSR-1"}}
		result = upload_result()
		commit = Mock()
		with patch.object(parcel_upload, "Event", return_value=guard), patch.object(
			parcel_upload.frappe, "db", Mock(commit=commit, rollback=Mock())
		), patch.object(tracking_history, "record_settlement") as recorded:
			outcome = parcel(
				Config(), {"name": "SO-1"}, upload_row(), result, True,
				lambda: self_never_called(),
			)
		self.assertEqual(outcome, "verified_covered")
		self.assertTrue(guard.inspected)
		recorded.assert_not_called()
		commit.assert_not_called()


class TestPostedUploadEvidence(unittest.TestCase):
	def test_posted_delivery_uses_the_new_charges_entry(self):
		guard = UploadGuard(covered=False)
		parcel = parcel_upload.ParcelUpload(
			doc=SimpleNamespace(name="UP-1"), review=SimpleNamespace(rows=[], created=[])
		)
		parcel.records = {("TRK-1", "Delivery"): {"name": "PXSR-1"}}
		result = upload_result()

		def process():
			result["charges_entries"].append("JE-NEW")
			return "settled"

		commit = Mock()
		with patch.object(parcel_upload, "Event", return_value=guard), patch.object(
			parcel_upload.frappe, "db", Mock(commit=commit, rollback=Mock())
		), patch.object(tracking_history, "record_settlement", return_value="PXTR-1") as recorded:
			outcome = parcel(
				Config(), {"name": "SO-1"}, upload_row(), result, False, process
			)
		self.assertEqual(outcome, "settled")
		recorded.assert_called_once()
		kwargs = recorded.call_args.kwargs
		self.assertEqual(kwargs["event"], "Delivery")
		self.assertEqual(kwargs["collection"], 1000.0)
		self.assertEqual(kwargs["invoice"], "SI-1")
		self.assertEqual(kwargs["fee_entry"], "JE-NEW")
		commit.assert_called_once()

	def test_posted_return_uses_the_new_return_cost_entry_and_zero_collection(self):
		guard = UploadGuard(covered=False)
		parcel = parcel_upload.ParcelUpload(
			doc=SimpleNamespace(name="UP-1"), review=SimpleNamespace(rows=[], created=[])
		)
		parcel.records = {("TRK-1", "Return"): {"name": "PXSR-1"}}
		result = upload_result()

		def process():
			result["return_costs"].append("JE-RET")
			return "return_costs"

		with patch.object(parcel_upload, "Event", return_value=guard), patch.object(
			parcel_upload.frappe, "db", Mock(commit=Mock(), rollback=Mock())
		), patch.object(tracking_history, "record_settlement", return_value="PXTR-1") as recorded:
			outcome = parcel(
				Config(),
				{"name": "SO-1", "custom_postex_sales_invoice": "SI-1"},
				upload_row(status="Return"), result, False, process,
			)
		self.assertEqual(outcome, "return_costs")
		kwargs = recorded.call_args.kwargs
		self.assertEqual(kwargs["event"], "Return")
		self.assertEqual(kwargs["collection"], 0)
		self.assertEqual(kwargs["fee_entry"], "JE-RET")
		self.assertEqual(kwargs["invoice"], "SI-1")


class TestPollingSettlementEvidence(unittest.TestCase):
	def poll(self, *, covered=False, settle_behavior=None, evidence_error=None, fee_entry_in_db=None):
		row = order(
			docstatus=1,
			custom_postex_status="Delivered",
			custom_postex_settled_on="",
			custom_postex_payout_checked_on="",
		)
		fake = PollingFrappe(row, invoice())
		if fee_entry_in_db:
			fake.db.values[("Sales Order", "SAL-ORD-1", "custom_postex_charges_entry")] = fee_entry_in_db
		guard = Guard()
		guard.covered = covered
		guard.name = "PXSR-POLL"
		client = Mock()
		client.payment_status.return_value = {
			"settle": True,
			"settlementDate": "2026-12-01",
			"cpr1": "CPR-1",
		}
		config = Config()

		def default_settle(*args, **kwargs):
			kwargs["result"].setdefault("charges_entries", []).append("JE-NEW")
			return args[2]

		with patch.object(settlement, "frappe", fake), patch.object(
			settlement, "get_account", return_value=FakeAccount()
		), patch.object(settlement, "AccountConfig", return_value=config), patch.object(
			settlement, "PostExClient", return_value=client
		), patch.object(settlement, "field_exists", return_value=False), patch.object(
			settlement, "tracking_conflict", return_value=None
		), patch("postex_integration.parcel_events.posting", return_value=guard), patch(
			"postex_integration.parcel_events.record_tracking_evidence",
			side_effect=evidence_error,
		) as recorded, patch.object(
			settlement, "settle_order", side_effect=settle_behavior or default_settle
		) as settle, patch.object(settlement, "bump_failures") as bump:
			result = settlement.reconcile_account(Config.name)
		self.config = config
		self.recorded, self.settle, self.result, self.bump = recorded, settle, result, bump
		return recorded, settle, result

	def test_successful_poll_attaches_evidence_with_verified_collection_and_new_entry(self):
		recorded, settle, result = self.poll(fee_entry_in_db="JE-OLD")
		self.assertEqual(result["settled"], 1)
		self.assertEqual(result.get("failed"), [])
		recorded.assert_called_once()
		args, kwargs = recorded.call_args
		self.assertIs(args[0], self.config)
		self.assertEqual(args[1].name, "PXSR-POLL")
		self.assertEqual(args[2].name, "SAL-ORD-1")
		self.assertEqual(args[3]["tracking"], "12345")
		self.assertEqual(args[4], "Delivery")
		self.assertEqual(kwargs["invoice"], "ACC-SINV-1")
		self.assertEqual(kwargs["fee_entry"], "JE-NEW")
		settle.assert_called_once()

	def test_covered_poll_still_attaches_evidence_from_existing_charges_entry(self):
		recorded, settle, result = self.poll(covered=True, fee_entry_in_db="JE-OLD")
		self.assertEqual(result["settled"], 0)
		self.assertEqual(result.get("failed"), [])
		settle.assert_not_called()
		recorded.assert_called_once()
		kwargs = recorded.call_args.kwargs
		self.assertEqual(kwargs["invoice"], "ACC-SINV-1")
		self.assertEqual(kwargs["fee_entry"], "JE-OLD")

	def test_poll_evidence_failure_rolls_back_the_posting(self):
		recorded, settle, result = self.poll(
			evidence_error=tracking_history.TrackingHistoryError(
				"Tracking record is Returned; it cannot become Delivered."
			)
		)
		self.assertEqual(result["settled"], 0)
		self.assertEqual(result["charges_entries"], [])
		self.assertTrue(result["failed"])
		self.assertIn("cannot become Delivered", result["failed"][0]["error"])
		self.bump.assert_called_once()

	def test_evidence_returning_none_does_not_fail_the_settlement(self):
		recorded, settle, result = self.poll(evidence_error=None)
		# record_settlement returns None when no tracking record exists; the
		# settled parcel is still counted and no failure is recorded.
		self.assertEqual(result["settled"], 1)
		recorded.assert_called_once()
		self.assertEqual(result.get("failed"), [])


if __name__ == "__main__":
	unittest.main()
