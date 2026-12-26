// PostEx Account: filter every mapping dropdown by the selected company and
// expose the operational actions (provision, webhook URL, sync, settle).
frappe.ui.form.on("PostEx Account", {
	refresh(frm) {
		set_mapping_queries(frm);
		configure_historical_setup(frm);
		if (frm.is_new()) {
			return;
		}
		if (frm.doc.enable_risk_gate) {
			frm.add_custom_button(__("Manual booking queue"), () => {
				frappe.route_options = { company: frm.doc.company };
				frappe.set_route("query-report", "PostEx Manual Booking Queue");
			});
		}

		frm.add_custom_button(__("Settlement log..."), () => {
			frappe.route_options = { account: frm.doc.name };
			frappe.new_doc("PostEx Settlement Upload");
		});

		frm.add_custom_button(__("Create default accounts"), () => {
			frappe.confirm(
				__(
					"Create the missing ledger accounts and the transit warehouse for {0} and map them?",
					[frm.doc.company]
				),
				() => {
					frappe.call({
						method: "postex_integration.api.create_default_accounts",
						args: { account: frm.doc.name },
						freeze: true,
						freeze_message: __("Provisioning accounts..."),
						callback: (r) => {
							const res = r.message || {};
							frappe.msgprint({
								title: __("Provisioning result"),
								message: [
									res.created && res.created.length
										? __("Created: ") + res.created.join(", ")
										: __("Nothing created"),
									res.mapped && res.mapped.length
										? __("Mapped: ") + res.mapped.join(", ")
										: "",
									res.missing && res.missing.length
										? __("Missing: ") + res.missing.join(" | ")
										: "",
								]
									.filter(Boolean)
									.join("<br>"),
								indicator: res.missing && res.missing.length ? "orange" : "green",
							});
							frm.reload_doc();
						},
					});
				}
			);
		});

		frm.add_custom_button(__("Show webhook URL"), () => {
			frappe.call({
				method: "postex_integration.api.webhook_url",
				args: { account: frm.doc.name },
				callback: (r) => {
					const url = (r.message || {}).url;
					if (!url) return;
					frappe.msgprint({
						title: __("PostEx webhook endpoint"),
						message: `<code style="word-break:break-all">${frappe.utils.escape_html(
							url
						)}</code><br><br>${__(
							"Register this URL in the PostEx merchant dashboard for this account. " +
								"Until it is registered, status changes only arrive with the 15-minute poll."
						)}`,
						wide: true,
						primary_action: {
							label: __("Copy URL"),
							action() {
								frappe.utils.copy_to_clipboard(url);
								frappe.show_alert({
									message: __("Webhook URL copied."),
									indicator: "green",
								});
							},
						},
					});
				},
			});
		});

		warn_when_webhook_is_silent(frm);

		frm.add_custom_button(
			__("Assign missing orders"),
			() => {
				frappe.confirm(
					__(
						"Label every PostEx order of {0} that has no PostEx Account yet? " +
							"A dry run is shown first.",
						[frm.doc.company]
					),
					() => assign_missing_orders(frm, 1)
				);
			},
			__("PostEx")
		);

		frm.add_custom_button(
			__("Sync now"),
			() => {
				frappe.call({
					method: "postex_integration.api.sync_now",
					args: { account: frm.doc.name },
					freeze: true,
					freeze_message: __("Syncing {0}...", [frm.doc.account_name]),
					callback: (r) => {
						const res = (r.message || {})[frm.doc.name] || {};
						frappe.msgprint({
							title: __("Sync result"),
							message: frappe.utils.escape_html(res.summary || JSON.stringify(res)),
							wide: true,
						});
						frm.reload_doc();
					},
				});
			},
			__("PostEx")
		);

		frm.add_custom_button(
			__("Settle now"),
			() => {
				frappe.call({
					method: "postex_integration.api.reconcile_payouts",
					args: { account: frm.doc.name },
					freeze: true,
					freeze_message: __("Checking settlements..."),
					callback: (r) => {
						const res = (r.message || {})[frm.doc.name] || {};
						frappe.msgprint({
							title: __("Settlement result"),
							message: __("Checked {0}, settled {1}, payments {2}", [
								res.checked || 0,
								res.settled || 0,
								(res.payments || []).length,
							]),
						});
					},
				});
			},
			__("PostEx")
		);
	},

	company(frm) {
		set_mapping_queries(frm);
	},

	historical_baseline_method(frm) {
		const method = frm.doc.historical_baseline_method;
		if (method === "No prior history") {
			frm.set_value("historical_file", "");
			frm.set_value("historical_journal_entry", "");
			frm.set_value("historical_acknowledge_unresolved", 0);
		} else if (method === "Unresolved cutoff") {
			frm.set_value("historical_journal_entry", "");
		} else {
			frm.set_value("historical_acknowledge_unresolved", 0);
		}
		configure_historical_setup(frm);
	},
});

const POSTEX_HISTORY_INPUTS = [
	"historical_file",
	"historical_cutoff",
	"historical_journal_entry",
	"historical_baseline_method",
	"historical_acknowledge_unresolved",
];

function configure_historical_setup(frm) {
	const confirmed = frm.doc.historical_status === "Confirmed";
	POSTEX_HISTORY_INPUTS.forEach((fieldname) => {
		frm.set_df_property(fieldname, "read_only", confirmed ? 1 : 0);
	});
	if (frm.is_new()) return;
	if (confirmed) return;

	const group = __("Historical Coverage");
	frm.add_custom_button(__("Preview historical coverage"), () => preview_history(frm), group);
	if (frm.doc.historical_status === "Previewed" && frm.doc.historical_digest) {
		frm
			.add_custom_button(__("Confirm historical coverage"), () => confirm_history(frm), group)
			.addClass("btn-primary");
	}
}

async function save_account_before_history(frm) {
	if (!frm.is_new() && !frm.is_dirty()) return true;
	try {
		await frm.save();
	} catch (e) {
		return false;
	}
	return !frm.is_new() && !frm.is_dirty();
}

function preview_history(frm) {
	const method = frm.doc.historical_baseline_method;
	if (method === "Unresolved cutoff" && !cint(frm.doc.historical_acknowledge_unresolved)) {
		frappe.msgprint({
			title: __("Historical cutoff acknowledgement required"),
			message: __(
				"Tick 'Confirm old returns remain unresolved' before previewing this method."
			),
			indicator: "orange",
		});
		return;
	}
	const proceed = () => {
		save_account_before_history(frm).then((ok) => {
			if (!ok) return;
			frappe.call({
				method: "postex_integration.history_setup.preview",
				args: { name: frm.doc.name },
				freeze: true,
				freeze_message: __("Checking historical evidence..."),
				callback: (r) => {
					if (r.exc || !r.message) return;
					const res = r.message || {};
					frappe.show_alert({
						message: res.summary || __("Historical preview ready."),
						indicator: res.status === "Previewed" ? "blue" : "orange",
					});
					frm.reload_doc();
				},
			});
		});
	};
	if (method === "Unresolved cutoff") {
		frappe.confirm(
			__(
				"Preview an unresolved cutoff? No historical parcel records will be created, and old returns through the cutoff date will remain blocked from automatic posting."
			),
			proceed
		);
	} else if (method === "No prior history") {
		frappe.confirm(
			__(
				"Preview this account as having no prior PostEx history? Do not choose this if the account has older settlements to reconcile."
			),
			proceed
		);
	} else {
		proceed();
	}
}

function confirm_history(frm) {
	if (frm.is_dirty()) {
		frappe.msgprint({
			title: __("Save or re-preview first"),
			message: __("Preview the current historical inputs before confirming."),
			indicator: "orange",
		});
		return;
	}
	const count = cint(frm.doc.historical_parcel_count || 0);
	const unresolved = frm.doc.historical_baseline_method === "Unresolved cutoff";
	const no_history = frm.doc.historical_baseline_method === "No prior history";
	const warning = unresolved
		? __("This confirms the cutoff only. No historical records are created and old returns through the cutoff can never post automatically.")
		: no_history
		? __("This records an empty historical baseline for a new account. No parcel records are created.")
		: __("This creates {0} permanent Historical return record(s) tied to Journal Entry {1}. No accounting documents are posted.", [
				count,
				frm.doc.historical_journal_entry || "-",
		  ]);
	frappe.confirm(warning, () => {
		frappe.call({
			method: "postex_integration.history_setup.confirm",
			args: { name: frm.doc.name, digest: frm.doc.historical_digest },
			freeze: true,
			freeze_message: __("Confirming historical coverage..."),
			callback: (r) => {
				if (r.exc || !r.message) return;
				const res = r.message || {};
				frappe.show_alert({
					message: res.summary || __("Historical coverage confirmed."),
					indicator: "green",
				});
				frm.reload_doc();
			},
		});
	});
}

function set_mapping_queries(frm) {
	if (!frm.fields_dict.mapping) return;
	const filters = () => ({ company: frm.doc.company, is_group: 0 });
	frm.set_query("account", "mapping", filters);
	frm.set_query("warehouse", "mapping", filters);
	frm.set_query("cost_center", "mapping", filters);
}

function warn_when_webhook_is_silent(frm) {
	if (!frm.doc.last_webhook_on || !frm.doc.enable_sync) return;
	const hours = -moment(frm.doc.last_webhook_on).diff(moment(), "hours");
	if (hours > 24) {
		frm.set_intro(
			__(
				"No webhook call received since {0}. Check that the URL registered in the PostEx dashboard matches this account (press 'Show webhook URL').",
				[frm.doc.last_webhook_on]
			),
			"orange"
		);
	}
}

function assign_missing_orders(frm, dry_run) {
	frappe.call({
		method: "postex_integration.api.backfill_accounts",
		args: { account: frm.doc.name, dry_run: dry_run },
		freeze: true,
		freeze_message: __("Scanning orders..."),
		callback: (r) => {
			const report = r.message || {};
			const block = (report.accounts || {})[frm.doc.name] || {};
			const lines = [
				__("Submitted orders: {0}", [block.submitted_orders || 0]),
				__("Without an account: {0}", [block.without_account || 0]),
				__("PostEx candidates: {0}", [block.postex_candidates || 0]),
				dry_run
					? __("Would assign: {0}", [block.would_assign || 0])
					: __("Assigned: {0}", [block.assigned || 0]),
				block.other_courier
					? __("Skipped (other courier): {0}", [block.other_courier])
					: "",
				block.skipped || "",
			].filter(Boolean);

			const options = {
				title: dry_run ? __("Assign missing orders (dry run)") : __("Assign missing orders"),
				message: lines.map((line) => frappe.utils.escape_html(line)).join("<br>"),
				indicator: block.skipped ? "orange" : "blue",
			};
			if (dry_run && (block.would_assign || 0) > 0) {
				options.primary_action = {
					label: __("Apply"),
					action() {
						assign_missing_orders(frm, 0);
					},
				};
			}
			frappe.msgprint(options);
			if (!dry_run) frm.reload_doc();
		},
	});
}
