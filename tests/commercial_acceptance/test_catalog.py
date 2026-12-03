"""TC02: exact approved 12-SKU commercial product matrix."""
import importlib


def test_twelve_products_have_exact_prices_capacity_and_periods():
    catalog=importlib.import_module('chatshare_site.catalog')
    products=catalog.list_products()
    expected={
        ('plus','shared_5'):[390,1200,3800],('plus','shared_3'):[790,2300,6800],
        ('pro','shared_5'):[1950,6000,15500],('pro','shared_3'):[3950,11500,29500],
    }
    assert len(products)==12
    assert len({p['product_id'] for p in products})==12
    for (tier,policy),prices in expected.items():
        matching=sorted([p for p in products if p['tier']==tier and p['pool_policy']==policy],key=lambda p:p['duration_seconds'])
        assert [p['duration_seconds'] for p in matching]==[86400,604800,2592000]
        assert [p['price_cents'] for p in matching]==prices
        assert [p['retention_seconds'] for p in matching]==[0,86400,259200]
        assert all(p['seat_limit']=={'shared_5':5,'shared_3':3,'exclusive':1}[policy] for p in matching)
        assert prices[0]/86400 > prices[1]/604800 > prices[2]/2592000
