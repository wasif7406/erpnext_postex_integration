"""Custom fields the integration needs on Sales Order / Sales Invoice.

They are created from code (not shipped as fixtures) so that installing the
app on an existing site never rewrites labels, positions or list settings the
merchant already customised. `ensure_custom_fields` is idempotent and only
creates what is missing.
"""

import frappe

from .constants import STATUS_OPTIONS

COURIER_OPTIONS = "\nPostEx\nQuick Delivery\nMissing Data\nFast And Quick"
PAYMENT_OPTIONS = "\nNot Paid\nPaid\nPaid (Approx)\nNo Payment Due"
STATUS_OPTIONS_TEXT = "\n" + "\n".join(STATUS_OPTIONS)

# Field order is driven purely by insert_after, so the list is ordered.
SALES_ORDER_FIELDS = [
	{
		"fieldname": "custom_postex_section",
		"label": "Courier Detail",
		"fieldtype": "Section Break",
		"insert_after": "column_break1",
		"print_hide": 1,
	},
	{
		"fieldname": "custom_courier",
		"label": "Courier Issued",
		"fieldtype": "Select",
		"options": COURIER_OPTIONS,
		"insert_after": "custom_postex_section",
		"in_list_view": 1,
		"in_standard_filter": 1,
	},
	{
		"fieldname": "custom_postex_account",
		"label": "PostEx Account",
		"fieldtype": "Link",
		"options": "PostEx Account",
		"insert_after": "custom_courier",
		"in_standard_filter": 1,
		"description": "Which PostEx merchant account books and settles this order (link filtered by company).",
	},
	{
		"fieldname": "custom_postex_status",
		"label": "Courier Status",
		"fieldtype": "Select",
		"options": STATUS_OPTIONS_TEXT,
		"insert_after": "custom_postex_account",
		"in_list_view": 1,
		"in_standard_filter": 1,
		"read_only": 1,
	},
	{
		"fieldname": "custom_postex_status_changed_on",
		"label": "Courier Status Changed On",
		"fieldtype": "Datetime",
		"insert_after": "custom_postex_status",
		"read_only": 1,
		"description": "Set every time the courier status actually changes; drives the 45-day late-return sweep.",
	},
	{
		"fieldname": "custom_postex_delivered_on",
		"label": "Courier Delivered On",
		"fieldtype": "Date",
		"insert_after": "custom_postex_status_changed_on",
		"read_only": 1,
		"description": "Delivery date reported by PostEx. The Delivery Note and the Sales Invoice are posted on it, so revenue lands in the month it was earned.",
	},
	{
		"fieldname": "custom_postex_review_reason",
		"label": "Auto-Booking Held",
		"fieldtype": "Data",
		"insert_after": "custom_postex_tracking_number",
		"read_only": 1,
		"in_standard_filter": 1,
		"description": "Set when the return-risk gate held this order for manual review instead of booking it automatically.",
	},
	{
		"fieldname": "custom_postex_last_synced_on",
		"label": "Courier Last Synced On",
		"fieldtype": "Datetime",
		"insert_after": "custom_postex_delivered_on",
		"read_only": 1,
	},
	{
		"fieldname": "custom_postex_last_attempt_on",
		"label": "Courier Last Attempt On",
		"fieldtype": "Datetime",
		"insert_after": "custom_postex_last_synced_on",
		"read_only": 1,
		"description": "Stamped on every sync attempt, success or failure. This is the sync cursor: the oldest attempt is polled first, so no order can be starved.",
	},
	{
		"fieldname": "custom_postex_sync_failures",
		"label": "Courier Sync Failures",
		"fieldtype": "Int",
		"default": "0",
		"insert_after": "custom_postex_last_attempt_on",
		"read_only": 1,
		"description": "Consecutive failures. Reset on success; 5 in a row quarantines the order.",
	},
	{
		"fieldname": "custom_postex_needs_attention",
		"label": "Courier Needs Attention",
		"fieldtype": "Check",
		"default": "0",
		"insert_after": "custom_postex_sync_failures",
		"read_only": 1,
		"description": "Quarantined after repeated failures: excluded from every automatic sweep. Use Re-queue for sync to clear it.",
	},
	{
		"fieldname": "custom_postex_booking_doubt",
		"label": "Booking Unconfirmed",
		"fieldtype": "Check",
		"default": "0",
		"insert_after": "custom_postex_needs_attention",
		"read_only": 1,
		"description": "The last booking call failed after it may have reached PostEx. Nothing retries automatically: check the reference at PostEx, then use 'Clear booking doubt'.",
	},
	{
		"fieldname": "custom_postex_delivery_fee",
		"label": "PostEx Delivery Fee",
		"fieldtype": "Currency",
		"insert_after": "custom_postex_needs_attention",
		"read_only": 1,
	},
	{
		"fieldname": "custom_postex_delivery_tax",
		"label": "PostEx Fee Tax",
		"fieldtype": "Currency",
		"insert_after": "custom_postex_delivery_fee",
		"read_only": 1,
	},
	{
		"fieldname": "custom_postex_reversal_fee",
		"label": "PostEx Return Fee",
		"fieldtype": "Currency",
		"insert_after": "custom_postex_delivery_tax",
		"read_only": 1,
	},
	{
		"fieldname": "custom_postex_reversal_tax",
		"label": "PostEx Return Fee Tax",
		"fieldtype": "Currency",
		"insert_after": "custom_postex_reversal_fee",
		"read_only": 1,
	},
	{
		"fieldname": "custom_create_postex_booking",
		"label": "Create PostEx Booking",
		"fieldtype": "Button",
		"insert_after": "custom_postex_reversal_tax",
	},
	{
		"fieldname": "custom_cancel_postex_booking",
		"label": "Cancel PostEx Booking",
		"fieldtype": "Button",
		"insert_after": "custom_create_postex_booking",
	},
	{
		"fieldname": "custom_postex_booking_cancelled",
		"label": "Booking Cancelled",
		"fieldtype": "Check",
		"default": "0",
		"insert_after": "custom_cancel_postex_booking",
		"read_only": 1,
		"description": "The booking was cancelled at PostEx and taken out of the automatic sync. Use 'Reopen PostEx Booking' to bring it back.",
	},
	{
		"fieldname": "custom_postex_cancelled_on",
		"label": "Booking Cancelled On",
		"fieldtype": "Datetime",
		"insert_after": "custom_postex_booking_cancelled",
		"read_only": 1,
	},
	{
		"fieldname": "custom_postex_cancel_reason",
		"label": "Cancellation Reason",
		"fieldtype": "Data",
		"insert_after": "custom_postex_cancelled_on",
		"read_only": 1,
	},
	{
		"fieldname": "custom_postex_col_break",
		"label": None,
		"fieldtype": "Column Break",
		"insert_after": "custom_postex_cancel_reason",
	},
	{
		"fieldname": "custom_postex_tracking_number",
		"label": "Courier Tracking ID",
		"fieldtype": "Data",
		"insert_after": "custom_postex_col_break",
		"in_standard_filter": 1,
		"read_only": 1,
	},
	{
		"fieldname": "custom_postex_replacement_of",
		"label": "Replacement Of",
		"fieldtype": "Link",
		"options": "Sales Order",
		"insert_after": "custom_postex_tracking_number",
		"read_only": 1,
		"in_standard_filter": 1,
		"description": "Original order explicitly selected when this replacement was reviewed. Never inferred automatically.",
	},
	{
		"fieldname": "custom_postex_replacement_reason",
		"label": "Replacement Reason",
		"fieldtype": "Small Text",
		"insert_after": "custom_postex_replacement_of",
		"read_only": 1,
	},
	{
		"fieldname": "custom_fetch_postex_status",
		"label": "Fetch PostEx Status",
		"fieldtype": "Button",
		"insert_after": "custom_postex_replacement_reason",
	},
	{
		"fieldname": "custom_postex_pickup_entry",
		"label": "Courier Pickup Entry",
		"fieldtype": "Link",
		"options": "Stock Entry",
		"insert_after": "custom_fetch_postex_status",
		"read_only": 1,
	},
	{
		"fieldname": "custom_postex_delivery_note",
		"label": "Courier Delivery Note",
		"fieldtype": "Link",
		"options": "Delivery Note",
		"insert_after": "custom_postex_pickup_entry",
		"read_only": 1,
	},
	{
		"fieldname": "custom_postex_return_entry",
		"label": "Courier Return Entry",
		"fieldtype": "Link",
		"options": "Stock Entry",
		"insert_after": "custom_postex_delivery_note",
		"read_only": 1,
	},
	{
		"fieldname": "custom_postex_return_charges_entry",
		"label": "Courier Return Charges Entry",
		"fieldtype": "Link",
		"options": "Journal Entry",
		"insert_after": "custom_postex_return_entry",
		"read_only": 1,
	},
	{
		"fieldname": "custom_postex_sales_invoice",
		"label": "Courier Sales Invoice",
		"fieldtype": "Link",
		"options": "Sales Invoice",
		"insert_after": "custom_postex_return_charges_entry",
		"read_only": 1,
	},
	{
		"fieldname": "custom_postex_payout_entry",
		"label": "Courier Payout Entry",
		"fieldtype": "Link",
		"options": "Payment Entry",
		"insert_after": "custom_postex_sales_invoice",
		"read_only": 1,
	},
	{
		"fieldname": "custom_postex_settled_on",
		"label": "Courier Settled On",
		"fieldtype": "Date",
		"insert_after": "custom_postex_payout_entry",
		"read_only": 1,
	},
	{
		"fieldname": "custom_postex_charges_entry",
		"label": "Courier Charges Entry",
		"fieldtype": "Link",
		"options": "Journal Entry",
		"insert_after": "custom_postex_settled_on",
		"read_only": 1,
	},
	{
		"fieldname": "custom_postex_payout_checked_on",
		"label": "Courier Payout Checked On",
		"fieldtype": "Datetime",
		"insert_after": "custom_postex_charges_entry",
		"read_only": 1,
		"description": "Settlement cursor: the least recently checked order is polled first, so no invoice can be starved by 40 others.",
	},
	{
		"fieldname": "custom_postex_closed_on",
		"label": "Courier Closed On",
		"fieldtype": "Datetime",
		"insert_after": "custom_postex_payout_checked_on",
		"read_only": 1,
		"description": "Set when the courier outcome was terminal and the Sales Order was closed by the integration. Cleared automatically if the parcel revives.",
	},
	{
		"fieldname": "custom_postex_loss_entry",
		"label": "Courier Loss Entry",
		"fieldtype": "Link",
		"options": "Stock Entry",
		"insert_after": "custom_postex_closed_on",
		"read_only": 1,
		"description": "Material Issue that wrote off the in-transit stock for a lost, damaged or stolen parcel.",
	},
	{
		"fieldname": "custom_postex_terminal_entry",
		"label": "Courier Terminal Charges",
		"fieldtype": "Link",
		"options": "Journal Entry",
		"insert_after": "custom_postex_loss_entry",
		"read_only": 1,
		"description": "Delivery/reversal cost of a parcel that did not result in a sale (lost, damaged, cancelled).",
	},
]

# No section break on Sales Invoice on purpose: sites that already use the
# single-company integration have an established layout, and adding a break in
# the middle of it only creates an empty-looking section.
SALES_INVOICE_FIELDS = [
	{
		"fieldname": "custom_postex_tracking_number",
		"label": "Courier Tracking ID",
		"fieldtype": "Data",
		"insert_after": "remarks",
		"in_standard_filter": 1,
		"read_only": 1,
	},
	{
		"fieldname": "custom_courier",
		"label": "Courier Issued",
		"fieldtype": "Select",
		"options": COURIER_OPTIONS,
		"insert_after": "custom_postex_tracking_number",
		"in_list_view": 1,
		"in_standard_filter": 1,
	},
	{
		"fieldname": "custom_postex_account",
		"label": "PostEx Account",
		"fieldtype": "Link",
		"options": "PostEx Account",
		"insert_after": "custom_courier",
		"in_standard_filter": 1,
		"read_only": 1,
	},
	{
		"fieldname": "custom_postex_status",
		"label": "Courier Status",
		"fieldtype": "Select",
		"options": STATUS_OPTIONS_TEXT,
		"insert_after": "custom_postex_account",
		"in_list_view": 1,
		"in_standard_filter": 1,
		"read_only": 1,
	},
	{
		"fieldname": "custom_courier_payment_status",
		"label": "Courier Payment",
		"fieldtype": "Select",
		"options": PAYMENT_OPTIONS,
		"insert_after": "custom_postex_status",
		"in_list_view": 1,
		"in_standard_filter": 1,
	},
	{
		"fieldname": "custom_courier_paid_on",
		"label": "Courier Paid On",
		"fieldtype": "Date",
		"insert_after": "custom_courier_payment_status",
		"read_only": 1,
	},
	{
		"fieldname": "custom_postex_delivery_fee",
		"label": "PostEx Delivery Fee",
		"fieldtype": "Currency",
		"insert_after": "custom_courier_paid_on",
		"read_only": 1,
	},
	{
		"fieldname": "custom_postex_delivery_tax",
		"label": "PostEx Fee Tax",
		"fieldtype": "Currency",
		"insert_after": "custom_postex_delivery_fee",
		"read_only": 1,
	},
	{
		"fieldname": "custom_postex_settled_on",
		"label": "Courier Settled On",
		"fieldtype": "Date",
		"insert_after": "custom_postex_delivery_tax",
		"read_only": 1,
	},
	{
		"fieldname": "custom_postex_payout_entry",
		"label": "Courier Payout Entry",
		"fieldtype": "Link",
		"options": "Payment Entry",
		"insert_after": "custom_postex_settled_on",
		"read_only": 1,
	},
	{
		"fieldname": "custom_postex_charges_entry",
		"label": "Courier Charges Entry",
		"fieldtype": "Link",
		"options": "Journal Entry",
		"insert_after": "custom_postex_payout_entry",
		"read_only": 1,
	},
]


def ensure_custom_fields():
	"""Create only the fields that are missing. Never updates existing ones."""
	created = []
	for doctype, specs in (
		("Sales Order", SALES_ORDER_FIELDS),
		("Sales Invoice", SALES_INVOICE_FIELDS),
	):
		for spec in specs:
			spec = {k: v for k, v in spec.items() if v is not None}
			name = f"{doctype}-{spec['fieldname']}"
			if frappe.db.exists("Custom Field", name):
				continue
			if frappe.get_meta(doctype).has_field(spec["fieldname"]):
				# Field exists as a standard field of a future ERPNext version.
				continue
			from frappe.custom.doctype.custom_field.custom_field import create_custom_field

			df = dict(spec)
			df["dt"] = doctype
			df["is_system_generated"] = 0
			try:
				create_custom_field(doctype, df, ignore_validate=True)
				created.append(name)
			except Exception:
				frappe.log_error(
					title="PostEx: could not create custom field",
					message=f"{name}\n{frappe.get_traceback()}",
				)
	frappe.clear_cache()
	return created
