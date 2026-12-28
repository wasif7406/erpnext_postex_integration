"""Per-line Check and Apply adapter for the Settlement Log reader."""
import json
from decimal import Decimal

import frappe

from . import parcel_store
from .parcel_events import Event, ReviewRequired, event_type
from .settlement_log import payment_state


SUCCESS = {'settled', 'already_settled', 'return_costs', 'return_already_booked', 'nothing_due'}
COUNTERS = ('nothing_due', 'return_charges', 'settled', 'return_already_booked')
LINKS = ('payments', 'charges_entries', 'return_costs', 'already_settled')


def amount(row):
	"""Signed expected net for the CSV parcel, not necessarily a new payment."""
	total = row['cod'] if event_type(row) == 'Delivery' else 0
	return round(total - sum(row[k] for k in ('fee', 'gst', 'itwh', 'stwh')), 2)


def proposal(guard):
	proof = guard.proof
	return {
		'event': guard.event, 'tracking': guard.tracking,
		'order': (guard.order or {}).get('name'), 'invoice': proof.get('invoice'),
		'covered': guard.covered,
		**{k: str(Decimal(str(proof[k])).quantize(Decimal('0.01'))) if proof.get(k) is not None else None
		   for k in ('outstanding', 'missing_fee', 'missing_tax')},
	}


class ParcelUpload:
	def __init__(self, doc, review, expected=None):
		self.doc, self.review, self.expected = doc, review, expected
		self.actions, self.details, self.records = {}, {}, {}
		self.errors = []

	def prepare(self, config, rows):
		pairs = [(r['tracking'], event_type(r)) for r in rows if r['status'] in ('Delivered', 'Return')]
		self.records = parcel_store.prefetch(config, pairs) if pairs else {}

	def __call__(self, config, order, row, result, dry_run, process):
		line = str(row['line'])
		event = event_type(row)
		guard = Event(config, order, row, event, 'CSV', self.doc.name)
		detail = self.details[line] = {'event': event, 'amount': amount(row)}
		# An unpaid parcel, or a zero-fee return, cannot authorize a posting.
		# Keep parser diagnostics, including missing orders, without claiming it.
		previous = self.records.get((guard.tracking, event))
		if not previous and ((event == 'Delivery' and payment_state(row)[0] != 'paid') or
		                     (event == 'Return' and not (row['fee'] or row['gst']))):
			return process()
		before = {k: result[k] for k in COUNTERS}
		sizes = {k: len(result[k]) for k in LINKS}
		created = len(self.review.created)
		zero = len(self.review.rows)
		try:
			if dry_run:
				guard.inspect(previous)
			else:
				guard.claim()
			detail.update(record=guard.name, reason=guard.proof.get('reason') or '')
			if guard.covered:
				if not dry_run:
					guard.finish()
					frappe.db.commit()
					detail['record'] = guard.name
				if guard.excluded:
					return 'excluded'
				return 'historical_covered' if guard.historical else 'verified_covered'

			action = proposal(guard)
			if self.expected is not None and action != self.expected.get(line):
				message = f'{guard.tracking}: proposed posting changed. Run Check again.'
				self.errors.append(message)
				raise ReviewRequired(message)
			outcome = process()
			if outcome not in SUCCESS:
				if not dry_run:
					frappe.db.rollback()
				if outcome == 'failed' and result['failed']:
					detail['reason'] = result['failed'][-1].get('error', '')
				return outcome
			self.actions[line] = action
			if dry_run:
				return outcome
			if event == 'Replacement':
				entry = self.review.rows[zero]
				decision = entry['decision']
				detail['reason'] = entry['notes']
				if decision == 'Skip':
					frappe.db.rollback()  # release the temporary claim
					detail['outcome'] = 'skipped_by_choice'
					return outcome
				if decision == 'Exclude':
					guard.save('Excluded', entry['reason'].strip())
					detail.update(outcome='excluded', reason=entry['reason'])
				else:
					guard.finish(entry['sales_order'])
					detail['outcome'] = 'replacement_verified'
			else:
				guard.finish()
			if detail.get('outcome') != 'excluded':
				from . import tracking_history

				entry = self.review.rows[zero] if event == 'Replacement' else {}
				tracking_history.record_settlement(
					config,
					guard.tracking,
					sales_order=entry.get('sales_order') or (order or {}).get('name'),
					settlement_record=guard.name,
					event=event,
					collection=row.get('cod') if event in ('Delivery', 'Replacement') else 0,
					fee=row.get('fee'),
					tax=row.get('gst'),
					invoice=entry.get('invoice')
					or (order or {}).get('custom_postex_sales_invoice'),
					fee_entry=entry.get('fee_entry')
					or (order or {}).get('custom_postex_charges_entry'),
				)
			frappe.db.commit()
			detail['record'] = guard.name
			return outcome
		except Exception as exc:
			if not dry_run:
				frappe.db.rollback()
				result.update(before)
				for k in LINKS:
					del result[k][sizes[k]:]
				del self.review.created[created:]
				for entry in self.review.rows[zero:]:
					entry.update(sales_order=(order or {}).get('name'), invoice=None, fee_entry=None, notes=str(exc)[:240])
			detail.pop('outcome', None)
			detail['reason'] = str(exc)[:500]
			if isinstance(exc, ReviewRequired):
				return 'needs_review'
			result['failed'].append({'tracking': guard.tracking, 'ref': row.get('ref'), 'error': str(exc)[:500]})
			return 'failed'

	def audit(self, result):
		rows = []
		for raw in result['parcel_rows']:
			data = {k: raw.get(k) for k in ('tracking', 'order_ref', 'outcome', 'reason')}
			data.update(self.details.get(str(raw['line']), {}))
			rows.append(data)
		if len(rows) != result['rows']:
			raise ValueError('Missing parcel audit rows. Run Check again.')
		return rows


def checked_actions(doc):
	if not doc.get('checked_actions'):
		frappe.throw('Run Check again to review individual settlement actions.')
	actions = json.loads(doc.checked_actions)
	if not isinstance(actions, dict):
		frappe.throw('Invalid settlement preview. Run Check again.')
	return actions
