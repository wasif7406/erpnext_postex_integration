"""Tests for the Desk schema and server-side audit protection of settlement uploads."""

import copy
import json
import shutil
import subprocess
import sys
import types
import unittest
from pathlib import Path

import frappe

if not hasattr(frappe, "model"):
	frappe.model = types.ModuleType("frappe.model")
	document = types.ModuleType("frappe.model.document")

	class Document:
		pass

	document.Document = Document
	frappe.model.document = document
	sys.modules["frappe.model"] = frappe.model
	sys.modules["frappe.model.document"] = document

from postex_integration.postex_integration.doctype.postex_settlement_upload.postex_settlement_upload import (  # noqa: E402
	PostExSettlementUpload,
)
from postex_integration.upload_review import RECONCILING  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
DOCTYPE = ROOT / "postex_integration" / "postex_integration" / "doctype"


class Row(dict):
	def set(self, key, value):
		self[key] = value


class FakeDoc(dict):
	def __init__(self, **values):
		super().__init__(**values)
		self.before = None
		self.flags = {}

	def __getattr__(self, key):
		try:
			return self[key]
		except KeyError as exc:
			raise AttributeError(key) from exc

	def __setattr__(self, key, value):
		if key in ("before", "flags"):
			object.__setattr__(self, key, value)
		else:
			self[key] = value

	def get(self, key, default=None):
		return super().get(key, default)

	def set(self, key, value):
		self[key] = value

	def append(self, fieldname, values):
		self.setdefault(fieldname, []).append(Row(values))

	def get_doc_before_save(self):
		return self.before


class Upload(FakeDoc, PostExSettlementUpload):
	pass


def review(**values):
	defaults = {
		"tracking": "1001",
		"ref": "REF-1",
		"sales_order": "SO-1",
		"fee": 179.4,
		"customer_name": "Customer One",
		"invoice": "SI-1",
		"fee_entry": "JE-1",
		"notes": "Checked",
		"decision": "Add",
		"reason": "",
		"customer": "",
		"item_code": "",
		"qty": 0,
		"warehouse": "",
	}
	defaults.update(values)
	return Row(defaults)


def upload(status="Checked", **values):
	base = {
		"account": "PEX-1",
		"settlement_file": "/private/files/a.csv",
		"from_date": None,
		"allow_full_history": 0,
		"wallet_credits": "",
		"status": status,
		"summary": "189 rows",
		"outcome_summary": "Already reconciled: 184",
		"cpr_summary": "CPR: 100",
		"checked_actions": '[{"tracking":"1001","decision":"Add"}]',
		"wallet_difference_count": 1,
		"rows": 189,
		"settled": 0,
		"already_paid": 115,
		"return_charges": 0,
		"return_already_booked": 61,
		"nothing_due": 5,
		"unpaid": 0,
		"partial_count": 0,
		"check_digest": "digest",
		"checked_on": "2026-12-26 10:00:00",
		"applied_on": None,
		"zero_review": [review()],
		"parcel_outcomes": [
			{
				"tracking": "1001",
				"event": "Return",
				"order_ref": "REF-1",
				"outcome": "already_reconciled",
				"reason": "existing return cost",
				"amount": 179.4,
				"record": "PSR-1",
			}
		],
		"exceptions": [{"result": "No Invoice", "detail": "missing"}],
		"booked": [{"kind": "Payment", "document_type": "Payment Entry", "document_name": "PE-1"}],
	}
	base.update(values)
	doc = Upload(**base)
	before = FakeDoc(**copy.deepcopy(base))
	doc.before = before
	return doc, before


class TestSchema(unittest.TestCase):
	def test_parent_outcomes_and_hidden_snapshot(self):
		doc = json.loads((DOCTYPE / "postex_settlement_upload" / "postex_settlement_upload.json").read_text())
		fields = {field["fieldname"]: field for field in doc["fields"]}
		self.assertEqual(fields["parcel_outcomes"]["fieldtype"], "Table")
		self.assertEqual(fields["parcel_outcomes"]["options"], "PostEx Settlement Outcome")
		self.assertEqual(fields["parcel_outcomes"]["read_only"], 1)
		self.assertEqual(fields["checked_actions"]["fieldtype"], "Long Text")
		self.assertEqual(fields["checked_actions"]["hidden"], 1)
		self.assertEqual(fields["checked_actions"]["read_only"], 1)
		self.assertNotIn("reqd", fields["from_date"])
		self.assertEqual(fields["allow_full_history"]["hidden"], 1)
		self.assertEqual(fields["allow_full_history"]["read_only"], 1)

	def test_outcome_schema_and_exclude_reason(self):
		outcome = json.loads((DOCTYPE / "postex_settlement_outcome" / "postex_settlement_outcome.json").read_text())
		self.assertEqual(
			outcome["field_order"],
			["tracking", "event", "order_ref", "outcome", "reason", "amount", "record"],
		)
		self.assertTrue(all(field.get("read_only") for field in outcome["fields"]))
		record = next(field for field in outcome["fields"] if field["fieldname"] == "record")
		self.assertEqual(record["options"], "PostEx Settlement Record")
		child = json.loads((DOCTYPE / "postex_zero_cod_review" / "postex_zero_cod_review.json").read_text())
		fields = {field["fieldname"]: field for field in child["fields"]}
		self.assertEqual(fields["decision"]["options"], "\nAdd\nSkip\nExclude")
		self.assertIn("reason", child["field_order"])
		self.assertEqual(fields["reason"]["depends_on"], "eval:doc.decision == 'Exclude'")


class TestValidation(unittest.TestCase):
	def test_checked_save_keeps_audit_fields_and_accepts_decision(self):
		doc, before = upload()
		doc.zero_review[0].set("decision", "Skip")
		doc.parcel_outcomes = []
		doc.checked_actions = "[]"
		doc.summary = "tampered"
		doc.rows = 0
		doc.validate()
		self.assertEqual(doc.summary, before.summary)
		self.assertEqual(doc.rows, 189)
		self.assertEqual(doc.checked_actions, before.checked_actions)
		self.assertEqual(doc.parcel_outcomes[0]["record"], "PSR-1")
		self.assertEqual(doc.zero_review[0]["decision"], "Skip")
		self.assertEqual(doc.status, "Checked")

	def test_exclude_requires_reason_and_empty_reason_is_cleared(self):
		doc, _ = upload()
		doc.zero_review[0].update(decision="Exclude", reason="  customer refused replacement ")
		doc.validate()
		self.assertEqual(doc.zero_review[0]["reason"], "customer refused replacement")

		doc, _ = upload()
		doc.zero_review[0].update(decision="Exclude", reason="   ")
		with self.assertRaisesRegex(ValueError, "reason is required"):
			doc.validate()

		doc, _ = upload()
		doc.zero_review[0].update(decision="Add", reason="stale")
		doc.validate()
		self.assertEqual(doc.zero_review[0]["reason"], "")

	def test_read_only_review_fields_are_restored(self):
		doc, _ = upload()
		doc.zero_review[0].update(fee=1, customer_name="Fake", invoice="BAD", fee_entry="BAD", notes="fake")
		doc.validate()
		row = doc.zero_review[0]
		self.assertEqual(row["fee"], 179.4)
		self.assertEqual(row["customer_name"], "Customer One")
		self.assertEqual(row["invoice"], "SI-1")
		self.assertEqual(row["fee_entry"], "JE-1")
		self.assertEqual(row["notes"], "Checked")

	def test_non_checked_rows_cannot_change(self):
		doc, _ = upload(status="Failed")
		doc.zero_review[0].update(decision="Skip", reason="nope")
		doc.validate()
		self.assertEqual(doc.zero_review[0]["decision"], "Add")
		self.assertEqual(doc.zero_review[0]["reason"], "")
		self.assertEqual(doc.status, "Failed")

	def test_review_structure_cannot_change(self):
		doc, _ = upload()
		doc.zero_review.append(review(tracking="9999"))
		with self.assertRaisesRegex(ValueError, "Review rows changed"):
			doc.validate()

	def test_input_change_resets_all_derived_state(self):
		doc, before = upload()
		doc.settlement_file = "/private/files/b.csv"
		doc.validate()
		self.assertEqual(doc.status, "Draft")
		for field in ("checked_on", "applied_on", "check_digest", "summary", "outcome_summary", "cpr_summary", "checked_actions"):
			self.assertIsNone(doc.get(field), field)
		for field in ("zero_review", "parcel_outcomes", "exceptions", "booked"):
			self.assertEqual(doc.get(field), [], field)
		for field in ("rows", "settled", "already_paid", "return_charges", "return_already_booked", "nothing_due", "unpaid", "partial_count", "wallet_difference_count"):
			self.assertEqual(doc.get(field), 0, field)
		self.assertEqual(before.status, "Checked")

	def test_applied_is_immutable_even_with_server_token(self):
		doc, _ = upload(status="Applied")
		doc.flags["postex_reconciling"] = RECONCILING
		with self.assertRaisesRegex(ValueError, "immutable"):
			doc.validate()

	def test_only_reconciling_identity_bypasses_server_protection(self):
		doc, _ = upload(status="Applying")
		doc.flags["postex_reconciling"] = True
		with self.assertRaisesRegex(ValueError, "Invalid settlement"):
			doc.validate()

		doc, _ = upload(status="Applying")
		doc.flags["postex_reconciling"] = RECONCILING
		doc.status = "Applied"
		doc.validate()
		self.assertEqual(doc.status, "Applied")

	def test_legacy_full_history_is_read_only(self):
		doc, _ = upload(status="Draft")
		doc.allow_full_history = 1
		doc.validate()
		self.assertEqual(doc.allow_full_history, 0)

		doc, _ = upload(status="Checked", allow_full_history=1)
		doc.allow_full_history = 0
		doc.validate()
		self.assertEqual(doc.allow_full_history, 1)

		doc, _ = upload(status="Draft", allow_full_history=0)
		doc.allow_full_history = 1
		doc.validate()
		self.assertEqual(doc.allow_full_history, 0)


class TestDeskJavaScript(unittest.TestCase):
	def test_node_ui_harness(self):
		node = shutil.which("node")
		if not node:
			self.skipTest("node is not installed")
		harness = ROOT / "postex_integration" / "tests" / "test_settlement_upload_ui.js"
		result = subprocess.run([node, str(harness)], capture_output=True, text=True, cwd=str(ROOT))
		self.assertEqual(result.returncode, 0, result.stderr or result.stdout)


if __name__ == "__main__":
	unittest.main()
