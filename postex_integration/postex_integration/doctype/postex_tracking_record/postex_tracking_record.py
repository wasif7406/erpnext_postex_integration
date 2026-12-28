import frappe
from frappe import _
from frappe.model.document import Document


def _forbidden():
	frappe.throw(
		_(
			"PostEx tracking history is an internal audit record. It can only be "
			"changed by booking, cancellation and settlement evidence processing."
		),
		frappe.ValidationError,
	)


class PostExTrackingRecord(Document):
	"""Read-only evidence outside the internal store's guarded transaction."""

	def validate(self):
		# tracking_history sets this server-only flag on its new record. Desk saves
		# and direct REST edits do not have it and are refused.
		if not getattr(getattr(self, "flags", None), "postex_tracking_store", False):
			_forbidden()

	def on_trash(self):
		_forbidden()

	def before_delete(self):
		_forbidden()
