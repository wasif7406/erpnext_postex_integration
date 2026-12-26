import frappe
from frappe import _
from frappe.model.document import Document


def _forbidden():
	frappe.throw(
		_("Settlement evidence is append-only and is written only by reconciliation."),
		frappe.ValidationError,
	)


class PostExSettlementEvidence(Document):
	"""Append-only proof; parcel_store inserts evidence inside its transaction."""

	def validate(self):
		_forbidden()

	def before_insert(self):
		_forbidden()

	def before_save(self):
		_forbidden()

	def db_insert(self, *args, **kwargs):
		_forbidden()

	def db_update(self, *args, **kwargs):
		_forbidden()

	def db_set(self, *args, **kwargs):
		_forbidden()

	def on_trash(self):
		_forbidden()

	def before_delete(self):
		_forbidden()
