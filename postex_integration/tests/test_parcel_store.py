"""Permanent parcel-store transaction and evidence tests against an isolated DB."""

import json
import re
import sqlite3
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from postex_integration import parcel_store as store
from postex_integration.postex_integration.doctype.postex_settlement_evidence import (
	postex_settlement_evidence as evidence_controller,
)
from postex_integration.postex_integration.doctype.postex_settlement_record import (
	postex_settlement_record as record_controller,
)


class LocalDB:
	def __init__(self):
		self.connection = sqlite3.connect(":memory:")
		self.connection.row_factory = sqlite3.Row
		self.commits = 0
		self._schema()

	def _schema(self):
		self.connection.executescript(
			"""
			create table `tabPostEx Settlement Record` (
				name text primary key, creation text, modified text, modified_by text,
				owner text, docstatus integer, idx integer, record_key text unique not null,
				tracking text, `event` text, account text, company text, status text,
				cpr text, upfront_cpr text, last_verified text,
				sales_order text, invoice text, source text, upload text, snapshot text,
				reason text, previous_status text, previous_reason text,
				excluded_at text, excluded_by text
			);
			create table `tabPostEx Settlement Evidence` (
				name text primary key, creation text, modified text, modified_by text,
				owner text, docstatus integer, idx integer, parent text, parenttype text,
				parentfield text, document_type text, document_name text, kind text,
				amount real
			);
			"""
		)

	def sql(self, query, values=None, as_dict=False):
		text = re.sub(r"\s+for\s+update\s*$", "", query.strip(), flags=re.I)
		text = text.replace("%s", "?")
		cursor = self.connection.execute(text, tuple(values or ()))
		if cursor.description:
			columns = [column[0] for column in cursor.description]
			rows = [dict(row) for row in cursor.fetchall()]
			if as_dict:
				return [SimpleNamespaceDict(row) for row in rows]
			return [tuple(row[column] for column in columns) for row in rows]
		return cursor.rowcount

	def commit(self):
		self.commits += 1
		self.connection.commit()

	def rollback(self):
		self.connection.rollback()


class SimpleNamespaceDict(dict):
	__getattr__ = dict.get


class ParcelStoreTest(unittest.TestCase):
	def setUp(self):
		self.db = LocalDB()
		self.config_a = SimpleNamespace(name="PEX-A", company="Co A")
		self.config_b = SimpleNamespace(name="PEX-B", company="Co B")
		self.denied = {}
		self.role = {"read": True, "write": True, "create": True}
		self.user = "manager@example.com"
		self.patches = [
			patch.object(store.frappe, "db", self.db),
			patch.object(store.frappe, "session", SimpleNamespace(user=self.user), create=True),
			patch.object(store.frappe, "has_permission", side_effect=self._has_permission, create=True),
			patch.object(store.frappe, "get_list", side_effect=self._get_list, create=True),
			patch.object(store, "_now", return_value="2026-12-26 19:00:00"),
			patch.object(store, "_user", return_value=self.user),
		]
		for entry in self.patches:
			entry.start()
		self.addCleanup(self._stop_patches)

	def _stop_patches(self):
		for entry in reversed(self.patches):
			entry.stop()

	def _has_permission(self, doctype, ptype, doc=None, **kwargs):
		if doctype == "PostEx Account":
			return doc not in self.denied.get("account", set())
		self.assertEqual(doctype, store.DOCTYPE)
		if not self.role.get(ptype, False):
			return False
		if doc is not None and doc in self.denied.get(ptype, set()):
			return False
		return True

	def _get_list(self, doctype, filters=None, fields=None, **kwargs):
		"""Model permission-filtered list reads, including per-document denials."""
		if not self.role.get("read", False):
			return []
		names = list((filters or {}).get("name", ["in", []])[1])
		if not names:
			return []
		columns = ", ".join(f"`{field}`" for field in fields)
		marks = ", ".join(["%s"] * len(names))
		rows = self.db.sql(
			f"select {columns} from `tab{doctype}` where name in ({marks}) order by name",
			tuple(names),
			as_dict=True,
		)
		return [row for row in rows if row["name"] not in self.denied.get("read", set())]

	def claim_and_save(self, config=None, tracking="28651110002635", event="Delivery", **values):
		config = config or self.config_a
		self.assertIsNone(store.claim(config, tracking, event))
		return store.save(config, tracking, event, **values)

	def test_key_is_deterministic_normalised_and_account_scoped(self):
		first = store.key(self.config_a, " 2865 1110 002635 ", "Delivery")
		self.assertEqual(first, store.key(self.config_a, "28651110002635", "Delivery"))
		self.assertNotEqual(first, store.key(self.config_a, "28651110002635", "Return"))
		self.assertNotEqual(
			store.key(self.config_a, "28651110002635", "Delivery"),
			store.key(self.config_b, "28651110002635", "Delivery"),
		)
		self.assertTrue(first.startswith("PXSR-"))
		with self.assertRaises(store.ParcelStoreError):
			store.key(self.config_a, "123", "Unknown")

	def test_claim_rolls_back_and_existing_claim_returns_previous_state(self):
		config = self.config_a
		self.assertIsNone(store.claim(config, "1001", "Delivery"))
		self.assertEqual(store.get(config, "1001", "Delivery")["status"], "Unresolved")
		self.db.rollback()
		self.assertIsNone(store.get(config, "1001", "Delivery"))
		self.assertEqual(self.db.commits, 0)

		proof = dict(document_type="Journal Entry", document_name="ACC-JV-9", kind="Fee", amount=179.4)
		self.claim_and_save(
			tracking="1001",
			status="Posted",
			source="Settlement Log",
			upload="PXSL-2026-0001",
			snapshot={"ref": "ORD-1", "amount": 179.4},
			evidence=[proof],
		)
		self.db.commit()
		previous = store.claim(config, "1001", "Delivery")
		self.assertEqual(previous["status"], "Posted")
		self.assertEqual(previous["source"], "Settlement Log")
		self.assertEqual(previous["snapshot"], {"ref": "ORD-1", "amount": 179.4})
		self.assertEqual(previous["evidence"], [proof])
		count = self.db.connection.execute(
			"select count(*) from `tabPostEx Settlement Record`"
		).fetchone()[0]
		self.assertEqual(count, 1)

	def test_evidence_append_only_and_first_source_upload_preserved(self):
		config = self.config_a
		evidence = {
			"document_type": "Journal Entry",
			"document_name": "ACC-JV-1",
			"kind": "Fee",
			"amount": 179.4,
		}
		name = self.claim_and_save(
			status="Posted",
			source="Settlement Log",
			upload="PXSL-2026-0001",
			snapshot={"net": 179.4},
			evidence=[evidence],
		)
		self.assertEqual(name, store.key(config, "28651110002635", "Delivery"))
		# Repeating the same evidence is harmless; a second proof is appended.
		store.save(config, "28651110002635", "Delivery", evidence=[evidence])
		second = dict(evidence, document_name="PE-2", kind="Payment", amount=500)
		store.save(config, "28651110002635", "Delivery", evidence=[second])
		record = store.get(config, "28651110002635", "Delivery")
		self.assertEqual(len(record["evidence"]), 2)
		self.assertEqual(record["evidence"][0]["document_name"], "ACC-JV-1")
		self.assertEqual(record["evidence"][1]["document_name"], "PE-2")

		# The first source/upload cannot be rewritten; blank does not erase it.
		store.save(config, "28651110002635", "Delivery", source="Settlement Log", upload="PXSL-2026-0001")
		with self.assertRaisesRegex(store.ParcelStoreError, "fixed to the first"):
			store.save(config, "28651110002635", "Delivery", source="API")
		with self.assertRaisesRegex(store.ParcelStoreError, "fixed to the first"):
			store.save(config, "28651110002635", "Delivery", upload="PXSL-2026-0002")
		# Evidence already recorded with a different amount is never overwritten.
		with self.assertRaisesRegex(store.ParcelStoreError, "already records"):
			store.save(
				config,
				"28651110002635",
				"Delivery",
				evidence=[dict(evidence, amount=180)],
			)
		with self.assertRaises(store.ParcelStoreError):
			store.save(config, "28651110002635", "Delivery", snapshot=["not", "an", "object"])
		with self.assertRaises(store.ParcelStoreError):
			store.save(config, "28651110002635", "Delivery", company="Other Co")
		self.assertEqual(self.db.commits, 0)

	def test_exclusion_is_reversible_for_replacement_only(self):
		config = self.config_a
		tracking = "28651110002635"
		proof = [dict(document_type="Journal Entry", document_name="ACC-JV-1", kind="ReplacementFee", amount=179.4)]
		self.claim_and_save(
			event="Replacement",
			status="Unresolved",
			source="Settlement Log",
			upload="PXSL-1",
			reason="original note",
			snapshot={"cod": 0},
			evidence=proof,
		)
		store.exclude(config, tracking, "Replacement", reason="Other business")
		excluded = store.get(config, tracking, "Replacement")
		self.assertEqual(excluded["status"], "Excluded")
		self.assertEqual(excluded["previous_status"], "Unresolved")
		self.assertEqual(excluded["reason"], "Other business")
		self.assertEqual(excluded["previous_reason"], "original note")
		self.assertEqual(excluded["source"], "Settlement Log")
		self.assertEqual(excluded["upload"], "PXSL-1")
		self.assertEqual(excluded["evidence"], proof)
		self.assertEqual(excluded["snapshot"], {"cod": 0})

		store.restore(config, tracking, "Replacement")
		restored = store.get(config, tracking, "Replacement")
		self.assertEqual(restored["status"], "Unresolved")
		self.assertEqual(restored["reason"], "original note")
		self.assertIsNone(restored["previous_status"])
		self.assertEqual(restored["evidence"], proof)
		self.assertEqual(restored["source"], "Settlement Log")
		self.assertEqual(self.db.commits, 0)

	def test_delivery_and_return_cannot_be_excluded(self):
		config = self.config_a
		for event in ("Delivery", "Return"):
			with self.subTest(event=event):
				proof = [dict(document_type="Journal Entry", document_name="ACC-JV-1", kind=event, amount=10)]
				self.claim_and_save(
					event=event,
					status="Posted",
					source="Settlement Log",
					evidence=proof,
				)
				tracking = "28651110002635"
				with self.assertRaisesRegex(store.ParcelStoreError, "Only a Replacement"):
					store.exclude(config, tracking, event, reason="No")
				with self.assertRaisesRegex(store.ParcelStoreError, "Only a Replacement"):
					store.save(config, tracking, event, status="Excluded", reason="No")
				self.assertEqual(store.get(config, tracking, event)["status"], "Posted")
				self.assertEqual(len(store.get(config, tracking, event)["evidence"]), 1)
				# Consume the first key so the next event gets its own record.
				self.db.connection.execute("delete from `tabPostEx Settlement Record` where name = ?", (store.key(config, tracking, event),))
				self.db.connection.execute("delete from `tabPostEx Settlement Evidence` where parent = ?", (store.key(config, tracking, event),))

	def test_historical_status_cannot_become_a_new_posting(self):
		config = self.config_a
		self.claim_and_save(
			event="Return",
			status="Historical",
			source="Historical",
			reason="Covered by lump entry",
			evidence=[dict(document_type="Journal Entry", document_name="ACC-LUMP", kind="Return", amount=78366.35)],
		)
		with self.assertRaisesRegex(store.ParcelStoreError, "Historical"):
			store.save(config, "28651110002635", "Return", status="Posted")
		store.save(
			config,
			"28651110002635",
			"Return",
			evidence=[dict(document_type="Journal Entry", document_name="ACC-LUMP-2", kind="Return", amount=1)],
		)
		self.assertEqual(len(store.get(config, "28651110002635", "Return")["evidence"]), 2)
		with self.assertRaisesRegex(store.ParcelStoreError, "Only a Replacement"):
			store.exclude(config, "28651110002635", "Return", reason="Review")
		with self.assertRaisesRegex(store.ParcelStoreError, "Only a Replacement"):
			store.restore(config, "28651110002635", "Return")
		self.assertEqual(store.get(config, "28651110002635", "Return")["status"], "Historical")

	def test_prefetch_enforces_roles_company_documents_and_returns_pair_keys(self):
		self.claim_and_save(status="Posted", source="CSV")
		other = self.config_b
		self.claim_and_save(config=other, tracking="2002", event="Return", status="Posted", source="CSV")
		self.db.commit()
		commits_before = self.db.commits
		result = store.prefetch(
			self.config_a,
			[("28651110002635", "Delivery"), ("2002", "Return"), ("missing", "Delivery")],
		)
		self.assertEqual(set(result), {("28651110002635", "Delivery")})
		self.assertEqual(result[("28651110002635", "Delivery")]["status"], "Posted")
		with self.assertRaises(store.ParcelStoreError):
			store.prefetch(self.config_a, [("broken",)])

		denied_name = store.key(self.config_a, "28651110002635", "Delivery")
		self.denied["read"] = {denied_name}
		self.assertEqual(store.prefetch(self.config_a, [("28651110002635", "Delivery")]), {})
		with self.assertRaises(store.frappe.PermissionError):
			store.get(self.config_a, "28651110002635", "Delivery")
		self.denied.clear()
		self.role["read"] = False
		with self.assertRaises(store.frappe.PermissionError):
			store.prefetch(self.config_a, [("28651110002635", "Delivery")])
		with self.assertRaises(store.frappe.PermissionError):
			store.get(self.config_a, "28651110002635", "Delivery")
		self.role["read"] = True
		self.role["create"] = False
		with self.assertRaises(store.frappe.PermissionError):
			store.claim(self.config_a, "3003", "Delivery")
		self.assertEqual(self.db.commits, commits_before)

	def test_save_and_exclude_require_an_existing_write_permission(self):
		with self.assertRaises(store.ParcelStoreError):
			store.save(self.config_a, "9999", "Delivery", status="Posted")
		self.claim_and_save(event="Replacement", status="Posted")
		self.denied["write"] = {store.key(self.config_a, "28651110002635", "Replacement")}
		with self.assertRaises(store.frappe.PermissionError):
			store.save(self.config_a, "28651110002635", "Replacement", status="Posted")
		with self.assertRaises(store.frappe.PermissionError):
			store.exclude(self.config_a, "28651110002635", "Replacement", reason="No")
		with self.assertRaises(store.frappe.PermissionError):
			store.restore(self.config_a, "28651110002635", "Replacement")
		self.assertEqual(self.db.commits, 0)

	def test_schema_exposes_searchable_cpr_fields_and_last_verified(self):
		root = Path(store.__file__).resolve().parent / "postex_integration" / "doctype"
		record = json.loads((root / "postex_settlement_record" / "postex_settlement_record.json").read_text())
		fields = {field["fieldname"]: field for field in record["fields"]}
		self.assertEqual(set(record["field_order"]), set(fields))
		self.assertEqual(fields["cpr"]["search_index"], 1)
		self.assertEqual(fields["upfront_cpr"]["search_index"], 1)
		self.assertEqual(fields["last_verified"]["fieldtype"], "Datetime")
		self.assertEqual(fields["last_verified"]["search_index"], 1)
		self.assertTrue((root / "postex_settlement_record" / "postex_settlement_record.js").is_file())

	def test_save_publishes_snapshot_cpr_and_last_verified(self):
		config = self.config_a
		name = self.claim_and_save(
			status="Posted",
			source="Settlement Log",
			snapshot={"ref": "ORD-1", "cpr": "CPR-AAA", "upfront_cpr": "UP-BBB"},
		)
		record = store.get(config, "28651110002635", "Delivery")
		self.assertEqual(record["cpr"], "CPR-AAA")
		self.assertEqual(record["upfront_cpr"], "UP-BBB")
		self.assertEqual(record["last_verified"], "2026-12-26 19:00:00")

		# A later snapshot without a CPR does not erase the searchable identifier.
		store.save(config, "28651110002635", "Delivery", snapshot={"ref": "ORD-1"})
		record = store.get(config, "28651110002635", "Delivery")
		self.assertEqual(record["cpr"], "CPR-AAA")
		self.assertEqual(record["upfront_cpr"], "UP-BBB")
		self.assertEqual(record["snapshot"], {"ref": "ORD-1"})
		claimed = store.claim(config, "28651110002635", "Delivery")
		self.assertEqual(claimed["cpr"], "CPR-AAA")
		self.assertEqual(claimed["last_verified"], "2026-12-26 19:00:00")
		prefetched = store.prefetch(config, [("28651110002635", "Delivery")])
		self.assertEqual(prefetched[("28651110002635", "Delivery")]["cpr"], "CPR-AAA")
		self.assertEqual(name, claimed["name"])

	def test_controllers_block_direct_orm_writes_inserts_and_deletes(self):
		for controller in (
			record_controller.PostExSettlementRecord(),
			evidence_controller.PostExSettlementEvidence(),
		):
			for method in (
				"validate", "before_insert", "before_save", "db_insert", "db_update",
				"db_set", "on_trash", "before_delete",
			):
				with self.subTest(controller=controller.__class__.__name__, method=method):
					with self.assertRaises(store.frappe.ValidationError):
						getattr(controller, method)()

	def test_whitelisted_restore_commits_to_unresolved_and_keeps_evidence(self):
		config = self.config_a
		tracking = "28651110002635"
		proof = [dict(document_type="Journal Entry", document_name="ACC-JV-1", kind="ReplacementFee", amount=100)]
		self.claim_and_save(
			event="Replacement",
			status="Unresolved",
			source="Settlement Log",
			upload="PXSL-1",
			snapshot={"cpr": "CPR-1", "upfront_cpr": "UP-1"},
			evidence=proof,
		)
		store.exclude(config, tracking, "Replacement", reason="Not this business")
		name = store.key(config, tracking, "Replacement")
		self.assertEqual(self.db.commits, 0)

		class FakeRecord:
			account = "PEX-A"
			company = "Co A"
			event = "Replacement"
			status = "Excluded"
			tracking = "28651110002635"
			checked = None

			def get(self, key, default=None):
				return getattr(self, key, default)

			def check_permission(self, ptype):
				self.checked = ptype

		fake = FakeRecord()
		with patch.object(record_controller.frappe, "get_doc", return_value=fake):
			result = record_controller.restore_to_unresolved(name)
		self.assertEqual(fake.checked, "write")
		self.assertEqual(result["status"], "Unresolved")
		self.assertEqual(result["source"], "Settlement Log")
		self.assertEqual(result["upload"], "PXSL-1")
		self.assertEqual(result["evidence"], proof)
		self.assertEqual(result["snapshot"], {"cpr": "CPR-1", "upfront_cpr": "UP-1"})
		self.assertEqual(self.db.commits, 1)

		# Company User Permission denial blocks even before a new record is claimed.
		self.denied["account"] = {"PEX-A"}
		with self.assertRaises(store.frappe.PermissionError):
			store.claim(config, "4004", "Delivery")
		self.db.rollback()


if __name__ == "__main__":
	unittest.main()
