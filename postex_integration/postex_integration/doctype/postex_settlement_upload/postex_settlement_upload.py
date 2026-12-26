import frappe
from frappe.model.document import Document

from postex_integration.upload_review import FINAL, INPUTS, review_key

DECISIONS = ("", "Add", "Skip", "Exclude")
AUDIT_TABLES = {
	"parcel_outcomes": ("tracking", "event", "order_ref", "outcome", "reason", "amount", "record"),
	"exceptions": (
		"result",
		"order_ref",
		"tracking",
		"invoice",
		"cod",
		"paid",
		"short",
		"detail",
	),
	"booked": ("kind", "document_type", "document_name"),
}
AUDIT_SCALARS = (
	"summary",
	"outcome_summary",
	"cpr_summary",
	"checked_actions",
	"wallet_difference_count",
	"rows",
	"skipped_before_cutover",
	"settled",
	"already_paid",
	"return_charges",
	"return_already_booked",
	"nothing_due",
	"unpaid",
	"partial_count",
	"checked_on",
	"applied_on",
)
ZERO_IMMUTABLE = ("fee", "customer_name", "invoice", "fee_entry", "notes")
ZERO_EDITABLE = ("decision", "reason", "customer", "item_code", "qty", "warehouse")


class PostExSettlementUpload(Document):
	"""Only the reconciliation service can advance the state or write audit evidence."""

	def validate(self):
		before = self.get_doc_before_save()
		if before and before.status in FINAL:
			frappe.throw(frappe._("Applied uploads are immutable. Create a new upload."))

		token = self.flags.get("postex_reconciling")
		if token is not None:
			from postex_integration.upload_review import RECONCILING

			if token is not RECONCILING:
				frappe.throw(frappe._("Invalid settlement reconciliation token."))
			return

		if hasattr(self, "allow_full_history"):
			# Preserve a historical 1 for the audit trail, but never let a new
			# upload enable the old full-history bypass (or turn it back on).
			if before is None or not before.get("allow_full_history"):
				self.allow_full_history = 0
			else:
				self.allow_full_history = before.get("allow_full_history")

		if before and before.status == "Applying":
			frappe.throw(
				frappe._("Apply in progress. For an interrupted run, use Check again.")
			)

		if not before or any(
			str(before.get(k) or "") != str(self.get(k) or "") for k in INPUTS
		):
			self._reset_audit_state()
			return

		# Ordinary saves may edit only inputs and (while Checked) the zero-COD
		# decisions. Restore every server-owned field/table so a read-only flag
		# cannot be bypassed with a direct REST save.
		for key in ("status", "check_digest", "checked_on", "applied_on"):
			self.set(key, before.get(key))
		for key in AUDIT_SCALARS:
			self.set(key, before.get(key))
		for fieldname, allowed in AUDIT_TABLES.items():
			self._restore_table(fieldname, before.get(fieldname) or [], allowed)

		old_rows = list(before.get("zero_review") or [])
		new_rows = list(self.get("zero_review") or [])
		if [review_key(row) for row in new_rows] != [review_key(row) for row in old_rows]:
			frappe.throw(frappe._("Review rows changed. Run Check again."))

		editable = before.status == "Checked"
		for row, previous in zip(new_rows, old_rows):
			for fieldname in ZERO_IMMUTABLE:
				row.set(fieldname, previous.get(fieldname))
			if not editable:
				for fieldname in ZERO_EDITABLE:
					row.set(fieldname, previous.get(fieldname))
				continue
			decision = str(row.get("decision") or "")
			if decision not in DECISIONS:
				frappe.throw(frappe._("Zero-COD decision must be Add, Skip or Exclude."))
			reason = str(row.get("reason") or "").strip()
			if decision == "Exclude":
				if not reason:
					frappe.throw(
						frappe._("Zero-COD row {0}: a reason is required to Exclude it.").format(
							row.get("tracking") or row.get("ref") or ""
						)
					)
				row.set("reason", reason)
			else:
				row.set("reason", "")

	def _reset_audit_state(self):
		self.status = "Draft"
		for key in (
			"checked_on",
			"applied_on",
			"check_digest",
			"summary",
			"outcome_summary",
			"cpr_summary",
			"checked_actions",
		):
			self.set(key, None)
		self.set("zero_review", [])
		self.set("parcel_outcomes", [])
		self.set("exceptions", [])
		self.set("booked", [])
		for key in (
			"wallet_difference_count",
			"rows",
			"skipped_before_cutover",
			"settled",
			"already_paid",
			"return_charges",
			"return_already_booked",
			"nothing_due",
			"unpaid",
			"partial_count",
		):
			self.set(key, 0)

	def _restore_table(self, fieldname, rows, allowed):
		self.set(fieldname, [])
		for row in rows:
			self.append(fieldname, {key: row.get(key) for key in allowed})
