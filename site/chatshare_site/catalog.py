"""Approved catalogue. Prices are integer CNY cents, never browser-derived."""
PRICES = {
    ('plus','shared_5'): (390,1200,3100), ('plus','shared_3'): (790,2300,5900),
    ('plus','exclusive'): (2490,7500,19900), ('pro','shared_5'): (1950,6000,15500),
    ('pro','shared_3'): (3950,11500,29500), ('pro','exclusive'): (12450,37500,99500),
}
PERIODS = (('day',86400,0,'24小时'),('week',604800,86400,'7天'),('month',2592000,259200,'30天'))
POLICIES = {'shared_5':(5,'五人共享'),'shared_3':(3,'三人共享'),'exclusive':(1,'独享')}

SALE_POLICIES = frozenset({'shared_5', 'shared_3'})

def list_products(*, include_retired=False):
    return [dict(product_id=f'{tier}-{policy}-{period}',tier=tier,pool_policy=policy,
                 seat_limit=POLICIES[policy][0],duration_seconds=duration,retention_seconds=retention,
                 price_cents=prices[index],title=f'{tier.title()} · {POLICIES[policy][1]} · {label}',enabled=True)
            for (tier,policy),prices in PRICES.items() if include_retired or policy in SALE_POLICIES
            for index,(period,duration,retention,label) in enumerate(PERIODS)]
