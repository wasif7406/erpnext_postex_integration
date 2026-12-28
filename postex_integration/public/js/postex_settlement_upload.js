// PostEx Settlement Upload: Check -> review decisions -> Apply.
//
// Check is read-only and fills the audit rows and zero-COD decisions. Decisions
// are explicit per parcel (no defaults and no bulk action) and can only be edited
// while the status is Checked. Apply saves pending changes first and sends the
// saved revision with the request.
(() => {
const FINISHED = ["Applied", "Applied with Exceptions"];
const DECISIONS = ["Add", "Skip", "Exclude"];

frappe.ui.form.on("PostEx Settlement Upload", {
	refresh(frm) {
		const status = frm.doc.status || "Draft";
		const finished = FINISHED.includes(status);
		const header_editable = status === "Draft" || status === "Checked" || status === "Failed";

		["account", "settlement_file", "from_date"].forEach((fieldname) => {
			frm.set_df_property(fieldname, "read_only", header_editable ? 0 : 1);
		});
		frm.set_df_property(
			"wallet_credits",
			"read_only",
			status === "Draft" || status === "Checked" ? 0 : 1
		);

		for (const [section, table] of [
			["section_zero_review", "zero_review"],
			["section_outcomes", "parcel_outcomes"],
			["section_exceptions", "exceptions"],
			["section_booked", "booked"],
		]) {
			frm.toggle_display(section, Boolean((frm.doc[table] || []).length));
		}
		frm.toggle_display("section_status", status !== "Draft");
		frm.toggle_display("section_result", status !== "Draft");
		frm.toggle_display("section_cpr", status !== "Draft");
		frm.toggle_display(
			"section_advanced",
			!finished && (header_editable || Boolean(frm.doc.from_date))
		);
		configure_zero_review(frm, status === "Checked");
		render_intro(frm);

		if (finished) {
			return;
		}

		const check_button = frm.add_custom_button(
			status === "Applying" ? __("Check again") : __("Check"),
			() => check(frm)
		);
		if (status !== "Checked") {
			check_button.addClass("btn-primary");
		}

		if (!frm.is_new() && status === "Checked") {
			frm.add_custom_button(__("Apply"), () => apply(frm)).addClass("btn-primary");
		}
	},
});

frappe.ui.form.on("PostEx Zero COD Review", {
	decision(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		if (row.decision !== "Exclude" && row.reason) {
			if (typeof frappe.model.set_value === "function") {
				frappe.model.set_value(cdt, cdn, "reason", "");
			} else {
				row.reason = "";
				frm.refresh_field("zero_review");
			}
		}
		render_intro(frm);
	},
});

function configure_zero_review(frm, editable) {
	const wrapper = frm.fields_dict.zero_review;
	if (!wrapper) {
		return;
	}
	const grid = wrapper.grid;
	if (grid) {
		lock_grid_rows(grid);
	}

	frm.set_df_property("zero_review", "read_only", editable ? 0 : 1);

	if (grid) {
		grid.refresh();
		lock_grid_rows(grid);
		if (typeof grid.toggle_checkboxes === "function") {
			grid.toggle_checkboxes(false);
		}
	}
}

function lock_grid_rows(grid) {
	grid.cannot_add_rows = true;
	grid.cannot_delete_rows = true;
	if (grid.df) {
		grid.df.cannot_add_rows = 1;
		grid.df.cannot_delete_rows = 1;
	}
}

function decision_state(doc) {
	const rows = doc.zero_review || [];
	const pending = rows.filter((row) => !DECISIONS.includes(row.decision)).length;
	const missing_reason = rows.filter(
		(row) => row.decision === "Exclude" && !String(row.reason || "").trim()
	).length;
	const exception_count = (doc.exceptions || []).length;
	const wallet_diffs = wallet_differences(doc);
	return {
		rows,
		pending,
		missing_reason,
		exception_count,
		wallet_diffs,
		needs_review: pending + missing_reason + exception_count + wallet_diffs,
		has_decisions: rows.some((row) => DECISIONS.includes(row.decision)),
	};
}

function render_intro(frm) {
	const doc = frm.doc || {};
	const status = doc.status || "Draft";
	const state = decision_state(doc);
	const bits = [
		__("{0} rows", [cint(doc.rows || 0)]),
		__("{0} new", [cint(doc.settled || 0)]),
		__("{0} needs review", [state.needs_review]),
	];
	const next = next_step(status, state);
	const lines = [
		`<strong>${esc(__("Check → Review → Apply"))}</strong>`,
		`<strong>${esc(status)}</strong> · ${esc(bits.join(" · "))}`,
	];
	if (next) {
		lines.push(`<span class="text-muted">${esc(next)}</span>`);
	}
	frm.set_intro(lines.join("<br>"), intro_color(status, state.needs_review));
}

function wallet_differences(doc) {
	return cint(doc.wallet_difference_count || 0);
}

function next_step(status, state) {
	if (status === "Draft") {
		return __("Run Check to read the file and identify anything that needs review.");
	}
	if (status === "Checked") {
		if (state.pending) {
			return __("Choose Add, Skip or Exclude on every zero-COD row, then Apply.");
		}
		if (state.missing_reason) {
			return __("Enter a reason for every excluded zero-COD row, then Apply.");
		}
		if (state.exception_count || state.wallet_diffs) {
			return __("Review the flagged items below, then Apply.");
		}
		return __("Review the counts, then Apply to book missing settlements and return costs.");
	}
	if (status === "Applying") {
		return state.has_decisions
			? __("A run is in progress or was interrupted. Check again discards saved decisions; wait if possible.")
			: __("A run is in progress or was interrupted. Wait, or run Check again.");
	}
	if (status === "Applied") {
		return __("Applied. No further booking from this screen.");
	}
	if (status === "Applied with Exceptions") {
		return __("Applied with exceptions. Review the flagged items below.");
	}
	if (status === "Failed") {
		return __("Check again before applying.");
	}
	return "";
}

function intro_color(status, needs_review) {
	if (status === "Failed") {
		return "red";
	}
	if (status === "Applied") {
		return "green";
	}
	if (status === "Applying" || status === "Applied with Exceptions" || needs_review) {
		return "orange";
	}
	return "blue";
}

function check(frm) {
	const rows = frm.doc.zero_review || [];
	const has_decisions = rows.some((row) => DECISIONS.includes(row.decision));
	const run_check = () => save_then(frm, () => run(frm, "check_settlement_upload", false));

	if (!has_decisions) {
		run_check();
		return;
	}
	frappe.confirm(
		__("Check again replaces the zero-COD review rows and discards saved Add / Skip / Exclude decisions and exclusion reasons. Continue?"),
		run_check
	);
}

function apply(frm) {
	if (frm.doc.status !== "Checked") {
		show_notice(
			__("Check first"),
			__("Save and run Check before applying. Current status: {0}.", [frm.doc.status || "Draft"])
		);
		return;
	}

	const issue = validate_zero_review(frm);
	if (issue) {
		show_notice(__("Review zero-COD rows"), issue);
		return;
	}

	const rows = frm.doc.zero_review || [];
	const add_count = rows.filter((row) => row.decision === "Add").length;
	const skip_count = rows.filter((row) => row.decision === "Skip").length;
	const exclude_count = rows.filter((row) => row.decision === "Exclude").length;
	const replacements = rows.filter((row) => row.decision === "Add" && !row.sales_order);
	const replacement_qty = replacements.reduce((total, row) => total + flt(row.qty), 0);
	const wallet_diffs = wallet_differences(frm.doc);
	const scope = frm.doc.from_date
		? __("Rows before {0} are excluded by the optional date filter.", [frm.doc.from_date])
		: __("All parcels in the file will be checked; already-booked parcels will not be posted again.");
	const confirm_parts = [
		__("Zero-COD: {0} Add / {1} Skip / {2} Exclude.", [add_count, skip_count, exclude_count]),
		__("Replacements (stock impact): {0} ({1} units).", [replacements.length, replacement_qty]),
	];
	if (wallet_diffs) {
		confirm_parts.push(__("Wallet differences: {0}.", [wallet_diffs]));
	}

	frappe.confirm(
		__("Apply this checked reconciliation? {0} {1} Accounting entries cannot be undone from this screen.", [
			scope,
			confirm_parts.join(" "),
		]),
		() => {
			// Decisions and wallet credits live on the saved document. Wallet
			// credits are inputs, so changing them resets status to Draft and
			// requires another Check before Apply.
			save_then(frm, () => {
				if (frm.doc.status !== "Checked") {
					show_notice(
						__("Check again"),
						__("This document is now {0}. Run Check again before applying.", [frm.doc.status || "Draft"])
					);
					return;
				}
				const after_save_issue = validate_zero_review(frm);
				if (after_save_issue) {
					show_notice(__("Review zero-COD rows"), after_save_issue);
					return;
				}
				run(frm, "apply_settlement_upload", true);
			});
		}
	);
}

function validate_zero_review(frm) {
	const rows = frm.doc.zero_review || [];
	for (let i = 0; i < rows.length; i++) {
		const row = rows[i];
		const label = row.tracking || row.ref || __("row {0}", [i + 1]);
		if (!DECISIONS.includes(row.decision)) {
			return __("Row {0} ({1}): choose Add, Skip or Exclude.", [i + 1, label]);
		}
		if (row.decision === "Exclude") {
			if (!String(row.reason || "").trim()) {
				return __("Row {0} ({1}): enter a reason for Exclude.", [i + 1, label]);
			}
			continue;
		}
		if (row.decision === "Skip" || row.sales_order) {
			// A matched Sales Order only needs the fee booked; an explicit Skip
			// needs nothing else.
			continue;
		}
		if (!row.customer) {
			return __("Row {0} ({1}): Customer is required for Add without a Sales Order.", [i + 1, label]);
		}
		if (!row.item_code) {
			return __("Row {0} ({1}): Item Code is required for Add without a Sales Order.", [i + 1, label]);
		}
		if (!(flt(row.qty) > 0)) {
			return __("Row {0} ({1}): Qty must be greater than 0 for Add without a Sales Order.", [i + 1, label]);
		}
		if (!row.warehouse) {
			return __("Row {0} ({1}): Warehouse is required for Add without a Sales Order.", [i + 1, label]);
		}
		if (!String(row.replacement_reason || "").trim()) {
			return __("Row {0} ({1}): enter a replacement reason for Add without a Sales Order.", [i + 1, label]);
		}
	}
	return "";
}

async function save_then(frm, callback) {
	if (!frm.is_dirty() && !frm.is_new()) {
		callback();
		return;
	}
	try {
		await frm.save();
	} catch (e) {
		return;
	}
	if (!frm.is_dirty() && !frm.is_new()) {
		callback();
	}
}

function run(frm, method, apply_now) {
	const args = { name: frm.doc.name };
	if (apply_now) {
		args.modified = frm.doc.modified;
	}
	frappe.call({
		method: "postex_integration.api." + method,
		args,
		freeze: true,
		freeze_message: apply_now ? __("Booking settlements...") : __("Checking the file..."),
		callback: (r) => {
			if (r.exc || !r.message) {
				return;
			}
			const res = r.message || {};
			frm.reload_doc();
			const exception_count = count_of(res.exceptions);
			show_alert(
				res.summary || res.outcome_summary || (apply_now ? __("Applied") : __("Checked")),
				exception_count || res.status === "Applied with Exceptions" || res.status === "Failed"
					? "orange"
					: "green"
			);
		},
	});
}

function count_of(value) {
	if (Array.isArray(value)) {
		return value.length;
	}
	return Number(value) || 0;
}

function esc(value) {
	return frappe.utils.escape_html(value == null ? "" : String(value));
}

function show_notice(title, message) {
	frappe.msgprint({
		title,
		indicator: "orange",
		message: esc(message),
	});
}

function show_alert(message, indicator) {
	frappe.show_alert({ message: esc(message), indicator }, 8);
}
})();
