import frappe
from frappe import _
from frappe.model.document import Document

from postex_integration import parcel_store

DOCTYPE = "PostEx Settlement Record"


def _forbidden():
	frappe.throw(
		_(
			"Settlement records are internal audit evidence. They can only be changed "
			"through reconciliation or the Restore To Unresolved action."
		),
		frappe.ValidationError,
	)


@frappe.whitelist()
def restore_to_unresolved(name):
	"""Re-enable one excluded Replacement so evidence must verify it again.

	Only the reversible user action is exposed here. The store applies role and
	company permissions and keeps the first source, snapshot and prior evidence;
	the restored status is Unresolved, never a fresh Posted claim.
	"""
	if not name:
		frappe.throw(_("A settlement record is required."))
	doc = frappe.get_doc(DOCTYPE, name)
	doc.check_permission("write")
	if doc.get("event") != "Replacement" or doc.get("status") != "Excluded":
		frappe.throw(_("Only an excluded Replacement record can be restored."))
	config = frappe._dict(name=doc.get("account"), company=doc.get("company"))
	try:
		parcel_store.restore(config, doc.get("tracking"), "Replacement")
		frappe.db.commit()
	except Exception:
		frappe.db.rollback()
		raise
	return parcel_store.get(config, doc.get("tracking"), "Replacement")


class PostExSettlementRecord(Document):
	"""Read-only audit record; parcel_store writes through guarded SQL."""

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
