"""Persistent sales catalog, separate from account capability tiers.

Legacy IDs remain available; explicit offers use opaque IDs and frozen N-person
vehicle promises. SQLite owns pricing/version/listing state; orders own snapshots.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

TIERS: Tuple[str, ...] = ("plus", "pro")
DENSITIES: Tuple[str, ...] = ("solo", "shared")
DURATIONS: Tuple[str, ...] = ("1d", "1w", "1m", "1q", "1y")

TIER_LABEL = {"plus": "Plus", "pro": "Pro"}
DENSITY_LABEL = {"solo": "独享", "shared": "拼车"}
DURATION_LABEL = {"1d": "1 天", "1w": "1 周", "1m": "1 个月", "1q": "1 季", "1y": "1 年"}
DURATION_KICKER = {"1d": "日卡", "1w": "周卡", "1m": "月卡", "1q": "季卡", "1y": "年卡"}
DURATION_UNIT = {"1d": "/ 天", "1w": "/ 周", "1m": "/ 月", "1q": "/ 季", "1y": "/ 年"}
DURATION_DAYS = {"1d": 1, "1w": 7, "1m": 30, "1q": 90, "1y": 365}

# 占位价（元）：档次 → 密度 → 时长
PRICE_TABLE: Dict[str, Dict[str, Dict[str, int]]] = {
    "plus": {
        "solo": {"1d": 6, "1w": 32, "1m": 99},
        "shared": {"1d": 2, "1w": 10, "1m": 39},
    },
    "pro": {
        "solo": {"1d": 12, "1w": 65, "1m": 199},
        "shared": {"1d": 4, "1w": 20, "1m": 69},
    },
}

# 该套餐对应的号组（半专属分池的过滤键；与 tiers.py 的 group 对齐）
_TIER_GROUP = {"plus": "plus", "pro": "pro"}


def prices() -> Dict[str, Dict[str, Dict[str, int]]]:
    """价格表（供超市页前端实时组合价使用）。"""
    return {tier: {density: {duration: price_of(tier, density, duration)
                            for duration in DURATIONS if price_of(tier, density, duration) is not None}
                   for density in DENSITIES} for tier in TIERS}


def parse_plan_id(plan_id: Optional[str]) -> Optional[Tuple[str, str, str]]:
    if not isinstance(plan_id, str) or not plan_id:
        return None
    detail = plan_detail(plan_id)
    return (detail['tier'], detail['density'], detail['duration']) if detail else None


def price_of(tier: str, density: str, duration: str):
    detail = plan_detail(f'{tier}-{density}-{duration}')
    return detail['price'] if detail else None


def plan_short_label(plan_id: str) -> str:
    """``"Plus · 独享 · 月卡"``（列表/订单里的简短标签）。"""
    parsed = parse_plan_id(plan_id)
    if not parsed:
        return plan_id or "—"
    tier, density, duration = parsed
    return f"{TIER_LABEL[tier]} · {DENSITY_LABEL[density]} · {DURATION_KICKER[duration]}"


def save_plan(plan_id, *, tier, density, seat_count, duration_days, amount_minor, currency='CNY', listed=True):
    from utils import catalog_store
    row = catalog_store.save(plan_id, tier=tier, density=density, seat_count=seat_count,
                             duration_days=duration_days, amount_minor=amount_minor, currency=currency, listed=listed)
    return _detail(row)


def plan_detail(plan_id: str, *, conn=None) -> Optional[Dict[str, Any]]:
    from utils import catalog_store
    return _detail(catalog_store.get(plan_id, conn=conn))


def order_detail(order: dict) -> Optional[Dict[str, Any]]:
    """Project a historical purchase from its immutable commercial snapshot."""
    current = plan_detail(order.get('tier_id') or '')
    if (order.get('snapshot_tier') and order.get('snapshot_density')
            and order.get('duration_seconds') and order.get('snapshot_seat_count') is not None
            and order.get('amount_minor') is not None):
        detail = _detail({'id': order['tier_id'], 'tier': order['snapshot_tier'],
                          'density': order['snapshot_density'], 'seat_count': order['snapshot_seat_count'],
                          'days': order['duration_seconds'] // 86400,
                          'amount_minor': order['amount_minor'], 'currency': order.get('currency') or 'CNY',
                          'version': order.get('catalog_version'), 'listed': bool(current and current['listed'])})
        return detail
    return current


def _detail(row):
    from decimal import Decimal
    if row is None:
        return None
    plan_id = row['id']
    tier, density = row['tier'], row['density']
    duration = next(key for key, days in DURATION_DAYS.items() if days == row['days'])
    legacy = plan_id in {f'{t}-{d}-{term}' for t in PRICE_TABLE for d in PRICE_TABLE[t] for term in PRICE_TABLE[t][d]}
    sharing = DENSITY_LABEL[density] if legacy else '独享' if density == 'solo' else str(row['seat_count']) + ' 人拼车'
    return {**row, 'duration': duration, 'group': tier,
            'sharing_label': '独享' if density == 'solo' else str(row['seat_count']) + ' 人拼车',
            'kicker': f"{TIER_LABEL[tier]} · {sharing} · {DURATION_KICKER[duration]}",
            'name': f"ChatGPT {TIER_LABEL[tier]} 队列", 'desc': '按所选人数和时长提供聊天使用权限。',
            'price': int(row['amount_minor'] // 100) if row['amount_minor'] % 100 == 0 else format(Decimal(row['amount_minor']) / 100, '.2f'),
            'unit': DURATION_UNIT[duration],
            'label': f"{TIER_LABEL[tier]} · {sharing} · {DURATION_LABEL[duration]}"}


def duration_options(tier: str, density: str, seat_count=None) -> List[Dict[str, Any]]:
    """Return the server-priced billing cycles for one tier/density combination.

    The checkout page uses this same catalog as the order endpoint.  Keeping the
    cycle in the plan id means the displayed amount and the amount saved on the
    order always come from one authoritative price table.
    """
    if tier not in TIERS or density not in DENSITIES:
        return []
    if seat_count is not None:
        return [detail for detail in all_plans() if detail['tier'] == tier
                and detail['density'] == density and detail['seat_count'] == seat_count]
    options: List[Dict[str, Any]] = []
    for duration in DURATIONS:
        detail = plan_detail(f"{tier}-{density}-{duration}")
        if detail is not None and detail['listed']:
            options.append(detail)
    return options


def all_plans() -> List[Dict[str, Any]]:
    from utils import catalog_store
    return [_detail(row) for row in catalog_store.all_rows() if row['listed']]


def has_active_plan(email: str) -> bool:
    """是否存在**未过期**的已支付订单（登录后分流 / Dashboard 空态共用）。

    口径与权益层一致（含续费叠加物化的 ``expires_at``），避免两处各算一套有效期。
    惰性导入，保持本模块对 FastAPI / 数据层无顶层依赖。

    这是**导航**判断不是**授权**判断：查库失败时答 False（把人送去 /store）比抛 500
    体验好，而真正的闸在 ``enforce_tier``，不会因为这里答错而漏放。
    """
    from utils import entitlements as _entitlements
    from utils.store import StoreError

    try:
        return bool(_entitlements.active_orders(email))
    except StoreError:
        return False
