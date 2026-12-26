"""Local checks for historical baseline readiness, membership and confirmation."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from postex_integration import history_setup as hs

HEADER = (
	"ORDER_REF_NUMBER,TRACKING_NUMBER,CUSTOMER_NAME,COD_AMOUNT,TRANSACTION_STATUS,"
	"RESERVE_CPR_NUMBER,RESERVE_PAYMENT,RESERVE_CPR_DATE,ORDER_DELIVERY_DATE,"
	"FEE,GST,ITWH (2%),STWH (2%)"
)


class Doc(dict):
	__getattr__ = dict.get
	__setattr__ = dict.__setitem__
	set = dict.__setitem__

	def __init__(self, **kwargs):
		super().__init__(**kwargs)
		self.flags = SimpleNamespace()

	def save(self, **kwargs):
		return self

	def check_permission(self, permission):
		return True


class Config(Doc):
	name = "PEX-A"
	company = "Aqreno Nova"
	delivery_charges = "Delivery Charges - AN"
	finance = "Postex Finance - AN"


def csv_file(folder, rows):
	path = Path(folder) / "historical.csv"
	lines = [HEADER]
	for index, row in enumerate(rows):
		ref, tracking, status, cpr_date, delivered, fee, gst = row
		lines.append(
			f"{ref},{tracking},Customer,0,{status},CPR-1,0,{cpr_date},{delivered},{fee},{gst},0,0"
		)
	path.write_text("\n".join(lines) + "\n")
	return path


def account(**overrides):
	base = {
		"name": "PEX-A",
		"company": "Aqreno Nova",
		"historical_status": "Not Set",
		"historical_baseline_method": hs.MODE_MATCHED,
		"historical_file": "",
		"historical_cutoff": "2026-10-19",
		"historical_journal_entry": "",
		"historical_acknowledge_unresolved": 0,
		"historical_parcel_count": 0,
		"historical_amount": 0,
		"historical_digest": "",
		"historical_previewed_on": "",
		"historical_confirmed_on": "",
		"historical_confirmed_by": "",
	}
	base.update(overrides)
	return Doc(**base)


def journal(name, debit, credit, *, company="Aqreno Nova", docstatus=1, extra=None):
	lines = [
		{"account": "Delivery Charges - AN", "debit_in_account_currency": debit, "credit_in_account_currency": 0},
		{"account": "Postex Finance - AN", "debit_in_account_currency": 0, "credit_in_account_currency": credit},
	]
	if extra:
		lines.extend(extra)
	return Doc(
		name=name,
		docstatus=docstatus,
		company=company,
		accounts=lines,
		total_debit=debit + sum(x.get("debit_in_account_currency", 0) for x in (extra or [])),
		total_credit=credit + sum(x.get("credit_in_account_currency", 0) for x in (extra or [])),
	)


class TestReadiness(unittest.TestCase):
	def test_apply_needs_confirmed_baseline_without_cutoff(self):
		self.assertIn("not confirmed", hs.apply_blocker(account(), None))
		self.assertIsNone(hs.apply_blocker(account(), "2026-11-20"))

	def test_confirmed_matched_baseline_needs_valid_metadata(self):
		doc = account(
			historical_status="Confirmed",
			historical_parcel_count=1,
			historical_amount=179.4,
			historical_journal_entry="ACC-JV-1",
			historical_digest="a" * 64,
			historical_previewed_on="2026-12-26",
			historical_confirmed_on="2026-12-26",
			historical_confirmed_by="Administrator",
		)
		self.assertIsNone(hs.apply_blocker(doc, ""))
		doc["historical_digest"] = "not-a-digest"
		self.assertIn("digest", hs.apply_blocker(doc, ""))
		doc["historical_digest"] = "a" * 64
		doc["historical_journal_entry"] = ""
		self.assertIn("no historical Journal Entry", hs.apply_blocker(doc, ""))

	def test_no_history_and_unresolved_modes_are_explicit(self):
		common = dict(
			historical_status="Confirmed",
			historical_cutoff="2026-12-26",
			historical_digest="b" * 64,
			historical_previewed_on="2026-12-26",
			historical_confirmed_on="2026-12-26",
			historical_confirmed_by="Administrator",
		)
		self.assertIsNone(
			hs.apply_blocker(account(historical_baseline_method=hs.MODE_NO_HISTORY, **common), None)
		)
		unresolved = account(
			historical_baseline_method=hs.MODE_UNRESOLVED,
			historical_acknowledge_unresolved=1,
			**common
		)
		self.assertIsNone(hs.apply_blocker(unresolved, None))
		unresolved["historical_acknowledge_unresolved"] = 0
		self.assertIn("acknowledgement", hs.apply_blocker(unresolved, None))


class TestPlan(unittest.TestCase):
	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory()
		self.addCleanup(self.tmp.cleanup)
		self.config = Config()
		self.patch_config = patch.object(hs, "AccountConfig", lambda doc: self.config)
		self.patch_config.start()
		self.addCleanup(self.patch_config.stop)
		path_patch = patch.object(hs, "_attached_path", side_effect=lambda value: str(value or ""))
		path_patch.start()
		self.addCleanup(path_patch.stop)

	def test_matched_plan_is_sorted_and_digest_tracks_membership(self):
		path = csv_file(
			self.tmp.name,
			[
				("A", "1002", "Return", "2026-10-19", "2026-10-12", 156, 23.4),
				("B", "1001", "Return", "2026-10-05", "2026-10-01", 156, 23.4),
				("C", "1003", "Return", "2026-10-20", "2026-10-12", 156, 23.4),
				("D", "1004", "Delivered", "2026-10-10", "2026-10-09", 156, 23.4),
			],
		)
		self.config.account = account(
			historical_file=str(path), historical_journal_entry="ACC-JV-1"
		)
		with (
			patch.object(hs, "_validate_journal") as validate,
			patch.object(hs, "_ensure_journal_unused"),
		):
			plan = hs.build_plan(self.config.account)
		self.assertEqual([row["tracking"] for row in plan["rows"]], ["1001", "1002"])
		self.assertEqual(plan["parcel_count"], 2)
		self.assertEqual(plan["amount"], 358.8)
		self.assertEqual(len(plan["digest"]), 64)
		validate.assert_called_once()
		self.assertEqual(validate.call_args.args[2], 358.8)

		# Changing one selected fee changes the digest; changing a row outside
		# the scope does not silently alter membership.
		csv_file(
			self.tmp.name,
			[
				("A", "1002", "Return", "2026-10-19", "2026-10-12", 157, 23.4),
				("B", "1001", "Return", "2026-10-05", "2026-10-01", 156, 23.4),
				("C", "1003", "Return", "2026-10-20", "2026-10-12", 156, 23.4),
			],
		)
		with (
			patch.object(hs, "_validate_journal"),
			patch.object(hs, "_ensure_journal_unused"),
		):
			changed = hs.build_plan(self.config.account)
		self.assertNotEqual(plan["digest"], changed["digest"])

	def test_historical_lump_mismatch_is_refused(self):
		"""The real lump is 67,319.60 against 78,366.35 of return rows."""
		rows = []
		for index in range(435):
			rows.append((f"R{index}", f"T{index}", "Return", "2026-10-19", "2026-10-12", 156, 23.4))
		rows.append(("LAST", "TLAST", "Return", "2026-10-19", "2026-10-12", 300, 27.35))
		path = csv_file(self.tmp.name, rows)
		doc = account(historical_file=str(path), historical_journal_entry="ACC-JV-2026-02826")
		entry = journal("ACC-JV-2026-02826", 67999.60, 67999.60)
		# Override only the amount to the recorded books figure (67,319.60).
		entry["accounts"][0]["debit_in_account_currency"] = 67319.60
		entry["accounts"][1]["credit_in_account_currency"] = 67319.60
		entry["total_debit"] = entry["total_credit"] = 67319.60
		with (
			patch.object(hs.frappe, "get_doc", return_value=entry),
			patch.object(hs, "_ensure_journal_unused"),
		):
			with self.assertRaisesRegex(hs.HistorySetupError, "78366.35") as caught:
				hs.build_plan(doc)
		self.assertIn("67319.60", str(caught.exception))
		self.assertIn("Unresolved cutoff", str(caught.exception))

	def test_unresolved_cutoff_requires_explicit_ack_and_registers_nothing(self):
		path = csv_file(
			self.tmp.name, [("A", "1001", "Return", "2026-10-19", "2026-10-12", 156, 23.4)]
		)
		doc = account(
			historical_baseline_method=hs.MODE_UNRESOLVED,
			historical_file=str(path),
			historical_cutoff="2026-10-19",
		)
		with self.assertRaisesRegex(hs.HistorySetupError, "acknowledgement"):
			hs.build_plan(doc)
		doc["historical_acknowledge_unresolved"] = 1
		plan = hs.build_plan(doc)
		self.assertEqual(plan["rows"], [])
		self.assertEqual(plan["amount"], 0)
		self.assertEqual(plan["mode"], hs.MODE_UNRESOLVED)
		self.assertIn("remain", plan["summary"])
		doc["historical_journal_entry"] = "ACC-JV-1"
		with self.assertRaisesRegex(hs.HistorySetupError, "Clear the historical Journal Entry"):
			hs.build_plan(doc)

	def test_no_prior_history_is_explicit_not_zero_rows_of_matched(self):
		doc = account(historical_baseline_method=hs.MODE_NO_HISTORY)
		plan = hs.build_plan(doc)
		self.assertEqual(plan["mode"], hs.MODE_NO_HISTORY)
		self.assertEqual(plan["rows"], [])
		doc["historical_file"] = "some-file.csv"
		with self.assertRaisesRegex(hs.HistorySetupError, "Clear the historical export"):
			hs.build_plan(doc)
		matched = account()
		with self.assertRaisesRegex(hs.HistorySetupError, "Attach the historical settlement export"):
			hs.build_plan(matched)

	def test_matched_zero_rows_can_be_confirmed_with_export(self):
		path = csv_file(
			self.tmp.name, [("A", "1001", "Delivered", "2026-10-19", "2026-10-12", 156, 23.4)]
		)
		doc = account(historical_file=str(path))
		plan = hs.build_plan(doc)
		self.assertEqual(plan["parcel_count"], 0)
		self.assertEqual(plan["amount"], 0)
		self.assertIn("zero-parcel", plan["summary"])

	def test_duplicate_historical_return_is_refused(self):
		path = csv_file(
			self.tmp.name,
			[
				("A", "1001", "Return", "2026-10-19", "2026-10-12", 156, 23.4),
				("B", "1001", "Return", "2026-10-19", "2026-10-12", 156, 23.4),
			],
		)
		doc = account(historical_file=str(path), historical_journal_entry="ACC-JV-1")
		with self.assertRaisesRegex(hs.HistorySetupError, "ambiguous"):
			hs.build_plan(doc)

	def test_undo_negative_and_zero_cost_returns(self):
		path = csv_file(
			self.tmp.name, [("A", "1001", "Return", "2026-10-19", "2026-10-12", 0, 0)]
		)
		doc = account(historical_file=str(path))
		plan = hs.build_plan(doc)
		self.assertEqual(plan["parcel_count"], 0)
		self.assertEqual(plan["ignored_zero_cost_returns"], 1)


class TestJournalValidation(unittest.TestCase):
	def setUp(self):
		self.config = Config()

	def test_valid_single_shape_journal(self):
		entry = journal("ACC-JV-1", 179.4, 179.4)
		with patch.object(hs.frappe, "get_doc", return_value=entry):
			hs._validate_journal(self.config, "ACC-JV-1", 179.4)

	def test_draft_wrong_company_and_extra_account_are_refused(self):
		for entry, phrase in [
			(journal("ACC-JV-1", 179.4, 179.4, docstatus=0), "submitted"),
			(journal("ACC-JV-1", 179.4, 179.4, company="Other"), "belongs to"),
			(
				journal(
					"ACC-JV-1",
					179.4,
					179.4,
					extra=[
						{
							"account": "Debtors - AN",
							"debit_in_account_currency": 10,
							"credit_in_account_currency": 0,
						}
					],
				),
				"only Delivery Charges",
			),
			(journal("ACC-JV-1", 178, 178), "but the selected return rows total"),
			(journal("ACC-JV-1", 179.4, 100), "but the selected return rows total"),
		]:
			with self.subTest(phrase=phrase), patch.object(hs.frappe, "get_doc", return_value=entry):
				with self.assertRaisesRegex(hs.HistorySetupError, phrase):
					hs._validate_journal(self.config, "ACC-JV-1", 179.4)

	def test_journal_cannot_be_reused_for_another_or_same_account(self):
		row = {"record": "PXSR-1", "account": "PEX-B", "company": "Aqreno Nova", "tracking": "1001"}
		with patch.object(hs.frappe.db, "sql", create=True, return_value=[row]):
			with self.assertRaisesRegex(hs.HistorySetupError, "already used as settlement evidence"):
				hs._ensure_journal_unused(self.config, "ACC-JV-1")
		row["account"] = "PEX-A"
		with patch.object(hs.frappe.db, "sql", create=True, return_value=[row]):
			with self.assertRaisesRegex(hs.HistorySetupError, "cannot be allocated a second time"):
				hs._ensure_journal_unused(self.config, "ACC-JV-1")
		with patch.object(hs.frappe.db, "sql", create=True, return_value=[]):
			hs._ensure_journal_unused(self.config, "ACC-JV-1")


class TestRowScope(unittest.TestCase):
	def setUp(self):
		self.config = Config()

	def _config(self, **kwargs):
		config = Config()
		config.account = account(**kwargs)
		return config

	def test_missing_return_cpr_date_is_unresolved(self):
		config = self._config()
		row = {"status": "Return", "cpr_date": "", "delivered_on": "2026-10-01", "fee": 156, "gst": 23.4}
		self.assertIn("CPR date", hs.row_issue(config, row))

	def test_known_unconfirmed_scope_and_confirmed_missing_record(self):
		row = {"status": "Return", "cpr_date": "2026-10-19", "fee": 156, "gst": 23.4}
		previewed = self._config(
			historical_status="Previewed", historical_cutoff="2026-10-19"
		)
		self.assertIn("not confirmed", hs.row_issue(previewed, row))
		confirmed = self._config(
			historical_status="Confirmed", historical_cutoff="2026-10-19"
		)
		self.assertIn("no Historical settlement record", hs.row_issue(confirmed, row))
		row["cpr_date"] = "2026-10-20"
		self.assertIsNone(hs.row_issue(confirmed, row))

	def test_zero_cost_return_and_post_cutoff_delivered_are_not_blocked(self):
		config = self._config(historical_status="Confirmed", historical_cutoff="2026-10-19")
		self.assertIsNone(
			hs.row_issue(
				config,
				{"status": "Return", "cpr_date": "2026-10-19", "fee": 0, "gst": 0},
			)
		)
		self.assertIsNone(
			hs.row_issue(
				config,
				{
					"status": "Delivered",
					"cpr_date": "2026-10-01",
					"delivered_on": "2026-10-01",
					"fee": 156,
					"gst": 23.4,
				},
			)
		)


class TestConfirm(unittest.TestCase):
	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory()
		self.addCleanup(self.tmp.cleanup)
		self.path = csv_file(
			self.tmp.name,
			[
				("A", "1001", "Return", "2026-10-19", "2026-10-12", 156, 23.4),
				("B", "1002", "Return", "2026-10-19", "2026-10-12", 150, 24),
			],
		)
		self.doc = account(
			historical_file=str(self.path),
			historical_journal_entry="ACC-JV-1",
			historical_status="Previewed",
			historical_parcel_count=2,
			historical_amount=353.4,
			historical_digest="",
			historical_previewed_on="2026-12-26 10:00:00",
		)
		self.cfg = Config()
		self.cfg.account = self.doc
		path_patch = patch.object(hs, "_attached_path", side_effect=lambda value: str(value or ""))
		path_patch.start()
		self.addCleanup(path_patch.stop)

	def _lock(self, kind, key, fn, **kwargs):
		return fn(key, **kwargs)

	def _plan(self, doc):
		with (
			patch.object(hs, "_validate_journal"),
			patch.object(hs, "_ensure_journal_unused"),
			patch.object(hs, "AccountConfig", lambda d: self.cfg),
		):
			return hs.build_plan(doc)

	def _previewed_doc(self):
		plan = self._plan(self.doc)
		self.doc["historical_digest"] = plan["digest"]
		self.doc["historical_summary"] = plan["summary"]
		return plan

	def test_confirm_seeds_historical_evidence_and_commits_once(self):
		plan = self._previewed_doc()
		claim = MagicMock(return_value=None)
		save = MagicMock()
		with (
			patch.object(hs, "run_locked", side_effect=self._lock),
			patch.object(hs, "_authorized_account", return_value=self.doc),
			patch.object(hs, "AccountConfig", lambda d: self.cfg),
			patch.object(hs, "_validate_journal"),
			patch.object(hs, "_ensure_journal_unused"),
			patch.object(hs, "parcel_store") as store,
			patch.object(hs.frappe.db, "commit", create=True) as commit,
			patch.object(hs.frappe.db, "rollback", create=True) as rollback,
		):
			store.claim.side_effect = claim
			store.save.side_effect = save
			result = hs.confirm("PEX-A", plan["digest"])
		self.assertEqual(result["status"], "Confirmed")
		self.assertEqual(self.doc["historical_status"], "Confirmed")
		self.assertEqual(claim.call_count, 2)
		self.assertEqual(save.call_count, 2)
		first = save.call_args_list[0].kwargs
		self.assertEqual(first["status"], "Historical")
		self.assertEqual(first["source"], "Historical")
		self.assertEqual(first["evidence"][0]["document_name"], "ACC-JV-1")
		self.assertEqual(first["evidence"][0]["kind"], "return_cost")
		self.assertEqual(first["evidence"][0]["amount"], 179.4)
		commit.assert_called()
		rollback.assert_not_called()

	def test_stale_digest_or_existing_settlement_aborts_without_commit(self):
		plan = self._previewed_doc()
		with (
			patch.object(hs, "run_locked", side_effect=self._lock),
			patch.object(hs, "_authorized_account", return_value=self.doc),
			patch.object(hs, "AccountConfig", lambda d: self.cfg),
			patch.object(hs, "_validate_journal"),
			patch.object(hs, "_ensure_journal_unused"),
			patch.object(hs.frappe.db, "commit", create=True) as commit,
			patch.object(hs.frappe.db, "rollback", create=True) as rollback,
		):
			with self.assertRaisesRegex(ValueError, "stale"):
				hs.confirm("PEX-A", "wrong")
			commit.assert_not_called()
			with self.assertRaisesRegex(hs.HistorySetupError, "already has a settlement record"):
				with patch.object(hs, "parcel_store") as store:
					store.claim.return_value = {"status": "Posted", "source": "CSV"}
					hs.confirm("PEX-A", plan["digest"])
			commit.assert_not_called()
			rollback.assert_called()

	def test_unresolved_confirmation_creates_no_parcel_records(self):
		self.doc.update(
			historical_baseline_method=hs.MODE_UNRESOLVED,
			historical_acknowledge_unresolved=1,
			historical_journal_entry="",
			historical_parcel_count=0,
			historical_amount=0,
			historical_file="",
		)
		plan = self._plan(self.doc)
		self.doc["historical_digest"] = plan["digest"]
		self.doc["historical_summary"] = plan["summary"]
		with (
			patch.object(hs, "run_locked", side_effect=self._lock),
			patch.object(hs, "_authorized_account", return_value=self.doc),
			patch.object(hs, "AccountConfig", lambda d: self.cfg),
			patch.object(hs, "parcel_store") as store,
			patch.object(hs.frappe.db, "commit", create=True),
		):
			result = hs.confirm("PEX-A", plan["digest"])
		self.assertEqual(result["mode"], hs.MODE_UNRESOLVED)
		store.claim.assert_not_called()
		store.save.assert_not_called()
		self.assertEqual(self.doc["historical_status"], "Confirmed")


class TestAttachmentAccess(unittest.TestCase):
	def test_attachment_requires_read_permission(self):
		class FileDoc:
			def __init__(self, deny=False):
				self.deny = deny
				self.checked = []

			def check_permission(self, permission):
				self.checked.append(permission)
				if self.deny:
					raise PermissionError("no access")

			def get_full_path(self):
				return __file__

		file_doc = FileDoc()
		with (
			patch.object(hs.frappe.db, "get_value", create=True, return_value="FILE-1"),
			patch.object(hs.frappe, "get_doc", return_value=file_doc),
		):
			self.assertEqual(hs._attached_path("/private/files/history.csv"), __file__)
		self.assertEqual(file_doc.checked, ["read"])

		denied = FileDoc(deny=True)
		with (
			patch.object(hs.frappe.db, "get_value", create=True, return_value="FILE-1"),
			patch.object(hs.frappe, "get_doc", return_value=denied),
		):
			with self.assertRaisesRegex(hs.HistorySetupError, "Could not load"):
				hs._attached_path("/private/files/history.csv")


class TestAccountMetadata(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		import sys
		import types

		if "frappe.model.document" not in sys.modules:
			try:
				import frappe  # noqa: F401
				from frappe.model.document import Document  # noqa: F401
			except (ImportError, ModuleNotFoundError):
				model = types.ModuleType("frappe.model")
				document = types.ModuleType("frappe.model.document")

				class Document:
					pass

				document.Document = Document
				model.document = document
				sys.modules.setdefault("frappe.model", model)
				sys.modules["frappe.model.document"] = document
		from postex_integration.postex_integration.doctype.postex_account.postex_account import (
			PostExAccount,
		)

		cls.validate = staticmethod(PostExAccount.validate_historical_baseline)

	def _doc(self, current, before):
		class Fake:
			def __init__(self, values, previous):
				self.values = values
				self.previous = previous
				self.flags = SimpleNamespace()

			def get(self, key, default=None):
				return self.values.get(key, default)

			def set(self, key, value):
				self.values[key] = value

			def get_doc_before_save(self):
				return self.previous

		return Fake(current, before)

	def test_previewed_inputs_change_resets_preview(self):
		before = account(
			historical_status="Previewed",
			historical_digest="a" * 64,
			historical_parcel_count=4,
			historical_amount=717.6,
			historical_journal_entry="ACC-JV-1",
			historical_file="/private/files/old.csv",
		)
		current = dict(before)
		current["historical_cutoff"] = "2026-10-20"
		doc = self._doc(current, before)
		self.validate(doc)
		self.assertEqual(doc.values["historical_status"], "Not Set")
		self.assertIsNone(doc.values["historical_digest"])
		self.assertEqual(doc.values["historical_parcel_count"], 0)
		self.assertEqual(doc.values["historical_amount"], 0)

	def test_unrelated_edit_preserves_preview_but_blocks_fabricated_confirm(self):
		before = account(
			historical_status="Previewed",
			historical_digest="a" * 64,
			historical_parcel_count=4,
			historical_amount=717.6,
			historical_journal_entry="ACC-JV-1",
		)
		current = dict(before)
		current["merchant_name"] = "Edited"
		current["historical_status"] = "Confirmed"
		doc = self._doc(current, before)
		self.validate(doc)
		self.assertEqual(doc.values["historical_status"], "Previewed")
		self.assertEqual(doc.values["historical_digest"], "a" * 64)

	def test_confirmed_inputs_are_immutable_and_metadata_cannot_be_replaced(self):
		before = account(
			historical_status="Confirmed",
			historical_digest="b" * 64,
			historical_parcel_count=4,
			historical_amount=717.6,
			historical_journal_entry="ACC-JV-1",
			historical_cutoff="2026-10-19",
		)
		current = dict(before)
		current["historical_journal_entry"] = "ACC-JV-2"
		doc = self._doc(current, before)
		with self.assertRaisesRegex(ValueError, "immutable"):
			self.validate(doc)
		current = dict(before)
		current["historical_digest"] = "c" * 64
		doc = self._doc(current, before)
		self.validate(doc)
		self.assertEqual(doc.values["historical_digest"], "b" * 64)

	def test_new_account_starts_unpreviewed(self):
		doc = self._doc(
			account(
				historical_status="Confirmed",
				historical_digest="d" * 64,
				historical_parcel_count=2,
				historical_amount=300,
			),
			None,
		)
		self.validate(doc)
		self.assertEqual(doc.values["historical_status"], "Not Set")
		self.assertIsNone(doc.values["historical_digest"])


if __name__ == "__main__":
	unittest.main()
