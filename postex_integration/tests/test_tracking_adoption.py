"""Feed sync and manual adoption preserve a safe tracking chain.

These tests use the in-memory Frappe stand-in from the replacement tests and
exercise the real ``sync._write_payload`` / ``api.link_booking`` paths with
``tracking_history``. Nothing here talks to a live site.
"""

from unittest.mock import Mock, patch

import frappe

from postex_integration import api, sync, tracking_history
from postex_integration.tests.test_replacements import (
	Config,
	ReplacementCase,
)


def payload(tracking, status="Booked", **values):
	data = {
		"trackingNumber": tracking,
		"transactionStatus": status,
		"transactionStatusHistory": [],
		"invoicePayment": 4500,
		"transactionFee": 0,
		"transactionTax": 0,
	}
	data.update(values)
	return data


def _matches_filter(actual, wanted):
	if isinstance(wanted, tuple) and wanted[0] == "!=":
		return actual != wanted[1]
	return actual == wanted


def empty_result():
	return {
		"tracking_filled": 0,
		"status_set": 0,
		"courier_filled": 0,
		"unchanged": 0,
	}


class FeedHistoryCase(ReplacementCase):
	def setUp(self):
		super().setUp()
		self.frappe._dict = frappe._dict
		self.frappe._ = lambda message: message
		self.frappe.throw = lambda message, *args, **kwargs: (_ for _ in ()).throw(
			ValueError(message)
		)
		self._commit_patch = patch.object(self.frappe.db, "commit", lambda: None)
		self._commit_patch.start()
		self._sync_frappe_patch = patch.object(sync, "frappe", self.frappe)
		self._sync_frappe_patch.start()
		self._api_frappe_patch = patch.object(api, "frappe", self.frappe)
		self._api_frappe_patch.start()

		# link_booking reads a list of Sales Order fields as a dict at the end.
		original_get_value = self.frappe.db.get_value

		def get_value(doctype, name, fieldname=None, as_dict=False):
			if isinstance(name, dict):
				for doc in (self.frappe.db.docs.get(doctype) or {}).values():
					if all(_matches_filter(doc.get(field), wanted) for field, wanted in name.items()):
						return doc.get(fieldname) if fieldname else doc
				return None
			if isinstance(name, str) and isinstance(fieldname, list) and as_dict:
				doc = self.frappe.db._find_doc(doctype, name)
				return {field: doc.get(field) for field in fieldname} if doc else {}
			return original_get_value(doctype, name, fieldname)

		self.frappe.db.get_value = get_value

	def tearDown(self):
		self._api_frappe_patch.stop()
		self._sync_frappe_patch.stop()
		self._commit_patch.stop()
		super().tearDown()

	def add_order(self, name, tracking="", **values):
		data = {
			"name": name,
			"docstatus": 1,
			"company": self.config.company,
			"custom_postex_account": self.config.name,
			"custom_postex_tracking_number": tracking,
			"custom_postex_status": "Booked" if tracking else "",
			"custom_courier": "PostEx",
			"custom_postex_booking_cancelled": 0,
			"custom_postex_booking_doubt": 0,
			"custom_postex_delivered_on": "",
			"custom_shopify_state": "",
			"shopify_order_number": "REF-1",
			"po_no": "REF-1",
		}
		data.update(values)
		return self.db.add_existing("Sales Order", data)

	def write(self, order, payload_data, tracking, **kwargs):
		result = empty_result()
		written = sync._write_payload(
			self.config,
			order,
			payload_data,
			tracking,
			result,
			**kwargs,
		)
		return written, result

	def record(self, tracking):
		return self.db.docs["PostEx Tracking Record"][
			tracking_history.key_for(self.config, tracking)
		]

	def test_feed_lifecycle_moves_forward_but_never_backwards(self):
		order = self.add_order("SO-LIFECYCLE", tracking="TRACK-LIFECYCLE")
		tracking_history.record_booking(
			self.config, order, "TRACK-LIFECYCLE", source="booking"
		)
		written, result = self.write(
			order, payload("TRACK-LIFECYCLE", "Delivered"), "TRACK-LIFECYCLE"
		)
		self.assertEqual(written, "TRACK-LIFECYCLE", result)
		self.assertIsNone(result.get("failures"))
		self.assertEqual(self.record("TRACK-LIFECYCLE")["lifecycle"], "Delivered")

		# A stale feed saying Booked cannot move a delivered identifier back.
		order["custom_postex_status"] = "Booked"
		written, result = self.write(
			order, payload("TRACK-LIFECYCLE", "Booked"), "TRACK-LIFECYCLE"
		)
		self.assertIsNone(written)
		self.assertEqual(self.record("TRACK-LIFECYCLE")["lifecycle"], "Delivered")
		self.assertIn("cannot become Booked", result["failures"][-1]["error"])

	def test_feed_switch_keeps_both_identifiers_and_is_replay_safe(self):
		order = self.add_order("SO-SWITCH", tracking="OLD-TRACK")
		tracking_history.record_booking(
			self.config, order, "OLD-TRACK", source="booking", expected_collection=4500
		)

		written, result = self.write(order, payload("NEW-TRACK"), "OLD-TRACK")

		self.assertEqual(written, "NEW-TRACK")
		self.assertEqual(order["custom_postex_tracking_number"], "NEW-TRACK")
		old = self.record("OLD-TRACK")
		new = self.record("NEW-TRACK")
		self.assertEqual(old["lifecycle"], "Superseded")
		self.assertEqual(old["sales_order"], "SO-SWITCH")
		self.assertEqual(new["role"], "Rebooking")
		self.assertEqual(new["replaces_tracking"], "OLD-TRACK")
		self.assertEqual(new["origin"], "sync")
		self.assertEqual(new["expected_collection"], 4500)

		# A repeated feed of the already-current identifier is idempotent.
		written_again, result_again = self.write(order, payload("NEW-TRACK"), "NEW-TRACK")
		self.assertEqual(written_again, "NEW-TRACK")
		self.assertEqual(result_again.get("failures"), None)
		self.assertEqual(len(self.docs("PostEx Tracking Record")), 2)
		self.assertEqual(self.record("NEW-TRACK")["last_seen_on"], new["last_seen_on"])
		self.assertEqual(self.record("OLD-TRACK")["lifecycle"], "Superseded")

	def test_switch_replay_finishes_after_the_history_was_written(self):
		order = self.add_order("SO-REPLAY", tracking="OLD-TRACK")
		tracking_history.record_booking(self.config, order, "OLD-TRACK", source="booking")
		written, _ = self.write(order, payload("NEW-TRACK"), "OLD-TRACK")
		self.assertEqual(written, "NEW-TRACK")

		# Simulate a crash after history was written but before the Sales Order
		# field moved: the same feed switch must finish without duplicating rows.
		self.frappe.db.set_value(
			"Sales Order", "SO-REPLAY", {"custom_postex_tracking_number": "OLD-TRACK"}
		)
		order["custom_postex_tracking_number"] = "OLD-TRACK"
		written, result = self.write(order, payload("NEW-TRACK"), "OLD-TRACK")
		self.assertEqual(written, "NEW-TRACK")
		self.assertEqual(order["custom_postex_tracking_number"], "NEW-TRACK")
		self.assertIsNone(result.get("failures"))
		self.assertEqual(len(self.docs("PostEx Tracking Record")), 2)
		self.assertEqual(self.record("NEW-TRACK")["replaces_tracking"], "OLD-TRACK")

	def test_terminal_cancellation_is_idempotent_but_not_revived(self):
		order = self.add_order("SO-TERMINAL", tracking="CANCELLED-TRACK")
		tracking_history.record_booking(
			self.config, order, "CANCELLED-TRACK", source="booking"
		)
		tracking_history.record_cancellation(
			self.config, order, "CANCELLED-TRACK", reason="Cancelled", source="booking"
		)
		written, result = self.write(order, payload("CANCELLED-TRACK", "Cancelled"), "CANCELLED-TRACK")
		self.assertEqual(written, "CANCELLED-TRACK")
		self.assertIsNone(result.get("failures"))
		self.assertEqual(self.record("CANCELLED-TRACK")["lifecycle"], "Cancelled")

		# The same identifier cannot come back as an active booking.
		self.frappe.db.set_value(
			"Sales Order", "SO-TERMINAL", {"custom_postex_status": "Cancelled"}
		)
		order["custom_postex_status"] = "Cancelled"
		written, result = self.write(order, payload("CANCELLED-TRACK", "Booked"), "CANCELLED-TRACK")
		self.assertIsNone(written)
		self.assertIn("cannot be adopted again", result["failures"][-1]["error"])

	def test_superseded_previous_is_valid_only_through_replaceable_lifecycle(self):
		order = self.add_order("SO-SUPERSEDED", tracking="OLD-TRACK")
		tracking_history.record_booking(self.config, order, "OLD-TRACK", source="booking")
		# Simulate a chain whose old identifier was already superseded by an
		# earlier courier change.  Replacing it explicitly must still work.
		self.frappe.db.set_value(
			"PostEx Tracking Record",
			tracking_history.key_for(self.config, "OLD-TRACK"),
			{"lifecycle": "Superseded"},
		)
		tracking_history.record_booking(
			self.config, order, "NEW-TRACK", source="sync", replaces_tracking="OLD-TRACK"
		)
		new = self.record("NEW-TRACK")
		self.assertEqual(new["role"], "Rebooking")
		self.assertEqual(new["replaces_tracking"], "OLD-TRACK")

	def test_feed_cannot_re_adopt_cancelled_tracking_after_order_is_cleared(self):
		order = self.add_order("SO-CANCELLED", tracking="OLD-TRACK")
		tracking_history.record_booking(self.config, order, "OLD-TRACK", source="booking")
		tracking_history.record_cancellation(
			self.config, order, "OLD-TRACK", reason="Customer cancelled", source="manual"
		)
		order["custom_postex_tracking_number"] = ""
		self.frappe.db.set_value(
			"Sales Order", "SO-CANCELLED", {"custom_postex_tracking_number": ""}
		)

		written, result = self.write(order, payload("OLD-TRACK"), "")

		self.assertIsNone(written)
		self.assertEqual(order["custom_postex_tracking_number"], "")
		self.assertEqual(self.record("OLD-TRACK")["lifecycle"], "Cancelled")
		self.assertIn("a cancelled or superseded identifier cannot be adopted again", result["failures"][-1]["error"])

	def test_stale_old_identifier_cannot_overwrite_the_current_switch(self):
		order = self.add_order("SO-STALE", tracking="")
		tracking_history.record_booking(self.config, order, "OLD-TRACK", source="booking")
		tracking_history.record_cancellation(
			self.config, order, "OLD-TRACK", reason="Cancelled", source="manual"
		)
		self.frappe.db.set_value(
			"Sales Order", "SO-STALE", {"custom_postex_tracking_number": "CURRENT-TRACK"}
		)
		order["custom_postex_tracking_number"] = "CURRENT-TRACK"
		tracking_history.record_booking(
			self.config, order, "CURRENT-TRACK", source="booking"
		)

		written, result = self.write(order, payload("OLD-TRACK"), "CURRENT-TRACK")

		self.assertIsNone(written)
		self.assertEqual(self.record("CURRENT-TRACK")["lifecycle"], "Booked")
		self.assertEqual(self.record("OLD-TRACK")["lifecycle"], "Cancelled")
		self.assertEqual(order["custom_postex_tracking_number"], "CURRENT-TRACK")
		self.assertIn("cannot replace", result["failures"][-1]["error"])

	def test_feed_cannot_take_tracking_owned_by_another_order(self):
		owner = self.add_order("SO-OWNER", tracking="STOLEN-TRACK")
		tracking_history.record_booking(
			self.config, owner, "STOLEN-TRACK", source="booking"
		)
		# The history owns the identifier even after its Sales Order field was cleared.
		self.frappe.db.set_value(
			"Sales Order", "SO-OWNER", {"custom_postex_tracking_number": ""}
		)
		owner["custom_postex_tracking_number"] = ""
		other = self.add_order("SO-OTHER", tracking="")
		self.frappe.db.set_value(
			"Sales Order", "SO-OTHER", {"custom_postex_tracking_number": ""}
		)

		written, result = self.write(other, payload("STOLEN-TRACK"), "")

		self.assertIsNone(written)
		self.assertEqual(other["custom_postex_tracking_number"], "")
		self.assertEqual(self.record("STOLEN-TRACK")["sales_order"], "SO-OWNER")
		self.assertEqual(len(self.docs("PostEx Tracking Record")), 1)
		self.assertIn("already recorded for Sales Order SO-OWNER", result["failures"][-1]["error"])

	def test_manual_link_records_adoption_with_manual_origin(self):
		order = self.add_order("SO-MANUAL", tracking="")
		order.as_dict = lambda: dict(order)
		order.add_comment = lambda **kwargs: None
		client = Mock()
		client.track_order.return_value = payload("MANUAL-TRACK", invoicePayment=4500)
		with (
			patch.object(api, "account_for_document", return_value=self.config),
			patch("postex_integration.utils.clear_failures", Mock()),
			patch.object(api.booking_module, "_log", Mock()),
			patch("postex_integration.client.PostExClient", return_value=client),
		):
			result = api.link_booking("SO-MANUAL", "MANUAL-TRACK")

		self.assertEqual(result["ok"], 1)
		self.assertEqual(order["custom_postex_tracking_number"], "MANUAL-TRACK")
		record = self.record("MANUAL-TRACK")
		self.assertEqual(record["origin"], "manual")
		self.assertEqual(record["sales_order"], "SO-MANUAL")
		self.assertEqual(record["expected_collection"], 4500)

	def test_manual_link_refuses_cancelled_identifier_without_writing(self):
		order = self.add_order("SO-MANUAL-CANCELLED", tracking="")
		order.as_dict = lambda: dict(order)
		order.add_comment = lambda **kwargs: None
		tracking_history.record_booking(
			self.config, order, "CANCELLED-TRACK", source="booking"
		)
		tracking_history.record_cancellation(
			self.config, order, "CANCELLED-TRACK", reason="Cancelled", source="manual"
		)
		order["custom_postex_tracking_number"] = ""
		self.frappe.db.set_value(
			"Sales Order", "SO-MANUAL-CANCELLED", {"custom_postex_tracking_number": ""}
		)
		client = Mock()
		client.track_order.return_value = payload("CANCELLED-TRACK")
		with (
			patch.object(api, "account_for_document", return_value=self.config),
			patch("postex_integration.utils.clear_failures", Mock()),
			patch.object(api.booking_module, "_log", Mock()),
			patch("postex_integration.client.PostExClient", return_value=client),
		):
			with self.assertRaisesRegex(ValueError, "a cancelled or superseded identifier cannot be adopted again"):
				api.link_booking("SO-MANUAL-CANCELLED", "CANCELLED-TRACK")

		self.assertEqual(order["custom_postex_tracking_number"], "")
		self.assertEqual(self.record("CANCELLED-TRACK")["lifecycle"], "Cancelled")
		self.assertEqual(len(self.docs("PostEx Tracking Record")), 1)
