"""Text composition for the PostEx add-order payload (no frappe needed)."""

import unittest

from postex_integration.order_text import (
	NOTE_LIMIT,
	OPEN_PARCEL_TEXT,
	order_detail_text,
	parcel_note_text,
)


class TestOrderDetail(unittest.TestCase):
	def test_item_names_joined(self):
		self.assertEqual(order_detail_text(["Shirt", "Shoes"]), "Shirt, Shoes")

	def test_blank_names_are_dropped(self):
		self.assertEqual(order_detail_text(["Shirt", "", None, "  "]), "Shirt")

	def test_falls_back_to_the_account_default(self):
		self.assertEqual(order_detail_text([], "Order"), "Order")

	def test_falls_back_to_order_when_nothing_is_set(self):
		self.assertEqual(order_detail_text([], ""), "Order")
		self.assertEqual(order_detail_text(None, None), "Order")

	def test_allow_open_is_appended(self):
		self.assertEqual(
			order_detail_text(["Shirt"], "Order", allow_open=True),
			f"Shirt, {OPEN_PARCEL_TEXT}",
		)

	def test_allow_open_is_not_repeated(self):
		self.assertEqual(
			order_detail_text(["Shirt, Allowed to open"], allow_open=True),
			"Shirt, Allowed to open",
		)
		self.assertEqual(
			order_detail_text([], "Allowed To Open", allow_open=True),
			"Allowed To Open",
		)

	def test_allow_open_off_is_unchanged(self):
		self.assertEqual(order_detail_text(["Shirt"], allow_open=False), "Shirt")


class TestParcelNote(unittest.TestCase):
	def test_trims_and_keeps_line_breaks(self):
		self.assertEqual(parcel_note_text("  Call before delivery  "), "Call before delivery")
		self.assertEqual(parcel_note_text("Call\r\nRing twice"), "Call\nRing twice")

	def test_empty_values(self):
		for value in (None, "", "   \n "):
			with self.subTest(value=value):
				self.assertEqual(parcel_note_text(value), "")

	def test_caps_the_note(self):
		note = "x" * (NOTE_LIMIT + 20)
		self.assertEqual(len(parcel_note_text(note)), NOTE_LIMIT)
		self.assertEqual(len(parcel_note_text(note, limit=10)), 10)


if __name__ == "__main__":
	unittest.main()
