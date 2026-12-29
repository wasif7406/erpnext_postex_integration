"""Per-line Check and Apply adapter for the Settlement Log reader."""
import json
from decimal import Decimal

import frappe

from . import parcel_store
from .parcel_events import Event, ReviewRequired, event_type, record_tracking_evidence
from .settlement_log import payment_state


SUCCESS = {'settled', 'already_settled', 'return_costs', 'return_already_booked', 'nothing_due'}
COUNTERS = ('nothing_due', 'return_charges', 'settled', 'return_already_booked')
LINKS = ('payments', 'charges_entries', 'return_costs', 'already_settled')


def amount(row):
	"""Signed expected net for the CSV parcel, not necessarily a new payment."""
	total = row['cod'] if event_type(row) == 'Delivery' else 0
	return round(total - sum(row[k] for k in ('fee', 'gst', 'itwh', 'stwh')), 2)


def _sales_order_link(order, field):
	"""Read a link from the order snapshot, else from the fresh Sales Order."""
	order = order or {}
	value = order.get(field) if hasattr(order, 'get') else getattr(order, field, None)
	if value:
		return value
	name = order.get('name') if hasattr(order, 'get') else getattr(order, 'name', None)
	if not name:
		return None
	return frappe.db.get_value('Sales Order', name, field) or None


def _posted_fee_entry(order, result, sizes, event, entry):
	"""Journal Entry created (or adopted) by the posting just performed."""
	if entry.get('fee_entry'):
		return entry['fee_entry']
	if event == 'Return':
		new_entries = (result.get('return_costs') or [])[sizes['return_costs']:]
		if new_entries:
			return new_entries[-1]
		return _sales_order_link(order, 'custom_postex_return_charges_entry')
	new_entries = (result.get('charges_entries') or [])[sizes['charges_entries']:]
	if new_entries:
		return new_entries[-1]
	return _sales_order_link(order, 'custom_postex_charges_entry')


def _covered_fee_entry(order, event):
	field = 'custom_postex_return_charges_entry' if event == 'Return' else 'custom_postex_charges_entry'
	return _sales_order_link(order, field)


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
					if not guard.excluded:
						record_tracking_evidence(
							config, guard, order, row, event,
							fee_entry=_covered_fee_entry(order, event),
						)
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
				entry = self.review.rows[zero] if event == 'Replacement' else {}
				record_tracking_evidence(
					config, guard, order, row, event,
					invoice=entry.get('invoice'),
					fee_entry=_posted_fee_entry(order, result, sizes, event, entry),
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
