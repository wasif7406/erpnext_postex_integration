import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint

from postex_integration.config import ensure_single_default, validate_mapping
from postex_integration.history_setup import HISTORY_INPUTS, HISTORY_METADATA


class PostExAccount(Document):
	def validate(self):
		self.validate_company()
		self.validate_name_per_company()
		ensure_single_default(self)
		validate_mapping(self)
		self.validate_auto_booking_policy()
		self.validate_historical_baseline()
		self.validate_warnings()

	def on_update(self):
		frappe.clear_cache()

	def on_trash(self):
		in_use = frappe.db.count("Sales Order", {"custom_postex_account": self.name})
		if in_use:
			frappe.throw(
				_(
					"PostEx Account {0} is used by {1} Sales Order(s). "
					"Disable it instead of deleting it."
				).format(self.name, in_use)
			)

	# ------------------------------------------------------------------
	def validate_company(self):
		if not self.company:
			frappe.throw(_("Company is required."))
		if not frappe.db.exists("Company", self.company):
			frappe.throw(_("Company {0} does not exist.").format(self.company))

	def validate_name_per_company(self):
		duplicate = frappe.db.get_value(
			"PostEx Account",
			{
				"company": self.company,
				"account_name": self.account_name,
				"name": ("!=", self.name or ""),
			},
			"name",
		)
		if duplicate:
			frappe.throw(
				_("Account name {0} already exists for {1} ({2}).").format(
					self.account_name, self.company, duplicate
				)
			)

	def validate_auto_booking_policy(self):
		"""Each auto-booking row must name an item **or** an item group, not both.

		An empty table with the gate ticked means "no restriction" (see
		`gates.product_gate_blocker`), so it is allowed — but say so, because a
		merchant who ticked the box usually expects a restriction.
		"""
		seen = set()
		for row in self.auto_booking_items or []:
			item, group = (row.item_code or "").strip(), (row.item_group or "").strip()
			if not item and not group:
				frappe.throw(
					_("Auto-Book Products row {0}: set an Item or an Item Group.").format(row.idx)
				)
			if item and group:
				frappe.throw(
					_(
						"Auto-Book Products row {0}: use either an Item or an Item Group, not both."
					).format(row.idx)
				)
			key = item or group
			if key in seen:
				frappe.throw(
					_("Auto-Book Products: {0} is listed twice.").format(key)
				)
			seen.add(key)

		if cint(self.enable_item_gate) and not (self.auto_booking_items or []):
			frappe.msgprint(
				_(
					"\"Only Auto-Book Listed Products\" is on but the list is empty, so every "
					"product is still auto-booked. Add the products ERPNext may book."
				),
				indicator="orange",
				alert=True,
			)

	def validate_historical_baseline(self):
		"""Only the preview/confirm service may advance or rewrite baseline metadata.

		A saved Previewed baseline is invalidated when an input changes; a
		Confirmed baseline is immutable.  Unrelated edits to the account do not
		erase a preview or confirmation.  Frappe fields are read-only on the form
		but that alone is not an API boundary.
		"""
		if getattr(self.flags, "postex_history_setup", False):
			return
		if not str(self.get("historical_baseline_method") or "").strip():
			self.set("historical_baseline_method", "Matched Journal Entry")
		before = self.get_doc_before_save()
		if not before:
			self.set("historical_status", "Not Set")
			for fieldname in HISTORY_METADATA:
				if fieldname == "historical_status":
					continue
				self.set(fieldname, 0 if fieldname in ("historical_parcel_count", "historical_amount") else None)
			return
		if str(before.get("historical_status") or "") == "Confirmed":
			for fieldname in HISTORY_INPUTS:
				if str(before.get(fieldname) or "") != str(self.get(fieldname) or ""):
					frappe.throw(
						_(
							"Confirmed historical coverage is immutable. "
							"Its source, cutoff, Journal Entry or method cannot be changed."
						)
					)
			for fieldname in HISTORY_METADATA:
				self.set(fieldname, before.get(fieldname))
			return
		changed = any(
			str(before.get(fieldname) or "") != str(self.get(fieldname) or "")
			for fieldname in HISTORY_INPUTS
		)
		if changed:
			self.set("historical_status", "Not Set")
			for fieldname in HISTORY_METADATA:
				if fieldname == "historical_status":
					continue
				self.set(fieldname, 0 if fieldname in ("historical_parcel_count", "historical_amount") else None)
			return
		# Metadata is server-owned; preserve it even if a direct API caller tries
		# to submit a fabricated Confirmed state along with another edit.
		for fieldname in HISTORY_METADATA:
			self.set(fieldname, before.get(fieldname))

	def validate_warnings(self):
		if self.enabled and not self.is_default and not self._company_has_default():
			frappe.msgprint(
				_(
					"{0} now has several enabled PostEx Accounts and none is Default. "
					"Automatic flows (auto booking, unassigned orders) will refuse to run "
					"until one is flagged as Default."
				).format(self.company),
				indicator="orange",
				alert=True,
			)
		if self.dry_run and self.enable_auto_booking:
			frappe.msgprint(
				_("Dry run is on, so auto booking will not send anything to PostEx."),
				indicator="orange",
				alert=True,
			)
		if self.enable_auto_booking and not (self.pickup_address or "").strip():
			frappe.msgprint(
				_("Auto booking is on but no pickup address is set; bookings will fail."),
				indicator="orange",
				alert=True,
			)
		if self.enabled and not self.get_password("api_token", raise_exception=False):
			frappe.msgprint(
				_("No API token set: sync, booking and settlement will be skipped."),
				indicator="orange",
				alert=True,
			)
		if not self.get_password("webhook_secret", raise_exception=False):
			frappe.msgprint(
				_("No webhook secret set: the PostEx webhook endpoint will reject calls."),
				indicator="orange",
				alert=True,
			)

	def _company_has_default(self) -> bool:
		"""True when another enabled account of this company is flagged Default."""
		return bool(
			frappe.db.exists(
				"PostEx Account",
				{
					"company": self.company,
					"enabled": 1,
					"is_default": 1,
					"name": ("!=", self.name or ""),
				},
			)
		)
