"""One reconciliation decision for Desk, polling and automatic return charges.

The caller owns the transaction. An event claim, its accounting documents and
its verified evidence must either all be committed, or all rolled back.
"""
from contextlib import contextmanager
from decimal import Decimal

import frappe

from . import parcel_evidence, parcel_store, history_setup


class ReviewRequired(ValueError):
	pass


MONEY = ('cod', 'fee', 'gst', 'itwh', 'stwh', 'withholding', 'upfront', 'reserve', 'balance')
IDENTIFIERS = ('ref', 'cpr', 'cpr_date', 'upfront_cpr', 'upfront_cpr_date')


def event_type(row):
	if row['status'] == 'Return':
		return 'Return'
	return 'Replacement' if row['cod'] == 0 else 'Delivery'


def snapshot(row):
	"""Do not turn omitted API fields into zero amounts or persist customer PII."""
	data = {k: row[k] for k in MONEY if row.get(k) is not None}
	data.update({k: str(row[k]).strip() for k in IDENTIFIERS if row.get(k)})
	if 'itwh' in data and 'stwh' in data:
		data['withholding'] = round(data['itwh'] + data['stwh'], 2)
	return data


def changed(previous, row):
	old, current = snapshot(previous or {}), snapshot(row)
	for key in MONEY + IDENTIFIERS:
		if key not in old or key not in current:
			continue
		a, b = old[key], current[key]
		if key in MONEY:
			a, b = (Decimal(str(v)).quantize(Decimal('0.01')) for v in (a, b))
		if a != b:
			return f'{key} changed from {a} to {b}. Verify the correction before posting.'
	return ''


def _lock_order(order):
	if not order:
		return None
	name = order['name'] if isinstance(order, dict) else order.name
	if not frappe.db.sql('select name from `tabSales Order` where name=%s for update', (name,)):
		raise ReviewRequired('Matched Sales Order no longer exists.')
	fresh = frappe.get_doc('Sales Order', name)
	invoice = fresh.get('custom_postex_sales_invoice')
	if invoice:
		frappe.db.sql('select name from `tabSales Invoice` where name=%s for update', (invoice,))
	return fresh


class Event:
	def __init__(self, config, order, row, event, source, upload=None):
		self.config, self.order, self.row = config, order, row
		self.event, self.source, self.upload = event, source, upload
		self.tracking = row['tracking']
		self.saved = False
		self.name = None

	def inspect(self, record):
		self.record = record or {}
		self.name = self.record.get('name')
		self.historical = self.record.get('status') == 'Historical'
		self.excluded = self.record.get('status') == 'Excluded'
		problem = changed(self.record.get('snapshot'), self.row)
		if problem:
			raise ReviewRequired(problem)
		if self.excluded and (self.event != 'Replacement' or not self.record.get('reason')):
			raise ReviewRequired('Invalid permanent exclusion.')
		self.proof = parcel_evidence.verify(self.config, self.order, self.row, self.event, record)
		state = self.proof['state']
		if state not in ('new', 'covered') or (record and state == 'new' and record.get('status') in ('Historical', 'Posted')):
			raise ReviewRequired(self.proof.get('reason') or 'Existing evidence no longer verifies.')
		self.covered = state == 'covered'
		if not self.covered:
			scope = self.row
			if self.source == 'Stock' and self.event == 'Return' and not self.row.get('cpr_date'):
				# A parcel ordered after the cutoff cannot belong to an older payout.
				# Never persist this lower bound as an actual CPR date.
				scope = dict(self.row, cpr_date=(self.order or {}).get('transaction_date'))
			issue = history_setup.row_issue(self.config, scope)
			if issue:
				raise ReviewRequired(issue)
		return self

	def claim(self):
		record = parcel_store.claim(self.config, self.tracking, self.event)
		self.order = _lock_order(self.order)
		return self.inspect(record)

	def save(self, status, reason=''):
		proof = self.proof
		self.name = parcel_store.save(self.config, self.tracking, self.event,
			status=status, source=self.record.get('source') or self.source,
			upload=self.record.get('upload') or self.upload,
			snapshot={**snapshot(self.record.get('snapshot') or {}), **snapshot(self.row)},
			sales_order=proof.get('sales_order') or (self.order or {}).get('name'), invoice=proof.get('invoice'),
			evidence=proof.get('evidence') or [], reason=reason or proof.get('reason') or '')
		self.saved = True

	def finish(self, sales_order=None):
		if self.saved:
			return
		if self.excluded:
			self.saved = True
			return
		if not self.covered:
			name = sales_order or (self.order or {}).get('name')
			if not name:
				raise ReviewRequired('Missing order after posting.')
			fresh = frappe.get_doc('Sales Order', name)
			self.proof = parcel_evidence.verify(self.config, fresh, self.row, self.event)
			if self.proof['state'] != 'covered':
				raise ReviewRequired(self.proof.get('reason') or 'Posting did not verify.')
		self.save('Historical' if self.historical else 'Posted')


def record_tracking_evidence(config, guard, order, row, event, *, invoice=None, fee_entry=None):
	"""Attach an already posted or covered event to existing tracking history.

	This is derived evidence only: ``tracking_history.record_settlement`` returns
	None for a legacy parcel without a tracking record (never inventing one) and
	creates no accounting document. The caller owns the transaction so history
	rolls back with the posting if this raises.
	"""
	from . import tracking_history

	row = row if hasattr(row, "get") else {}
	order = order if hasattr(order, "get") else {}
	proof = getattr(guard, "proof", None) or {}
	record = getattr(guard, "record", None) or {}
	tracking = getattr(guard, "tracking", None) or row.get("tracking")
	if not tracking:
		return None
	return tracking_history.record_settlement(
		config,
		tracking,
		sales_order=proof.get("sales_order") or order.get("name") or record.get("sales_order") or None,
		settlement_record=getattr(guard, "name", None) or record.get("name"),
		event=event,
		collection=row.get("cod") if event in ("Delivery", "Replacement") else 0,
		fee=row.get("fee"),
		tax=row.get("gst"),
		invoice=invoice or proof.get("invoice") or order.get("custom_postex_sales_invoice") or None,
		fee_entry=fee_entry,
	)


@contextmanager
def posting(config, order, row, event, source):
	"""Automatic paths must roll back on every exception, including failed read-back."""
	guard = Event(config, order, row, event, source).claim()
	yield guard
	if guard.covered:
		guard.finish()
	if not guard.saved:
		raise ReviewRequired('Posting finished without verified parcel evidence.')
