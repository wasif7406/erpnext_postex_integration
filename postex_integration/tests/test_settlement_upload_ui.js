const assert = require("assert");
const fs = require("fs");
const path = require("path");

const source = fs.readFileSync(
	path.resolve(__dirname, "../public/js/postex_settlement_upload.js"),
	"utf8"
);

const handlers = {};
const calls = [];
const notices = [];
const alerts = [];
const confirms = [];
const buttons = [];
const toggles = {};
const intros = [];
const locals = {};

global.__ = (text, values = []) => {
	let i = 0;
	return String(text).replace(/\{(\d+)\}/g, (_, index) => String(values[Number(index)]));
};
global.cint = (value) => parseInt(value || 0, 10);
global.flt = (value) => parseFloat(value || 0);
global.locals = locals;
global.frappe = {
	ui: {
		form: {
			on(doctype, value) {
				handlers[doctype] = Object.assign(handlers[doctype] || {}, value);
			},
		},
	},
	confirm(message, callback) {
		confirms.push(message);
		callback();
	},
	call(options) {
		calls.push(options);
	},
	msgprint(options) {
		notices.push(options.message || "");
	},
	show_alert(options) {
		alerts.push(options.message || "");
	},
	model: {
		set_value(cdt, cdn, field, value) {
			locals[cdt][cdn][field] = value;
		},
	},
	utils: { escape_html: (value) => String(value) },
};

eval(source);

function makeRow(values = {}) {
	return Object.assign(
		{
			tracking: "1001",
			ref: "REF-1",
			sales_order: "SO-1",
			fee: 179.4,
			decision: "Add",
			reason: "",
			customer: "",
			item_code: "",
			qty: 0,
			warehouse: "",
		},
		values
	);
}

function makeFrm(doc) {
	const frm = {
		doc,
		fields_dict: {
			zero_review: {
				grid: {
					refresh() {},
					toggle_checkboxes() {},
					df: {},
				},
			},
		},
		is_dirty: () => false,
		is_new: () => false,
		set_df_property() {},
		toggle_display(fieldname, shown) {
			toggles[fieldname] = shown;
		},
		add_custom_button(label, callback) {
			const button = { label, callback, addClass() {} };
			buttons.push(button);
			return button;
		},
		set_intro(html, color) {
			intros.push({ html, color });
		},
		refresh_field() {},
		reload_doc() {},
		async save() {},
	};
	return frm;
}

function resetCaptures() {
	calls.length = 0;
	notices.length = 0;
	alerts.length = 0;
	confirms.length = 0;
	buttons.length = 0;
	intros.length = 0;
	for (const key of Object.keys(toggles)) delete toggles[key];
	for (const key of Object.keys(locals)) delete locals[key];
}

function baseDoc(rows, extra = {}) {
	return Object.assign(
		{
			account: "PEX-1",
			settlement_file: "/private/files/a.csv",
			status: "Checked",
			rows: 2,
			settled: 1,
			wallet_difference_count: 0,
			summary: "2 rows",
			zero_review: rows,
			parcel_outcomes: [{ tracking: "9999", outcome: "already_reconciled" }],
			exceptions: [],
			booked: [],
			modified: "2026-12-26 12:00:00",
		},
		extra
	);
}

function clickButton(label) {
	const button = buttons.find((item) => item.label === label);
	assert(button, `button ${label} not found: ${buttons.map((b) => b.label).join(",")}`);
	button.callback();
}

function testRefreshAndIntro() {
	resetCaptures();
	const doc = baseDoc([makeRow({ decision: "" })], { parcel_outcomes: [{ tracking: "9" }] });
	const frm = makeFrm(doc);
	handlers["PostEx Settlement Upload"].refresh(frm);
	assert(buttons.some((b) => b.label === "Apply"));
	assert(buttons.some((b) => b.label === "Check"));
	assert.strictEqual(toggles.section_zero_review, true);
	assert.strictEqual(toggles.section_outcomes, true);
	assert.strictEqual(toggles.section_advanced, true);
	assert(intros[0].html.includes("1 needs review"));
	assert(intros[0].html.includes("Choose Add, Skip or Exclude"));

	resetCaptures();
	handlers["PostEx Settlement Upload"].refresh(
		makeFrm(baseDoc([], { status: "Applied", parcel_outcomes: [] }))
	);
	assert(!buttons.some((b) => b.label === "Apply"));
	assert(!buttons.some((b) => b.label === "Check"));
	assert.strictEqual(toggles.section_outcomes, false);
	assert.strictEqual(toggles.section_advanced, false);
}

function testApplyValidation() {
	resetCaptures();
	let frm = makeFrm(baseDoc([makeRow({ decision: "" })]));
	handlers["PostEx Settlement Upload"].refresh(frm);
	clickButton("Apply");
	assert(notices[0].includes("choose Add, Skip or Exclude"));
	assert.strictEqual(calls.length, 0);

	resetCaptures();
	frm = makeFrm(
		baseDoc([makeRow({ decision: "Exclude", reason: "   " })])
	);
	handlers["PostEx Settlement Upload"].refresh(frm);
	clickButton("Apply");
	assert(notices[0].includes("enter a reason for Exclude"));
	assert.strictEqual(calls.length, 0);

	resetCaptures();
	frm = makeFrm(
		baseDoc([makeRow({ decision: "Add", sales_order: "", customer: "" })])
	);
	handlers["PostEx Settlement Upload"].refresh(frm);
	clickButton("Apply");
	assert(notices[0].includes("Customer is required"));
	assert.strictEqual(calls.length, 0);
}

function testExcludeAndApplyConfirmation() {
	resetCaptures();
	const rows = [
		makeRow({ tracking: "1001", decision: "Exclude", reason: "not our parcel", sales_order: "" }),
		makeRow({ tracking: "1002", sales_order: "SO-2", decision: "Add" }),
		makeRow({ tracking: "1003", sales_order: "SO-3", decision: "Skip" }),
	];
	const doc = baseDoc(rows, { from_date: "2026-12-01", wallet_difference_count: 1 });
	const frm = makeFrm(doc);
	handlers["PostEx Settlement Upload"].refresh(frm);
	clickButton("Apply");
	assert.strictEqual(calls.length, 1);
	assert.strictEqual(calls[0].method, "postex_integration.api.apply_settlement_upload");
	assert.strictEqual(calls[0].args.modified, doc.modified);
	assert(confirms[0].includes("1 Add / 1 Skip / 1 Exclude"));
	assert(confirms[0].includes("Rows before 2026-12-01 are excluded by the optional date filter."));
	assert(confirms[0].includes("Wallet differences: 1."));

	resetCaptures();
	const noDate = makeFrm(
		baseDoc([makeRow({ tracking: "2001", sales_order: "SO-4", decision: "Skip" })])
	);
	handlers["PostEx Settlement Upload"].refresh(noDate);
	clickButton("Apply");
	assert(confirms[0].includes("All parcels in the file will be checked; already-booked parcels will not be posted again."));
	assert(!confirms[0].includes("No cutover"));
}

function testChildDecisionClearsReason() {
	resetCaptures();
	locals["PostEx Zero COD Review"] = {
		row1: { decision: "Exclude", reason: "manual exclusion" },
	};
	const frm = makeFrm(baseDoc([makeRow({ decision: "Exclude", reason: "manual exclusion" })]));
	locals["PostEx Zero COD Review"].row1.decision = "Skip";
	handlers["PostEx Zero COD Review"].decision(
		frm,
		"PostEx Zero COD Review",
		"row1"
	);
	assert.strictEqual(locals["PostEx Zero COD Review"].row1.reason, "");
}

function testCheckWarningMentionsExclude() {
	resetCaptures();
	const frm = makeFrm(
		baseDoc([makeRow({ decision: "Exclude", reason: "manual exclusion" })])
	);
	handlers["PostEx Settlement Upload"].refresh(frm);
	clickButton("Check");
	assert(confirms[0].includes("Add / Skip / Exclude"));
	assert(confirms[0].includes("exclusion reasons"));
	// save_then is async; the call happens on the microtask after the confirm.
	return new Promise((resolve) =>
		setTimeout(() => {
			assert.strictEqual(calls.length, 1);
			assert.strictEqual(calls[0].method, "postex_integration.api.check_settlement_upload");
			resolve();
		}, 0)
	);
}

(async () => {
	testRefreshAndIntro();
	testApplyValidation();
	testExcludeAndApplyConfirmation();
	testChildDecisionClearsReason();
	await testCheckWarningMentionsExclude();
	console.log("settlement upload UI harness passed");
})().catch((error) => {
	console.error(error);
	process.exit(1);
});
