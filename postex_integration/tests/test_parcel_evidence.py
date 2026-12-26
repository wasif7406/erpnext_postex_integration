"""Read-only parcel accounting evidence regression tests."""

from __future__ import annotations

import types
import unittest
from collections.abc import Mapping
from unittest.mock import patch

from postex_integration import parcel_evidence as evidence
from postex_integration import replacements


ACC = "PEX-ACC-1"
COMPANY = "Test Co"
TRACKING = "12345"
REF = "ORD-1"
CUSTOMER = "CUST-1"


def config(**overrides):
	base = {
		"name": ACC,
		"company": COMPANY,
		"debtors": "Debtors - TC",
		"finance": "Postex Finance - TC",
		"delivery_charges": "Delivery Charges - TC",
		"tax_withheld": "PostEx Tax Withheld - TC",
		"unsettled_cod": "PostEx Unsettled COD - TC",
		"unaccounted": "PostEx Unaccounted Amount - TC",
		"withholding_percent": 4.0,
	}
	base.update(overrides)
	return types.SimpleNamespace(**base)


class Doc(dict):
	def __getattr__(self, key):
		try:
			return self[key]
		except KeyError as exc:
			raise AttributeError(key) from exc


def doc(**values):
	return Doc(values)


def row(**overrides):
	base = {
		"tracking": TRACKING,
		"ref": REF,
		"status": "Delivered",
		"cod": 1000.0,
		"fee": 100.0,
		"gst": 20.0,
		"itwh": 20.0,
		"stwh": 20.0,
		"upfront": 0.0,
		"reserve": 1000.0,
		"balance": 0.0,
		"cpr": "CPR-1",
		"cpr_date": "2026-12-01",
		"delivered_on": "2026-11-30",
	}
	base.update(overrides)
	return base


class FakeDB:
	"""The verifier may run read queries; any accounting write fails the test."""

	def __init__(self, fake):
		self.fake = fake
		self.sql_calls = []

	def __getattr__(self, name):
		if name in {"set_value", "commit", "rollback", "savepoint", "insert", "delete"}:
			raise AssertionError(f"parcel_evidence tried to write via db.{name}")
		raise AttributeError(name)

	def sql(self, query, params=None, as_dict=False):
		self.sql_calls.append((query, params, as_dict))
		text = " ".join(str(query).split())
		params = tuple(params or ())
		if "from `tabJournal Entry`" in text and "user_remark like" in text:
			if not params:
				return []
			company = params[0]
			patterns = []
			for value in params[1:]:
				text_value = str(value)
				patterns.append(text_value[1:-1] if text_value.startswith("%") and text_value.endswith("%") else text_value)
			rows = []
			for (doctype, _name), item in self.fake.docs.items():
				if doctype != "Journal Entry" or item.get("docstatus") != 1 or item.get("company") != company:
					continue
				remark = str(item.get("user_remark") or "")
				if any(pattern.lower() in remark.lower() for pattern in patterns):
					rows.append({"name": _name, "user_remark": remark})
			return rows
		return []


class FakeFrappe:
	def __init__(self, docs=None):
		self.docs = {}
		for item in docs or []:
			doctype = item["doctype"]
			self.docs[(doctype, item["name"])] = item
		self.db = FakeDB(self)
		self.sles = []

	def get_doc(self, doctype, name=None):
		if isinstance(doctype, Mapping):
			raise AssertionError("not expected")
		key = (doctype, name)
		if key not in self.docs:
			raise RuntimeError(f"{doctype} {name} not found")
		return self.docs[key]

	def get_all(self, doctype, filters=None, fields=None, limit=None, **kwargs):
		filters = filters or {}
		if doctype == "Payment Entry Reference":
			out = []
			for (doc_type, name), item in self.docs.items():
				if doc_type != "Payment Entry" or item.get("docstatus") == 2:
					continue
				for ref in item.get("references") or []:
					if all(ref.get(key) == value for key, value in filters.items()):
						out.append({"parent": name})
			return out
		if doctype == "Journal Entry Account":
			out = []
			for (doc_type, name), item in self.docs.items():
				if doc_type != "Journal Entry" or item.get("docstatus") == 2:
					continue
				for line in item.get("accounts") or []:
					if all(line.get(key) == value for key, value in filters.items()):
						out.append({"parent": name})
			return out
		if doctype == "Stock Ledger Entry":
			out = []
			for item in self.sles:
				if all(item.get(key) == value for key, value in filters.items()):
					out.append(item)
			return out
		if doctype in ("Sales Invoice Item", "Delivery Note Item"):
			return []
		return []


def base_docs():
	so = doc(
		doctype="Sales Order",
		name="SO-1",
		docstatus=1,
		company=COMPANY,
		custom_postex_account=ACC,
		custom_courier="PostEx",
		custom_postex_tracking_number=TRACKING,
		custom_postex_status="Delivered",
		po_no=REF,
		shopify_order_number=REF,
		customer=CUSTOMER,
		grand_total=1000.0,
		custom_postex_sales_invoice="SI-1",
		custom_postex_delivery_fee=100.0,
		custom_postex_delivery_tax=20.0,
		custom_postex_reversal_fee=0.0,
		custom_postex_reversal_tax=0.0,
		custom_postex_charges_entry="",
		custom_postex_payout_entry="",
		custom_postex_return_charges_entry="",
		custom_postex_delivery_note="",
		items=[
			doc(
				name="SOI-1",
				item_code="ITEM-1",
				qty=1,
				rate=1000.0,
				amount=1000.0,
				delivered_qty=0.0,
			)
		],
	)
	si = doc(
		doctype="Sales Invoice",
		name="SI-1",
		docstatus=1,
		company=COMPANY,
		custom_postex_account=ACC,
		custom_postex_tracking_number=TRACKING,
		custom_courier_payment_status="",
		customer=CUSTOMER,
		grand_total=1000.0,
		outstanding_amount=1000.0,
		is_return=0,
		update_stock=0,
		items=[
			doc(
				name="SII-1",
				item_code="ITEM-1",
				qty=1,
				amount=1000.0,
				rate=1000.0,
				sales_order="SO-1",
				so_detail="SOI-1",
				delivery_note="",
				warehouse="Stores - TC",
			)
		],
	)
	return [so, si]


def order_map(so):
	return types.SimpleNamespace(
		name=so["name"], custom_postex_sales_invoice=so.get("custom_postex_sales_invoice")
	)


def add_je(fake, name, fee=0.0, tax=0.0, debtor_credit=0.0, finance_credit=0.0,
		unsettled_credit=0.0, customer=CUSTOMER, invoice="SI-1", remark="", include_invoice_ref=True):
	accounts = []
	if fee:
		accounts.append(
			doc(account="Delivery Charges - TC", debit_in_account_currency=fee, credit_in_account_currency=0)
		)
	if tax:
		accounts.append(
			doc(account="PostEx Tax Withheld - TC", debit_in_account_currency=tax, credit_in_account_currency=0)
		)
	if debtor_credit:
		line = doc(
			account="Debtors - TC",
			debit_in_account_currency=0,
			credit_in_account_currency=debtor_credit,
		)
		if include_invoice_ref:
			line.update(
				party_type="Customer",
				party=customer,
				reference_type="Sales Invoice",
				reference_name=invoice,
			)
		accounts.append(line)
	if finance_credit:
		accounts.append(
			doc(account="Postex Finance - TC", debit_in_account_currency=0, credit_in_account_currency=finance_credit)
		)
	if unsettled_credit:
		accounts.append(
			doc(account="PostEx Unsettled COD - TC", debit_in_account_currency=0, credit_in_account_currency=unsettled_credit)
		)
	doc_value = doc(
		doctype="Journal Entry",
		name=name,
		docstatus=1,
		company=COMPANY,
		user_remark=remark,
		accounts=accounts,
	)
	fake.docs[("Journal Entry", name)] = doc_value
	return doc_value


def add_return_je(fake, name, amount, credit_account="Postex Finance - TC", remark=""):
	doc_value = doc(
		doctype="Journal Entry",
		name=name,
		docstatus=1,
		company=COMPANY,
		user_remark=remark,
		accounts=[
			doc(account="Delivery Charges - TC", debit_in_account_currency=amount, credit_in_account_currency=0),
			doc(account=credit_account, debit_in_account_currency=0, credit_in_account_currency=amount),
		],
	)
	fake.docs[("Journal Entry", name)] = doc_value
	return doc_value


def add_payment(fake, name="PE-1", allocated=840.0, paid=840.0, references=None, invoice="SI-1", **overrides):
	base = doc(
		doctype="Payment Entry",
		name=name,
		docstatus=1,
		company=COMPANY,
		payment_type="Receive",
		paid_from="Debtors - TC",
		paid_to="Postex Finance - TC",
		party_type="Customer",
		party=CUSTOMER,
		paid_amount=paid,
		references=references if references is not None else [
			doc(reference_doctype="Sales Invoice", reference_name=invoice, allocated_amount=allocated)
		],
	)
	base.update(overrides)
	fake.docs[("Payment Entry", name)] = base
	return base


def add_excluded_record(**overrides):
	base = {
		"status": "Excluded",
		"tracking": TRACKING,
		"event": "Delivery",
		"account": ACC,
		"company": COMPANY,
		"sales_order": "",
		"invoice": "",
		"reason": "Not our replacement",
		"evidence": [],
	}
	base.update(overrides)
	return base


class EvidenceCase(unittest.TestCase):
	def setUp(self):
		self.cfg = config()
		self.calls = {}

	def make_fake(self, extra_docs=None, sles=None):
		docs = base_docs() + list(extra_docs or [])
		fake = FakeFrappe(docs)
		fake.sles = list(sles or [])
		patches = [
			patch.object(evidence, "frappe", fake),
			patch.object(replacements, "frappe", fake),
			patch.object(replacements, "_fee_ledger_rows", self._fee_rows),
		]
		for item in patches:
			item.start()
			self.addCleanup(item.stop)
		self.fake = fake
		return fake

	def _fee_rows(self, *args, **kwargs):
		return self.calls.get("fee_rows", [])

	def verify(self, row_data=None, order=None, event="Delivery", record=None, fake=None):
		order = order if order is not None else (order_map(fake.docs[("Sales Order", "SO-1")]) if fake and ("Sales Order", "SO-1") in fake.docs else None)
		return evidence.verify(self.cfg, order, row_data or row(), event, record)


class TestDeliveryEvidence(EvidenceCase):
	def test_no_posting_is_new_and_reports_proposed_amounts(self):
		fake = self.make_fake()
		result = self.verify(fake=fake)
		self.assertEqual(result["state"], "new")
		self.assertEqual(result["outstanding"], 1000.0)
		self.assertEqual(result["missing_fee"], 120.0)
		self.assertEqual(result["missing_tax"], 40.0)
		self.assertEqual(result["sales_order"], "SO-1")
		self.assertEqual(result["invoice"], "SI-1")
		self.assertEqual(
			{(e["document_type"], e["document_name"], e["kind"], e["amount"]) for e in result["evidence"]},
			{
				("Sales Order", "SO-1", "sales_order", 1000.0),
				("Sales Invoice", "SI-1", "sales_invoice", 1000.0),
			},
		)
		self.assertFalse(fake.db.sql_calls and any("insert" in q.lower() or "update" in q.lower() for q, _, _ in fake.db.sql_calls))

	def test_paid_status_without_ledger_evidence_is_not_covered(self):
		fake = self.make_fake()
		fake.docs[("Sales Invoice", "SI-1")]["custom_courier_payment_status"] = "Paid"
		result = self.verify(fake=fake)
		self.assertEqual(result["state"], "new")
		self.assertEqual(result["missing_fee"], 120.0)
		self.assertEqual(result["missing_tax"], 40.0)

	def test_full_charge_and_fully_allocated_payout_cover_delivery(self):
		fake = self.make_fake()
		add_je(fake, "JE-1", fee=120.0, tax=40.0, debtor_credit=160.0)
		add_payment(fake, "PE-1", allocated=840.0, paid=840.0)
		fake.docs[("Sales Invoice", "SI-1")]["outstanding_amount"] = 0.0
		fake.docs[("Sales Order", "SO-1")]["custom_postex_charges_entry"] = "JE-1"
		fake.docs[("Sales Order", "SO-1")]["custom_postex_payout_entry"] = "PE-1"
		fake.docs[("Sales Invoice", "SI-1")]["custom_postex_charges_entry"] = "JE-1"
		fake.docs[("Sales Invoice", "SI-1")]["custom_postex_payout_entry"] = "PE-1"
		result = self.verify(fake=fake)
		self.assertEqual(result["state"], "covered", result["reason"])
		self.assertEqual(result["missing_fee"], 0.0)
		self.assertEqual(result["missing_tax"], 0.0)
		self.assertEqual(result["outstanding"], 0.0)
		kinds = {(e["kind"], e["amount"]) for e in result["evidence"]}
		self.assertIn(("delivery_charges", 120.0), kinds)
		self.assertIn(("tax_withheld", 40.0), kinds)
		self.assertIn(("payment", 840.0), kinds)

	def test_payment_entry_can_allocate_other_invoices_but_must_allocate_paid_amount(self):
		fake = self.make_fake()
		add_je(fake, "JE-1", fee=120.0, tax=40.0, debtor_credit=160.0)
		add_payment(
			fake,
			"PE-1",
			allocated=840.0,
			paid=1000.0,
			references=[
				doc(reference_doctype="Sales Invoice", reference_name="SI-1", allocated_amount=840.0),
				doc(reference_doctype="Sales Invoice", reference_name="SI-OTHER", allocated_amount=160.0),
			],
		)
		fake.docs[("Sales Invoice", "SI-1")]["outstanding_amount"] = 0.0
		result = self.verify(fake=fake)
		self.assertEqual(result["state"], "covered", result["reason"])
		self.assertIn(
			("Payment Entry", "PE-1", "payment", 840.0),
			{(e["document_type"], e["document_name"], e["kind"], e["amount"]) for e in result["evidence"]},
		)

	def test_payment_entry_missing_allocation_is_review(self):
		fake = self.make_fake()
		add_je(fake, "JE-1", fee=120.0, tax=40.0, debtor_credit=160.0)
		add_payment(
			fake,
			"PE-1",
			allocated=840.0,
			paid=840.0,
			references=[doc(reference_doctype="Sales Invoice", reference_name="SI-OTHER", allocated_amount=840.0)],
		)
		fake.docs[("Sales Order", "SO-1")]["custom_postex_payout_entry"] = "PE-1"
		fake.docs[("Sales Invoice", "SI-1")]["outstanding_amount"] = 0.0
		result = self.verify(fake=fake)
		self.assertEqual(result["state"], "review")
		self.assertIn("allocation", result["reason"].lower())

	def test_unallocated_part_of_payment_is_review(self):
		fake = self.make_fake()
		add_je(fake, "JE-1", fee=120.0, tax=40.0, debtor_credit=160.0)
		add_payment(fake, "PE-1", allocated=840.0, paid=1000.0)
		fake.docs[("Sales Invoice", "SI-1")]["outstanding_amount"] = 0.0
		result = self.verify(fake=fake)
		self.assertEqual(result["state"], "review")
		self.assertIn("paid amount", result["reason"].lower())

	def test_partial_payout_is_review_never_new(self):
		fake = self.make_fake()
		add_je(fake, "JE-1", fee=120.0, tax=40.0, debtor_credit=160.0)
		add_payment(fake, "PE-1", allocated=500.0, paid=500.0)
		fake.docs[("Sales Invoice", "SI-1")]["outstanding_amount"] = 340.0
		result = self.verify(fake=fake)
		self.assertEqual(result["state"], "review")
		self.assertIn("partial", result["reason"].lower())

	def test_missing_tax_with_valid_payout_can_complete_only_if_it_clears_balance(self):
		fake = self.make_fake()
		add_je(fake, "JE-1", fee=120.0, tax=0.0, debtor_credit=120.0)
		add_payment(fake, "PE-1", allocated=840.0, paid=840.0)
		fake.docs[("Sales Invoice", "SI-1")]["outstanding_amount"] = 40.0
		result = self.verify(fake=fake)
		self.assertEqual(result["state"], "new", result["reason"])
		self.assertEqual(result["missing_fee"], 0.0)
		self.assertEqual(result["missing_tax"], 40.0)
		self.assertEqual(result["outstanding"], 40.0)

	def test_full_charges_without_payout_is_safe_new(self):
		fake = self.make_fake()
		add_je(fake, "JE-1", fee=120.0, tax=40.0, debtor_credit=160.0)
		fake.docs[("Sales Invoice", "SI-1")]["outstanding_amount"] = 840.0
		result = self.verify(fake=fake)
		self.assertEqual(result["state"], "new", result["reason"])
		self.assertEqual(result["missing_fee"], 0.0)
		self.assertEqual(result["missing_tax"], 0.0)
		self.assertEqual(result["outstanding"], 840.0)

	def test_closed_invoice_without_explained_closure_does_not_repost_charges(self):
		fake = self.make_fake()
		fake.docs[("Sales Invoice", "SI-1")]["outstanding_amount"] = 0.0
		result = self.verify(fake=fake)
		self.assertEqual(result["state"], "review")
		self.assertIn("already closed", result["reason"].lower())

	def test_closed_invoice_with_full_charges_but_no_payout_evidence_is_review(self):
		fake = self.make_fake()
		add_je(fake, "JE-1", fee=120.0, tax=40.0, debtor_credit=160.0)
		fake.docs[("Sales Invoice", "SI-1")]["outstanding_amount"] = 0.0
		fake.docs[("Sales Invoice", "SI-1")]["custom_courier_payment_status"] = "Paid"
		result = self.verify(fake=fake)
		self.assertEqual(result["state"], "review")
		self.assertIn("closed", result["reason"].lower())

	def test_charges_alone_may_close_invoice_when_no_payout_is_expected(self):
		fake = self.make_fake()
		so = fake.docs[("Sales Order", "SO-1")]
		si = fake.docs[("Sales Invoice", "SI-1")]
		so["grand_total"] = 100.0
		si["grand_total"] = 100.0
		# Expected fee 120 + withholding 40 = 160 against a 100 invoice.
		# Charges credit all 100 of Debtors; the 60 excess goes to Finance.
		add_je(fake, "JE-1", fee=120.0, tax=40.0, debtor_credit=100.0, finance_credit=60.0)
		si["outstanding_amount"] = 0.0
		result = self.verify(row_data=row(cod=100.0), fake=fake)
		self.assertEqual(result["state"], "covered", result["reason"])

	def test_invoice_total_must_match_sales_order_and_csv_cod(self):
		fake = self.make_fake()
		fake.docs[("Sales Invoice", "SI-1")]["grand_total"] = 1010.0
		result = self.verify(fake=fake)
		self.assertEqual(result["state"], "review")
		self.assertIn("total", result["reason"].lower())

	def test_overbooked_charge_and_wrong_classification_are_review(self):
		fake = self.make_fake()
		add_je(fake, "JE-1", fee=130.0, tax=40.0, debtor_credit=170.0)
		result = self.verify(fake=fake)
		self.assertEqual(result["state"], "review")
		self.assertIn("exceed", result["reason"].lower())

		fake2 = self.make_fake()
		bad = add_je(fake2, "JE-BAD", fee=120.0, tax=40.0, debtor_credit=0.0, finance_credit=160.0)
		bad["user_remark"] = "PostEx delivery charges + 4% tax withheld REF-1 / SI-1"
		result2 = self.verify(fake=fake2)
		self.assertEqual(result2["state"], "review")

	def test_debtors_credit_without_invoice_allocation_is_review(self):
		fake = self.make_fake()
		add_je(
			fake,
			"JE-1",
			fee=120.0,
			tax=40.0,
			debtor_credit=160.0,
			include_invoice_ref=False,
			remark="PostEx delivery charges REF-1 / SI-1",
		)
		result = self.verify(fake=fake)
		self.assertEqual(result["state"], "review")
		self.assertIn("debtors", result["reason"].lower())

	def test_unknown_api_values_are_derived_or_reviewed_never_assumed_zero(self):
		fake = self.make_fake()
		unknown = row()
		for key in ("fee", "gst", "itwh", "stwh"):
			unknown.pop(key)
		result = self.verify(row_data=unknown, fake=fake)
		self.assertEqual(result["state"], "new", result["reason"])
		self.assertEqual(result["missing_fee"], 120.0)
		self.assertEqual(result["missing_tax"], 40.0)

		partial = row()
		partial.pop("gst")
		result2 = self.verify(row_data=partial, fake=fake)
		self.assertEqual(result2["state"], "review")
		self.assertIn("gst", result2["reason"].lower())

	def test_row_cod_must_match_sales_order_total(self):
		fake = self.make_fake()
		result = self.verify(row_data=row(cod=999.0), fake=fake)
		self.assertEqual(result["state"], "review")
		self.assertIn("cod", result["reason"].lower())

	def test_company_or_account_mismatch_is_review(self):
		fake = self.make_fake()
		fake.docs[("Sales Invoice", "SI-1")]["company"] = "Other Co"
		result = self.verify(fake=fake)
		self.assertEqual(result["state"], "review")
		self.assertIn("company", result["reason"].lower())

		fake2 = self.make_fake()
		fake2.docs[("Sales Order", "SO-1")]["custom_postex_account"] = "OTHER-ACC"
		result2 = self.verify(fake=fake2)
		self.assertEqual(result2["state"], "review")
		self.assertIn("account", result2["reason"].lower())


	def test_accounting_read_failure_is_review_not_new(self):
		fake = self.make_fake()
		with patch.object(evidence, "_journal_names_referencing", side_effect=evidence.EvidenceError("database read failed")):
			result = self.verify(fake=fake)
		self.assertEqual(result["state"], "review")
		self.assertIn("database read failed", result["reason"])


class TestReturnEvidence(EvidenceCase):
	def return_row(self, **overrides):
		values = row(status="Return", fee=110.0, gst=20.0)
		values.update(overrides)
		return values

	def test_return_without_cost_entry_is_new_for_full_return_fee(self):
		fake = self.make_fake()
		result = self.verify(row_data=self.return_row(), event="Return", fake=fake)
		self.assertEqual(result["state"], "new", result["reason"])
		self.assertEqual(result["missing_fee"], 130.0)
		self.assertEqual(result["missing_tax"], 0.0)
		self.assertIsNone(result["outstanding"])

	def test_valid_return_cost_entry_covers(self):
		fake = self.make_fake()
		add_return_je(fake, "JE-RET", 130.0, remark=f"Return courier cost {REF} / {TRACKING}")
		result = self.verify(row_data=self.return_row(), event="Return", fake=fake)
		self.assertEqual(result["state"], "covered", result["reason"])
		self.assertEqual(result["missing_fee"], 0.0)
		self.assertIn(
			("Journal Entry", "JE-RET", "return_cost", 130.0),
			{(e["document_type"], e["document_name"], e["kind"], e["amount"]) for e in result["evidence"]},
		)

	def test_return_je_debiting_unexpected_account_is_review(self):
		fake = self.make_fake()
		doc_value = add_return_je(fake, "JE-RET", 130.0, remark=f"Return courier cost {REF} / {TRACKING}")
		doc_value["accounts"].append(
			doc(account="Suspense - TC", debit_in_account_currency=1.0, credit_in_account_currency=0)
		)
		result = self.verify(row_data=self.return_row(), event="Return", fake=fake)
		self.assertEqual(result["state"], "review")

	def test_return_without_sales_order_cannot_be_new_but_historical_allocation_can_cover(self):
		fake = self.make_fake()
		add_return_je(
			fake,
			"JE-HIST",
			500.0,
			credit_account="PostEx Unaccounted Amount - TC",
			remark="Historical return fee lump",
		)
		no_order = evidence.verify(self.cfg, None, self.return_row(), "Return")
		self.assertEqual(no_order["state"], "review")

		record = {
			"status": "Historical",
			"tracking": TRACKING,
			"event": "Return",
			"account": ACC,
			"company": COMPANY,
			"sales_order": "",
			"invoice": "",
			"evidence": [{"document_type": "Journal Entry", "document_name": "JE-HIST", "kind": "return_cost", "amount": 130.0}],
		}
		result = evidence.verify(self.cfg, None, self.return_row(), "Return", record=record)
		self.assertEqual(result["state"], "covered", result["reason"])
		self.assertEqual(result["sales_order"], "")
		self.assertEqual(result["missing_fee"], 0.0)
		self.assertEqual(result["evidence"], [{"document_type": "Journal Entry", "document_name": "JE-HIST", "kind": "return_cost", "amount": 130.0}])

	def test_historical_allocation_above_pool_or_below_expected_is_review(self):
		fake = self.make_fake()
		add_return_je(fake, "JE-HIST", 100.0, credit_account="PostEx Unaccounted Amount - TC")
		record = {
			"status": "Historical", "tracking": TRACKING, "event": "Return",
			"account": ACC, "company": COMPANY, "sales_order": "", "invoice": "",
			"evidence": [{"document_type": "Journal Entry", "document_name": "JE-HIST", "kind": "return_cost", "amount": 101.0}],
		}
		result = evidence.verify(self.cfg, None, self.return_row(), "Return", record=record)
		self.assertEqual(result["state"], "review")
		self.assertIn("pool", result["reason"].lower())
		record["evidence"][0]["amount"] = 99.0
		result2 = evidence.verify(self.cfg, None, self.return_row(), "Return", record=record)
		self.assertEqual(result2["state"], "review")
		self.assertIn("expected", result2["reason"].lower())

	def test_historical_return_company_owner_and_identity_are_checked(self):
		fake = self.make_fake()
		add_return_je(fake, "JE-HIST", 130.0, credit_account="PostEx Unaccounted Amount - TC")
		record = {
			"status": "Historical", "tracking": TRACKING, "event": "Return",
			"account": ACC, "company": COMPANY, "sales_order": "", "invoice": "",
			"evidence": [{"document_type": "Journal Entry", "document_name": "JE-HIST", "kind": "return_cost", "amount": 130.0}],
		}
		for field, value in (("tracking", "99999"), ("account", "OTHER"), ("company", "Other Co"), ("event", "Delivery")):
			bad = dict(record)
			bad[field] = value
			result = evidence.verify(self.cfg, None, self.return_row(), "Return", record=bad)
			self.assertEqual(result["state"], "review", field)
		fake.docs[("Journal Entry", "JE-HIST")]["company"] = "Other Co"
		result = evidence.verify(self.cfg, None, self.return_row(), "Return", record=record)
		self.assertEqual(result["state"], "review")
		self.assertIn("company", result["reason"].lower())

	def test_historical_return_requires_return_cost_evidence(self):
		self.make_fake()
		record = {
			"status": "Historical", "tracking": TRACKING, "event": "Return",
			"account": ACC, "company": COMPANY, "sales_order": "", "invoice": "", "evidence": [],
		}
		result = evidence.verify(self.cfg, None, self.return_row(), "Return", record=record)
		self.assertEqual(result["state"], "review")
		bad = dict(record)
		bad["evidence"] = [{"document_type": "Sales Order", "document_name": "SO-X", "kind": "sales_order", "amount": 0.0}]
		result = evidence.verify(self.cfg, None, self.return_row(), "Return", record=bad)
		self.assertEqual(result["state"], "review")


class TestReplacementEvidence(EvidenceCase):
	def setUp(self):
		super().setUp()
		self.calls["fee_rows"] = []

	def replacement_docs(self, fee_total=120.0):
		so = doc(
			doctype="Sales Order", name="SO-R", docstatus=1, company=COMPANY,
			custom_postex_account=ACC, custom_courier="PostEx",
			custom_postex_tracking_number=TRACKING, custom_postex_status="Delivered",
			po_no=REF, shopify_order_number=REF, customer=CUSTOMER,
			grand_total=0.0, net_total=0.0, per_delivered=100.0,
			custom_postex_delivery_fee=100.0, custom_postex_delivery_tax=20.0,
			custom_postex_charges_entry="",
			custom_postex_sales_invoice="SI-R", custom_postex_delivery_note="",
			items=[doc(name="SOI-R", item_code="ITEM-1", qty=2.0, rate=0.0, amount=0.0, delivered_qty=2.0)],
		)
		si = doc(
			doctype="Sales Invoice", name="SI-R", docstatus=1, company=COMPANY,
			custom_postex_account=ACC, custom_postex_tracking_number=TRACKING,
			customer=CUSTOMER, grand_total=0.0, net_total=0.0, outstanding_amount=0.0,
			is_return=0, update_stock=1, custom_postex_charges_entry="",
			items=[
				doc(name="SII-R", item_code="ITEM-1", qty=2.0, amount=0.0, rate=0.0,
					sales_order="SO-R", so_detail="SOI-R", warehouse="Stores - TC", delivery_note="")
			],
		)
		return [so, si], [{"voucher_type": "Sales Invoice", "voucher_no": "SI-R", "item_code": "ITEM-1", "warehouse": "Stores - TC", "actual_qty": -2.0, "is_cancelled": 0}]

	def fee_rows(self, name="JE-FEE", amount=120.0, credit_account="Postex Finance - TC"):
		return [
			{"entry": name, "account": "Delivery Charges - TC", "debit": amount, "credit": 0.0},
			{"entry": name, "account": credit_account, "debit": 0.0, "credit": amount},
		]

	def test_replacement_without_order_is_safe_new(self):
		self.make_fake()
		result = evidence.verify(self.cfg, None, row(cod=0.0), "Replacement")
		self.assertEqual(result["state"], "new")
		self.assertEqual(result["missing_fee"], 120.0)
		self.assertEqual(result["missing_tax"], 0.0)
		self.assertEqual(result["evidence"], [])

	def test_replacement_requires_zero_cod_row(self):
		self.make_fake()
		result = evidence.verify(self.cfg, None, row(cod=10.0), "Replacement")
		self.assertEqual(result["state"], "review")
		self.assertIn("zero-cod", result["reason"].lower())

	def test_missing_replacement_stock_or_order_link_is_review(self):
		self.make_fake()
		docs, sles = self.replacement_docs()
		fake = FakeFrappe(docs)
		with patch.object(evidence, "frappe", fake), patch.object(replacements, "frappe", fake), patch.object(replacements, "_fee_ledger_rows", self._fee_rows):
			so = docs[0]
			result = evidence.verify(self.cfg, types.SimpleNamespace(name="SO-R"), row(cod=0.0), "Replacement")
			self.assertEqual(result["state"], "review")
			self.assertIn("stock", result["reason"].lower())
			# A Delivery Note in addition to the stock-updating invoice is ambiguous.
			fake2 = FakeFrappe(docs)
			fake2.docs[("Sales Order", "SO-R")]["custom_postex_delivery_note"] = "DN-1"
			fake2.docs[("Delivery Note Item", "x")] = doc(doctype="Delivery Note Item", name="x")
			with patch.object(evidence, "frappe", fake2), patch.object(replacements, "frappe", fake2), patch.object(replacements, "_fee_ledger_rows", self._fee_rows):
				result2 = evidence.verify(self.cfg, types.SimpleNamespace(name="SO-R"), row(cod=0.0), "Replacement")
				self.assertEqual(result2["state"], "review")

	def test_full_replacement_order_stock_and_ledger_fee_cover(self):
		docs, sles = self.replacement_docs()
		# Base delivery documents are not used here.
		fake = FakeFrappe(docs)
		fake.sles = sles
		with patch.object(evidence, "frappe", fake), patch.object(replacements, "frappe", fake), patch.object(replacements, "_fee_ledger_rows", self._fee_rows):
			self.calls["fee_rows"] = self.fee_rows()
			result = evidence.verify(self.cfg, types.SimpleNamespace(name="SO-R"), row(cod=0.0), "Replacement")
		self.assertEqual(result["state"], "covered", result["reason"])
		self.assertEqual(result["missing_fee"], 0.0)
		self.assertEqual(result["missing_tax"], 0.0)
		self.assertEqual(result["outstanding"], 0.0)
		kinds = {(e["kind"], e["document_name"], e["amount"]) for e in result["evidence"]}
		self.assertIn(("replacement_fee", "JE-FEE", 120.0), kinds)
		self.assertIn(("sales_invoice", "SI-R", 0.0), kinds)

	def test_partial_replacement_fee_is_new_for_shortfall(self):
		docs, sles = self.replacement_docs()
		fake = FakeFrappe(docs)
		fake.sles = sles
		with patch.object(evidence, "frappe", fake), patch.object(replacements, "frappe", fake), patch.object(replacements, "_fee_ledger_rows", self._fee_rows):
			self.calls["fee_rows"] = self.fee_rows("JE-FEE", 50.0)
			result = evidence.verify(self.cfg, types.SimpleNamespace(name="SO-R"), row(cod=0.0), "Replacement")
		self.assertEqual(result["state"], "new", result["reason"])
		self.assertEqual(result["missing_fee"], 70.0)
		self.assertEqual(result["missing_tax"], 0.0)
		self.assertIn(("replacement_fee", "JE-FEE", 50.0), {(e["kind"], e["document_name"], e["amount"]) for e in result["evidence"]})

	def test_wrong_fee_ledger_classification_is_review(self):
		docs, sles = self.replacement_docs()
		fake = FakeFrappe(docs)
		fake.sles = sles
		with patch.object(evidence, "frappe", fake), patch.object(replacements, "frappe", fake), patch.object(replacements, "_fee_ledger_rows", self._fee_rows):
			self.calls["fee_rows"] = self.fee_rows(credit_account="PostEx Unsettled COD - TC")
			result = evidence.verify(self.cfg, types.SimpleNamespace(name="SO-R"), row(cod=0.0), "Replacement")
		self.assertEqual(result["state"], "review")

	def test_unresolved_restored_replacement_with_no_evidence_rechecks_new(self):
		self.make_fake()
		record = {
			"status": "Unresolved", "tracking": TRACKING, "event": "Replacement",
			"account": ACC, "company": COMPANY, "sales_order": "", "invoice": "", "evidence": [],
		}
		result = evidence.verify(self.cfg, None, row(cod=0.0), "Replacement", record=record)
		self.assertEqual(result["state"], "new")
		# Other events and non-empty claims remain blocked.
		for event in ("Delivery", "Return"):
			bad = dict(record, event=event)
			result_bad = evidence.verify(self.cfg, None, row(status="Return" if event == "Return" else "Delivered"), event, record=bad)
			self.assertEqual(result_bad["state"], "review", event)
		delivery_record = dict(record, event="Delivery", sales_order="SO-1", invoice="SI-1")
		result_delivery = evidence.verify(self.cfg, types.SimpleNamespace(name="SO-1"), row(), "Delivery", record=delivery_record)
		self.assertEqual(result_delivery["state"], "review")

	def test_unresolved_restored_replacement_with_order_rechecks_missing_fee_new(self):
		docs, sles = self.replacement_docs()
		fake = FakeFrappe(docs)
		fake.sles = sles
		with patch.object(evidence, "frappe", fake), patch.object(replacements, "frappe", fake), patch.object(replacements, "_fee_ledger_rows", self._fee_rows):
			self.calls["fee_rows"] = []
			record = {
				"status": "Unresolved", "tracking": TRACKING, "event": "Replacement",
				"account": ACC, "company": COMPANY, "sales_order": "SO-R", "invoice": "SI-R", "evidence": [],
			}
			result = evidence.verify(self.cfg, types.SimpleNamespace(name="SO-R"), row(cod=0.0), "Replacement", record=record)
		self.assertEqual(result["state"], "new", result["reason"])
		self.assertEqual(result["missing_fee"], 120.0)
		self.assertEqual(result["outstanding"], 0.0)


class TestRecordIdentityAndEvidence(EvidenceCase):
	def test_excluded_cannot_override_different_identities(self):
		self.make_fake()
		order = types.SimpleNamespace(name="SO-1")
		result = evidence.verify(self.cfg, order, row(), "Delivery", record=add_excluded_record(sales_order="SO-1"))
		self.assertEqual(result["state"], "covered")
		self.assertIn("Excluded", result["reason"])
		bad_fields = [
			("tracking", "99999"),
			("account", "OTHER"),
			("company", "Other Co"),
			("event", "Return"),
		]
		for field, value in bad_fields:
			bad = add_excluded_record(sales_order="SO-1")
			bad[field] = value
			res = evidence.verify(self.cfg, order, row(), "Delivery", record=bad)
			self.assertEqual(res["state"], "review", field)
		for overrides in (
			{"sales_order": "SO-2"},
			{"invoice": "SI-OTHER"},
		):
			kwargs = dict(sales_order="SO-1")
			kwargs.update(overrides)
			bad = add_excluded_record(**kwargs)
			res = evidence.verify(self.cfg, order, row(), "Delivery", record=bad)
			self.assertEqual(res["state"], "review", overrides)

	def test_posted_record_with_tampered_or_missing_evidence_is_review(self):
		fake = self.make_fake()
		add_je(fake, "JE-1", fee=120.0, tax=40.0, debtor_credit=160.0)
		add_payment(fake, "PE-1", allocated=840.0, paid=840.0)
		fake.docs[("Sales Invoice", "SI-1")]["outstanding_amount"] = 0.0
		first = self.verify(fake=fake)
		self.assertEqual(first["state"], "covered", first["reason"])
		record = {
			"status": "Posted", "tracking": TRACKING, "event": "Delivery",
			"account": ACC, "company": COMPANY, "sales_order": "SO-1", "invoice": "SI-1",
			"evidence": list(first["evidence"]),
		}
		again = evidence.verify(self.cfg, types.SimpleNamespace(name="SO-1"), row(), "Delivery", record=record)
		self.assertEqual(again["state"], "covered", again["reason"])
		tampered = dict(record, evidence=[dict(item) for item in record["evidence"]])
		tampered["evidence"][0]["amount"] += 1.0
		bad_amount = evidence.verify(self.cfg, types.SimpleNamespace(name="SO-1"), row(), "Delivery", record=tampered)
		self.assertEqual(bad_amount["state"], "review")
		missing = dict(record, evidence=[{"document_type": "Journal Entry", "document_name": "JE-MISSING", "kind": "delivery_charges", "amount": 120.0}])
		bad_doc = evidence.verify(self.cfg, types.SimpleNamespace(name="SO-1"), row(), "Delivery", record=missing)
		self.assertEqual(bad_doc["state"], "review")
		empty = dict(record, evidence=[])
		no_evidence = evidence.verify(self.cfg, types.SimpleNamespace(name="SO-1"), row(), "Delivery", record=empty)
		self.assertEqual(no_evidence["state"], "review")

	def test_posted_record_claiming_delivery_that_is_not_booked_is_review(self):
		self.make_fake()
		record = {
			"status": "Posted", "tracking": TRACKING, "event": "Delivery",
			"account": ACC, "company": COMPANY, "sales_order": "SO-1", "invoice": "SI-1",
			"evidence": [{"document_type": "Sales Order", "document_name": "SO-1", "kind": "sales_order", "amount": 1000.0}],
		}
		result = evidence.verify(self.cfg, types.SimpleNamespace(name="SO-1"), row(), "Delivery", record=record)
		self.assertEqual(result["state"], "review")

	def test_record_evidence_amount_and_document_type_are_exact(self):
		self.make_fake()
		record = {
			"status": "Historical", "tracking": TRACKING, "event": "Return",
			"account": ACC, "company": COMPANY, "sales_order": "", "invoice": "",
			"evidence": [{"document_type": "Sales Invoice", "document_name": "SI-1", "kind": "return_cost", "amount": 130.0}],
		}
		result = evidence.verify(self.cfg, None, row(status="Return", fee=110.0, gst=20.0), "Return", record=record)
		self.assertEqual(result["state"], "review")
		self.assertIn("Journal Entry", result["reason"])

	def test_unknown_record_status_is_review(self):
		self.make_fake()
		record = add_excluded_record(status="Bogus")
		result = evidence.verify(self.cfg, types.SimpleNamespace(name="SO-1"), row(), "Delivery", record=record)
		self.assertEqual(result["state"], "review")
		self.assertIn("status", result["reason"].lower())


class TestReadOnlyAndBoundaries(unittest.TestCase):
	def test_remark_tokens_respect_identifier_and_decimal_boundaries(self):
		self.assertTrue(evidence._remark_mentions("Return ORD-1 / 12345", ["ORD-1"]))
		self.assertTrue(evidence._remark_mentions("tracking 12345, fee 100", ["12345"]))
		self.assertFalse(evidence._remark_mentions("Return ORD-10 / 123450", ["ORD-1"]))
		self.assertFalse(evidence._remark_mentions("amount 12345.50 fee", ["12345"]))
		self.assertFalse(evidence._remark_mentions("X-ORD-1", ["ORD-1"]))
		self.assertFalse(evidence._remark_mentions("ORD-1.5", ["ORD-1"]))

	def test_get_does_not_use_second_positional_default_on_documents(self):
		class DocumentLike:
			def get(self, key, filters=None):
				if key == "status":
					return "Delivered"
				return None

			@property
			def field(self):
				return "attribute-value"

		doc_value = DocumentLike()
		self.assertEqual(evidence._get(doc_value, "status"), "Delivered")
		self.assertEqual(evidence._get(doc_value, "field"), "attribute-value")
		self.assertIsNone(evidence._get(doc_value, "missing"))

	def test_module_reads_only_no_write_calls(self):
		import inspect
		source = inspect.getsource(evidence)
		for token in ("frappe.db.set_value", "frappe.db.commit", "frappe.db.sql(\n\t\t\tinsert", ".insert(", ".save(", "frappe.db.delete"):
			self.assertNotIn(token, source)


if __name__ == "__main__":
	unittest.main()
