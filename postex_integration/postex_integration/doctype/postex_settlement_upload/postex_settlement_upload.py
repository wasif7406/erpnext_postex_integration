import frappe
from frappe.model.document import Document

from postex_integration.upload_review import FINAL, INPUTS, review_key


class PostExSettlementUpload(Document):
	"""Only the reconciliation service can advance the state or write evidence."""

	def validate(self):
		before = self.get_doc_before_save()
		if before and before.status in FINAL:
			frappe.throw(frappe._('Applied uploads are immutable. Create a new upload.'))
		if self.flags.get('postex_reconciling'):
			return
		if before and before.status == 'Applying':
			frappe.throw(frappe._('Apply in progress. For an interrupted run, use Check again.'))
		if not before or any(str(before.get(k) or '') != str(self.get(k) or '') for k in INPUTS):
			self.status = 'Draft'
			for key in ('checked_on', 'applied_on', 'check_digest', 'summary', 'outcome_summary', 'cpr_summary'):
				self.set(key, None)
			for key in ('zero_review', 'exceptions', 'booked'):
				self.set(key, [])
			for key in ('wallet_difference_count', 'rows', 'skipped_before_cutover', 'settled', 'already_paid', 'return_charges',
			            'return_already_booked', 'nothing_due', 'unpaid', 'partial_count'):
				self.set(key, 0)
			return
		for key in ('status', 'check_digest', 'checked_on', 'applied_on'):
			self.set(key, before.get(key))
		old = before.get('zero_review') or []
		new = self.get('zero_review') or []
		if [review_key(r) for r in new] != [review_key(r) for r in old]:
			frappe.throw(frappe._('Review rows changed. Run Check again.'))
		for row, previous in zip(new, old):
			for field in ('fee', 'customer_name', 'invoice', 'fee_entry', 'notes'):
				row.set(field, previous.get(field))
