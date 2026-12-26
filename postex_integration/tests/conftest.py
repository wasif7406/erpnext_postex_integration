"""Local unit-test imports only. Never replace Frappe when running in a bench.

No mocked database: tests needing one must explicitly patch it. A green local
suite cannot verify ERPNext controllers, actual postings or transaction locks.
"""

import sys
from datetime import date, datetime, timedelta
from importlib.machinery import ModuleSpec
from types import ModuleType, SimpleNamespace

try:
	import frappe
except ModuleNotFoundError as exc:
	if exc.name != 'frappe':
		raise

	def module(name):
		mod = ModuleType(name)
		mod.__spec__ = ModuleSpec(name, loader=None)
		sys.modules[name] = mod
		return mod

	class Row(dict):
		__getattr__ = dict.get
		__setattr__ = dict.__setitem__

	def flt(value=0, precision=None):
		try:
			num = float(value or 0)
		except (ValueError, TypeError):
			return 0.0
		return round(num, precision) if precision is not None else num

	def getdate(value=None):
		return date.fromisoformat(str(value)[:10]) if value else date.today()

	def unavailable(*args, **kwargs):
		raise AssertionError('Mock the Frappe operation explicitly or run inside a bench')

	def throw(message, *args, **kwargs):
		raise ValueError(message)

	frappe = module('frappe')
	frappe._ = lambda text: text
	frappe._dict = Row
	frappe.whitelist = lambda *a, **k: lambda fn: fn
	frappe.throw = throw
	frappe.conf = {}
	frappe.db = SimpleNamespace()
	frappe.ValidationError = ValueError
	frappe.PermissionError = PermissionError
	frappe.get_doc = frappe.get_all = frappe.get_meta = frappe.get_cached_value = unavailable
	frappe.get_traceback = lambda: ''
	frappe.log_error = lambda *args, **kwargs: None
	frappe.exceptions = module('frappe.exceptions')
	frappe.exceptions.LockTimeoutError = type('LockTimeoutError', (Exception,), {})
	utils = frappe.utils = module('frappe.utils')
	utils.flt = flt
	utils.cint = lambda value=0: int(flt(value))
	utils.now_datetime = datetime.now
	utils.nowdate = lambda: date.today().isoformat()
	utils.getdate = getdate
	utils.add_to_date = lambda value, **kw: value + timedelta(**kw)
	utils.add_days = lambda value, n: getdate(value) + timedelta(days=n)
	utils.date_diff = lambda a, b: (getdate(a) - getdate(b)).days
	utils.get_datetime = lambda value: datetime.fromisoformat(str(value))
	model = frappe.model = module('frappe.model')
	document = model.document = module('frappe.model.document')

	class Document:
		pass

	document.Document = Document
