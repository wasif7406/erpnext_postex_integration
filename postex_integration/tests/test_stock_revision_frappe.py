"""Mock Frappe row for stock tests."""


class Row(dict):
	"""Attribute-friendly dict used to stand in for ERPNext child rows.

	Keys win over dict methods so a row with an `items` key behaves like a
	Frappe child doc rather than exposing `dict.items`.
	"""

	def __getattribute__(self, key):
		if not (key.startswith("__") and key.endswith("__")):
			if dict.__contains__(self, key):
				return dict.__getitem__(self, key)
		return object.__getattribute__(self, key)

	def __getattr__(self, key):
		try:
			return self[key]
		except KeyError as exc:
			raise AttributeError(key) from exc

	def __setattr__(self, key, value):
		self[key] = value
