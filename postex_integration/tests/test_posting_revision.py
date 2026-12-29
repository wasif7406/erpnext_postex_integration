"""Posting failures must fail the row, not become a false settlement.

These cases pin the accounting boundary between a settlement source (polling or
settlement-log CSV) and the shared booking core:

* a failed charges JE or payout PE raises;
* the caller is the only place that increments `settled`, and only after success;
* a polling response can never stamp an order settled when its invoice is missing
  or cancelled;
* retrying after a failed payout sees the committed charges and only makes the PE.
"""

import unittest
from unittest.mock import Mock, patch

from postex_integration import settlement


class AttrDict(dict):
	__getattr__ = dict.__getitem__

	def __setattr__(self, key, value):
		self[key] = value


class Config:
	name = "PEX-ACC-1"
	company = "Test Co"
	delivery_charges = "Delivery Charges"
	finance = "Courier Finance"
	tax_withheld = "Withheld Tax"
	debtors = "Debtors"
	unsettled_cod = "Unsettled COD"
	withholding_percent = 4
	cost_center = "Main"
	dry_run = False


class FakeDocument:
	def __init__(self, values, *, fail_insert=False, fail_submit=False, fail_cancel=False):
		self.values = dict(values)
		self.doctype = values.get("doctype")
		self.name = values.get("name")
		self.docstatus = 0
		self.fail_insert = fail_insert
		self.fail_submit = fail_submit
		self.fail_cancel = fail_cancel
		self.accounts = []
		self.cancelled = False
		self.flags = type("Flags", (), {})()

	def append(self, field, row):
		if field == "accounts":
			self.accounts.append(row)

	def insert(self, **kwargs):
		if self.fail_insert:
			raise RuntimeError("insert failed")
		self.name = self.name or f"DOC-{self.doctype or 'X'}-1"
		self.docstatus = 0

	def submit(self):
		if self.fail_submit:
			raise RuntimeError("submit failed")
		self.docstatus = 1

	def cancel(self):
		if self.fail_cancel:
			raise RuntimeError("cancel failed")
		self.docstatus = 2
		self.cancelled = True


class FakeDB:
	def __init__(self, sql_rows=None):
		self.sql_rows = sql_rows or []
		self.sql_calls = []
		self.saved = []
		self.rolled = []
		self.commits = 0
		self.set_calls = []
		self.values = {}

	def savepoint(self, name):
		self.saved.append(name)

	def rollback(self, save_point=None):
		if save_point:
			self.rolled.append(save_point)
		return True

	def commit(self):
		self.commits += 1

	def sql(self, query, params=None, as_dict=False):
		self.sql_calls.append((query, params, as_dict))
		return list(self.sql_rows)

	def get_value(self, doctype, name, field, *args, **kwargs):
		if isinstance(name, dict):
			name = name.get("name")
		if isinstance(field, (list, tuple)) and kwargs.get("as_dict"):
			row = {key: self.values.get((doctype, name, key)) for key in field}
			return row if any(value is not None for value in row.values()) else None
		return self.values.get((doctype, name, field))

	def set_value(self, doctype, name, values, **kwargs):
		self.set_calls.append((doctype, name, dict(values), kwargs))
		for field, value in values.items():
			self.values[(doctype, name, field)] = value


class FakeFrappe:
	_dict = AttrDict

	def __init__(self, sql_rows=None):
		self.db = FakeDB(sql_rows)
		self.documents = {}
		self.log_errors = []

	def get_traceback(self):
		return "fake traceback"

	def get_doc(self, doctype_or_values, name=None):
		if isinstance(doctype_or_values, dict):
			doctype = doctype_or_values.get("doctype")
			factory = self.documents.get(("factory", doctype))
			if callable(factory):
				return factory(doctype_or_values)
			return FakeDocument(doctype_or_values)
		key = (doctype_or_values, name)
		value = self.documents.get(key)
		if isinstance(value, Exception):
			raise value
		if value is None:
			raise RuntimeError(f"{doctype_or_values} {name} not found")
		if callable(value):
			return value()
		return value

	def log_error(self, *args, **kwargs):
		self.log_errors.append((args, kwargs))

	def get_all(self, *args, **kwargs):
		return []


def order(**values):
	base = {
		"name": "SAL-ORD-1",
		"customer": "Customer A",
		"company": Config.company,
		"grand_total": 1000.0,
		"shopify_order_number": "SHP-1",
		"custom_postex_charges_entry": "",
		"custom_postex_payout_entry": "",
		"custom_postex_delivery_fee": 100.0,
		"custom_postex_delivery_tax": 18.0,
		"custom_postex_tracking_number": "12345",
		"custom_postex_sales_invoice": "ACC-SINV-1",
	}
	base.update(values)
	return AttrDict(base)


def invoice(**values):
	base = {
		"name": "ACC-SINV-1",
		"grand_total": 1000.0,
		"outstanding_amount": 1000.0,
		"docstatus": 1,
		"custom_postex_charges_entry": "",
		"custom_postex_payout_entry": "",
	}
	base.update(values)
	return AttrDict(base)


class TestBookChargesRaises(unittest.TestCase):
	def test_je_insert_failure_rolls_back_and_raises(self):
		fake = FakeFrappe()
		fake.documents[("factory", "Journal Entry")] = lambda values: FakeDocument(
			values, fail_insert=True
		)
		result = {}
		with patch.object(settlement, "frappe", fake):
			with self.assertRaises(settlement.SettlementPostingError) as caught:
				settlement._book_charges(
					Config(), order(), invoice(), "2026-12-01", "12345", result
				)
		self.assertEqual(caught.exception.step, "charges")
		self.assertTrue(fake.db.saved)
		self.assertEqual(fake.db.rolled, fake.db.saved)
		self.assertNotIn("charges_entries", result)
		self.assertEqual(result.get("settled", 0), 0)

	def test_je_submit_failure_rolls_back_and_raises(self):
		fake = FakeFrappe()
		fake.documents[("factory", "Journal Entry")] = lambda values: FakeDocument(
			values, fail_submit=True
		)
		result = {}
		with patch.object(settlement, "frappe", fake):
			with self.assertRaises(settlement.SettlementPostingError) as caught:
				settlement._book_charges(
					Config(), order(), invoice(), "2026-12-01", "12345", result
				)
		self.assertEqual(caught.exception.step, "charges")
		self.assertEqual(fake.db.rolled, fake.db.saved)
		self.assertNotIn("charges_entries", result)

	def test_stale_cancelled_charge_link_is_offered_for_takeover(self):
		fake = FakeFrappe()
		fake.db.values[("Journal Entry", "ACC-JV-OLD", "docstatus")] = 2
		fake.documents[("Sales Invoice", "ACC-SINV-1")] = invoice()
		result = {}
		with patch.object(settlement, "frappe", fake), patch.object(
			settlement, "claim_field", return_value=True
		) as claim:
			settlement._book_charges(
				Config(),
				order(custom_postex_charges_entry="ACC-JV-OLD"),
				invoice(),
				"2026-12-01",
				"12345",
				result,
			)
		self.assertEqual(claim.call_args.kwargs["allow"], "ACC-JV-OLD")
		self.assertEqual(len(result["charges_entries"]), 1)


class TestCreatePaymentRaises(unittest.TestCase):
	def group(self):
		return {
			"cpr": "CPR-1",
			"date": "2026-12-01",
			"customer": "Customer A",
			"company": Config.company,
			"account": Config.name,
			"refs": [
				{
					"reference_doctype": "Sales Invoice",
					"reference_name": "ACC-SINV-1",
					"allocated_amount": 1000.0,
				}
			],
			"orders": ["SAL-ORD-1"],
			"total": 1000.0,
		}

	def test_pe_submit_failure_rolls_back_and_raises(self):
		fake = FakeFrappe()
		fake.documents[("factory", "Payment Entry")] = lambda values: FakeDocument(
			values, fail_submit=True
		)
		result = {}
		with patch.object(settlement, "frappe", fake):
			with self.assertRaises(settlement.SettlementPostingError) as caught:
				settlement._create_payment(Config(), self.group(), result)
		self.assertEqual(caught.exception.step, "payment")
		self.assertEqual(fake.db.rolled, fake.db.saved)
		self.assertNotIn("payments", result)
		self.assertEqual(result.get("settled", 0), 0)

	def test_lost_claim_cancels_our_pe_and_raises(self):
		fake = FakeFrappe()
		created = []

		def factory(values):
			doc = FakeDocument(values)
			created.append(doc)
			return doc

		fake.documents[("factory", "Payment Entry")] = factory
		result = {}
		with patch.object(settlement, "frappe", fake), patch.object(
			settlement, "_claim_payout", return_value=False
		):
			with self.assertRaises(settlement.SettlementPostingError):
				settlement._create_payment(Config(), self.group(), result)
		self.assertTrue(created[0].cancelled)
		self.assertNotIn("payments", result)
		self.assertEqual(result.get("settled", 0), 0)


class TestSettleOrderFailureContract(unittest.TestCase):
	def call(self, **kwargs):
		return settlement.settle_order(
			Config(),
			order(),
			invoice(),
			settled_on="2026-12-01",
			cpr="CPR-1",
			tracking="12345",
			**kwargs,
		)

	def test_charge_failure_raises_and_payment_is_not_attempted(self):
		result = {}
		error = settlement.SettlementPostingError("charges boom", "charges")
		with patch.object(settlement, "_book_charges", side_effect=error), patch.object(
			settlement, "_create_payment"
		) as pay, patch.object(settlement, "bump_failures") as bump, patch.object(
			settlement, "log_error"
		):
			with self.assertRaises(settlement.SettlementPostingError):
				self.call(result=result)
		pay.assert_not_called()
		bump.assert_called_once()
		self.assertEqual(result.get("settled", 0), 0)
		self.assertNotIn("failed", result)

	def test_payment_failure_raises_and_never_counts_settled(self):
		result = {"charges_entries": ["ACC-JV-1"]}
		pay_error = settlement.SettlementPostingError("payment boom", "payment")
		with patch.object(settlement, "_book_charges", return_value=invoice()), patch.object(
			settlement, "_linked_payout_entry", return_value=None
		), patch.object(settlement, "_create_payment", side_effect=pay_error), patch.object(
			settlement, "bump_failures"
		) as bump, patch.object(settlement, "log_error"):
			with self.assertRaises(settlement.SettlementPostingError) as caught:
				self.call(result=result)
		self.assertTrue(caught.exception.failure_recorded)
		bump.assert_called_once()
		self.assertEqual(result["charges_entries"], ["ACC-JV-1"])
		self.assertEqual(result.get("settled", 0), 0)
		self.assertNotIn("failed", result)

	def test_retry_after_failed_payment_only_posts_the_missing_payment(self):
		result = {}
		book = Mock(side_effect=[invoice(), invoice()])
		payment_calls = []

		def fake_payment(config, group, accumulator):
			payment_calls.append(group)
			if len(payment_calls) == 1:
				raise settlement.SettlementPostingError("payment boom", "payment")
			accumulator.setdefault("payments", []).append("ACC-PAY-1")
			return "ACC-PAY-1"

		with patch.object(settlement, "_book_charges", book), patch.object(
			settlement, "_linked_payout_entry", return_value=None
		), patch.object(settlement, "_create_payment", side_effect=fake_payment), patch.object(
			settlement, "_verify_settled"
		) as verify, patch.object(settlement, "bump_failures"), patch.object(
			settlement, "log_error"
		):
			with self.assertRaises(settlement.SettlementPostingError):
				self.call(result=result)
			self.call(result=result)
		self.assertEqual(result.get("payments"), ["ACC-PAY-1"])
		self.assertEqual(result.get("settled", 0), 0)  # caller owns success count
		self.assertEqual(book.call_count, 2)
		self.assertEqual(len(payment_calls), 2)
		verify.assert_called_once_with(order(), "ACC-SINV-1", "2026-12-01", "ACC-PAY-1")

	def test_existing_submitted_payment_is_not_duplicated(self):
		result = {}
		with patch.object(settlement, "_book_charges", return_value=invoice()), patch.object(
			settlement, "_linked_payout_entry", return_value="ACC-PAY-OLD"
		), patch.object(settlement, "_create_payment") as pay, patch.object(
			settlement, "bump_failures"
		) as bump, patch.object(settlement, "log_error"):
			with self.assertRaises(settlement.SettlementPostingError) as caught:
				self.call(result=result)
		self.assertEqual(caught.exception.step, "payment")
		pay.assert_not_called()
		bump.assert_called_once()


class TestVerifiedSuccess(unittest.TestCase):
	def setUp(self):
		self.fake = FakeFrappe()
		self.fake.db.values.update(
			{
				("Sales Invoice", "ACC-SINV-1", "docstatus"): 1,
				("Sales Invoice", "ACC-SINV-1", "outstanding_amount"): 0.0,
				("Sales Invoice", "ACC-SINV-1", "custom_courier_payment_status"): (
					settlement.PAYMENT_PAID
				),
				("Sales Invoice", "ACC-SINV-1", "custom_postex_settled_on"): "2026-12-01",
				("Sales Invoice", "ACC-SINV-1", "custom_postex_payout_entry"): "ACC-PAY-1",
				("Payment Entry", "ACC-PAY-1", "docstatus"): 1,
				("Sales Order", "SAL-ORD-1", "custom_postex_settled_on"): "2026-12-01",
				("Sales Order", "SAL-ORD-1", "custom_postex_payout_entry"): "ACC-PAY-1",
			}
		)

	def verify(self, **invoice_values):
		for field, value in invoice_values.items():
			self.fake.db.values[("Sales Invoice", "ACC-SINV-1", field)] = value
		with patch.object(settlement, "frappe", self.fake):
			settlement._verify_settled(
				order(), "ACC-SINV-1", "2026-12-01", "ACC-PAY-1"
			)

	def test_complete_links_and_zero_outstanding_verify(self):
		self.verify()

	def test_outstanding_after_payment_fails_verification(self):
		with self.assertRaisesRegex(settlement.SettlementPostingError, "outstanding"):
			self.verify(outstanding_amount=5.0)

	def test_invoice_payout_link_must_match(self):
		with self.assertRaisesRegex(settlement.SettlementPostingError, "invoice payout"):
			self.verify(custom_postex_payout_entry="")

	def test_order_payout_link_must_match(self):
		self.fake.db.values[("Sales Order", "SAL-ORD-1", "custom_postex_payout_entry")] = (
			"ACC-PAY-OTHER"
		)
		with self.assertRaisesRegex(settlement.SettlementPostingError, "order payout"):
			self.verify()

	def test_order_settled_date_must_be_saved(self):
		self.fake.db.values[("Sales Order", "SAL-ORD-1", "custom_postex_settled_on")] = ""
		with self.assertRaisesRegex(settlement.SettlementPostingError, "order settlement date"):
			self.verify()


class FakeAccount:
	name = Config.name
	enabled = 1
	enable_sync = 1

	def get_password(self, *args, **kwargs):
		return "token"


class PollingFrappe(FakeFrappe):
	def __init__(self, order_row, invoice_doc=None):
		super().__init__([order_row])
		self.invoice_doc = invoice_doc

	def get_doc(self, doctype_or_values, name=None):
		if not isinstance(doctype_or_values, dict) and doctype_or_values == "Sales Invoice":
			if isinstance(self.invoice_doc, Exception):
				raise self.invoice_doc
			return self.invoice_doc
		return super().get_doc(doctype_or_values, name)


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


class TestPollingSafety(unittest.TestCase):
	def poll(self, invoice_doc, settle_behavior=None, covered=False):
		row = order(
			docstatus=1,
			custom_postex_status="Delivered",
			custom_postex_settled_on="",
			custom_postex_payout_checked_on="",
		)
		fake = PollingFrappe(row, invoice_doc)
		self.fake = fake
		self.guard = Guard()
		self.guard.covered = covered
		client = Mock()
		client.payment_status.return_value = {
			"settle": True,
			"settlementDate": "2026-12-01",
			"cpr1": "CPR-1",
		}
		config = Config()
		with patch.object(settlement, "frappe", fake), patch.object(
			settlement, "get_account", return_value=FakeAccount()
		), patch.object(settlement, "AccountConfig", return_value=config), patch.object(
			settlement, "PostExClient", return_value=client
		), patch.object(settlement, "field_exists", return_value=False), patch.object(
			settlement, "tracking_conflict", return_value=None
		), patch("postex_integration.parcel_events.posting", return_value=self.guard), patch("postex_integration.parcel_events.record_tracking_evidence", return_value=None), (
			patch.object(settlement, "settle_order", side_effect=settle_behavior)
			if settle_behavior else patch.object(settlement, "settle_order", return_value=invoice_doc)
		) as settle, patch.object(
			settlement, "bump_failures"
		) as bump, patch.object(
			settlement, "_mark_settled_on_order"
		) as mark:
			result = settlement.reconcile_account(Config.name)
		self.settle, self.result = settle, result
		return result, bump, mark

	def test_covered_event_skips_posting_and_counts_nothing(self):
		result, _bump, mark = self.poll(invoice(), covered=True)
		self.settle.assert_not_called()
		self.assertEqual(result["settled"], 0)
		self.assertEqual(result.get("failed", []), [])
		mark.assert_not_called()

	def test_failed_posting_rolls_back_partial_result_links(self):
		def fail(*args, **kwargs):
			kwargs["result"]["charges_entries"].append("TEMP-JE")
			kwargs["result"]["payments"].append("TEMP-PE")
			raise settlement.SettlementPostingError("boom", "payment")
		result, _bump, mark = self.poll(invoice(), settle_behavior=fail)
		self.assertEqual(result["settled"], 0)
		self.assertEqual(result["charges_entries"], [])
		self.assertEqual(result["payments"], [])
		self.assertIn("boom", result["failed"][-1]["error"])
		mark.assert_not_called()

	def test_polling_query_excludes_zero_grand_total_orders(self):
		self.poll(invoice())
		query = self.fake.db.sql_calls[0][0]
		self.assertIn("ifnull(grand_total, 0) > 0", query)

	def test_missing_invoice_is_failed_not_marked_settled(self):
		result, bump, mark = self.poll(RuntimeError("not found"))
		self.assertEqual(result.get("settled", 0), 0)
		self.assertEqual(len(result.get("failed", [])), 1)
		self.assertIn("not found", result["failed"][0]["error"])
		bump.assert_called_once()
		mark.assert_not_called()

	def test_draft_or_cancelled_invoice_is_not_marked_settled(self):
		for docstatus in (0, 2):
			with self.subTest(docstatus=docstatus):
				result, bump, mark = self.poll(invoice(docstatus=docstatus))
				self.assertEqual(result.get("settled", 0), 0)
				self.assertIn("not submitted", result["failed"][0]["error"])
				bump.assert_called_once()
				mark.assert_not_called()

	def test_posting_exception_is_reported_and_loop_continues(self):
		error = settlement.SettlementPostingError("payment boom", "payment")
		error.failure_recorded = True
		invoice_doc = invoice()
		row = order(
			docstatus=1,
			custom_postex_status="Delivered",
			custom_postex_settled_on="",
			custom_postex_payout_checked_on="",
		)
		fake = PollingFrappe(row, invoice_doc)
		guard = Guard()
		client = Mock()
		client.payment_status.return_value = {
			"settle": True,
			"settlementDate": "2026-12-01",
			"cpr1": "CPR-1",
		}
		with patch.object(settlement, "frappe", fake), patch.object(
			settlement, "get_account", return_value=FakeAccount()
		), patch.object(settlement, "AccountConfig", return_value=Config()), patch.object(
			settlement, "PostExClient", return_value=client
		), patch.object(settlement, "field_exists", return_value=False), patch.object(
			settlement, "tracking_conflict", return_value=None
		), patch("postex_integration.parcel_events.posting", return_value=guard), patch("postex_integration.parcel_events.record_tracking_evidence", return_value=None), patch.object(
			settlement, "settle_order", side_effect=error
		), patch.object(
			settlement, "bump_failures"
		) as bump, patch.object(settlement, "_mark_settled_on_order") as mark:
			result = settlement.reconcile_account(Config.name)
		self.assertEqual(result.get("settled", 0), 0)
		self.assertEqual(result["failed"][0]["error"], "payment boom")
		bump.assert_not_called()  # settle_order already recorded this failure
		mark.assert_not_called()

	def test_success_is_counted_once_after_settlement(self):
		invoice_doc = invoice()
		row = order(
			docstatus=1,
			custom_postex_status="Delivered",
			custom_postex_settled_on="",
			custom_postex_payout_checked_on="",
		)
		fake = PollingFrappe(row, invoice_doc)
		guard = Guard()
		client = Mock()
		client.payment_status.return_value = {
			"settle": True,
			"settlementDate": "2026-12-01",
			"cpr1": "CPR-1",
		}
		with patch.object(settlement, "frappe", fake), patch.object(
			settlement, "get_account", return_value=FakeAccount()
		), patch.object(settlement, "AccountConfig", return_value=Config()), patch.object(
			settlement, "PostExClient", return_value=client
		), patch.object(settlement, "field_exists", return_value=False), patch.object(
			settlement, "tracking_conflict", return_value=None
		), patch("postex_integration.parcel_events.posting", return_value=guard), patch("postex_integration.parcel_events.record_tracking_evidence", return_value=None), patch.object(
			settlement, "settle_order", return_value=invoice_doc
		) as settle, patch.object(
			settlement, "bump_failures"
		), patch.object(settlement, "_mark_settled_on_order"):
			result = settlement.reconcile_account(Config.name)
		self.assertEqual(result["settled"], 1)
		self.assertEqual(result.get("failed", []), [])
		self.assertEqual(guard.finished, 1)
		self.assertEqual(settle.call_count, 1)


if __name__ == "__main__":
	unittest.main()
