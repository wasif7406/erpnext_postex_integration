"""Reconcile the merchant's PostEx **Settlement Log** export against ERPNext.

The `payment-status` API is only a hint: an order can sit on `settle: false`
for weeks after a CPR has paid it. The merchant's Settlement Logs CSV is the
authoritative record of the parcels in a payout, so this module reconciles from
that file and nothing else.

Nothing is booked from an ambiguous match, a malformed file, a duplicate CSV
row, an unsupported transaction status or an invalid return-cost journal link.
Every row in a valid file receives exactly one reconciliation outcome. The
result also carries a CPR-level expected-net breakdown, with explicit flags
where the CSV cannot prove a complete split or timing picture.
"""

import csv
import os
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from decimal import Decimal, InvalidOperation

import frappe
from frappe.utils import flt

from .config import AccountConfig, get_account
from .constants import PAYMENT_APPROX, PAYMENT_NOT_DUE, PAYMENT_NOT_PAID, PAYMENT_PAID
from .exceptions import PostExConfigError
from .settlement import booked_return_cost, settle_order, tracking_conflict
from .utils import existing_invoice, log_error

DELIVERED = "Delivered"
RETURNED = "Return"
UNASSIGNED_CPR = "(missing CPR)"
MONEY_EPSILON = 0.005
MAX_VALIDATION_ERRORS = 50

# Headers always present in the Settlement Logs export. Upfront and balance
# columns are optional for older exports; absent columns read as zero.
REQUIRED_HEADERS = (
	"ORDER_REF_NUMBER",
	"TRACKING_NUMBER",
	"TRANSACTION_STATUS",
	"COD_AMOUNT",
	"RESERVE_PAYMENT",
	"RESERVE_CPR_NUMBER",
	"RESERVE_CPR_DATE",
	"ORDER_DELIVERY_DATE",
	"FEE",
	"GST",
	"ITWH (2%)",
	"STWH (2%)",
)

MONEY_COLUMNS = (
	("COD_AMOUNT", "cod", False),
	("UPFRONT_PAYMENT", "upfront", True),
	("RESERVE_PAYMENT", "reserve", True),
	("BALANCE_PAYMENT", "balance", True),
	("FEE", "fee", True),
	("GST", "gst", True),
	("ITWH (2%)", "itwh", True),
	("STWH (2%)", "stwh", True),
)

OUTCOME_KEYS = (
	"skipped_before_cutover",
	"duplicate_row",
	"unsupported_status",
	"settled",
	"already_settled",
	"already_paid",
	"zero_review",
	"nothing_due",
	"unpaid",
	"partial",
	"unmatched",
	"ambiguous",
	"duplicate_tracking",
	"no_invoice",
	"invoice_not_submitted",
	"return_costs",
	"return_already_booked",
	"return_no_cost",
	"verified_covered",
	"needs_review",
	"excluded",
	"historical_covered",
	"failed",
)

# Outcomes a parcel handler may return without invoking process().  They only
# describe why no accounting action was taken; they never claim to have posted.
HANDLER_SKIP_OUTCOMES = frozenset(
	("verified_covered", "needs_review", "excluded", "historical_covered")
)
HANDLER_NO_PROCESS_OUTCOMES = HANDLER_SKIP_OUTCOMES | {"failed"}
_FINALIZE_DEFERRED = ContextVar("postex_settlement_finalize_deferred", default=0)

# Result fields an accounting process can mutate. If the handler rolls a
# process success back and downgrades it to failed/needs_review, these are
# restored; failure and review details are retained.
_PROCESS_SCALARS = (
	"settled",
	"already_paid",
	"nothing_due",
	"unpaid",
	"return_charges",
	"return_already_booked",
	"return_no_cost",
	"needs_review",
	"verified_covered",
	"excluded",
	"historical_covered",
)
_PROCESS_LISTS = (
	"already_settled",
	"partial",
	"zero_review",
	"unpaid_rows",
	"return_costs",
	"return_link_issues",
	"unmatched",
	"ambiguous_matches",
	"no_invoice",
	"invoice_not_submitted",
	"duplicate_trackings",
	"duplicate_rows",
	"unsupported_status",
	"charges_entries",
	"payments",
)


class SettlementLogError(ValueError):
	"""A CSV failed validation; nothing from the file may be booked."""

	def __init__(self, message, errors=None):
		super().__init__(message)
		self.errors = list(errors or [message])


# Rounding tolerance for the "was the whole COD paid?" comparison. PostEx
# amounts are whole rupees, so half a rupee can only ever be rounding noise.
PAYMENT_TOLERANCE = 0.5


# ---------------------------------------------------------------------------
# Parsing and validation
# ---------------------------------------------------------------------------
def _money(raw, label, line, errors, blank_ok=True):
	text = (raw or "").strip()
	if not text:
		if blank_ok:
			return 0.0
		errors.append(f"row {line}: {label} is required")
		return 0.0
	try:
		value = Decimal(text.replace(",", ""))
	except (InvalidOperation, ValueError):
		errors.append(f"row {line}: {label} is not a number ({text!r})")
		return 0.0
	if not value.is_finite():
		errors.append(f"row {line}: {label} must be finite")
		return 0.0
	if value < 0:
		errors.append(f"row {line}: {label} cannot be negative")
		return 0.0
	if abs(value) > Decimal("1000000000000"):
		errors.append(f"row {line}: {label} is out of range")
		return 0.0
	cents = value.quantize(Decimal("0.01"))
	if value != cents:
		errors.append(f"row {line}: {label} has more than two decimal places")
		return 0.0
	return float(cents)


def _date(raw, label, line, errors):
	text = (raw or "").strip()
	if not text:
		return ""
	try:
		value = datetime.fromisoformat(text.replace("Z", "+00:00"))
	except ValueError:
		errors.append(f"row {line}: {label} is not an ISO date ({text!r})")
		return ""
	return value.date().isoformat()


def load_log(path: str) -> list:
	"""Strictly parse and validate a Settlement Logs CSV.

	Any malformed header or row rejects the whole file: no partial file is
	booked. Rows keep ``line`` (the CSV line number) for audit messages.
	"""
	return parse_log(path, strict=True)


def parse_log(path: str, strict: bool = False) -> list:
	"""Read a Settlement Logs CSV into normalised rows.

	``strict=True`` rejects blank tracking numbers and an empty data set. The
	default keeps the historical parser behaviour of skipping a row with no
	tracking number; reconcile always uses strict loading.
	"""
	if not path or not os.path.exists(path):
		raise FileNotFoundError(f"Settlement log not found: {path}")

	errors = []
	rows = []
	try:
		with open(path, encoding="utf-8-sig", newline="") as fh:
			reader = csv.reader(fh)
			try:
				header = [str(value or "").strip() for value in next(reader)]
			except StopIteration:
				raise SettlementLogError("Settlement log is empty")
			if not header:
				raise SettlementLogError("Settlement log has no header row")
			seen = set()
			for column in header:
				if not column:
					continue
				if column in seen:
					errors.append(f"duplicate column {column!r}")
				seen.add(column)
			missing = [column for column in REQUIRED_HEADERS if column not in seen]
			if missing:
				errors.append("missing required column(s): " + ", ".join(missing))
			if errors:
				raise SettlementLogError("Invalid Settlement Log header: " + "; ".join(errors), errors)

			index = {column: pos for pos, column in enumerate(header) if column}
			for line_no, values in enumerate(reader, start=2):
				if not values or all(not str(value).strip() for value in values):
					continue
				if len(values) != len(header):
					errors.append(
						f"row {line_no}: expected {len(header)} fields, got {len(values)}"
					)
					if len(errors) >= MAX_VALIDATION_ERRORS:
						break
					continue

				def cell(column):
					pos = index.get(column)
					return values[pos] if pos is not None else ""

				tracking = cell("TRACKING_NUMBER").strip().replace(" ", "")
				if not tracking:
					if strict:
						errors.append(f"row {line_no}: TRACKING_NUMBER is empty")
					if len(errors) >= MAX_VALIDATION_ERRORS:
						break
					continue

				row = {
					"line": line_no,
					"ref": cell("ORDER_REF_NUMBER").strip(),
					"tracking": tracking,
					"customer": cell("CUSTOMER_NAME").strip(),
					"status": cell("TRANSACTION_STATUS").strip(),
					"cpr": cell("RESERVE_CPR_NUMBER").strip(),
					"cpr_date": _date(
						cell("RESERVE_CPR_DATE"), "RESERVE_CPR_DATE", line_no, errors
					),
					"upfront_cpr": cell("UPFRONT_CPR_NUMBER").strip(),
					"upfront_cpr_date": _date(
						cell("UPFRONT_CPR_DATE"), "UPFRONT_CPR_DATE", line_no, errors
					),
					"reserve_cpr": cell("RESERVE_CPR_NUMBER").strip(),
					"delivered_on": _date(
						cell("ORDER_DELIVERY_DATE"), "ORDER_DELIVERY_DATE", line_no, errors
					),
				}
				for header_name, key, blank_ok in MONEY_COLUMNS:
					row[key] = _money(
						cell(header_name), header_name, line_no, errors, blank_ok=blank_ok
					)
				rows.append(row)
				if len(errors) >= MAX_VALIDATION_ERRORS:
					break
	except SettlementLogError:
		raise
	except (UnicodeError, csv.Error) as exc:
		raise SettlementLogError(f"Could not read Settlement Log CSV: {exc}")

	if errors:
		raise SettlementLogError(
			f"Settlement Log failed validation ({len(errors)} error(s)): {errors[0]}", errors
		)
	if strict and not rows:
		raise SettlementLogError("Settlement Log has no parcel rows")
	return rows


def _validate_snapshot(parsed_rows) -> list:
	"""Validate a pre-parsed snapshot without mutating or re-reading the file."""
	if not isinstance(parsed_rows, (list, tuple)):
		raise SettlementLogError("parsed_rows must be a list of parsed log rows")
	errors = []
	out = []
	for idx, row in enumerate(parsed_rows):
		line = row.get("line") if isinstance(row, dict) else idx + 2
		line = line or idx + 2
		if not isinstance(row, dict):
			errors.append(f"row {line}: parsed row is not a mapping")
			continue
		tracking = str(row.get("tracking") or "").strip().replace(" ", "")
		if not tracking:
			errors.append(f"row {line}: TRACKING_NUMBER is empty")
		item = dict(row)
		item["line"] = line
		item["tracking"] = tracking
		item["ref"] = str(row.get("ref") or "").strip()
		item["status"] = str(row.get("status") or "").strip()
		item["customer"] = str(row.get("customer") or "").strip()
		for key in ("cpr", "reserve_cpr", "upfront_cpr"):
			item[key] = str(row.get(key) or "").strip()
		for header_name, key, blank_ok in MONEY_COLUMNS:
			raw = row.get(key, 0 if blank_ok else None)
			item[key] = _money(
				str(raw if raw is not None else ""),
				header_name,
				line,
				errors,
				blank_ok=blank_ok,
			)
		for key, label in (
			("cpr_date", "RESERVE_CPR_DATE"),
			("upfront_cpr_date", "UPFRONT_CPR_DATE"),
			("delivered_on", "ORDER_DELIVERY_DATE"),
		):
			item[key] = _date(str(row.get(key) or ""), label, line, errors)
		if len(errors) >= MAX_VALIDATION_ERRORS:
			break
		out.append(item)
	if errors:
		raise SettlementLogError(
			f"Parsed settlement rows failed validation ({len(errors)} error(s)): {errors[0]}",
			errors,
		)
	return out


# ---------------------------------------------------------------------------
# Cutover and payment state
# ---------------------------------------------------------------------------
def apply_blocker(from_date, allow_full_history=False):
	"""Legacy cutover guard. Full-history replay is no longer enabled here.

	The parcel-handler path uses its coverage records and its own guard. A legacy
	caller with no cutover cannot bypass the guard by ticking the old override.
	"""
	if from_date:
		return None
	return (
		"Set 'Reconcile From' (the day after the last CPR already reconciled). "
		"The legacy full-history override is disabled; use parcel reconciliation "
		"for a complete export."
	)


def as_cutover_date(value) -> str:
	"""Normalise a cutover date/date-string to ISO ``YYYY-MM-DD``."""
	if not value:
		return ""
	if hasattr(value, "strftime"):
		return value.strftime("%Y-%m-%d")
	return str(value)[:10]


def row_before_cutover(row, from_date) -> bool:
	"""True when this row's best available settlement date predates the cutover.

	Prefer the final reserve CPR date, then the upfront CPR date. The delivery date is
	only a last resort when neither payout date is present (and no date at all
	still behaves conservatively as before the cutover).
	"""
	cutover = as_cutover_date(from_date)
	if not cutover:
		return False
	payout_date = (
		row.get("cpr_date")
		or row.get("upfront_cpr_date")
		or row.get("delivered_on")
		or ""
	)
	return str(payout_date)[:10] < cutover


def payment_legs(row) -> float:
	"""Every payment leg PostEx recorded for this parcel."""
	return flt(row.get("upfront")) + flt(row.get("reserve")) + flt(row.get("balance"))


def payment_state(row):
	"""Return ``(state, legs, cod)`` for a Settlement Log row.

	``paid`` requires the whole COD, not merely one leg. Only an exactly zero
	COD is ``nothing_due``; zero-COD rows are separately routed through the
	review handler/second path in :func:`reconcile`.
	"""
	cod = flt(row.get("cod"))
	legs = payment_legs(row)
	if cod == 0:
		return "nothing_due", legs, cod
	if legs <= PAYMENT_TOLERANCE:
		return "unpaid", legs, cod
	if legs >= cod - PAYMENT_TOLERANCE:
		return "paid", legs, cod
	return "partial", legs, cod


# ---------------------------------------------------------------------------
# Order resolution
# ---------------------------------------------------------------------------
def _resolve_order(company: str, row, account: str | None = None) -> dict:
	"""Resolve one log row without guessing between multiple Sales Orders."""
	params = {"company": company, "tracking": row["tracking"], "ref": row.get("ref") or ""}
	account_sql = ""
	if account:
		account_sql = " and (ifnull(custom_postex_account, '') in ('', %(account)s))"
		params["account"] = account
	rows = frappe.db.sql(
		f"""
		select name, po_no, customer, company, grand_total, shopify_order_number,
		       custom_postex_sales_invoice, custom_postex_settled_on,
		       custom_postex_charges_entry, custom_postex_return_charges_entry,
		       custom_postex_tracking_number, custom_postex_account,
		       custom_postex_payout_entry
		from `tabSales Order`
		where docstatus = 1
		  and company = %(company)s
		  {account_sql}
		  and (
		    custom_postex_tracking_number = %(tracking)s
		    {("or po_no = %(ref)s" if row.get("ref") else "")}
		  )
		order by (custom_postex_tracking_number = %(tracking)s) desc, transaction_date desc
		""",
		params,
		as_dict=True,
	)
	tracking_matches = [r for r in rows if (r.get("custom_postex_tracking_number") or "") == row["tracking"]]
	ref_matches = [r for r in rows if row.get("ref") and (r.get("po_no") or "") == row["ref"]]
	candidates = []
	seen = set()
	for candidate in tracking_matches + ref_matches:
		if candidate["name"] not in seen:
			seen.add(candidate["name"])
			candidates.append(
				{
					"sales_order": candidate["name"],
					"tracking": candidate.get("custom_postex_tracking_number") or "",
					"po_no": candidate.get("po_no") or "",
				}
			)

	if len(tracking_matches) > 1:
		return {
			"order": None,
			"ambiguous": True,
			"reason": f"{len(tracking_matches)} Sales Orders use tracking {row['tracking']}",
			"candidates": candidates,
		}
	if len(tracking_matches) == 1:
		order_name = tracking_matches[0]["name"]
		other_ref_matches = [r for r in ref_matches if r["name"] != order_name]
		if other_ref_matches:
			return {
				"order": None,
				"ambiguous": True,
				"reason": (
					f"tracking {row['tracking']} matches {order_name}, but reference "
					f"{row.get('ref')} matches {other_ref_matches[0]['name']}"
				),
				"candidates": candidates,
			}
		return {"order": tracking_matches[0], "ambiguous": False, "reason": "", "candidates": candidates}

	if len(ref_matches) > 1:
		return {
			"order": None,
			"ambiguous": True,
			"reason": f"{len(ref_matches)} Sales Orders use reference {row.get('ref')}",
			"candidates": candidates,
		}
	if len(ref_matches) == 1:
		order = ref_matches[0]
		stored = str(order.get("custom_postex_tracking_number") or "").strip().replace(" ", "")
		if stored and stored != row["tracking"]:
			return {
				"order": None,
				"ambiguous": True,
				"reason": (
					f"reference {row.get('ref')} resolves to {order['name']}, whose stored "
					f"tracking {stored} differs from log tracking {row['tracking']}"
				),
				"candidates": candidates,
			}
		return {"order": order, "ambiguous": False, "reason": "", "candidates": candidates}
	return {"order": None, "ambiguous": False, "reason": "", "candidates": []}


def _find_order(company: str, row, account: str | None = None) -> dict | None:
	"""Unique order for one row, or None when absent/ambiguous (compat helper)."""
	resolved = _resolve_order(company, row, account=account)
	return resolved["order"]


def _invoice_for(order) -> str | None:
	return order.get("custom_postex_sales_invoice") or existing_invoice(order["name"])


# ---------------------------------------------------------------------------
# Return-cost journal validation
# ---------------------------------------------------------------------------
def _get(obj, key, default=None):
	if isinstance(obj, dict):
		return obj.get(key, default)
	return getattr(obj, key, default)


def validate_return_entry(entry, config, keys, expected_total=None) -> str | None:
	"""Return why a return-cost Journal Entry is invalid, or None when valid.

	The link field is only a pointer. A cancelled draft, a different company, a
	journal touching Debtors, a non-return shape or a remark that does not name
	this parcel must not be treated as an already-booked return cost.
	"""
	if entry is None:
		return "journal entry is missing"
	if int(flt(_get(entry, "docstatus", 0))) != 1:
		return "journal entry is not submitted"
	company = _get(entry, "company")
	if not company or (config.company and company != config.company):
		return f"journal entry belongs to {company!r}, not {config.company}"
	needles = [str(key).strip() for key in (keys or ()) if str(key or "").strip()]
	remark = str(_get(entry, "user_remark") or _get(entry, "remark") or "")
	if not needles or not any(needle in remark for needle in needles):
		return "journal entry remark does not identify this parcel"

	accounts = _get(entry, "accounts") or []
	delivery_debit = finance_credit = total_debit = total_credit = 0.0
	touches_debtors = False
	for line in accounts:
		account = _get(line, "account")
		debit = flt(
			_get(line, "debit_in_account_currency")
			if _get(line, "debit_in_account_currency") is not None
			else _get(line, "debit", 0)
		)
		credit = flt(
			_get(line, "credit_in_account_currency")
			if _get(line, "credit_in_account_currency") is not None
			else _get(line, "credit", 0)
		)
		total_debit += debit
		total_credit += credit
		if account == config.delivery_charges:
			delivery_debit += debit
		if account == config.finance:
			finance_credit += credit
		if account == config.debtors and (debit or credit):
			touches_debtors = True

	if touches_debtors:
		return "journal entry touches Debtors; this is not a return-cost entry"
	if delivery_debit <= MONEY_EPSILON:
		return f"journal entry debits no Delivery Charges ({config.delivery_charges})"
	if finance_credit <= MONEY_EPSILON:
		return f"journal entry credits no Courier Finance ({config.finance})"
	if abs(delivery_debit - finance_credit) > 0.01:
		return (
			f"journal entry Delivery Charges debit {delivery_debit:.2f} does not equal "
			f"Courier Finance credit {finance_credit:.2f}"
		)
	if abs(total_debit - total_credit) > 0.01:
		return "journal entry is not balanced"
	if expected_total is not None and delivery_debit > flt(expected_total) + 0.01:
		return (
			f"journal entry return cost {delivery_debit:.2f} exceeds the CSV return cost "
			f"{flt(expected_total):.2f}"
		)
	return None


def _return_keys(order, row=None) -> tuple:
	keys = []
	for key in (
		(row or {}).get("tracking"),
		order.get("custom_postex_tracking_number"),
		order.get("shopify_order_number"),
		order.get("po_no"),
		order.get("name"),
	):
		text = str(key or "").strip()
		if text and text not in keys:
			keys.append(text)
	return tuple(keys)


def _stock_return_keys(order) -> tuple:
	# Same matching keys as stock._book_courier_cost so the amount considered
	# already booked is the amount that helper would consider booked.
	keys = []
	for key in (
		order.get("custom_postex_tracking_number"),
		order.get("shopify_order_number"),
		order.get("po_no"),
		order.get("name"),
	):
		text = str(key or "").strip()
		if text and text not in keys:
			keys.append(text)
	return tuple(keys)


def _return_entry_issue(config, name, keys, expected_total):
	if not name:
		return "no journal entry is linked"
	try:
		entry = frappe.get_doc("Journal Entry", name)
	except Exception as exc:
		return f"journal entry {name} could not be loaded: {exc}"
	return validate_return_entry(entry, config, keys, expected_total)


# ---------------------------------------------------------------------------
# Result helpers
# ---------------------------------------------------------------------------
def _base_result(account, path, cutover, effective_dry_run, config_dry_run=False):
	return {
		"account": account,
		"file": os.path.basename(path or ""),
		"from_date": cutover,
		"rows": 0,
		"skipped_before_cutover": 0,
		"settled": 0,
		"already_paid": 0,
		"already_settled": [],
		"partial": [],
		"nothing_due": 0,
		"zero_review": [],
		"unpaid": 0,
		"unpaid_rows": [],
		"return_charges": 0,
		"return_costs": [],
		"return_already_booked": 0,
		"return_no_cost": 0,
		"return_link_issues": [],
		"unmatched": [],
		"ambiguous_matches": [],
		"no_invoice": [],
		"invoice_not_submitted": [],
		"duplicate_trackings": [],
		"duplicate_rows": [],
		"unsupported_status": [],
		"needs_review_rows": [],
		"verified_covered": 0,
		"needs_review": 0,
		"excluded": 0,
		"historical_covered": 0,
		"parcel_rows": [],
		"charges_entries": [],
		"payments": [],
		"failed": [],
		"dry_run": bool(effective_dry_run),
		"config_dry_run": bool(config_dry_run),
		"outcomes": {key: 0 for key in OUTCOME_KEYS},
		"outcome_total": 0,
		"unaccounted_rows": 0,
		"cpr_breakdown": {},
		"cpr_issues": [],
	}


def _outcome(result, key, row=None):
	if key not in result["outcomes"]:
		result["outcomes"][key] = 0
	result["outcomes"][key] += 1
	if row is not None and key in (
		"unpaid",
		"partial",
		"unmatched",
		"ambiguous",
		"duplicate_tracking",
		"failed",
		"verified_covered",
		"needs_review",
		"excluded",
		"historical_covered",
	):
		_flag_for_outcome(result, row, key)


_OUTCOME_REASONS = {
	"settled": "settled from settlement log",
	"already_settled": "invoice already settled without a new payment entry",
	"already_paid": "invoice payment status already recorded as paid",
	"nothing_due": "zero-COD delivery handled",
	"zero_review": "zero-COD delivery requires review",
	"unpaid": "no payment leg has landed",
	"partial": "partial payment only; invoice not settled",
	"return_costs": "return cost booked",
	"return_already_booked": "return cost already booked",
	"return_no_cost": "return row has no cost",
	"unmatched": "no unique Sales Order matched",
	"duplicate_tracking": "tracking is also used by another Sales Order",
	"no_invoice": "delivered order has no submitted Sales Order invoice",
	"invoice_not_submitted": "linked invoice is not submitted",
	"failed": "reconciliation failed; see failed entries",
	"verified_covered": "covered by an existing settlement record",
	"needs_review": "settlement requires manual review",
	"excluded": "excluded from settlement",
	"historical_covered": "covered by historical settlement records",
	"skipped_before_cutover": "before the selected settlement cutover",
	"duplicate_row": "duplicate tracking number in this file",
	"unsupported_status": "unsupported transaction status",
	"ambiguous": "multiple or conflicting Sales Order matches",
}


def _outcome_reason(result, row, outcome):
	"""A short human-readable reason for one parcel-row outcome."""
	if outcome == "failed":
		tracking = row.get("tracking")
		for item in reversed(result.get("failed") or []):
			if isinstance(item, dict) and item.get("tracking") == tracking and item.get("error"):
				return str(item["error"])[:500]
	if outcome == "skipped_before_cutover":
		return f"before selected cutover {result.get('from_date') or ''}".strip()
	if outcome == "needs_review":
		tracking = row.get("tracking")
		for item in reversed(result.get("needs_review_rows") or []):
			if item.get("tracking") == tracking and item.get("reason"):
				return str(item["reason"])[:500]
	return _OUTCOME_REASONS.get(outcome, str(outcome))


def _record_parcel_row(result, row, outcome):
	"""Record the single final outcome of every valid CSV row."""
	result.setdefault("parcel_rows", []).append(
		{
			"line": row.get("line"),
			"tracking": row.get("tracking") or "",
			"order_ref": row.get("ref") or "",
			"outcome": outcome,
			"reason": _outcome_reason(result, row, outcome),
		}
	)


def _snapshot_process_result(result):
	return (
		{key: result.get(key, 0) for key in _PROCESS_SCALARS},
		{key: list(result.get(key) or []) for key in _PROCESS_LISTS},
	)


def _restore_process_result(result, snapshot):
	"""Undo accounting counters/lists from a process result the handler rejected."""
	scalars, lists = snapshot
	for key, value in scalars.items():
		result[key] = value
	for key, value in lists.items():
		result[key] = list(value)


def _row_review_recorded(result, row):
	tracking = row.get("tracking")
	return any(
		item.get("tracking") == tracking
		for item in (result.get("needs_review_rows") or [])
		if isinstance(item, dict)
	)


def _record_failure(result, config, order, row, step, error, reference=None):
	entry = {
		"sales_order": order.get("name") if order else None,
		"ref": row.get("ref") if row else "",
		"tracking": row.get("tracking") if row else "",
		"step": step,
		"reference": reference,
		"error": str(error)[:500],
	}
	result["failed"].append(entry)
	try:
		log_error(
			f"PostEx settlement log: {step} failed",
			f"{(order or {}).get('name', '-')} / {(row or {}).get('tracking', '-')}: {error}",
			"Sales Order",
			(order or {}).get("name"),
		)
	except Exception:
		pass
	return entry


def _merge_sub_failures(result, config, order, row, sub_failed, step):
	# Sub-helpers already log; carry their failure records into the public
	# result exactly once and add parcel context where absent.
	for item in sub_failed:
		if isinstance(item, dict):
			entry = dict(item)
			entry.setdefault("sales_order", order.get("name") if order else None)
			entry.setdefault("ref", row.get("ref") if row else "")
			entry.setdefault("tracking", row.get("tracking") if row else "")
			entry.setdefault("step", step)
			result["failed"].append(entry)
		else:
			_record_failure(result, config, order, row, step, str(item))


@contextmanager
def _defer_finalization():
	"""Keep the parcel handler's transaction boundary intact.

	Inside process() the legacy helpers must not commit or roll back a parcel;
	the handler records coverage and owns the final transaction decision.
	"""
	token = _FINALIZE_DEFERRED.set(_FINALIZE_DEFERRED.get() + 1)
	try:
		yield
	finally:
		_FINALIZE_DEFERRED.reset(token)


def _rollback():
	if _FINALIZE_DEFERRED.get():
		return
	frappe.db.rollback()


def _commit():
	if _FINALIZE_DEFERRED.get():
		return
	frappe.db.commit()


# ---------------------------------------------------------------------------
# CPR-level expected-net breakdown
# ---------------------------------------------------------------------------
def _new_cpr(cpr):
	return {
		"cpr": cpr,
		"rows": 0,
		"delivered_rows": 0,
		"return_rows": 0,
		"gross_cod": 0.0,
		"returned_cod": 0.0,
		"payment_legs": {"upfront": 0.0, "reserve": 0.0, "balance": 0.0, "total": 0.0},
		"delivered_fee": 0.0,
		"delivered_gst": 0.0,
		"return_fee": 0.0,
		"return_gst": 0.0,
		"fee_total": 0.0,
		"gst_total": 0.0,
		"itwh": 0.0,
		"stwh": 0.0,
		"withholding_total": 0.0,
		"deductions_total": 0.0,
		"expected_net": 0.0,
		"dates": [],
		"flags": [],
		"issues": [],
	}


def _cpr_entry(result, cpr):
	key = cpr or UNASSIGNED_CPR
	entry = result["cpr_breakdown"].get(key)
	if entry is None:
		entry = _new_cpr(key)
		result["cpr_breakdown"][key] = entry
	return entry


def _add_money(entry, key, value):
	entry[key] = round(flt(entry.get(key, 0)) + flt(value), 2)


def _add_leg(entry, leg, value):
	entry["payment_legs"][leg] = round(flt(entry["payment_legs"].get(leg, 0)) + flt(value), 2)


def _cpr_flag(entry, flag, issue=None):
	if flag not in entry["flags"]:
		entry["flags"].append(flag)
	if issue and issue not in entry["issues"]:
		entry["issues"].append(issue)


def _add_date(entry, value):
	value = as_cutover_date(value)
	if value and value not in entry["dates"]:
		entry["dates"].append(value)


def _row_primary_cpr(row):
	return (row.get("reserve_cpr") or row.get("upfront_cpr") or "").strip()


def _record_cpr_row(result, row):
	"""Add one in-scope, unique, supported row to the CPR breakdown."""
	primary = _row_primary_cpr(row)
	upfront_cpr = (row.get("upfront_cpr") or "").strip()
	reserve_cpr = (row.get("reserve_cpr") or "").strip()
	main = _cpr_entry(result, primary)
	main["rows"] += 1
	if row["status"] == RETURNED:
		main["return_rows"] += 1
		_add_money(main, "returned_cod", row["cod"])
		_add_money(main, "return_fee", row["fee"])
		_add_money(main, "return_gst", row["gst"])
	else:
		main["delivered_rows"] += 1
		_add_money(main, "gross_cod", row["cod"])
		_add_money(main, "delivered_fee", row["fee"])
		_add_money(main, "delivered_gst", row["gst"])
	_add_money(main, "itwh", row["itwh"])
	_add_money(main, "stwh", row["stwh"])
	_add_date(main, row.get("cpr_date") or row.get("delivered_on"))
	_add_date(main, row.get("upfront_cpr_date"))

	upfront = flt(row.get("upfront"))
	reserve = flt(row.get("reserve"))
	balance = flt(row.get("balance"))
	split = bool(upfront_cpr and reserve_cpr and upfront_cpr != reserve_cpr and (upfront > 0 or reserve > 0))
	if split:
		up_entry = _cpr_entry(result, upfront_cpr)
		res_entry = _cpr_entry(result, reserve_cpr)
		# Deductions are only recorded at parcel level in the CSV. Attribute
		# them to the primary (reserve, else upfront) CPR and flag both legs.
		for entry in (up_entry, res_entry):
			_cpr_flag(
				entry,
				"incomplete_split",
				f"split payout {row.get('tracking')}: {upfront_cpr} upfront / "
				f"{reserve_cpr} reserve; per-leg deduction allocation is unavailable",
			)
		if upfront:
			_add_leg(up_entry, "upfront", upfront)
			_add_date(up_entry, row.get("upfront_cpr_date"))
			up_entry["rows"] += 0 if up_entry is main else 1
		if reserve:
			_add_leg(res_entry, "reserve", reserve)
			_add_date(res_entry, row.get("cpr_date"))
			res_entry["rows"] += 0 if res_entry is main else 1
	else:
		# Normal single-CPR payout, including an upfront-only payout.
		target = _cpr_entry(result, reserve_cpr or upfront_cpr)
		if target is not main:
			main["rows"] -= 1
			target["rows"] += 1
		if upfront and upfront_cpr:
			_add_leg(target, "upfront", upfront)
			_add_date(target, row.get("upfront_cpr_date"))
		if reserve and reserve_cpr:
			_add_leg(target, "reserve", reserve)
			_add_date(target, row.get("cpr_date"))

	# Payment legs whose CPR number is absent cannot be attributed to a payout.
	unassigned_legs = False
	if upfront and not upfront_cpr:
		_add_leg(_cpr_entry(result, UNASSIGNED_CPR), "upfront", upfront)
		unassigned_legs = True
	if reserve and not reserve_cpr:
		_add_leg(_cpr_entry(result, UNASSIGNED_CPR), "reserve", reserve)
		unassigned_legs = True
	if balance:
		balance_target = reserve_cpr or upfront_cpr
		if balance_target:
			_add_leg(_cpr_entry(result, balance_target), "balance", balance)
			_cpr_flag(
				_cpr_entry(result, balance_target),
				"incomplete_split",
				f"row {row.get('line')} ({row.get('tracking')}): balance leg has no CPR column; attributed to {balance_target}",
			)
		else:
			_add_leg(_cpr_entry(result, UNASSIGNED_CPR), "balance", balance)
			unassigned_legs = True
	if unassigned_legs:
		_cpr_flag(
			main,
			"incomplete_split",
			f"row {row.get('line')} ({row.get('tracking')}): payment leg has no CPR number",
		)
		_cpr_flag(
			_cpr_entry(result, UNASSIGNED_CPR),
			"missing_cpr",
			f"row {row.get('line')} ({row.get('tracking')}): payment leg has no CPR number",
		)


def _flag_for_outcome(result, row, outcome):
	entry = _cpr_entry(result, _row_primary_cpr(row))
	label = f"{row.get('ref') or '-'} / {row.get('tracking')}"
	if outcome == "unpaid":
		_cpr_flag(entry, "timing", f"{label}: delivered but no payment leg has landed")
	elif outcome == "partial":
		_cpr_flag(entry, "timing", f"{label}: partial payment only; invoice was not settled")
	elif outcome == "unmatched":
		_cpr_flag(entry, "unmatched_order", f"{label}: no unique Sales Order matched")
	elif outcome == "ambiguous":
		_cpr_flag(entry, "ambiguous_match", f"{label}: multiple or conflicting Sales Order matches")
	elif outcome == "duplicate_tracking":
		_cpr_flag(entry, "duplicate_tracking", f"{label}: tracking is also used by another Sales Order")
	elif outcome == "failed":
		_cpr_flag(entry, "failed", f"{label}: reconciliation failed; see failed entries")
	elif outcome == "nothing_due":
		_cpr_flag(entry, "zero_cod", f"{label}: zero-COD handled")
	elif outcome == "zero_review":
		_cpr_flag(entry, "zero_cod_review", f"{label}: zero-COD needs review")
	elif outcome == "needs_review":
		_cpr_flag(entry, "needs_review", f"{label}: settlement requires review")


def _finalize_cpr(result, excluded_cprs):
	for key, entry in result["cpr_breakdown"].items():
		legs = entry["payment_legs"]
		legs["total"] = round(
			flt(legs.get("upfront")) + flt(legs.get("reserve")) + flt(legs.get("balance")), 2
		)
		entry["fee_total"] = round(flt(entry["delivered_fee"]) + flt(entry["return_fee"]), 2)
		entry["gst_total"] = round(flt(entry["delivered_gst"]) + flt(entry["return_gst"]), 2)
		entry["withholding_total"] = round(flt(entry["itwh"]) + flt(entry["stwh"]), 2)
		entry["deductions_total"] = round(
			entry["fee_total"] + entry["gst_total"] + entry["withholding_total"], 2
		)
		entry["expected_net"] = round(flt(legs["total"]) - flt(entry["deductions_total"]), 2)
		entry["updated_on"] = max(entry["dates"]) if entry["dates"] else ""
		if key in excluded_cprs:
			_cpr_flag(
				entry,
				"incomplete_cutover",
				f"the cutover excludes at least one other row belonging to CPR {key}",
			)
		entry["flags"] = sorted(entry["flags"])
	result["cpr_issues"] = [
		{"cpr": key, "flags": entry["flags"], "issues": list(entry["issues"])}
		for key, entry in sorted(result["cpr_breakdown"].items())
		if entry["flags"] or entry["issues"]
	]


# ---------------------------------------------------------------------------
# Zero-COD handler
# ---------------------------------------------------------------------------
def _handle_zero(config, order, row, result, dry_run, zero_handler, ambiguous=None):
	if zero_handler is None:
		entry = {
			"ref": row.get("ref"),
			"tracking": row.get("tracking"),
			"status": row.get("status"),
			"cod": row.get("cod"),
			"sales_order": order.get("name") if order else None,
			"unmatched": order is None,
			"ambiguous": bool(ambiguous),
			"reason": "zero-COD delivered parcel requires review (no zero_handler configured)",
		}
		if ambiguous:
			entry["candidates"] = ambiguous.get("candidates") or []
			entry["detail"] = ambiguous.get("reason") or ""
		result["zero_review"].append(entry)
		return "zero_review"

	before = int(result.get("nothing_due", 0))
	failed_before = len(result.get("failed") or [])
	try:
		ret = zero_handler(config, order, row, result, dry_run)
	except Exception as exc:
		result["nothing_due"] = before
		if len(result.get("failed") or []) <= failed_before:
			_record_failure(result, config, order, row, "zero_handler", str(exc))
		if not dry_run:
			_rollback()
		return "failed"

	after = int(result.get("nothing_due", 0))
	failed_after = len(result.get("failed") or [])
	if ret == "nothing_due" and after == before + 1 and failed_after == failed_before:
		if dry_run:
			return "nothing_due"
		try:
			_commit()
		except Exception as exc:
			result["nothing_due"] = before
			if len(result.get("failed") or []) <= failed_before:
				_record_failure(result, config, order, row, "zero_handler_commit", str(exc))
			_rollback()
			return "failed"
		return "nothing_due"
	if failed_after > failed_before:
		# A handler may have recorded its own failure before returning/raising.
		# Restore any stray success increment and never classify as success.
		result["nothing_due"] = before
		if not dry_run:
			_rollback()
		return "failed"

	result["nothing_due"] = before
	_record_failure(
		result,
		config,
		order,
		row,
		"zero_handler",
		f"zero_handler contract violation: return={ret!r}, nothing_due delta={after - before}",
	)
	if not dry_run:
		_rollback()
	return "failed"


# ---------------------------------------------------------------------------
# Return booking
# ---------------------------------------------------------------------------
def _handle_return(config, order, row, result, dry_run):
	total = round(flt(row.get("fee")) + flt(row.get("gst")), 2)
	if total <= MONEY_EPSILON:
		result["return_no_cost"] += 1
		return "return_no_cost"

	link_keys = _return_keys(order, row)
	ledger_keys = _stock_return_keys(order)
	linked = order.get("custom_postex_return_charges_entry")
	link_issue = None
	if linked:
		link_issue = _return_entry_issue(config, linked, link_keys, total)
		if link_issue:
			result["return_link_issues"].append(
				{
					"sales_order": order.get("name"),
					"ref": row.get("ref"),
					"tracking": row.get("tracking"),
					"entry": linked,
					"issue": link_issue,
				}
			)

	booked, booked_entry = booked_return_cost(order["name"], ledger_keys, config)
	booked = round(flt(booked), 2)
	if booked > total + MONEY_EPSILON:
		_record_failure(
			result,
			config,
			order,
			row,
			"return_cost",
			f"return cost already booked {booked:.2f} exceeds the CSV return cost {total:.2f}",
			booked_entry,
		)
		return "failed"

	if linked:
		if link_issue:
			_record_failure(
				result,
				config,
				order,
				row,
				"return_cost_link",
				f"linked return-cost Journal Entry {linked} is invalid: {link_issue}",
				linked,
			)
			return "failed"
		if abs(booked - total) <= MONEY_EPSILON:
			result["return_already_booked"] += 1
			return "return_already_booked"
		_record_failure(
			result,
			config,
			order,
			row,
			"return_cost_link",
			f"linked return-cost Journal Entry {linked} does not cover the full {total:.2f} "
			f"(ledger booked {booked:.2f})",
			linked,
		)
		return "failed"

	# No link. An existing ledger entry (typically a manual catch-up) is valid
	# only when it passes the same shape/amount/ownership checks.
	if booked > MONEY_EPSILON:
		ledger_issue = _return_entry_issue(config, booked_entry, link_keys, total)
		if ledger_issue:
			_record_failure(
				result,
				config,
				order,
				row,
				"return_cost_ledger",
				f"existing return-cost Journal Entry {booked_entry} is invalid: {ledger_issue}",
				booked_entry,
			)
			return "failed"
	if booked >= total - MONEY_EPSILON:
		if not dry_run and booked_entry:
			try:
				frappe.db.set_value(
					"Sales Order",
					order["name"],
					"custom_postex_return_charges_entry",
					booked_entry,
					update_modified=False,
				)
				_commit()
			except Exception as exc:
				_record_failure(
					result,
					config,
					order,
					row,
					"return_cost_link",
					f"could not link existing return-cost Journal Entry {booked_entry}: {exc}",
					booked_entry,
				)
				_rollback()
				return "failed"
		result["return_already_booked"] += 1
		return "return_already_booked"

	if dry_run:
		result["return_charges"] += 1
		return "return_costs"

	from .stock import _book_courier_cost  # imported late: stock imports settlement

	try:
		so = frappe.get_doc("Sales Order", order["name"])
	except Exception as exc:
		_record_failure(result, config, order, row, "return_cost", f"could not load Sales Order: {exc}")
		return "failed"
	sub = {"failed": [], "return_costs": []}
	try:
		_book_courier_cost(
			config,
			so,
			total,
			"custom_postex_return_charges_entry",
			"return_costs",
			"PostEx return charges (settlement log)",
			"settlement-log",
			sub,
		)
	except Exception as exc:
		_record_failure(result, config, order, row, "return_cost", str(exc))
		_rollback()
		return "failed"

	sub_failed = sub.get("failed") or []
	if sub_failed:
		_merge_sub_failures(result, config, order, row, sub_failed, "settlement-log")
		_rollback()
		return "failed"

	new_entries = sub.get("return_costs") or []
	if not new_entries:
		# A concurrent run or a stale guard can make the helper do nothing.
		fresh = frappe.get_doc("Sales Order", order["name"])
		linked_now = fresh.get("custom_postex_return_charges_entry")
		issue_now = _return_entry_issue(config, linked_now, link_keys, total) if linked_now else "no entry linked"
		if linked_now and not issue_now:
			now_booked, _ = booked_return_cost(order["name"], ledger_keys, config)
			if abs(flt(now_booked) - total) <= MONEY_EPSILON:
				result["return_already_booked"] += 1
				return "return_already_booked"
		_record_failure(
			result,
			config,
			order,
			row,
			"return_cost",
			f"return-cost booking created no journal entry ({issue_now or 'no ledger cover'})",
		)
		return "failed"

	entry_name = new_entries[-1]
	validation = _return_entry_issue(config, entry_name, link_keys, total)
	if validation:
		_record_failure(
			result,
			config,
			order,
			row,
			"return_cost_link",
			f"new return-cost Journal Entry {entry_name} failed validation: {validation}",
			entry_name,
		)
		_rollback()
		return "failed"
	linked_after = frappe.db.get_value(
		"Sales Order", order["name"], "custom_postex_return_charges_entry"
	)
	if linked_after != entry_name:
		_record_failure(
			result,
			config,
			order,
			row,
			"return_cost_link",
			f"Sales Order {order['name']} links {linked_after!r}, not new Journal Entry {entry_name}",
			entry_name,
		)
		_rollback()
		return "failed"

	result["return_costs"].append(entry_name)
	result["return_charges"] += 1
	_commit()
	return "return_costs"


# ---------------------------------------------------------------------------
# Delivery settlement verification
# ---------------------------------------------------------------------------
def _invoice_doc(name):
	return frappe.get_doc("Sales Invoice", name)


def _settle_verified(config, order, invoice, row, result, dry_run):
	"""Post through settlement.settle_order; only a clean return is success.

	settlement.py owns posting, its savepoints and its verification contract:
	failure raises ``SettlementPostingError`` and never reports success. A
	charge posted before a later payment failure stays committed for retry; we
	record the row as failed once and commit the order's failure state.
	"""
	if dry_run:
		return "settled"
	sub = {}
	try:
		settle_order(
			config,
			order,
			invoice,
			settled_on=row["cpr_date"] or row.get("upfront_cpr_date") or row["delivered_on"],
			cpr=row.get("cpr") or row.get("upfront_cpr") or "",
			tracking=row["tracking"],
			result=sub,
			fee=row["fee"],
			fee_tax=row["gst"],
			withholding=flt(row["itwh"] + row["stwh"], 2),
		)
	except Exception as exc:
		_record_failure(
			result,
			config,
			order,
			row,
			getattr(exc, "step", "settlement"),
			str(exc),
		)
		_commit()
		return "failed"

	# The posting helper appends only documents it actually created. Do not
	# count either outcome until the helper returned cleanly.
	result["charges_entries"].extend(sub.get("charges_entries") or [])
	result["payments"].extend(sub.get("payments") or [])
	if sub.get("already_settled") and not sub.get("payments"):
		result["already_settled"].extend(sub.get("already_settled") or [])
		_commit()
		return "already_settled"
	if not sub.get("payments"):
		_record_failure(
			result,
			config,
			order,
			row,
			"settlement",
			"settle_order returned without a Payment Entry or already-settled signal",
		)
		_commit()
		return "failed"
	result["settled"] += 1
	_commit()
	return "settled"


def _payment_status_outcome(invoice):
	"""Classify a non-open courier status only when the invoice agrees with it.

	Returns ``(outcome, reason, detail)`` or ``None`` when the invoice is open
	and may be settled. A status alone is not evidence: inconsistent or unknown
	statuses are sent to review instead of being counted as already paid.
	"""
	status = str(invoice.get("custom_courier_payment_status") or "").strip()
	if status in ("", PAYMENT_NOT_PAID):
		return None
	outstanding = flt(invoice.get("outstanding_amount"))
	is_return = bool(flt(invoice.get("is_return")))
	total = invoice.get("grand_total")
	if status == PAYMENT_PAID:
		if outstanding > MONEY_EPSILON:
			return (
				"needs_review",
				f"invoice is marked Paid but still has outstanding {outstanding:.2f}",
			)
		if is_return:
			return "needs_review", "a credit note is marked Paid as a delivery settlement"
		return "already_paid", "invoice is marked Paid with no outstanding"
	if status == PAYMENT_APPROX:
		if outstanding > MONEY_EPSILON:
			return (
				"needs_review",
				f"invoice is marked Paid (Approx) but still has outstanding {outstanding:.2f}",
			)
		if is_return:
			return "needs_review", "a credit note is marked Paid (Approx)"
		return "already_paid", "invoice retains its historical Paid (Approx) settlement"
	if status == PAYMENT_NOT_DUE:
		if outstanding > MONEY_EPSILON:
			return (
				"needs_review",
				f"invoice is marked No Payment Due but still has outstanding {outstanding:.2f}",
			)
		if is_return:
			return "needs_review", "a credit note is marked No Payment Due"
		if total is not None and flt(total) > MONEY_EPSILON:
			return (
				"needs_review",
				f"non-zero invoice {flt(total):.2f} is marked No Payment Due",
			)
		return "already_paid", "zero-value invoice is marked No Payment Due"
	return "needs_review", f"unrecognized courier payment status {status!r}"


def _process_row(config, order, row, result, dry_run, zero_handler):
	"""Run the existing accounting path for one resolved CSV row.

	Does not increment ``outcomes``; the outer reconcile loop records exactly
	one outcome after the parcel handler returns. No commit/rollback is issued
	when this runs under a parcel handler (the suppression context is entered
	by the outer call).
	"""
	# Delivered zero-COD rows are handled before any unmatched/invoice gate.
	if row["status"] == DELIVERED and flt(row["cod"]) == 0:
		return _handle_zero(config, order, row, result, dry_run, zero_handler)

	if not order:
		result["unmatched"].append(
			{
				"line": row.get("line"),
				"ref": row.get("ref"),
				"tracking": row.get("tracking"),
				"status": row.get("status"),
			}
		)
		return "unmatched"

	clash = tracking_conflict(row["tracking"], order["name"])
	if clash:
		result["duplicate_trackings"].append(
			{
				"line": row.get("line"),
				"sales_order": order["name"],
				"tracking": row["tracking"],
				"also_used_by": clash,
			}
		)
		return "duplicate_tracking"

	if row["status"] == RETURNED:
		return _handle_return(config, order, row, result, dry_run)

	# Delivered, nonzero COD. Only a full COD may settle the invoice.
	state, legs, cod = payment_state(row)
	if state == "unpaid":
		result["unpaid"] += 1
		result["unpaid_rows"].append(
			{
				"line": row.get("line"),
				"ref": row.get("ref"),
				"tracking": row.get("tracking"),
				"sales_order": order["name"],
				"cod": cod,
			}
		)
		return "unpaid"
	if state == "partial":
		result["partial"].append(
			{
				"line": row.get("line"),
				"ref": row["ref"],
				"tracking": row["tracking"],
				"cod": cod,
				"paid": round(legs, 2),
				"short": round(cod - legs, 2),
			}
		)
		return "partial"

	try:
		invoice_name = _invoice_for(order)
	except Exception as exc:
		_record_failure(result, config, order, row, "invoice", str(exc))
		return "failed"
	if not invoice_name:
		result["no_invoice"].append(order["name"])
		return "no_invoice"
	try:
		invoice = _invoice_doc(invoice_name)
	except Exception as exc:
		_record_failure(result, config, order, row, "invoice", str(exc), invoice_name)
		return "failed"
	if invoice.docstatus != 1:
		result["invoice_not_submitted"].append(
			{
				"sales_order": order["name"],
				"invoice": invoice_name,
				"docstatus": invoice.docstatus,
			}
		)
		return "invoice_not_submitted"

	payment_issue = _payment_status_outcome(invoice)
	if payment_issue:
		outcome, reason = payment_issue
		if outcome == "already_paid":
			result["already_paid"] += 1
		else:
			result["needs_review"] += 1
			result["needs_review_rows"].append(
				{
					"line": row.get("line"),
					"ref": row.get("ref"),
					"tracking": row.get("tracking"),
					"sales_order": order["name"],
					"invoice": invoice_name,
					"reason": reason,
				}
			)
		return outcome

	outcome = _settle_verified(config, order, invoice, row, result, dry_run)
	if outcome == "settled" and dry_run:
		result["settled"] += 1
	return outcome


# ---------------------------------------------------------------------------
# Reconciliation
# ---------------------------------------------------------------------------
def reconcile_account_locked(account: str, path: str, dry_run: bool = True, from_date: str = None) -> dict:
	from .tasks import run_locked

	return run_locked(
		"settle", account, lambda acc: reconcile(acc, path, dry_run=dry_run, from_date=from_date)
	)


def reconcile(
	account: str = None,
	path: str = None,
	dry_run: bool = True,
	from_date: str = None,
	zero_handler=None,
	parsed_rows=None,
	parcel_handler=None,
) -> dict:
	"""Reconcile one Settlement Log CSV for one PostEx account.

	``parsed_rows`` is an optional pre-validated snapshot from :func:`load_log`.
	When supplied the file is not read again; the snapshot is validated and
	never mutated. Every valid row gets exactly one entry in ``outcomes`` and
	exactly one entry in ``parcel_rows``.

	``parcel_handler`` is the production reconciliation boundary. For every
	in-scope, supported and unambiguous row (including an unmatched zero-COD
	row) it is called as
	``handler(config, order, row, result, effective_dry_run, process)``.
	Calling ``process()`` runs the legacy row accounting without recording an
	outcome; the handler may instead return one of ``verified_covered``,
	``needs_review``, ``excluded`` or ``historical_covered``. An apply without
	a parcel handler is refused so the parcel-coverage safeguards cannot be
	bypassed. Dry-run previews remain available without one.

	Delivery rows whose COD is exactly zero are routed to ``zero_handler`` even
	when no Sales Order matches. Without a zero handler they are placed in
	``zero_review`` and nothing is written.
	"""
	cutover = as_cutover_date(from_date)
	requested_dry_run = bool(dry_run)
	try:
		account_doc = get_account(account)
		config = AccountConfig(account_doc)
	except PostExConfigError as exc:
		return {"skipped": f"mapping incomplete: {exc}"}

	config_dry_run = bool(getattr(config, "dry_run", False))
	effective_dry_run = requested_dry_run or config_dry_run
	if parcel_handler is not None and not callable(parcel_handler):
		raise TypeError("parcel_handler must be callable when supplied")
	if not effective_dry_run and parcel_handler is None:
		raise ValueError(
			"parcel_handler is required for settlement apply; dry-run previews "
			"remain available without one"
		)
	result = _base_result(
		config.name, path, cutover, effective_dry_run, config_dry_run=config_dry_run
	)

	try:
		if parsed_rows is not None:
			rows = _validate_snapshot(parsed_rows)
		else:
			rows = load_log(path)
	except (SettlementLogError, FileNotFoundError, OSError, UnicodeError) as exc:
		result["skipped"] = f"invalid Settlement Log: {exc}"
		result["errors"] = getattr(exc, "errors", [str(exc)])
		return result

	result["rows"] = len(rows)
	in_scope = [row for row in rows if not row_before_cutover(row, cutover)]
	counts = Counter(row["tracking"] for row in in_scope)
	duplicate_input = {tracking for tracking, count in counts.items() if count > 1}
	excluded_cprs = set()
	for row in rows:
		if row_before_cutover(row, cutover):
			for key in (row.get("upfront_cpr"), row.get("reserve_cpr")):
				if key:
					excluded_cprs.add(key)

	if parcel_handler is not None:
		prepare = getattr(parcel_handler, "prepare", None)
		if callable(prepare):
			# Give the coverage store a chance to prefetch before the first row.
			# A defensive copy keeps the caller from changing the loop roster.
			prepare(config, list(in_scope))

	for row in rows:
		if row_before_cutover(row, cutover):
			result["skipped_before_cutover"] += 1
			_outcome(result, "skipped_before_cutover", row)
			_record_parcel_row(result, row, "skipped_before_cutover")
			continue

		if row["tracking"] in duplicate_input:
			result["duplicate_rows"].append(
				{
					"line": row.get("line"),
					"ref": row.get("ref"),
					"tracking": row.get("tracking"),
					"status": row.get("status"),
					"reason": "duplicate TRACKING_NUMBER in this file",
				}
			)
			_outcome(result, "duplicate_row", row)
			_record_parcel_row(result, row, "duplicate_row")
			continue

		if row["status"] not in (DELIVERED, RETURNED):
			result["unsupported_status"].append(
				{
					"line": row.get("line"),
					"ref": row.get("ref"),
					"tracking": row.get("tracking"),
					"status": row.get("status"),
				}
			)
			_outcome(result, "unsupported_status", row)
			_record_parcel_row(result, row, "unsupported_status")
			continue

		_record_cpr_row(result, row)

		try:
			resolved = _resolve_order(config.company, row, account=config.name)
		except Exception as exc:
			_record_failure(result, config, None, row, "order_match", str(exc))
			_outcome(result, "failed", row)
			_record_parcel_row(result, row, "failed")
			continue
		order = resolved["order"]

		if resolved["ambiguous"]:
			result["ambiguous_matches"].append(
				{
					"line": row.get("line"),
					"ref": row.get("ref"),
					"tracking": row.get("tracking"),
					"status": row.get("status"),
					"reason": resolved["reason"],
					"candidates": resolved["candidates"],
				}
			)
			_outcome(result, "ambiguous", row)
			_record_parcel_row(result, row, "ambiguous")
			continue

		if parcel_handler is None:
			outcome = _process_row(
				config, order, row, result, effective_dry_run, zero_handler
			)
			_outcome(result, outcome, row)
			_record_parcel_row(result, row, outcome)
			continue

		process_calls = 0
		process_outcome = None
		process_raised = False
		process_snapshot = None

		def process():
			nonlocal process_calls, process_outcome, process_raised, process_snapshot
			if process_calls:
				raise RuntimeError("parcel_handler process() may be called only once per row")
			process_calls += 1
			process_snapshot = _snapshot_process_result(result)
			try:
				with _defer_finalization():
					value = _process_row(
						config, order, row, result, effective_dry_run, zero_handler
					)
			except BaseException:
				process_raised = True
				raise
			process_outcome = value
			return value

		counter_before = {
			key: int(result.get(key, 0)) for key in HANDLER_SKIP_OUTCOMES
		}
		failure_before = len(result.get("failed") or [])
		review_before = len(result.get("needs_review_rows") or [])
		with _defer_finalization():
			returned = parcel_handler(
				config, order, row, result, effective_dry_run, process
			)

		if not isinstance(returned, str) or not returned:
			raise ValueError("parcel_handler must return a non-empty outcome string")
		if process_raised:
			if returned not in ("failed", "needs_review"):
				raise ValueError(
					"parcel_handler must return 'failed' or 'needs_review' after "
					"process() raised"
				)
		elif process_calls:
			# A handler may keep the process result or downgrade it to review/
			# failure after its own verification or commit failed. It may never
			# turn a failure or review into success.
			if process_outcome == "failed" and returned != "failed":
				raise ValueError("parcel_handler cannot upgrade a failed process outcome")
			if process_outcome == "needs_review" and returned not in (
				"needs_review",
				"failed",
			):
				raise ValueError("parcel_handler cannot upgrade a needs_review outcome")
			if returned not in (process_outcome, "failed", "needs_review"):
				raise ValueError(
					f"parcel_handler changed process outcome {process_outcome!r} to {returned!r}"
				)
		elif returned not in HANDLER_NO_PROCESS_OUTCOMES:
			raise ValueError(
				f"parcel_handler returned {returned!r} without calling process()"
			)

		# If the handler rejected what process() tentatively succeeded at, undo
		# its counters/lists; keep failure/review evidence for the audit trail.
		if process_snapshot is not None and (
			process_raised or returned != process_outcome
		):
			_restore_process_result(result, process_snapshot)

		outcome = returned
		if outcome == "failed" and len(result.get("failed") or []) == failure_before:
			_record_failure(
				result,
				config,
				order,
				row,
				"parcel_handler",
				"parcel handler failed before or after posting; see handler audit",
			)
		if outcome == "needs_review" and not any(
			isinstance(item, dict) and item.get("tracking") == row.get("tracking")
			for item in (result.get("needs_review_rows") or [])[review_before:]
		):
			result["needs_review_rows"].append(
				{
					"line": row.get("line"),
					"ref": row.get("ref"),
					"tracking": row.get("tracking"),
					"sales_order": (order or {}).get("name"),
					"invoice": None,
					"reason": "parcel handler requires review",
				}
			)
		if (
			outcome in HANDLER_SKIP_OUTCOMES
			and int(result.get(outcome, 0)) == counter_before[outcome]
		):
			# Count a handler-only skip once; if the handler (or process) already
			# incremented its own counter, keep that increment instead.
			result[outcome] = counter_before[outcome] + 1
		_outcome(result, outcome, row)
		_record_parcel_row(result, row, outcome)

	_finalize_cpr(result, excluded_cprs)
	result["outcome_total"] = sum(result["outcomes"].values())
	result["unaccounted_rows"] = result["rows"] - result["outcome_total"]
	if len(result["parcel_rows"]) != len(rows):
		raise RuntimeError(
			f"parcel outcome count {len(result['parcel_rows'])} does not match {len(rows)} rows"
		)
	return result
