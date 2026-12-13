"""Pure text helpers for the PostEx add-order payload.

Kept free of `frappe` imports so the composition rules can be unit-tested
without a bench. `booking.build_payload` is the only caller.
"""

# The exact wording printed on the parcel. PostEx shows it as the Order Detail
# and the rider reads it before handing the parcel over.
OPEN_PARCEL_TEXT = "Allowed to open"

# PostEx accepts a short note; the portal's Notes box is meant for one or two
# lines ("Call before delivery"), not a document. Keep the payload well inside
# any server-side limit instead of letting it be rejected or trimmed silently.
NOTE_LIMIT = 500


def order_detail_text(items, default_detail="", allow_open=False) -> str:
	"""The `orderDetail` string: item names, then "Allowed to open" if asked.

	`allow_open` is already a bool at this point (`booking` converts the Check
	field with `cint`, so the string "0" cannot be mistaken for true).
	"""
	names = [str(name).strip() for name in (items or []) if str(name or "").strip()]
	text = ", ".join(names)
	if not text:
		text = (default_detail or "").strip() or "Order"
	if allow_open and OPEN_PARCEL_TEXT.lower() not in text.lower():
		text = f"{text}, {OPEN_PARCEL_TEXT}"
	return text


def parcel_note_text(note, limit: int = NOTE_LIMIT) -> str:
	"""A Shopify note, normalised for the PostEx `transactionNotes`."""
	if not note:
		return ""
	text = str(note).replace("\r\n", "\n").replace("\r", "\n").strip()
	if limit and len(text) > limit:
		text = text[:limit].rstrip()
	return text
