"""Exercise Check/Apply with real CSV parsing and mocked Frappe IO."""

import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from postex_integration import parcel_events as events, api, settlement_log as sl, upload_service as service
from postex_integration.upload_review import choices, credits, compare_payouts


class Upload(dict):
	__getattr__ = dict.get
	__setattr__ = dict.__setitem__
	set = dict.__setitem__

	def append(self, field, row):
		self[field].append(row)

	def check_permission(self, action):
		assert action == 'write'

	def save(self):
		self.modified += 1


class TestUpload(unittest.TestCase):
	def setUp(self):
		stack = ExitStack()
		self.addCleanup(stack.close)
		self.file = Path(stack.enter_context(tempfile.TemporaryDirectory())) / 'review.csv'
		self.file.write_text('ORDER_REF_NUMBER,TRACKING_NUMBER,CUSTOMER_NAME,COD_AMOUNT,TRANSACTION_STATUS,RESERVE_CPR_NUMBER,RESERVE_PAYMENT,RESERVE_CPR_DATE,ORDER_DELIVERY_DATE,FEE,GST,ITWH (2%),STWH (2%),UPFRONT_PAYMENT,BALANCE_PAYMENT\n'
		                     'A,1001,One,0,Delivered,CPR1,0,2026-11-30,2026-11-24,156,23.40,0,0,0,0\n'
		                     'B,1002,Two,0,Delivered,CPR1,0,2026-11-30,2026-11-25,156,23.40,0,0,0,0\n')
		self.doc = Upload(account='PX', name='TEST', status='Draft', modified=1, flags=SimpleNamespace(),
		                  from_date='2026-11-20', settlement_file='review.csv')
		cfg = SimpleNamespace(enabled=True, company='Co', name='PX', dry_run=False)
		self.cfg = cfg
		def throw(message):
			raise ValueError(message)
		def match(company, row, account):
			return {'order': {'name':'SO'} if row['ref'] == 'B' else None, 'ambiguous':False}
		self.db = stack.enter_context(patch.object(service.frappe, 'db'))
		for module, key, value in ((api, 'settlement_file_path', lambda doc: str(self.file)),
		                           (service.frappe, 'throw', throw), (service.frappe, 'get_doc', lambda *args: self.doc),
		                           (service, 'get_account', lambda a: cfg), (sl, 'get_account', lambda a: cfg),
		                           (sl, 'AccountConfig', lambda a: cfg), (sl, '_resolve_order', match)):
			stack.enter_context(patch.object(module, key, value))
		self.history = stack.enter_context(patch.object(events.history_setup, 'row_issue', return_value=None))
		self.prefetch = stack.enter_context(patch.object(events.parcel_store, 'prefetch', return_value={}))
		self.claim = stack.enter_context(patch.object(events.parcel_store, 'claim', return_value=None))
		self.store = stack.enter_context(patch.object(events.parcel_store, 'save', return_value='REC-1'))
		stack.enter_context(patch.object(events, '_lock_order', side_effect=lambda order: order))
		self.verify = stack.enter_context(patch.object(events.parcel_evidence, 'verify', side_effect=lambda cfg, order, *args:
			{'state': 'covered' if order is self.doc else 'new', 'evidence': []}))
		self.process = stack.enter_context(patch.object(service, 'process_replacement'))
		stack.enter_context(patch.object(service.tracking_history, 'record_settlement', return_value=None))
		self.process.return_value = dict(created=True, sales_order='SO1', invoice='SI1', fee_entry='JE1', fee_amount=179.4)

	def execute(self, check=False):
		return service.run('PX', 'TEST', check, str(self.doc.modified))

	def test_check_add_and_skip(self):
		self.assertEqual(self.execute(True)['status'], 'Checked')
		self.process.assert_not_called()
		self.assertEqual(len(self.doc.zero_review), 2)
		self.assertEqual(self.doc.nothing_due, 2)
		with self.assertRaisesRegex(ValueError, 'choose Add or Skip'):
			self.execute()
		first, second = self.doc.zero_review
		first.update(decision='Add')
		with self.assertRaisesRegex(ValueError, 'select customer'):
			self.execute()
		first.update(customer='C', item_code='IT', qty=1, warehouse='Stores', replacement_reason='Damaged item reshipped')
		second.update(decision='Skip')
		self.assertEqual(self.execute()['booked'], 3)
		self.assertEqual([(c.args[2]['tracking'], c.args[4]) for c in self.process.call_args_list], [('1001', True), ('1001', False)])
		self.assertEqual(self.doc.zero_review[1]['decision'], 'Skip')
		with self.assertRaisesRegex(ValueError, 'already applied'):
			self.execute()

	def test_matched_needs_no_selection(self):
		self.execute(True)
		self.doc.zero_review[0]['decision'] = 'Skip'
		self.doc.zero_review[1]['decision'] = 'Add'
		self.process.return_value = dict(created=False, sales_order='SO', invoice='INV', fee_entry='JE', fee_amount=179.4)
		self.assertEqual(self.execute()['booked'], 1)
		self.assertEqual(self.process.call_args.args[1]['name'], 'SO')

	def test_file_settings_stale_version_and_account_mode(self):
		with self.assertRaisesRegex(ValueError, 'Run Check'):
			self.execute()
		self.execute(True)
		with self.assertRaisesRegex(ValueError, 'saved review'):
			service.run('PX', 'TEST', False, 'old')
		self.cfg.dry_run = True
		with self.assertRaisesRegex(ValueError, 'dry-run'):
			self.execute()
		self.cfg.dry_run = False
		self.doc.from_date = '2026-11-22'
		with self.assertRaisesRegex(ValueError, 'settings changed'):
			self.execute()
		self.doc.from_date = '2026-11-20'
		self.file.write_text('changed')
		with self.assertRaisesRegex(ValueError, 'settings changed'):
			self.execute()
		self.process.assert_not_called()

	def test_no_missing_or_duplicate_decision(self):
		self.execute(True)
		row = self.doc.zero_review[0]
		row['decision'] = 'Skip'
		with self.assertRaises(ValueError):
			choices([row, row])
		self.doc.zero_review.pop()
		with self.assertRaises(ValueError):
			self.execute()
		self.assertEqual(self.doc.status, 'Checked')
		self.process.assert_not_called()

	def test_skip_and_permanent_exclusion_are_distinct(self):
		self.execute(True)
		first, second = self.doc.zero_review
		first.update(decision='Exclude', reason=' ')
		second.update(decision='Skip')
		with self.assertRaisesRegex(ValueError, 'reason'):
			self.execute()
		first['reason'] = 'Not a replacement'
		self.execute()
		self.process.assert_not_called()
		self.store.assert_called_once()
		self.assertEqual(self.store.call_args.kwargs['status'], 'Excluded')
		self.assertEqual([x['outcome'] for x in self.doc.parcel_outcomes], ['excluded', 'skipped_by_choice'])

	def test_changed_shortfall_requires_fresh_check(self):
		self.execute(True)
		for row in self.doc.zero_review:
			row.update(decision='Skip')
		self.verify.side_effect = lambda *a: {'state': 'new', 'missing_fee': 1.25}
		with self.assertRaisesRegex(ValueError, 'proposed posting changed'):
			self.execute()
		self.claim.assert_not_called()

	def test_failed_read_back_rolls_back_documents_and_links(self):
		self.execute(True)
		self.doc.zero_review[0].update(decision='Add', customer='C', item_code='IT', qty=1, warehouse='Stores', replacement_reason='Damaged item reshipped')
		self.doc.zero_review[1].update(decision='Skip')
		self.verify.side_effect = lambda *a: {'state': 'new'}
		result = self.execute()
		self.assertEqual(result['status'], 'Applied with Exceptions')
		self.assertEqual(result['booked'], 0)
		self.assertFalse(self.doc.zero_review[0].get('invoice'))
		self.store.assert_not_called()
		self.assertTrue(self.db.rollback.called)

	def test_prior_evidence_revalidated_without_new_decisions(self):
		self.doc.from_date = None
		self.verify.side_effect = lambda *a: {'state': 'covered'}
		self.execute(True)
		self.assertFalse(self.doc.zero_review)
		self.assertEqual(len(self.doc.parcel_outcomes), 2)
		self.claim.assert_not_called()
		with patch.object(events.history_setup, 'apply_blocker', return_value=None):
			self.execute()
		self.process.assert_not_called()
		self.assertEqual(self.doc.booked, [])

	def test_credit_comparison(self):
		text, count = compare_payouts({'C1':{'expected_net':500.75}, 'C2':{'expected_net':50, 'flags':['timing']}}, credits('C1,324.50\nC2,50'))
		self.assertIn('176.25', text)
		self.assertIn('provisional', text)
		self.assertEqual(count, 1)
		for bad in ('A,10\nA,20', 'A,1,000', 'A,nan'):
			with self.assertRaises(ValueError):
				credits(bad)
