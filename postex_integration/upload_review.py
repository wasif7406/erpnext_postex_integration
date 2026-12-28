"""Settlement upload review rules. No database or Desk dependencies."""

import hashlib
import json
import re
from decimal import Decimal
from pathlib import Path

RECONCILING = object()  # A browser cannot supply this server-only identity.
INPUTS = ('account', 'settlement_file', 'from_date', 'wallet_credits')
FINAL = ('Applied', 'Applied with Exceptions')
DECISIONS = ('decision', 'customer', 'item_code', 'qty', 'warehouse', 'reason', 'replacement_of', 'replacement_reason')


def digest(doc, path):
	state = [str(doc.get(k) or '') for k in INPUTS]
	h = hashlib.sha256(json.dumps(state).encode())
	with Path(path).open('rb') as stream:
		for chunk in iter(lambda: stream.read(1024 * 128), b''):
			h.update(chunk)
	return h.hexdigest()


def review_key(row):
	return tuple(str(row.get(k) or '') for k in ('tracking', 'ref', 'sales_order'))


def choices(rows):
	"""Use only decisions and mapping inputs; amounts and identifiers come from the file."""
	selected = {}
	for row in rows:
		key = review_key(row)
		if key in selected or not key[0]:
			raise ValueError('Zero-COD review has missing or repeated rows. Run Check again.')
		if row.get('decision') not in ('Add', 'Skip', 'Exclude'):
			raise ValueError(f'{key[0]}: choose Add or Skip, or explicitly Exclude with a reason.')
		if row.get('decision') == 'Exclude' and not str(row.get('reason') or '').strip():
			raise ValueError(f'{key[0]}: a permanent exclusion requires a reason.')
		if row.get('decision') == 'Add' and not key[2]:
			if not all(row.get(k) for k in ('customer', 'item_code', 'warehouse')) or float(row.get('qty') or 0) <= 0:
				raise ValueError(f'{key[0]}: select customer, stock item, quantity and warehouse.')
			if not str(row.get('replacement_reason') or '').strip():
				raise ValueError(f'{key[0]}: enter a replacement reason before creating a replacement order.')
		selected[key] = {k: row.get(k) for k in DECISIONS}
	return selected


def credits(text):
	out = {}
	for n, line in enumerate((text or '').splitlines(), 1):
		if not line.strip():
			continue
		parts = [s.strip() for s in line.split(',')]
		if len(parts) != 2 or not parts[0] or not re.fullmatch(r'-?[0-9]{1,14}(?:\.[0-9]{1,2})?', parts[1]):
			raise ValueError(f'Wallet credit line {n}: use CPR number, amount (example: CPR-123, 1234.50).')
		if parts[0] in out:
			raise ValueError(f'Duplicate wallet credit on line {n}. Enter one total per CPR.')
		out[parts[0]] = Decimal(parts[1])
	return out


def compare_payouts(breakdown, actual):
	"""A statement comparison only, never authorization for a balancing entry."""
	lines, differences = [], 0
	for cpr in sorted(set(breakdown) | set(actual)):
		group = breakdown.get(cpr)
		if group is None:
			lines.append(f'{cpr}: credit {actual[cpr]:,.2f} · not in this export')
			differences += 1
			continue
		net = Decimal(str(group['expected_net'])).quantize(Decimal('0.01'))
		line = f'{cpr}: expected {net:,.2f}'
		if cpr in actual:
			delta = net - actual[cpr]
			line += f' · credited {actual[cpr]:,.2f} · difference {delta:,.2f}'
			differences += int(delta != 0)
		elif actual:
			line += ' · no statement amount supplied'
		flags = group.get('flags') or []
		if flags:
			line += ' · provisional: ' + ', '.join(str(f).replace('_', ' ') for f in flags)
		lines.append(line)
	return '\n'.join(lines), differences
