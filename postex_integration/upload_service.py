"""Check a frozen parsed file, collect individual decisions, then apply under the payout lock."""

from html import escape

import frappe
from frappe.utils import cint, flt, now_datetime

from . import settlement_log
from .config import get_account
from .replacements import process_replacement
from .upload_review import FINAL, choices, compare_payouts, credits, digest, review_key


class Review:
	def __init__(self, selected=None):
		self.selected = selected
		self.rows = []
		self.errors = []
		self.created = []

	def __call__(self, config, order, row, result, dry_run):
		entry = {
			'tracking': row['tracking'], 'ref': row['ref'], 'customer_name': row['customer'],
			'sales_order': (order or {}).get('name'), 'fee': flt(row['fee'] + row['gst'], 2),
		}
		self.rows.append(entry)
		if self.selected is None:
			if not dry_run:
				raise ValueError('Missing review decisions.')
			entry['notes'] = 'Existing order · verify fee only' if order else 'Missing order · choose replacement details to add'
		else:
			try:
				choice = self.selected.get(review_key(entry))
				if not choice:
					raise ValueError('Order match changed since Check. Run Check again.')
				entry.update(choice)
				if choice['decision'] == 'Skip':
					entry['notes'] = 'Skipped by reviewer · no changes'
				else:
					posted = process_replacement(config, order, row, choice, dry_run)
					for k in ('sales_order', 'invoice', 'fee_entry'):
						entry[k] = posted.get(k)
					entry['notes'] = 'Replacement created' if posted['created'] else 'Existing order · no stock change'
					if posted['created'] and not dry_run:
						self.created.extend([('Replacement', 'Sales Order', posted['sales_order']),
						                     ('Replacement', 'Sales Invoice', posted['invoice'])])
					if posted['fee_amount'] and not dry_run:
						self.created.append(('Replacement fee', 'Journal Entry', posted['fee_entry']))
						entry['notes'] += f" · fee posted {posted['fee_amount']:,.2f}"
			except Exception as exc:
				entry['notes'] = str(exc)[:240]
				self.errors.append(f"{row['tracking']}: {entry['notes']}")
				raise
		result['nothing_due'] += 1
		return 'nothing_due'


def _save(doc):
	doc.flags.postex_reconciling = True
	doc.save()
	frappe.db.commit()


def run(account, name, dry_run, modified=None):
	from .api import settlement_file_path, _settlement_exceptions

	doc = frappe.get_doc('PostEx Settlement Upload', name)
	doc.check_permission('write')
	if doc.account != account or doc.status in FINAL:
		frappe.throw('Account changed or upload already applied. Reload the upload.')
	account_doc = get_account(account)
	if not account_doc.enabled:
		frappe.throw('Select an enabled PostEx account.')
	if not dry_run:
		if not modified or str(modified) != str(doc.modified):
			frappe.throw('The saved review changed. Reload and verify the decisions before applying.')
		if doc.status != 'Checked' or not doc.check_digest or not doc.checked_on:
			frappe.throw('Run Check before applying this upload.')
		if cint(account_doc.dry_run):
			frappe.throw('This account is in dry-run mode. Nothing was posted.')
		blocker = settlement_log.apply_blocker(doc.from_date, doc.allow_full_history)
		if blocker:
			frappe.throw(blocker)
	path = settlement_file_path(doc)
	fingerprint = digest(doc, path)
	if not dry_run and fingerprint != doc.check_digest:
		frappe.throw('The file or settings changed. Run Check again.')
	try:
		statement = credits(doc.wallet_credits)
		selected = None if dry_run else choices(doc.get('zero_review') or [])
		rows = settlement_log.load_log(path)
	except ValueError as exc:
		frappe.throw(str(exc))
	if not rows or fingerprint != digest(doc, path):
		frappe.throw('The file is empty or changed while being read. Check the file again.')

	def execute(review, preview):
		result = settlement_log.reconcile(account, path, dry_run=preview, from_date=doc.from_date,
		                                  parsed_rows=rows, zero_handler=review)
		if result.get('skipped'):
			frappe.throw(str(result['skipped']))
		if result.get('unaccounted_rows') or result['rows'] != len(rows):
			frappe.throw('Row totals do not reconcile. Review the file before proceeding.')
		return result

	review = Review(selected)
	result = execute(review, True)
	if not dry_run:
		# Preflight every Add before the first parcel can commit. A changed or deleted
		# match must never turn a fee-only decision into a new stock movement.
		if review.errors:
			frappe.throw(escape(review.errors[0]))
		if {r['tracking'] for r in review.rows} != {key[0] for key in selected}:
			frappe.throw('Zero-COD rows changed. Run Check again.')
		doc.status = 'Applying'
		_save(doc)
		review = Review(selected)
		result = execute(review, False)
		if result.get('dry_run'):
			frappe.throw('The account is now in dry-run mode. Check again.')

	for field in ('rows', 'skipped_before_cutover', 'settled', 'already_paid', 'return_charges',
	              'return_already_booked', 'nothing_due', 'unpaid'):
		doc.set(field, result.get(field, 0))
	doc.partial_count = len(result.get('partial') or [])
	doc.set('zero_review', review.rows)
	doc.set('exceptions', _settlement_exceptions(result))
	doc.set('booked', [])
	if not dry_run:
		for key, kind, doctype in (('charges_entries', 'Settlement charges', 'Journal Entry'),
		                           ('payments', 'Payment', 'Payment Entry'), ('return_costs', 'Return cost', 'Journal Entry')):
			review.created.extend((kind, doctype, value) for value in result.get(key, []))
		for kind, doctype, value in review.created:
			doc.append('booked', {'kind': kind, 'document_type': doctype, 'document_name': value})
	doc.cpr_summary, differences = compare_payouts(result.get('cpr_breakdown', {}), statement)
	doc.wallet_difference_count = differences
	doc.outcome_summary = '\n'.join(f"{key.replace('_', ' ').capitalize()}: {count}" for key, count in result['outcomes'].items() if count)
	doc.check_digest = fingerprint
	if dry_run:
		doc.status = 'Checked'
		doc.checked_on = now_datetime()
	else:
		doc.status = 'Applied with Exceptions' if doc.exceptions or differences else 'Applied'
		doc.applied_on = now_datetime()
	zero = f'{len(review.rows)} zero-COD to review' if dry_run else f"{sum(r.get('decision') == 'Skip' for r in review.rows)} skipped by choice"
	doc.summary = (f"{doc.rows} rows · {doc.settled} {'to settle' if dry_run else 'settled'} · "
	               f"{doc.return_charges} new return costs · {zero} · {len(doc.exceptions)} exceptions")
	if differences:
		doc.summary += f' · {differences} wallet differences'
	_save(doc)
	return {'name': name, 'status': doc.status, 'dry_run': dry_run, 'summary': doc.summary,
	        'exceptions': len(doc.exceptions), 'booked': len(doc.booked)}
