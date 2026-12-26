// Settlement records are audit evidence. The only user action is re-enabling
// an excluded Replacement; it returns to Unresolved and must verify again.
frappe.ui.form.on("PostEx Settlement Record", {
	refresh(frm) {
		if (frm.doc.status !== "Excluded" || frm.doc.event !== "Replacement") {
			return;
		}
		frm.add_custom_button(__("Restore to Unresolved"), () => {
			frappe.confirm(
				__(
					"Make this excluded replacement available for reconciliation again? " +
					"Existing source, snapshot and evidence are kept; the next check must verify the accounting before it can be posted."
				),
				() => {
					frappe.call({
						method:
							"postex_integration.postex_integration.doctype.postex_settlement_record.postex_settlement_record.restore_to_unresolved",
						args: { name: frm.doc.name },
						freeze: true,
						freeze_message: __("Restoring..."),
						callback: (r) => {
							if (r.exc) {
								return;
							}
							frm.reload_doc();
							frappe.show_alert({
								message: __("Restored to Unresolved. Reconciliation must verify it again."),
								indicator: "blue",
							});
						},
					});
				}
			);
		});
	},
});
