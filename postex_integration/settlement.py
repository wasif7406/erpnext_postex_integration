"""COD settlement: courier charges, 4% withheld tax and the payout entry.

At settlement PostEx has already collected the COD, deducted its delivery fee
plus GST on that fee, and withheld advance tax. The net amount lands in the
merchant wallet (`Courier Finance` of that account).

    JE: Dr Delivery Charges (fee + GST)
        Dr Tax Withheld      (withholding % of the COD)
        Cr Debtors           (party + invoice reference)
    PE: Dr Courier Finance / Cr Debtors   (allocated to the invoice)

Two settlement paths exist and both end up here:

* `reconcile_account` walks the account's delivered orders and asks the
  `payment-status` API whether each one is paid (the polling path);
* `settlement_log.reconcile` reads the merchant's Settlement Log export, where
  every CPR batch carries the exact fee / GST / ITWH / STWH that was deducted
  (the authoritative path — the API's `settle` flag can stay false for an order
  that a CPR has already paid).

Everything that decides *what* to book lives in this module so the two paths
cannot drift apart:

* the withheld tax is computed on the **COD collected** (`order.grand_total`),
  never on the invoice total, because that is what PostEx withholds;
* an invoice whose receivable is already cleared (`outstanding <= 0`, e.g. a
  historical import parked it elsewhere) still gets its charges booked — the
  cost then reduces `Unsettled COD` instead of `Debtors`, because that is where
  the money is parked — and is marked paid instead of silently skipped;
* one tracking number backed by two Sales Orders is refused rather than paid
  twice;
* charges the ledger already holds for an invoice — including a *manual* journal
  entry, which never sets `custom_postex_charges_entry` — are read back and only
  the shortfall is posted. Booking the same fee or tax twice credits `Debtors`
  twice, which is how four settled invoices ended up showing a customer advance.
"""

import re
import uuid

import frappe
from frappe.utils import flt, now_datetime, nowdate

from .client import PostExClient
from .config import AccountConfig, get_account
from .constants import (
	MAX_PAYMENT_STATUS_CALLS,
	PAYMENT_PAID,
)
from .exceptions import PostExAPIError, PostExConfigError
from .utils import (
	bump_failures,
	claim_field,
	clear_failures,
	field_exists,
	log_error,
	today_or,
)

SETTLEMENT_CURSOR = "custom_postex_payout_checked_on"

# Anything smaller is rounding noise: PostEx settles in whole rupees and the
# connection fee/tax carry two decimals.
CHARGE_EPSILON = 0.01


class SettlementPostingError(RuntimeError):
	"""Accounting for one order did not complete.

	The caller must record this row as failed and must not count it as settled.
	`failure_recorded` says that `settle_order` already bumped the order's
	consecutive-failure counter, so a caller does not bump it a second time.
	"""

	def __init__(self, message, step="settlement"):
		super().__init__(message)
		self.step = step
		self.failure_recorded = False


def _failure_entry(result, sales_order, error):
	"""Record a failed polling row in the run accumulator (once)."""
	text = str(error or "settlement failed")[:300]
	result.setdefault("failed", []).append(
		{"sales_order": sales_order, "step": "settlement", "error": text}
	)


def _new_savepoint(label: str) -> str:
	# Unique per attempt so a rolled-back earlier savepoint can never be reused
	# by a later row in the same caller transaction.
	return f"postex_{label}_{uuid.uuid4().hex[:12]}"


def _rollback_savepoint(name: str) -> bool:
	"""Roll back one posting attempt. False when the savepoint is already gone."""
	try:
		frappe.db.rollback(save_point=name)
		return True
	except Exception:
		return False


# ---------------------------------------------------------------------------
# Claim / guard helpers
# ---------------------------------------------------------------------------
def _is_submitted(doctype: str, name: str) -> bool:
	"""True only for a submitted document; a cancelled/draft/deleted one is not a
	live claim and may be replaced (see `utils.claim_field`)."""
	return frappe.db.get_value(doctype, name, "docstatus") == 1


def _cancel_quietly(doc) -> bool:
	"""Cancel a document this run created by mistake. True when it is cancelled."""
	try:
		doc.flags.ignore_permissions = True
		doc.cancel()
		return frappe.db.get_value(doc.doctype, doc.name, "docstatus") == 2
	except Exception:
		log_error(
			"PostEx: could not cancel a duplicate document",
			f"{doc.doctype} {doc.name}\n{frappe.get_traceback()}",
		)
		return False


def tracking_conflict(tracking: str, sales_order: str) -> str | None:
	"""Another submitted Sales Order already claims this tracking number.

	Two orders sharing one tracking is how a single CPR gets paid twice: the
	courier reports the same parcel settled and each order books its own
	receivable. The duplicate is reported (never guessed) so a human can fix the
	mapping instead of the books receiving phantom money.
	"""
	tracking = (tracking or "").strip().replace(" ", "")
	if not tracking or not field_exists("Sales Order", "custom_postex_tracking_number"):
		return None
	return frappe.db.get_value(
		"Sales Order",
		{
			"custom_postex_tracking_number": tracking,
			"docstatus": 1,
			"name": ("!=", sales_order),
		},
		"name",
	)


# ---------------------------------------------------------------------------
# Cron entry point
# ---------------------------------------------------------------------------
def reconcile_all(company=None) -> dict:
	accounts = frappe.get_all(
		"PostEx Account",
		filters={"enabled": 1, "enable_sync": 1, **({"company": company} if company else {})},
		fields=["name"],
	)
	out = {"accounts": len(accounts), "results": {}}
	for row in accounts:
		try:
			out["results"][row.name] = reconcile_account(row.name)
		except Exception:
			log_error("PostEx settlement failed", f"{row.name}\n{frappe.get_traceback()}")
			out["results"][row.name] = {"error": "exception"}
	return out


def reconcile_account_locked(account: str) -> dict:
	"""Cron entry point: settlement under the account's settlement lock."""
	from .tasks import run_locked

	return run_locked("settle", account, reconcile_account)


def reconcile_account(account: str, limit: int = MAX_PAYMENT_STATUS_CALLS) -> dict:
	account_doc = get_account(account)
	if not account_doc.enabled or not account_doc.enable_sync:
		return {"skipped": "disabled"}
	if not account_doc.get_password("api_token", raise_exception=False):
		return {"skipped": "no token"}

	try:
		config = AccountConfig(account_doc)
	except PostExConfigError as exc:
		return {"skipped": f"mapping incomplete: {exc}"}
	if config.dry_run:
		return {"skipped": "dry run: no documents created"}
	client = PostExClient(account_doc)
	result = {
		"account": account_doc.name,
		"checked": 0,
		"settled": 0,
		"charges_entries": [],
		"payments": [],
		"already_settled": [],
		"duplicate_trackings": [],
		"failed": [],
	}

	orders = frappe.db.sql(
		f"""
		select name, customer, company, shopify_order_number, grand_total,
		       custom_postex_tracking_number, custom_postex_sales_invoice,
		       custom_postex_delivery_fee, custom_postex_delivery_tax,
		       custom_postex_charges_entry, custom_postex_payout_entry, po_no
		from `tabSales Order`
		where docstatus = 1
		  and company = %(company)s
		  and custom_postex_account = %(account)s
		  and custom_postex_status = 'Delivered'
		  and ifnull(grand_total, 0) > 0
		  and ifnull(custom_postex_sales_invoice, '') != ''
		  and ifnull(custom_postex_settled_on, '') = ''
		  and ifnull(custom_postex_needs_attention, 0) = 0
		order by {_cursor_order()}, modified asc
		limit %(limit)s
		""",
		{"company": config.company, "account": config.name, "limit": int(limit)},
		as_dict=True,
	)

	for row in orders:
		order = frappe._dict(row)
		# Settlement has its own cursor: every checked order is stamped, so a
		# permanently failing or forever-unsettled invoice rotates to the back
		# instead of occupying one of the 40 slots on every single run.
		_stamp_checked(order.name)
		tracking = (order.custom_postex_tracking_number or "").strip().replace(" ", "")
		if not tracking:
			continue
		result["checked"] += 1

		clash = tracking_conflict(tracking, order.name)
		if clash:
			result["duplicate_trackings"].append(
				{"sales_order": order.name, "tracking": tracking, "also_used_by": clash}
			)
			continue

		try:
			dist = client.payment_status(tracking)
		except PostExAPIError as exc:
			result["failed"].append(
				{"sales_order": order.name, "step": "settlement", "error": str(exc)[:300]}
			)
			bump_failures(order.name, "settlement", str(exc))
			continue
		# The API call worked: "not settled yet" is a healthy answer, not a
		# failure, but it is not a successful posting either. Keep any earlier
		# posting failure until a settlement actually finishes.
		if not dist or not _is_true(dist.get("settle")):
			continue

		settled_on = today_or(dist.get("settlementDate"))
		cpr = str(dist.get("cpr1") or dist.get("cprNumber_1") or "").strip()
		invoice_name = (order.custom_postex_sales_invoice or "").strip()
		try:
			invoice = frappe.get_doc("Sales Invoice", invoice_name)
		except Exception as exc:
			message = f"invoice {invoice_name or '(blank)'} not found or unreadable: {exc}"
			bump_failures(order.name, "settlement", message)
			_failure_entry(result, order.name, message)
			continue
		if invoice.docstatus != 1:
			# A cancelled/draft invoice is not evidence of a payout. Marking the
			# order settled here hid the missing invoice from every later run.
			message = f"invoice {invoice_name} is not submitted (docstatus {invoice.docstatus})"
			bump_failures(order.name, "settlement", message)
			_failure_entry(result, order.name, message)
			continue

		row = {
			"tracking": tracking,
			"ref": order.get("po_no") or order.get("shopify_order_number") or "",
			"status": "Delivered",
			"cod": flt(order.get("grand_total")),
			"fee": order.get("custom_postex_delivery_fee"),
			"gst": order.get("custom_postex_delivery_tax"),
			"itwh": None,
			"stwh": None,
			"cpr": cpr,
			"cpr_date": settled_on,
			"delivered_on": settled_on,
		}
		covered = False
		links = ("charges_entries", "payments", "already_settled")
		link_sizes = {key: len(result.get(key) or []) for key in links}
		try:
			from .parcel_events import posting, record_tracking_evidence

			with posting(config, order, row, "Delivery", source="API") as event:
				if event.covered:
					covered = True
				else:
					settle_order(
						config,
						order,
						invoice,
						settled_on=settled_on,
						cpr=cpr,
						tracking=tracking,
						result=result,
					)
					event.finish()
			# The guard has finished (and claimed its settlement record name);
			# attach derived history evidence in the same transaction.
			new_charges = (result.get("charges_entries") or [])[
				link_sizes["charges_entries"]:
			]
			fee_entry = (
				new_charges[-1]
				if new_charges
				else (
					frappe.db.get_value(
						"Sales Order", order.name, "custom_postex_charges_entry"
					)
					or order.get("custom_postex_charges_entry")
				)
			)
			record_tracking_evidence(
				config,
				event,
				order,
				row,
				"Delivery",
				invoice=invoice_name,
				fee_entry=fee_entry,
			)
			# Commit before counting it: coverage and accounting commit together.
			frappe.db.commit()
		except Exception as exc:
			frappe.db.rollback()
			for key in links:
				del result[key][link_sizes[key]:]
			if not getattr(exc, "failure_recorded", False):
				bump_failures(order.name, "settlement", str(exc))
			_failure_entry(result, order.name, exc)
			continue
		if not covered:
			result["settled"] += 1

	frappe.db.commit()
	return result


# ---------------------------------------------------------------------------
# One order: charges + payout (shared by both settlement paths)
# ---------------------------------------------------------------------------
def _linked_payout_entry(order, invoice):
	"""A submitted Payment Entry already linked from the order or invoice."""
	entry = (invoice.get("custom_postex_payout_entry") if invoice else None) or (
		order.get("custom_postex_payout_entry") if order else None
	)
	if not entry and order and order.get("name"):
		entry = frappe.db.get_value(
			"Sales Order", order.get("name"), "custom_postex_payout_entry"
		)
	if entry and _is_submitted("Payment Entry", entry):
		return entry
	return None


def _verify_settled(order, invoice_name, settled_on, payment_entry=None):
	"""Read back a settlement before any caller may call it successful."""
	problems = []
	date = str(settled_on or "")[:10]
	try:
		invoice = frappe.db.get_value(
			"Sales Invoice",
			invoice_name,
			[
				"docstatus",
				"outstanding_amount",
				"custom_courier_payment_status",
				"custom_postex_settled_on",
				"custom_postex_payout_entry",
			],
			as_dict=True,
		)
	except Exception as exc:
		raise SettlementPostingError(
			f"verification could not read invoice {invoice_name}: {exc}"
		) from exc
	if not invoice:
		raise SettlementPostingError(f"verification could not find invoice {invoice_name}")
	docstatus = invoice.get("docstatus")
	outstanding = flt(invoice.get("outstanding_amount"))
	if docstatus != 1:
		problems.append(f"invoice docstatus is {docstatus}")
	if outstanding > CHARGE_EPSILON:
		problems.append(f"invoice outstanding is {outstanding:.2f}")
	if (invoice.get("custom_courier_payment_status") or "") != PAYMENT_PAID:
		problems.append("invoice is not marked paid")
	if str(invoice.get("custom_postex_settled_on") or "")[:10] != date:
		problems.append("invoice settlement date is missing or different")
	if payment_entry:
		if not _is_submitted("Payment Entry", payment_entry):
			problems.append(f"payment entry {payment_entry} is not submitted")
		if invoice.get("custom_postex_payout_entry") != payment_entry:
			problems.append("invoice payout entry link is missing or different")
	order_settled = frappe.db.get_value("Sales Order", order.name, "custom_postex_settled_on")
	if str(order_settled or "")[:10] != date:
		problems.append("order settlement date is missing or different")
	if payment_entry:
		order_payment = frappe.db.get_value(
			"Sales Order", order.name, "custom_postex_payout_entry"
		)
		if order_payment != payment_entry:
			problems.append("order payout entry link is missing or different")
	if problems:
		raise SettlementPostingError("verification failed: " + "; ".join(problems))


def settle_order(
	config: AccountConfig,
	order,
	invoice,
	settled_on: str,
	cpr: str = "",
	tracking: str = "",
	result: dict | None = None,
	fee=None,
	fee_tax=None,
	withholding=None,
):
	"""Book the courier charges and the payout for one delivered order.

	`fee`, `fee_tax` and `withholding` override the values derived from the
	Sales Order / invoice; the settlement-log path passes the exact figures the
	CPR deducted. `result` is the caller's accumulator (None for a one-off call).

	Raises `SettlementPostingError` when either accounting half did not post.
	The caller records the row as failed and must not increment `settled`; this
	function does not append to `result["failed"]` or `result["settled"]`.
	`settle_order` bumps the order's failure counter once before re-raising.
	A retry is safe: a posted charge is detected from the ledger and only a
	missing payout is created.
	"""
	result = result if result is not None else {}

	try:
		invoice = _book_charges(
			config,
			order,
			invoice,
			settled_on,
			tracking,
			result,
			fee=fee,
			fee_tax=fee_tax,
			withholding=withholding,
		)

		outstanding = flt(invoice.outstanding_amount)
		existing_payment = _linked_payout_entry(order, invoice)
		if outstanding <= 0:
			# Nothing left to receive: the receivable may have been cleared by
			# a payout entry whose post-claim stamping was interrupted. Repair
			# the links atomically and retain that entry's reference.
			savepoint = _new_savepoint("mark")
			frappe.db.savepoint(savepoint)
			try:
				_mark_invoice_paid(order, invoice.name, settled_on, existing_payment)
				_mark_settled_on_order(order.name, settled_on)
				clear_failures(order.name)
				_verify_settled(order, invoice.name, settled_on, existing_payment)
			except Exception as exc:
				rolled = _rollback_savepoint(savepoint)
				note = "" if rolled else "; savepoint rollback failed"
				if isinstance(exc, SettlementPostingError):
					if note:
						raise SettlementPostingError(f"{exc}{note}") from exc
					raise
				raise SettlementPostingError(
					f"mark paid verification failed: {exc}{note}"
				) from exc
			result.setdefault("already_settled", []).append(order.name)
			return invoice

		if existing_payment:
			# A submitted payout already exists. Creating another would pay the
			# same invoice twice; leave the inconsistent outstanding for review.
			raise SettlementPostingError(
				f"payment entry {existing_payment} is already submitted for invoice "
				f"{invoice.name} but outstanding is {outstanding:.2f}",
				"payment",
			)

		group = {
			"cpr": cpr,
			"date": settled_on,
			"customer": order.customer,
			"company": config.company,
			"account": config.name,
			"refs": [
				{
					"reference_doctype": "Sales Invoice",
					"reference_name": invoice.name,
					"allocated_amount": outstanding,
				}
			],
			"orders": [order.name],
			"total": outstanding,
		}
		payment_entry = _create_payment(config, group, result)
		_verify_settled(order, invoice.name, settled_on, payment_entry)
		return invoice
	except Exception as exc:
		message = str(exc) or exc.__class__.__name__
		recorded = False
		try:
			bump_failures(order.name, "settlement", message)
			recorded = True
		except Exception as bump_exc:
			log_error(
				"PostEx settlement failure could not be recorded",
				f"{order.name}: {message}\n{bump_exc}",
				"Sales Order",
				order.name,
			)
		if isinstance(exc, SettlementPostingError):
			exc.failure_recorded = recorded
			raise
		wrapped = SettlementPostingError(message)
		wrapped.failure_recorded = recorded
		raise wrapped from exc


# ---------------------------------------------------------------------------
# Charges
# ---------------------------------------------------------------------------
def withholding_amount(cod, percent) -> float:
	"""The 2% + 2% advance tax PostEx withholds, on the **COD collected**.

	Not on the invoice total: a consignment split over two invoices, or an
	invoice carrying a discount, would then withhold 4% of the wrong number and
	drift from the settlement log.
	"""
	if not cod:
		return 0.0
	return flt(flt(cod) * flt(percent) / 100.0, 2)


def charge_split(net, outstanding):
	"""Where the courier charges land: (to_debtors, excess, excess_role).

	* `outstanding > 0` -> reduce the receivable, the remainder (a small invoice
	  with a large fee) goes to the courier wallet, which is what the money
	  actually does.
	* `outstanding <= 0` -> the receivable was already cleared (historical
	  import, manual JV). Debiting `Debtors` would leave a credit balance, and
	  skipping the entry — the previous behaviour — silently dropped a real cost
	  and left the invoice stuck on "Not Paid". The money is parked in the
	  courier receivable, so the cost reduces that (`unsettled_cod`).
	"""
	net = flt(net, 2)
	outstanding = flt(outstanding, 2)
	if outstanding > 0:
		to_debtors = min(net, outstanding)
		return to_debtors, flt(net - to_debtors, 2), "finance"
	return 0.0, net, "unsettled_cod"


def charge_shortfall(needed_fee, needed_wh, booked_fee=0.0, booked_wh=0.0):
	"""What still has to be posted after the entries already booked for the invoice.

	Both settlement paths only ever guarded on `custom_postex_charges_entry`, a
	link a *manual* journal entry never sets. Two entries for the same courier
	cost credit `Debtors` twice, and the customer ends up holding an advance:
	four settled invoices (Irfan Ali, Kashif Khan, Zafar Iqbal −79.96 each,
	Muhammad Umar −143.92) went negative by exactly the 4% withheld tax that had
	already been booked by hand. Posting only the shortfall makes such a manual
	catch-up harmless.
	"""
	fee = flt(flt(needed_fee) - flt(booked_fee), 2)
	withheld = flt(flt(needed_wh) - flt(booked_wh), 2)
	if fee < CHARGE_EPSILON:
		fee = 0.0
	if withheld < CHARGE_EPSILON:
		withheld = 0.0
	return fee, withheld


def return_shortfall(total, booked=0.0) -> float:
	"""What is still missing for a parcel that produced no sale.

	Same rule as `charge_shortfall`, one number: the return leg has no invoice
	and therefore no withheld tax, only the delivery-attempt + reversal cost.
	"""
	remaining = flt(flt(total) - flt(booked), 2)
	return 0.0 if remaining < CHARGE_EPSILON else remaining


def _return_remark_matches(remark: str, needles) -> bool:
	"""True only for a whole identifier, never an order number inside a longer one."""
	for needle in needles:
		pattern = rf"(?<![A-Za-z0-9_-]){re.escape(needle)}(?![A-Za-z0-9_-])"
		if re.search(pattern, remark, re.IGNORECASE):
			return True
	return False


def _like_literal(value: str) -> str:
	return "%" + value.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"


def booked_return_cost(sales_order: str, keys, config: AccountConfig):
	"""(delivery charges already booked, entry) for one returned parcel.

	A return produces no invoice, so an entry identifies the parcel by both its
	ledger shape and an **exact** identifier in its remark. Each candidate entry
	is checked independently: same company, submitted, balanced, Delivery Charges
	debit matched 1:1 by Courier Finance credit, no Debtors or other account.
	Amounts are never pooled from entries whose classification fails, and an
	identifier inside a longer order number or tracking number is not a match.
	"""
	needles = []
	for key in keys or ():
		text = str(key or "").strip()
		if text and text not in needles:
			needles.append(text)
	if not needles:
		return 0.0, None

	params = {
		"company": config.company,
		"charges": config.delivery_charges,
	}
	likes = []
	for index, needle in enumerate(needles):
		params[f"needle{index}"] = _like_literal(needle)
		likes.append(f"je.user_remark like %(needle{index})s escape '!'")

	rows = frappe.db.sql(
		f"""
		select je.name as entry, je.company as company,
		       jea.account as account,
		       ifnull(jea.debit_in_account_currency, 0) as debit,
		       ifnull(jea.credit_in_account_currency, 0) as credit,
		       je.user_remark as user_remark
		from `tabJournal Entry` je
		join `tabJournal Entry Account` jea on jea.parent = je.name
		where je.docstatus = 1
		  and je.company = %(company)s
		  and je.name in (
		      select parent from `tabJournal Entry Account`
		      where account = %(charges)s
		        and ifnull(debit_in_account_currency, 0) > 0
		  )
		  and ({" or ".join(likes)})
		order by je.name, jea.idx
		""",
		params,
		as_dict=True,
	)

	entries = {}
	for row in rows or []:
		remark = str(row.get("user_remark") or "")
		if not _return_remark_matches(remark, needles):
			continue
		name = str(row.get("entry") or "").strip()
		if not name:
			continue
		if row.get("company") != config.company:
			raise SettlementPostingError(
				f"return-cost Journal Entry {name} does not belong to {config.company}",
				"return_cost",
			)
		entry = entries.setdefault(
			name,
			{
				"company": row.get("company"),
				"charges_debit": 0.0,
				"charges_credit": 0.0,
				"finance_debit": 0.0,
				"finance_credit": 0.0,
				"debtors": 0.0,
				"other_debit": 0.0,
				"other_credit": 0.0,
				"total_debit": 0.0,
				"total_credit": 0.0,
			},
		)
		account = str(row.get("account") or "").strip()
		debit = flt(row.get("debit"))
		credit = flt(row.get("credit"))
		entry["total_debit"] += debit
		entry["total_credit"] += credit
		if account == config.delivery_charges:
			entry["charges_debit"] += debit
			entry["charges_credit"] += credit
		elif account == config.finance:
			entry["finance_debit"] += debit
			entry["finance_credit"] += credit
		elif account == config.debtors:
			entry["debtors"] += debit + credit
		else:
			entry["other_debit"] += debit
			entry["other_credit"] += credit

	booked = 0.0
	first = None
	for name, entry in entries.items():
		if entry["debtors"] > CHARGE_EPSILON:
			# A delivered parcel's own settlement charge is not a return cost.
			continue
		if entry["company"] != config.company:
			raise SettlementPostingError(
				f"return-cost Journal Entry {name} does not belong to {config.company}",
				"return_cost",
			)
		if (
			abs(entry["total_debit"] - entry["total_credit"]) > CHARGE_EPSILON
			or entry["charges_debit"] <= CHARGE_EPSILON
			or entry["charges_credit"] > CHARGE_EPSILON
			or entry["finance_debit"] > CHARGE_EPSILON
			or abs(entry["charges_debit"] - entry["finance_credit"]) > CHARGE_EPSILON
			or entry["other_debit"] > CHARGE_EPSILON
			or entry["other_credit"] > CHARGE_EPSILON
		):
			raise SettlementPostingError(
				f"return-cost candidate Journal Entry {name} is not a clean "
				"Dr Delivery Charges / Cr Courier Finance entry; verify it manually",
				"return_cost",
			)
		booked += entry["charges_debit"]
		first = first or name
	return flt(booked, 2), first


def _booked_charges(invoice_name: str, config: AccountConfig):
	"""(delivery charges, withholding, entry) already booked for this invoice.

	Read from the ledger, because the link field cannot be trusted to exist: a
	hand-made entry books the cost and leaves `custom_postex_charges_entry`
	empty. Only Journal Entries that reference the invoice on a **Debtors** row
	count — that is how every settlement entry is written, and it keeps the
	return-leg cost (which never touches Debtors) out of the comparison.
	"""
	if not invoice_name:
		return 0.0, 0.0, None
	rows = frappe.db.sql(
		"""
		select je.name as entry, jea.account as account,
		       sum(jea.debit_in_account_currency) as debit
		from `tabJournal Entry` je
		join `tabJournal Entry Account` jea on jea.parent = je.name
		where je.docstatus = 1
		  and je.company = %(company)s
		  and jea.account in %(accounts)s
		  and je.name in (
		      select parent from `tabJournal Entry Account`
		      where reference_type = 'Sales Invoice'
		        and reference_name = %(invoice)s
		        and account = %(debtors)s
		        and party_type = 'Customer'
		  )
		group by je.name, jea.account
		""",
		{
			"accounts": (config.delivery_charges, config.tax_withheld),
			"invoice": invoice_name,
			"debtors": config.debtors,
			"company": config.company,
		},
		as_dict=True,
	)
	fee = 0.0
	withheld = 0.0
	entry = None
	for row in rows:
		if row["account"] == config.delivery_charges:
			fee = flt(fee + flt(row["debit"]), 2)
		else:
			withheld = flt(withheld + flt(row["debit"]), 2)
		entry = entry or row["entry"]
	return flt(fee, 2), flt(withheld, 2), entry


def _entry_charges(entry: str, config: AccountConfig):
	"""(delivery charges, withholding) an existing journal entry already posted.

	The linked entry can be partial — a manual fee entry that never booked the
	withheld tax — so its own amounts are read instead of assuming the link means
	"everything is booked".
	"""
	if not entry:
		return 0.0, 0.0
	rows = frappe.get_all(
		"Journal Entry Account",
		fields=["account", "debit_in_account_currency"],
		filters={"parent": entry, "account": ["in", [config.delivery_charges, config.tax_withheld]]},
		limit=20,
	)
	fee = 0.0
	withheld = 0.0
	for row in rows:
		if row["account"] == config.delivery_charges:
			fee = flt(fee + flt(row["debit_in_account_currency"]), 2)
		else:
			withheld = flt(withheld + flt(row["debit_in_account_currency"]), 2)
	return fee, withheld


def _adopt_charges_entry(sales_order: str, invoice_name: str, entry: str):
	"""Record an already-booked charges entry on both documents.

	Nothing is created here: the entry exists from an earlier run or a manual
	correction, and this only makes sure neither settlement path books it again.
	"""
	if not entry:
		return
	frappe.db.set_value(
		"Sales Order", sales_order, "custom_postex_charges_entry", entry, update_modified=False
	)
	frappe.db.set_value(
		"Sales Invoice", invoice_name, "custom_postex_charges_entry", entry, update_modified=False
	)


def _book_charges(
	config: AccountConfig,
	order,
	invoice,
	settled_on,
	tracking,
	result,
	fee=None,
	fee_tax=None,
	withholding=None,
):
	"""Book the courier fee (+GST) and the withheld tax for one invoice.

	The withheld tax is a percentage of the **COD collected**, which is the
	Sales Order total, not the invoice total: when one consignment is split over
	two invoices (or an invoice carries a discount) the invoice total is not what
	PostEx withheld, and 4% of it would drift from the settlement log.
	"""
	existing = order.custom_postex_charges_entry
	stale = None
	if existing and not _is_submitted("Journal Entry", existing):
		stale = existing
		existing = None
	# The invoice can carry the link while the order does not (a backfill, or an
	# entry posted against the invoice only).
	on_invoice = invoice.get("custom_postex_charges_entry")
	if on_invoice and not _is_submitted("Journal Entry", on_invoice):
		on_invoice = None
	if not existing and on_invoice:
		existing = on_invoice
		_adopt_charges_entry(order.name, invoice.name, on_invoice)

	if fee is None:
		fee = flt(order.custom_postex_delivery_fee)
	if fee_tax is None:
		fee_tax = flt(order.custom_postex_delivery_tax)
	charges = flt(fee + fee_tax, 2)

	cod = flt(order.get("grand_total")) or flt(invoice.grand_total)
	if withholding is None:
		withholding = withholding_amount(cod, config.withholding_percent)
	withholding = flt(withholding, 2)

	# A manual journal entry never sets the link field, so guard on the ledger
	# too and post only what is still missing. The linked entry counts as booked
	# as well: it may have covered the fee but not the withheld tax.
	booked_fee, booked_wh, booked_entry = _booked_charges(invoice.name, config)
	if existing:
		link_fee, link_wh = _entry_charges(existing, config)
		booked_fee = max(booked_fee, link_fee)
		booked_wh = max(booked_wh, link_wh)
		booked_entry = booked_entry or existing
	charges, withholding = charge_shortfall(charges, withholding, booked_fee, booked_wh)

	net = flt(charges + withholding, 2)
	if net <= 0:
		_adopt_charges_entry(order.name, invoice.name, booked_entry)
		return invoice

	outstanding = flt(invoice.outstanding_amount)
	to_debtors, excess, excess_role = charge_split(net, outstanding)
	excess_account = config.finance if excess_role == "finance" else config.unsettled_cod

	je = frappe.get_doc(
		{
			"doctype": "Journal Entry",
			"voucher_type": "Journal Entry",
			"company": config.company,
			"posting_date": settled_on,
			"user_remark": f"PostEx delivery charges + {flt(config.withholding_percent):g}% tax withheld "
			f"{order.shopify_order_number or order.name} / {tracking} / {invoice.name} [{config.name}]",
		}
	)
	if charges > 0:
		je.append(
			"accounts",
			{
				"account": config.delivery_charges,
				"debit_in_account_currency": charges,
				"cost_center": config.cost_center,
			},
		)
	if withholding > 0:
		je.append(
			"accounts",
			{
				"account": config.tax_withheld,
				"debit_in_account_currency": withholding,
				"cost_center": config.cost_center,
			},
		)
	if to_debtors > 0:
		je.append(
			"accounts",
			{
				"account": config.debtors,
				"credit_in_account_currency": to_debtors,
				"party_type": "Customer",
				"party": order.customer,
				"reference_type": "Sales Invoice",
				"reference_name": invoice.name,
				"cost_center": config.cost_center,
			},
		)
	if excess > 0:
		je.append(
			"accounts",
			{
				"account": excess_account,
				"credit_in_account_currency": excess,
				"cost_center": config.cost_center,
			},
		)

	savepoint = _new_savepoint("charges")
	frappe.db.savepoint(savepoint)
	try:
		je.insert(ignore_permissions=True)
		je.submit()
	except Exception as exc:
		rolled = _rollback_savepoint(savepoint)
		note = "" if rolled else "; savepoint rollback failed"
		raise SettlementPostingError(f"charges: {exc}{note}", "charges") from exc

	# Claim the order *conditionally*: a concurrent run may have booked its own
	# charges entry while this one was submitting. `allow=existing` takes over a
	# link left on a cancelled/draft entry by an interrupted run.
	# The caller owns the transaction; the claim must not commit on its own.
	try:
		claimed = claim_field(
			"Sales Order",
			order.name,
			"custom_postex_charges_entry",
			je.name,
			allow=existing or stale,
			commit=False,
		)
	except Exception as exc:
		_rollback_savepoint(savepoint)  # safe no-op if claim_field committed
		cleanup = ""
		try:
			if je.name and _is_submitted("Journal Entry", je.name) and not _cancel_quietly(je):
				cleanup = f"; could not cancel {je.name} for retry"
		except Exception as cancel_exc:
			cleanup = f"; cleanup failed for {je.name}: {cancel_exc}"
		raise SettlementPostingError(f"charges claim: {exc}{cleanup}", "charges") from exc
	if not claimed:
		if not _cancel_quietly(je):
			raise SettlementPostingError(
				f"duplicate charges entry prevented ({je.name}); could not cancel it",
				"charges",
			)
		raise SettlementPostingError(
			f"duplicate charges entry prevented ({je.name})", "charges"
		)

	try:
		frappe.db.set_value(
			"Sales Invoice",
			invoice.name,
			{
				"custom_postex_charges_entry": je.name,
				"custom_postex_account": config.name,
			},
			update_modified=False,
		)
	except Exception as exc:
		# The caller owns the transaction; a retry sees the ledger and adopts
		# the invoice link.
		raise SettlementPostingError(f"charges invoice link: {exc}", "charges") from exc
	result.setdefault("charges_entries", []).append(je.name)

	return frappe.get_doc("Sales Invoice", invoice.name)


# ---------------------------------------------------------------------------
# Payment entry
# ---------------------------------------------------------------------------
def _create_payment(config: AccountConfig, group, result):
	if not group["refs"]:
		return None
	savepoint = _new_savepoint("payment")
	frappe.db.savepoint(savepoint)
	try:
		pe = frappe.get_doc(
			{
				"doctype": "Payment Entry",
				"payment_type": "Receive",
				"party_type": "Customer",
				"party": group["customer"],
				"company": group["company"],
				"posting_date": group["date"] or nowdate(),
				"paid_from": config.debtors,
				"paid_to": config.finance,
				"paid_amount": group["total"],
				"received_amount": group["total"],
				"reference_no": group["cpr"] or f"PostEx {config.name}",
				"reference_date": group["date"] or nowdate(),
				"remarks": f"PostEx COD settlement {group['cpr'] or ''} "
				f"({len(group['orders'])} invoice(s)) via {config.name}".strip(),
				"references": group["refs"],
			}
		)
		pe.insert(ignore_permissions=True)
		pe.submit()
	except Exception as exc:
		rolled = _rollback_savepoint(savepoint)
		note = "" if rolled else "; savepoint rollback failed"
		raise SettlementPostingError(
			f"payment {group['cpr']}/{group['customer']}: {exc}{note}", "payment"
		) from exc

	# Claim every order of the group. The claim is a conditional UPDATE, so a
	# concurrent run that already paid one of them makes us the loser instead of
	# silently overwriting its link (which is what duplicated payouts before).
	# Claims belong to the caller's transaction. A later loss aborts the event
	# and its caller rolls back the submitted entry and any claims.
	claimed = []
	try:
		for sales_order in group["orders"]:
			if not _claim_payout(sales_order, pe.name):
				cleanup = _drop_duplicate_payment(pe, claimed, group)
				message = f"duplicate payment prevented {pe.name}"
				if cleanup:
					message += f"; {cleanup}"
				raise SettlementPostingError(message, "payment")
			claimed.append(sales_order)
	except SettlementPostingError:
		raise
	except Exception as exc:
		cleanup = _drop_duplicate_payment(pe, claimed, group)
		note = f"; {cleanup}" if cleanup else ""
		raise SettlementPostingError(
			f"payment claim {group['cpr']}/{group['customer']}: {exc}{note}", "payment"
		) from exc

	stamp_savepoint = _new_savepoint("stamp")
	frappe.db.savepoint(stamp_savepoint)
	try:
		for sales_order in claimed:
			frappe.db.set_value(
				"Sales Order",
				sales_order,
				{"custom_postex_settled_on": group["date"]},
				update_modified=False,
			)
		for ref in group["refs"]:
			frappe.db.set_value(
				"Sales Invoice",
				ref["reference_name"],
				{
					"custom_postex_payout_entry": pe.name,
					"custom_postex_settled_on": group["date"],
					"custom_courier_payment_status": PAYMENT_PAID,
					"custom_courier_paid_on": group["date"],
					"custom_postex_account": config.name,
				},
				update_modified=False,
			)
		for sales_order in claimed:
			clear_failures(sales_order)
	except Exception as exc:
		# Undo partial stamping; the caller rolls back the payment and claims
		# together if verification or event completion fails.
		_rollback_savepoint(stamp_savepoint)
		raise SettlementPostingError(
			f"payment {group['cpr']}/{group['customer']} posted but stamping failed: {exc}",
			"payment",
		) from exc
	# No commit here: the event's caller commits only after verification and the
	# parcel-coverage record succeed together.
	result.setdefault("payments", []).append(pe.name)
	return pe.name


def _mark_invoice_paid(order, invoice_name, settled_on, payment_entry=None):
	"""Flag a settled invoice as paid without creating a payment entry.

	Used when the receivable is already zero: there is no cash left to move, but
	the courier *has* paid, and the invoice must stop advertising "Not Paid".
	"""
	values = {
		"custom_postex_settled_on": settled_on,
		"custom_courier_payment_status": PAYMENT_PAID,
		"custom_courier_paid_on": settled_on,
	}
	if payment_entry:
		values["custom_postex_payout_entry"] = payment_entry
	frappe.db.set_value(
		"Sales Invoice",
		invoice_name,
		values,
		update_modified=False,
	)


def _claim_payout(sales_order: str, payment_entry: str) -> bool:
	"""Claim one order for this payment entry.

	`allow` matters here: if an interrupted run left a link to a payment entry
	that was never submitted, the order would otherwise be unclaimable forever.
	A link to a *submitted* entry is a real claim and is never taken over.
	"""
	if claim_field("Sales Order", sales_order, "custom_postex_payout_entry", payment_entry, commit=False):
		return True
	current = frappe.db.get_value("Sales Order", sales_order, "custom_postex_payout_entry")
	if current and not _is_submitted("Payment Entry", current):
		return claim_field(
			"Sales Order",
			sales_order,
			"custom_postex_payout_entry",
			payment_entry,
			allow=current,
			commit=False,
		)
	return False


def _drop_duplicate_payment(pe, claimed, group):
	"""Another run already paid part of this group: undo our payment.

	The payment entry is cancelled (which reverses its GL and its allocations)
	and the orders we had claimed are released, so the next run settles them
	again. A link to a cancelled entry is taken over by the next claim. Returns
	a cleanup error for the caller to include in its raised exception.
	"""
	if not _cancel_quietly(pe):
		return f"could not cancel duplicate payment entry {pe.name}"
	if claimed:
		try:
			frappe.db.sql(
				"""
				update `tabSales Order`
				set custom_postex_payout_entry = null
				where name in %s
				  and custom_postex_payout_entry = %s
				""",
				(tuple(claimed), pe.name),
			)
		except Exception as exc:
			return f"cancelled {pe.name} but could not release claims: {exc}"
	return None


def _mark_settled_on_order(sales_order, settled_on):
	# No commit here: the caller commits only after the complete settlement is
	# stamped, so an interrupted run cannot leave a half-applied repair behind.
	frappe.db.set_value(
		"Sales Order", sales_order, "custom_postex_settled_on", settled_on, update_modified=False
	)


def _stamp_checked(sales_order):
	if not field_exists("Sales Order", SETTLEMENT_CURSOR):
		return
	frappe.db.set_value(
		"Sales Order",
		sales_order,
		SETTLEMENT_CURSOR,
		now_datetime(),
		update_modified=False,
	)


def _cursor_order() -> str:
	"""Settlement cursor, or `modified` on a site that has not migrated yet."""
	if field_exists("Sales Order", SETTLEMENT_CURSOR):
		return f"ifnull({SETTLEMENT_CURSOR}, '1900-01-01 00:00:00')"
	return f"ifnull(modified, '1900-01-01 00:00:00')"


def _is_true(value) -> bool:
	return value is True or str(value).lower() in ("true", "1", "yes")


def unpaid_delivered(config: AccountConfig, limit: int = 0) -> list:
	"""Delivered + invoiced but not settled — the cash the courier still holds."""
	filters = {
		"docstatus": 1,
		"company": config.company,
		"custom_postex_account": config.name,
		"custom_postex_status": "Delivered",
		"custom_postex_settled_on": ("is", "not set"),
	}
	return frappe.get_all(
		"Sales Order",
		filters=filters,
		fields=["name", "customer", "custom_postex_tracking_number", "custom_postex_sales_invoice", "grand_total"],
		limit=limit or None,
		order_by="transaction_date asc",
	)
