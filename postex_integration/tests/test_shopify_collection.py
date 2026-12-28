import sys
import types
from unittest.mock import patch

import pytest

from postex_integration import booking, parcel_evidence


class Doc(dict):
	__getattr__ = dict.get


@pytest.mark.parametrize('status,link', [('Needs Review','SO'),('Processing','SO'),('Verified','OTHER')])
def test_held_or_mislinked_cod_cannot_settle(status, link):
	so = Doc(name='SO',custom_shopify_store='store',shopify_order_id='12',grand_total=100)
	record = Doc(payment_type='COD',cod_amount=100,status=status,sales_order=link)
	db = types.SimpleNamespace(exists=lambda *a:True,get_value=lambda *a,**kw:record)
	with patch.object(parcel_evidence,'_load_order',return_value=so), patch.object(parcel_evidence.frappe,'db',db):
		with pytest.raises(parcel_evidence.EvidenceError,match='on hold'):
			parcel_evidence._verify_delivery(None,so,{},'TR',{},'',[])


def test_non_shopify_booking_keeps_original_amount():
	assert booking._collection_amount(Doc(grand_total=100)) == 100


@pytest.mark.parametrize('amount', [0, 60, 100])
def test_shopify_uses_verified_amount_only(amount):
	policy = types.ModuleType('shopify_integration.order_policy')
	policy.booking_amount = lambda so: amount
	with patch.dict(sys.modules, {'shopify_integration.order_policy':policy}):
		assert booking._collection_amount(Doc(custom_shopify_store='store',grand_total=100)) == amount


def test_unverified_no_fallback():
	with patch.dict(sys.modules, {'shopify_integration.order_policy':None}):
		with pytest.raises(booking.PostExConfigError):
			booking._collection_amount(Doc(custom_shopify_store='store',grand_total=100))


@pytest.mark.parametrize('payment,amount', [('Partial',60),('Prepaid',0),('COD',50)])
def test_automatic_poll_cannot_settle_shopify_advance_as_full_cod(payment, amount):
	so = Doc(name='SO',custom_shopify_store='store',shopify_order_id='12',grand_total=100)
	db = types.SimpleNamespace(exists=lambda *a:True,get_value=lambda *a,**kw:Doc(payment_type=payment,cod_amount=amount,status='Verified',sales_order='SO'))
	with patch.object(parcel_evidence,'_load_order',return_value=so), patch.object(parcel_evidence.frappe,'db',db):
		with pytest.raises(parcel_evidence.EvidenceError,match='Non-full'):
			parcel_evidence._verify_delivery(None,so,{},'TR',{},'',[])
