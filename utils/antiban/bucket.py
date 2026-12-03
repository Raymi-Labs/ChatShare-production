"""IP-账号桶：分配与迁移。

核心不变量（2026-09-15 改版。旧版的「账号-桶终身粘性、永不漂移」已作废——那正是
设计 §1 差距表第 1 行：节点坏了账号只能留在原地等冷却。见 docs/ALGORITHM_PROXY.md
§0 决策 2、§5）：

  1. **一个账号同一时刻只在一个桶上**（§8 不变量 1）。桶登记处是绑定的真相源；
  2. **节点健康时不得迁移**（§8 不变量 2）。迁移只有三个触发：当前节点被判定
     unusable（立刻，不等 T）、degraded 持续 > T、已迁出账号的 preferred 恢复健康；
     「别的节点更好」不是触发条件；
  3. **迁入后的最短停留时间内不得再迁出**（§6.2 / §8 不变量 4），硬判定 unusable 是例外；
  4. **迁回 preferred 需要 preferred 健康 ∧ 已过最短停留时间**（§8 不变量 7）；
  5. **迁移是换出口，不是解绑**：找不到合格落位点时**不迁**，账号保持绑定在原节点。
     `STRICT_IP_BINDING` 的协调方式就在这里——严格模式下「分不到健康出口」的处置是
     准入层拒绝（503），而不是让账号漂到默认出口；迁移路径在两个模式下都不把账号
     变成「未绑定」；
  6. 分配策略（首次分配）：新账号选择"已有账号最少 & healthy"的桶，容量上限由
     BUCKET_MAX_ACCOUNTS_PER_IP 控制；迁移落位与首次分配共用 §5 的同一个选点函数
     （`utils.proxy_probe.select_assignable`）；
  7. routing.py 的 bindings 作为桶的唯一数据源；antiban_bucket.json 只保存运行期状态
     （last_request_at、status、preferred/since）；
  8. 半专属分池：桶按账号 plan_type 定型（free 池 / plus 池分列），新账号与迁移都只进
     同档或未定型桶，绝不跨档混池。

节点健康口径：`node_health()` 把两个登记处取更坏者——本模块的桶状态（真实请求失败
归因降级）与 W2-C 的三态（主动探测）。任一登记处判坏即为坏（fail closed）；W2-C 的
登记处不可用时退回桶状态单一口径。
"""

from utils.request_timing import timed
import json
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import utils.globals as globals
from utils import configs
from utils.antiban.concurrency import anon_id
from utils.Logger import logger
from utils.routing import get_routing_config, update_single_binding
from utils.antiban import state as protection_state

_write_lock = threading.Lock()

# 迁移的触发原因（枚举，写进日志。§5 的三条边各一个）
REASON_NODE_UNUSABLE = "node_unusable"
REASON_NODE_DEGRADED = "node_degraded"
REASON_PREFERRED_RECOVERED = "preferred_recovered"

# 迁移相关参数在 W3-A 落进 configs.py 之前先在这里声明默认值（roadmap §1.2）。
# 运行期读 configs 优先，未声明时用这里的常量——测试与运维因此引用同一个真源。
#   NODE_MIGRATE_DWELL_S   §6.2 的 M：迁入后最短停留时间
#   NODE_MIGRATE_DEGRADED_GRACE_S  §5 的 T：degraded 持续多久才算「不好用」
# roadmap 的 W2-D 一行把两者写成同一个参数名，但语义不同（一个是迁出闸门、一个是迁入
# 后的滞回），合并会丢掉其中一条，所以分列。
NODE_MIGRATE_DWELL_S: float = 300.0
NODE_MIGRATE_DEGRADED_GRACE_S: float = 300.0

# §3 的三态偏序：healthy < degraded < unusable
_STATE_SEVERITY = {"healthy": 0, "degraded": 1, "unusable": 2}


def _config_param(name: str, fallback: float) -> float:
    """读参数：configs 声明了就用它，否则用 fallback（非数字当配置错误处理，不崩）。"""
    raw = None
    attr = name
    for attr in (name, name.lower()):
        raw = getattr(configs, attr, None)
        if raw is not None:
            break
    if raw is None:
        return float(fallback)
    try:
        return float(raw)
    except (TypeError, ValueError):
        logger.warning(f"[proxy][migrate] ignoring non-numeric configs.{attr}={raw!r}")
        return float(fallback)


def _dwell_s() -> float:
    return _config_param("NODE_MIGRATE_DWELL_S", NODE_MIGRATE_DWELL_S)


def _grace_s() -> float:
    return _config_param("NODE_MIGRATE_DEGRADED_GRACE_S", NODE_MIGRATE_DEGRADED_GRACE_S)


def _persist() -> None:
    with _write_lock:
        with open(globals.ANTIBAN_BUCKET_FILE, "w", encoding="utf-8") as f:
            json.dump(globals.antiban_bucket, f, indent=2, ensure_ascii=False)


def _ensure_structure() -> None:
    globals.antiban_bucket.setdefault("buckets", {})
    globals.antiban_bucket.setdefault("account_index", {})
    # 迁移新增：preferred（§2 的「首选」，不是唯一）与 since（进入 current 的时刻）
    globals.antiban_bucket.setdefault("account_preferred", {})
    globals.antiban_bucket.setdefault("account_since", {})


def _now() -> int:
    return int(time.time())


def _bucket_id_for_proxy(proxy_url: str) -> str:
    return f"bkt::{proxy_url}"


def _account_plan_type(token: str) -> Optional[str]:
    """解析账号 plan_type（free/plus/...）；解析失败返回 None（不强制分区，回落未定型桶）。"""
    try:
        from utils import store as _store
        acct = _store.get_account(token)
        return (acct or {}).get("plan_type")
    except Exception:
        return None


def _plan_family(value: Optional[str]) -> Optional[str]:
    """Map upstream aliases to the routing family used by the pool.

    Some imported workspaces report ``prolite`` while the managed pool is
    intentionally split only into Free/Plus/Pro.  Keeping the stored label
    intact but comparing its family prevents a healthy Pro exit from becoming
    an artificial "no candidate" result for those accounts.
    """
    if not value:
        return None
    value = str(value).strip().lower()
    if value in {"pro", "prolite"}:
        return "pro"
    if value in {"plus", "pluslite"}:
        return "plus"
    if value == "free":
        return "free"
    return value


def _ip_blocked(proxy_url: Optional[str]) -> bool:
    """IP 信誉前置过滤（惰性导入 iprep，fail-open）。已知黑 IP 的桶跳过。"""
    try:
        from utils.antiban import iprep
        return iprep.is_blocked(proxy_url)
    except Exception:
        return False


def _sync_from_routing() -> None:
    """把 routing_config.json 中已存在的 bindings 吸收到桶里（幂等）。

    存量绑定不补 preferred/since：`account_preferred()` 会把缺失的 preferred 读成
    current，而缺失的 since 是「不设最短停留」——给存量账号发明一个停留时间等于
    凭空冻结一批本该能迁走的账号。
    """
    _ensure_structure()
    routing = get_routing_config()
    bindings = routing.get("bindings", {})
    changed = False
    live_tokens = set(bindings) | set(globals.token_list)
    # The cache is not an account registry. Removed/rotated credentials must not
    # recreate routes during the preferred-exit recovery sweep after a restart.
    for token in set(globals.antiban_bucket['account_index']) - live_tokens:
        for key in ('account_index', 'account_preferred', 'account_since'):
            globals.antiban_bucket[key].pop(token, None)
        changed = True
    managed_urls = {p.get('proxy_url') for p in routing.get('proxies', [])}
    managed_urls.update(b.get('proxy_url') for b in bindings.values())
    for cached in globals.antiban_bucket['buckets'].values():
        kept = [t for t in cached.get('accounts', []) if t in live_tokens]
        if kept != cached.get('accounts', []):
            cached['accounts'] = kept
            cached['last_request_at'] = {t:v for t,v in cached.get('last_request_at', {}).items() if t in live_tokens}
            changed = True
        if cached.get('proxy_url') not in managed_urls and cached.get('status') != 'dead':
            cached['status'] = 'dead'
            changed = True
    # New imports must become empty allocation candidates without assigning any
    # account as a side effect. The admission policy still gates pending probes.
    for entry in routing.get('proxies', []):
        url = entry.get('proxy_url')
        if not url:
            continue
        bid = _bucket_id_for_proxy(url)
        if bid not in globals.antiban_bucket['buckets']:
            globals.antiban_bucket['buckets'][bid] = {
                'proxy_url':url,'proxy_name':entry.get('name',''),'group':'',
                'accounts':[],'last_request_at':{},'status':'healthy',
                'degraded_until':0,'created_at':_now(),'plan_type':None}
            changed = True
        elif globals.antiban_bucket['buckets'][bid].get('status') == 'dead':
            globals.antiban_bucket['buckets'][bid]['status'] = 'healthy'
            changed = True
    for token, binding in bindings.items():
        proxy_url = binding.get("proxy_url")
        if not proxy_url:
            continue
        bucket_id = _bucket_id_for_proxy(proxy_url)
        previous_id = globals.antiban_bucket["account_index"].get(token)
        if previous_id and previous_id != bucket_id:
            previous = globals.antiban_bucket["buckets"].get(previous_id)
            if previous is not None:
                previous["accounts"] = [item for item in previous.get("accounts", []) if item != token]
                previous.get("last_request_at", {}).pop(token, None)
            changed = True
        bucket = globals.antiban_bucket["buckets"].setdefault(bucket_id, {
            "proxy_url": proxy_url,
            "proxy_name": binding.get("proxy_name", ""),
            "group": binding.get("group", ""),
            "accounts": [],
            "last_request_at": {},
            "status": "healthy",
            "degraded_until": 0,
            "created_at": _now(),
            "plan_type": None,
        })
        if token not in bucket["accounts"]:
            bucket["accounts"].append(token)
            changed = True
        # 半专属分池：未定型桶从首个账号反推档位（防 legacy 混档桶继续混入新号）
        if not bucket.get("plan_type") and bucket["accounts"]:
            inferred = _account_plan_type(bucket["accounts"][0])
            if inferred:
                bucket["plan_type"] = inferred
                changed = True
        if globals.antiban_bucket["account_index"].get(token) != bucket_id:
            globals.antiban_bucket["account_index"][token] = bucket_id
            changed = True
    if changed:
        _persist()
        logger.info(f"[antiban] synced {len(bindings)} routing bindings into buckets")


def _record_binding(token: str, bucket_id: str, *, now: Optional[float] = None) -> None:
    """登记一条绑定：current（account_index）/ preferred / since。

    preferred 用 setdefault：它是「首选」，只在账号第一次落脚时确定，迁移不改写它
    （§2：preferred 是首选、不是唯一）。since 每次落脚都刷新——它是最短停留时间的
    计时起点（§6.2）。
    """
    _ensure_structure()
    ts = _now() if now is None else int(now)
    previous = globals.antiban_bucket["account_index"].get(token)
    preferred = previous if previous in globals.antiban_bucket["buckets"] else bucket_id
    globals.antiban_bucket["account_preferred"].setdefault(token, preferred)
    globals.antiban_bucket["account_index"][token] = bucket_id
    globals.antiban_bucket["account_since"][token] = ts


def account_location(token: str) -> Dict[str, Any]:
    """账号此刻的位置视图（只读）：{token, current, preferred, since}。

    preferred 缺失（本轮之前的存量状态）时读成 current；首次迁移记录绑定时，
    会先将这个原节点保存为 preferred。current 指向的桶已被移除时同理。
    """
    _ensure_structure()
    buckets = globals.antiban_bucket["buckets"]
    current = globals.antiban_bucket["account_index"].get(token)
    preferred = globals.antiban_bucket["account_preferred"].get(token)
    if not preferred or preferred not in buckets:
        preferred = current if current in buckets else None
    return {
        "token": token,
        "current": current,
        "preferred": preferred,
        "since": globals.antiban_bucket["account_since"].get(token) or 0,
    }


def _node_probe_view(proxy_url: Optional[str]) -> Tuple[str, Optional[float]]:
    """W2-C 节点三态（``utils.proxy_probe``）的只读视图：``(state, degraded_since)``。

    登记处不可用/未探测过 → ``("healthy", None)``：未探测过没有反对证据，且重启后
    fail closed 会让每个节点都不可迁移（proxy_probe.node_state 同样是这个口径）。
    惰性导入：guard 在模块层导入本模块，模块层反向导入会成环。
    """
    if not proxy_url:
        return "healthy", None
    proxy_probe = _proxy_probe_module()
    if proxy_probe is None:
        return "healthy", None
    try:
        state = proxy_probe.node_state(proxy_url)
        if state != "degraded":
            return state, None
        return state, _probe_degraded_since(proxy_probe, proxy_url)
    except Exception as e:  # pragma: no cover - 防御
        logger.warning(f"[proxy][migrate] node registry unreadable: {_error_label(e)}")
        return "healthy", None


def _probe_degraded_since(proxy_probe, proxy_url: str) -> Optional[float]:
    """节点转入 degraded 的时刻（§3 裁定 2 的起算点 = 快照里的 ``state_since``）。"""
    node_id = _redact(proxy_url)
    for row in proxy_probe.snapshot_all_nodes():
        if row.get("node_id") == node_id:
            since = row.get("state_since")
            return float(since) if since else None
    return None


def _local_node_state(bucket: Dict, ts: float) -> str:
    """桶登记处自己的状态（真实请求失败归因降级的落点）。

    degraded 窗口过期即读成 healthy（与 ``circuit.bucket_ineligible_reason`` 同一口径：
    窗口过了就该恢复，不必等 heal_buckets 的定时器）。未识别状态按 degraded 处理——
    读不懂的状态不能当健康用。
    """
    status = bucket.get("status")
    if status == "dead":
        return "unusable"
    if status == "degraded":
        until = bucket.get("degraded_until")
        if isinstance(until, (int, float)) and not isinstance(until, bool) and float(until) > ts:
            return "degraded"
        return "healthy"
    if status in (None, "healthy"):
        return "healthy"
    return "degraded"


def node_health(bucket_id: Optional[str], *, now: Optional[float] = None) -> str:
    """节点的合并健康口径：``healthy`` / ``degraded`` / ``unusable``。

    两个登记处取**更坏者**（任一判坏即为坏）：本模块的桶状态（真实请求失败归因）与
    W2-C 的三态（主动探测）。取更坏而不是取其一，是因为两者观察的是同一件事的不同
    侧面——真实请求失败说明用户已经在受伤，探测失败说明马上要受伤，任何一个都不该被
    另一个的健康读数覆盖。
    """
    if not bucket_id:
        return "unusable"
    _ensure_structure()
    bucket = globals.antiban_bucket["buckets"].get(bucket_id)
    if bucket is None:
        return "unusable"
    ts = float(_now() if now is None else now)
    local = _local_node_state(bucket, ts)
    probed, _ = _node_probe_view(bucket.get("proxy_url"))
    probed = probed if probed in _STATE_SEVERITY else "degraded"
    return local if _STATE_SEVERITY[local] >= _STATE_SEVERITY[probed] else probed


def node_degraded_since(bucket_id: Optional[str], *, now: Optional[float] = None) -> Optional[float]:
    """节点已持续 degraded 了多久的起算点（§3 裁定 2：转入 degraded 的那一刻）。

    两个登记处都给出起算点时取**最早**的那个：任一登记处观察到「已经坏了很久」，
    就足以说明这个节点该迁了；取最晚会把另一个登记处的观察白白等掉。
    读不到起算点（状态是中途进入的、或登记处不提供）→ 返回 None，此时**不迁**：
    「坏了多久不知道」不等于「坏很久了」。
    """
    if not bucket_id or bucket_id not in globals.antiban_bucket.get("buckets", {}):
        return None
    bucket = globals.antiban_bucket["buckets"][bucket_id]
    ts = float(_now() if now is None else now)
    stamps: List[float] = []
    if _local_node_state(bucket, ts) == "degraded":
        at = bucket.get("degraded_at")
        if isinstance(at, (int, float)) and not isinstance(at, bool):
            stamps.append(float(at))
    probed, probe_since = _node_probe_view(bucket.get("proxy_url"))
    if probed == "degraded" and probe_since is not None:
        stamps.append(float(probe_since))
    return min(stamps) if stamps else None


def geo_compatible(token: str, proxy_url: Optional[str]) -> bool:
    """迁移目标的国家是否与账号指纹相容（§6.1 / §8 不变量 3）。

    本轮（W2-D）的落地程度：**只挡可证矛盾**。
      * 目标节点的国家取自 geo 缓存（只读，不联网、不做 DNS）；
      * 账号侧取指纹里持久化的 timezone（``fingerprint.get_timezone``）；
      * 两者都有 → 比较；不一致即不相容。
    判定不了（任一侧缺失，或该国家不在地区表里）一律放行：指纹的 timezone 在拿不到
    geo 时会落成部署缺省值，把「判定不了」读成「不相容」会让存量账号再也迁不出去，
    等于把决策 2 静默取消。放行的是「未判定」，不是「已确认相容」。
    """
    account_tz = _account_timezone(token)
    if not account_tz:
        return True
    node_tz = _node_timezone(proxy_url)
    if not node_tz:
        return True
    return str(account_tz) == str(node_tz)


def _account_timezone(token: str) -> Optional[str]:
    try:
        from utils.antiban import fingerprint
        return fingerprint.get_timezone(token)
    except Exception:  # pragma: no cover - 指纹层不可用时不判定
        return None


def _node_timezone(proxy_url: Optional[str]) -> Optional[str]:
    """目标节点的 timezone：只读 geo 缓存（不发 DNS、不联网）。"""
    if not proxy_url:
        return None
    try:
        from utils.antiban import geo as _geo
        cached = _geo.cached_geo(proxy_url) or {}
        tz = cached.get("timezone")
        if tz:
            return str(tz)
        return _geo.timezone_for_country(cached.get("country"))
    except Exception:  # pragma: no cover - geo 层不可用时不判定
        return None


def _proxy_probe_module():
    """W2-C 的节点登记处（惰性导入：guard 在模块层导入本模块）。不可用返回 None。"""
    try:
        from utils import proxy_probe
        return proxy_probe
    except Exception:  # pragma: no cover - 依赖不可用时迁移退化为桶状态单一口径
        return None


def _bind_node_account(token: str, proxy_url: Optional[str]) -> None:
    """把账号记到节点登记处（§4「当前账号数 = 分配记账」）。

    用匿名 id：节点登记处的账号集合会被 evacuate 钩子对外交出、也可能进运维视图，
    它不需要真 token 才能工作——迁移层用 ``_token_for_anon`` 反查。
    """
    if not proxy_url:
        return
    module = _proxy_probe_module()
    if module is None:
        return
    try:
        module.bind_account(proxy_url, anon_id(token))
    except Exception as e:  # pragma: no cover - 防御
        logger.warning(f"[proxy][migrate] node registry bind failed: {_error_label(e)}")


def _unbind_node_account(token: str, proxy_url: Optional[str]) -> None:
    if not proxy_url:
        return
    module = _proxy_probe_module()
    if module is None:
        return
    try:
        module.unbind_account(proxy_url, anon_id(token))
    except Exception as e:  # pragma: no cover - 防御
        logger.warning(f"[proxy][migrate] node registry unbind failed: {_error_label(e)}")


def _mirror_accounts_to_node_registry() -> None:
    """把桶登记处的绑定镜像进节点登记处（幂等）。

    §5 的选点函数（``proxy_probe.select_assignable``）按节点登记处的账号数排序，而
    绑定的真相源在本模块。镜像一次，两个登记处的「当前账号数」才是同一个数；否则
    排序主键会读到一个恒为 0 的负载。遍历的是桶的 ``accounts``（成员名单），不是
    ``account_index``（反查表）——两份记录不一致时，前者才是账。
    """
    module = _proxy_probe_module()
    if module is None:
        return
    _ensure_structure()
    for bucket in globals.antiban_bucket["buckets"].values():
        proxy_url = bucket.get("proxy_url")
        if not proxy_url:
            continue
        for token in list(bucket.get("accounts", [])):
            try:
                module.bind_account(proxy_url, anon_id(token))
            except Exception as e:  # pragma: no cover - 防御
                logger.warning(f"[proxy][migrate] node registry mirror failed: {_error_label(e)}")
                return


def _token_for_anon(anon: str) -> Optional[str]:
    """匿名 id → token。evacuate 钩子交出来的是节点登记处的匿名 id（§7.2 的日志卫生
    在节点层同样成立），迁移要落到真实的绑定上，所以在这里反查。

    不做持久化的反查表：映射由桶登记处现算（账号数是可枚举的量级），少一份会泄漏
    身份的副本。
    """
    if not anon:
        return None
    _ensure_structure()
    for token in list(globals.antiban_bucket["account_index"].keys()):
        if anon_id(token) == anon:
            return token
    return None


def _pick_least_loaded_healthy(plan_type: Optional[str] = None) -> Optional[Tuple[str, Dict]]:
    """返回 (bucket_id, bucket)：账号最少、healthy、未满、且档位匹配（或未定型）的桶。

    plan_type 为 None 时不设档位过滤（向后兼容：旧桶/未知档号均开放）。
    """
    cap = configs.bucket_max_accounts_per_ip
    candidates = []
    for bucket_id, bucket in globals.antiban_bucket["buckets"].items():
        if node_health(bucket_id) != "healthy":
            continue
        from utils.proxy_observations import admitted
        if not admitted(bucket.get("proxy_url")):
            continue
        size = len({protection_state.key(t) for t in bucket.get("accounts", [])})
        if size >= cap:
            continue
        # 半专属分池：有账号的桶只接受同档；空桶可重新定型，避免历史档位浪费出口。
        bucket_tier = bucket.get("plan_type")
        # 公益账号可共用代理出口（不是共用付费账号）；仍受健康、容量与 IP 信誉限制。
        if (size and plan_type and _plan_family(plan_type) != 'free' and bucket_tier
                and _plan_family(bucket_tier) != _plan_family(plan_type)):
            continue
        # IP 信誉前置过滤：已知黑 IP（数据中心/垃圾/高欺诈）的桶跳过
        if _ip_blocked(bucket.get("proxy_url")):
            continue
        candidates.append((size, bucket_id, bucket))
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0])
    _, bucket_id, bucket = candidates[0]
    return bucket_id, bucket


@timed("route")
def assign_account(token: str) -> Optional[str]:
    """核心分配函数。已绑定 → 直接返回桶 id；未绑定 → 选最空同档 healthy 桶 & 写入 routing_config。"""
    if not configs.enable_antiban or not token:
        return None
    _ensure_structure()

    if not globals.antiban_bucket["buckets"]:
        _sync_from_routing()
    identities = protection_state.keys((*globals.antiban_bucket['account_index'], token))
    identity = identities[token]
    siblings = [sibling for sibling, bid in globals.antiban_bucket['account_index'].items()
                if bid in globals.antiban_bucket['buckets'] and identities[sibling] == identity]
    if siblings:
        # A previously split identity converges on its most recently assigned
        # exit. Subsequent migrations move every credential together.
        anchor = max(siblings, key=lambda t: globals.antiban_bucket['account_since'].get(t, 0))
        target_id = globals.antiban_bucket['account_index'][anchor]
        for sibling in siblings:
            if globals.antiban_bucket['account_index'][sibling] != target_id:
                _move_single_account(sibling, target_id, now=_now(), reason='identity_alignment')
        if token not in siblings:
            target = globals.antiban_bucket['buckets'][target_id]
            target['accounts'].append(token)
            _record_binding(token, target_id)
            update_single_binding(token, target.get('proxy_name', ''), target['proxy_url'], target.get('group'))
            _bind_node_account(token, target.get('proxy_url'))
            _persist()
        return target_id
    plan_type = _account_plan_type(token)
    pick = _pick_least_loaded_healthy(plan_type)
    if not pick:
        # 所有同档桶都满了/不健康；严格模式拒绝漂移；宽松模式 → 拒绝分配让上游走默认
        if configs.strict_ip_binding:
            logger.warning(
                f"[antiban] no healthy bucket for {anon_id(token)} "
                f"(plan_type={plan_type}, strict_ip_binding=True); caller must handle"
            )
        return None

    bucket_id, bucket = pick
    # 半专属分池：空桶首次被某档账号占用时定型为那档
    if plan_type and (not bucket.get("plan_type") or not bucket.get("accounts")):
        bucket["plan_type"] = plan_type
    bucket["accounts"].append(token)
    bucket.setdefault("last_request_at", {})[token] = 0
    _record_binding(token, bucket_id)
    _bind_node_account(token, bucket.get("proxy_url"))
    _persist()

    # 同步回 routing_config.json，保持跨重启一致
    try:
        update_single_binding(
            token,
            proxy_name=bucket.get("proxy_name", ""),
            proxy_url=bucket.get("proxy_url", ""),
            group_name=bucket.get("group") or None,
        )
    except Exception as e:  # pragma: no cover - defensive
        logger.error(f"[antiban] failed to persist binding to routing_config: {e}")

    logger.info(
        f"[antiban] {anon_id(token)} assigned to bucket "
        f"{bucket.get('proxy_name','?')} ({len(bucket['accounts'])}/{configs.bucket_max_accounts_per_ip})"
    )
    return bucket_id


def get_bucket_proxy(token: str) -> Optional[str]:
    if not configs.enable_antiban or not token:
        return None
    _ensure_structure()
    bucket_id = globals.antiban_bucket["account_index"].get(token)
    if not bucket_id:
        return None
    bucket = globals.antiban_bucket["buckets"].get(bucket_id, {})
    return bucket.get("proxy_url")


def get_bucket_meta(bucket_id: Optional[str]) -> Dict:
    if not bucket_id:
        return {}
    return globals.antiban_bucket.get("buckets", {}).get(bucket_id, {})


def has_buckets() -> bool:
    """池子里是否存在任何桶。

    准入层用它区分两种「分不到桶」：池子是空的（没配代理，没有绑定契约可违约）
    与池子有桶但一个都接纳不了（严格绑定被违反）。判据只看桶是否存在，不看状态——
    后者由 circuit.bucket_ineligible_reason 负责。
    """
    return bool(globals.antiban_bucket.get("buckets"))


def mark_used(token: str) -> None:
    if not configs.enable_antiban or not token:
        return
    _ensure_structure()
    bucket_id = globals.antiban_bucket["account_index"].get(token)
    if not bucket_id:
        return
    bucket = globals.antiban_bucket["buckets"].get(bucket_id)
    if not bucket:
        return
    bucket.setdefault("last_request_at", {})[token] = _now()
    # 写盘频率控制：每 5 次请求批量刷一次，避免 I/O 瓶颈
    bucket["_dirty_count"] = bucket.get("_dirty_count", 0) + 1
    if bucket["_dirty_count"] >= 5:
        bucket["_dirty_count"] = 0
        _persist()


def degrade_bucket(bucket_id: str, seconds: int) -> None:
    """转入 degraded。

    ``degraded_at`` 记的是**转入 degraded 的那一刻**（§3 裁定 2）：迁移判定「degraded
    持续 > T」的起算点就是它。同一段降级里重复调用不改写它——重复降级延长的是冷却窗，
    不是把「已经坏了多久」清零；而**已经恢复**（状态回到 healthy，或冷却窗已过期）之后
    再次降级是新的一段，起点重新算。
    """
    if not bucket_id or bucket_id not in globals.antiban_bucket.get("buckets", {}):
        return
    bucket = globals.antiban_bucket["buckets"][bucket_id]
    now = _now()
    if _local_node_state(bucket, now) != "degraded" or bucket.get("degraded_at") is None:
        bucket["degraded_at"] = now
    bucket["status"] = "degraded"
    bucket["degraded_until"] = max(bucket.get("degraded_until", 0), now + seconds)
    _persist()
    logger.warning(f"[antiban] bucket {_redact(bucket.get('proxy_url'))} degraded for {seconds}s")


def heal_buckets() -> int:
    """定时任务：把已过冷却时间的 degraded 桶恢复为 healthy。返回恢复数量。"""
    _ensure_structure()
    restored = 0
    now = _now()
    for bucket in globals.antiban_bucket["buckets"].values():
        if bucket.get("status") == "degraded" and bucket.get("degraded_until", 0) <= now:
            bucket["status"] = "healthy"
            bucket["degraded_until"] = 0
            bucket["degraded_at"] = None   # 状态卫生：落盘的状态里 healthy 桶不带降级起点。
            # 判定不依赖这一行（degrade_bucket 会按「是否已在降级中」重新起算），
            # 但留着它，运维读 antiban_bucket.json 时不会看到一条自相矛盾的残留。
            restored += 1
    if restored:
        _persist()
        logger.info(f"[antiban] healed {restored} degraded bucket(s)")
    return restored


def get_bucket_stats() -> Dict[str, int]:
    _ensure_structure()
    buckets = globals.antiban_bucket["buckets"]
    return {
        "bucket_count": len(buckets),
        "account_total": sum(len(b.get("accounts", [])) for b in buckets.values()),
        "healthy": sum(1 for b in buckets.values() if b.get("status") == "healthy"),
        "degraded": sum(1 for b in buckets.values() if b.get("status") == "degraded"),
    }


def snapshot_all_buckets() -> List[Dict[str, Any]]:
    """全部桶的只读快照（``INTERFACE_DESIGN.md`` §7 的节点一侧）。

    每条：``bucket_id`` / ``state`` / ``status`` / ``account_count`` / ``capacity`` /
    ``plan_type`` / ``degraded_until``。

    节点标识只以**不可逆摘要**出现：``bucket_id`` 的字面量是 ``bkt::{proxy_url}``，
    而代理串内嵌 ``user:pass``（§6：快照与日志不含代理凭据）。摘要不是可选的美化，
    是那条约束的落地方式；代理 URL 与凭据一律不进返回值。

    ``state`` 是 :func:`node_health` 的合并口径（被动归因与主动探测取更坏者），
    ``status`` 是桶登记处自己的那一份。两个都给：排查「这个节点到底坏没坏」时，
    「桶认为自己在降级」和「探测认为它不可用」是两条不同的证据，不能只剩一条。

    **只读**：不建结构、不落盘、不改状态、不建索引（`.get` 而非 `setdefault`）。
    """
    now = float(_now())
    buckets = globals.antiban_bucket.get("buckets") or {}
    capacity = int(getattr(configs, "bucket_max_accounts_per_ip", 0) or 0)
    rows: List[Dict[str, Any]] = []
    for bucket_id, bucket in buckets.items():
        until = bucket.get("degraded_until")
        rows.append({
            "bucket_id": anon_id(bucket_id),
            "state": node_health(bucket_id, now=now),
            "status": str(bucket.get("status") or ""),
            "account_count": len({protection_state.key(t) for t in bucket.get("accounts") or []}),
            "capacity": capacity,
            "plan_type": bucket.get("plan_type"),
            "degraded_until": float(until) if isinstance(until, (int, float)) and not isinstance(until, bool) else 0.0,
        })
    rows.sort(key=lambda row: row["bucket_id"])
    return rows


def bulk_assign(tokens: List[str]) -> Dict[str, int]:
    """应用启动时批量分配已加载的 tokens。"""
    if not configs.enable_antiban:
        return {"assigned": 0, "skipped": 0}
    _ensure_structure()
    _sync_from_routing()

    assigned = skipped = 0
    for token in tokens:
        if not token:
            continue
        if globals.antiban_bucket["account_index"].get(token):
            skipped += 1
            continue
        if assign_account(token):
            assigned += 1
        else:
            skipped += 1
    logger.info(f"[antiban] bulk_assign result: assigned={assigned} skipped={skipped}")
    return {"assigned": assigned, "skipped": skipped}


def resync_from_routing(*, assign_unbound: bool = True) -> Dict[str, int]:
    """热同步：routing_config.json 改动后调用，重建桶索引并重新分配未绑定账号。

    清除已不存在的代理对应的桶（保留桶历史 metadata 但标记为 dead）。
    """
    if not configs.enable_antiban:
        return {"synced": 0}
    _ensure_structure()

    # 1. 从 routing 重新导入 bindings
    _sync_from_routing()

    # 2. 清理：routing 里已不存在的 proxy_url 对应的桶标记为 dead
    routing = get_routing_config()
    valid_proxy_urls = {p.get("proxy_url") for p in routing.get("proxies", []) if p.get("proxy_url")}
    dead_count = 0
    for bucket_id, bucket in globals.antiban_bucket["buckets"].items():
        if bucket.get("proxy_url") not in valid_proxy_urls:
            if bucket.get("status") != "dead":
                bucket["status"] = "dead"
                dead_count += 1

    # 3. 清理孤儿 account_index（对应的桶已消失）
    orphaned = [tk for tk, bid in globals.antiban_bucket["account_index"].items()
                if bid not in globals.antiban_bucket["buckets"]]
    for tk in orphaned:
        globals.antiban_bucket["account_index"].pop(tk, None)

    # 4. 已存在 token 但未在任何桶 → 尝试重新分配到 healthy 桶
    reassigned = 0
    for token in list(globals.token_list) if assign_unbound else []:
        if not token:
            continue
        if globals.antiban_bucket["account_index"].get(token):
            continue
        if assign_account(token):
            reassigned += 1

    _persist()
    logger.info(
        f"[antiban] resync_from_routing: "
        f"dead_buckets={dead_count}, orphaned={len(orphaned)}, reassigned={reassigned}"
    )
    return {
        "dead_buckets": dead_count,
        "orphaned": len(orphaned),
        "reassigned": reassigned,
    }


# ---------------------------------------------------------------------------
# 迁移（W2-D）：节点不好用 → 账号迁到健康节点（决策 2 / §5）
# ---------------------------------------------------------------------------


def _redact(proxy_url: Optional[str]) -> str:
    """§7.2：节点只以不可逆摘要出现（与 ``guard.redact_proxy`` 同一真源）。"""
    try:
        from utils.antiban.guard import redact_proxy
        return redact_proxy(proxy_url)
    except Exception:  # pragma: no cover - guard 不可用时也不回显原值
        return "proxy:?"


def _error_label(exc: BaseException) -> str:
    try:
        from utils.antiban.guard import redacted_error_label
        return redacted_error_label(exc)
    except Exception:  # pragma: no cover
        return type(exc).__name__


def migration_reason(token: str, *, now: Optional[float] = None) -> Optional[str]:
    """这个账号此刻该不该迁出、原因是什么（§5 的触发表）。纯判定，无副作用。

    ::

        current 被判定 unusable                      → 立刻迁（不等 T，也不等最短停留）
        已迁出且 preferred 恢复健康 ∧ 过最短停留        → 迁回
        current 被判定 degraded 持续 > T ∧ 过最短停留   → 迁
        其余（含「current 健康」「别的节点更好」）       → 不迁

    两条约束在这里合流：`since` 管迁出频率（§6.2 的滞回），`preferred` 管迁回的落点
    （§8 不变量 7）。未绑定的账号返回 None——那是分配问题，不是迁移问题。
    """
    if not configs.enable_antiban or not token:
        return None
    _ensure_structure()
    buckets = globals.antiban_bucket["buckets"]
    current = globals.antiban_bucket["account_index"].get(token)
    if not current or current not in buckets:
        return None
    ts = float(_now() if now is None else now)
    location = account_location(token)

    state = node_health(current, now=ts)
    if state == "unusable":
        # §6.2 的例外：硬判定 unusable 时不看最短停留。账号留在坏节点上没有任何意义，
        # 而「抖动」这个顾虑在节点已经不可用时也不成立。
        return REASON_NODE_UNUSABLE

    dwell_ok = (ts - location["since"]) >= _dwell_s()

    preferred = location["preferred"]
    if preferred and preferred != current and node_health(preferred, now=ts) == "healthy" and dwell_ok:
        return REASON_PREFERRED_RECOVERED

    if state == "degraded":
        since = node_degraded_since(current, now=ts)
        if since is not None and (ts - since) > _grace_s() and dwell_ok:
            return REASON_NODE_DEGRADED
    return None


def _candidate_bucket_ids(token: str, current_id: str, *, now: float) -> List[str]:
    """§5 的候选集合：healthy ∧ 账号数 < 硬上限 ∧ 档位相容 ∧ 国家相容 ∧ 非已知黑 IP。"""
    cap = configs.bucket_max_accounts_per_ip
    plan_type = _account_plan_type(token)
    out: List[str] = []
    for bucket_id, bucket in globals.antiban_bucket["buckets"].items():
        if bucket_id == current_id:
            continue
        if node_health(bucket_id, now=now) != "healthy":
            continue   # §8 不变量 6：低于摘除阈值的节点不得接收任何新账号
        if len({protection_state.key(t) for t in bucket.get("accounts", [])}) >= cap:
            continue   # §8 不变量 5：清点的是桶登记处的真实账号数（含尚在保留期的）
        tier = bucket.get("plan_type")
        if plan_type and tier and _plan_family(tier) != _plan_family(plan_type):
            continue   # 半专属分池：迁移也不跨档混池
        proxy_url = bucket.get("proxy_url")
        if not proxy_url or _ip_blocked(proxy_url):
            continue
        from utils.proxy_observations import admitted
        if not admitted(proxy_url):
            continue
        if not geo_compatible(token, proxy_url):
            continue   # §6.1 / §8 不变量 3：地理/指纹一致
        out.append(bucket_id)
    return out


def _pick_target_bucket(candidate_ids: List[str]) -> Optional[str]:
    """§5 的排序：账号数升序 → 延迟升序 → 最近变更时间升序。

    与首次分配共用同一个函数（``proxy_probe.select_assignable``）：两处各写一份排序，
    迟早会分叉出「新号往空节点走、迁号往快节点走」这种没人能解释的行为差异。
    候选已在 ``_candidate_bucket_ids`` 里做过国家/档位/上限过滤——那是调用方的活
    （选点函数拿不到账号，也就无法比对指纹）。
    """
    proxy_probe = _proxy_probe_module()
    if proxy_probe is None:
        return None
    by_url: Dict[str, str] = {}
    for bucket_id in candidate_ids:
        url = globals.antiban_bucket["buckets"][bucket_id].get("proxy_url")
        if url:
            by_url[str(url)] = bucket_id
    if not by_url:
        return None
    chosen = proxy_probe.select_assignable(list(by_url), max_accounts=configs.bucket_max_accounts_per_ip)
    return by_url.get(str(chosen)) if chosen else None


async def _measure_round(candidate_ids: List[str], *, now: float, probe) -> None:
    """§5「测一轮所有候选」：一次探测同时刷新延迟与三态。

    测速失败不阻止迁移：选点退回已有测量（延迟 EWMA + 已判定的状态）。把账号留在
    已知坏的节点上等一次测速成功，是把运维问题变成用户问题。
    """
    if probe is None:
        return
    proxy_probe = _proxy_probe_module()
    if proxy_probe is None:
        return
    urls = [globals.antiban_bucket["buckets"][bid].get("proxy_url") for bid in candidate_ids]
    urls = [str(url) for url in urls if url]
    if not urls:
        return
    try:
        await proxy_probe.probe_all(urls, probe, now=now)
    except Exception as e:  # noqa: BLE001 - 测速是尽力而为
        logger.warning(
            f"[proxy][migrate] measurement round failed ({_error_label(e)}); "
            "ranking on existing measurements"
        )


def _move_single_account(token: str, target_id: str, *, now: float, reason: str) -> Optional[str]:
    """落位：把账号从当前桶移到目标桶，并让三处登记处跟上。

    ``preferred`` 不动（§2）：迁出改的是 current。
    """
    _ensure_structure()
    buckets = globals.antiban_bucket["buckets"]
    source_id = globals.antiban_bucket["account_index"].get(token)
    source = buckets.get(source_id) or {}
    target = buckets.get(target_id)
    if not target or source_id == target_id:
        return None

    try:
        source.get("accounts", []).remove(token)
    except ValueError:
        pass
    (source.get("last_request_at") or {}).pop(token, None)
    target.setdefault("accounts", []).append(token)
    target.setdefault("last_request_at", {})[token] = 0
    plan_type = _account_plan_type(token)
    if plan_type and not target.get("plan_type"):
        target["plan_type"] = plan_type

    _record_binding(token, target_id, now=now)
    _persist()

    # routing 绑定跟随：不写它，重启后 resync 会把账号带回坏节点
    try:
        update_single_binding(
            token,
            proxy_name=target.get("proxy_name", ""),
            proxy_url=target.get("proxy_url", ""),
            group_name=target.get("group") or None,
        )
    except Exception as e:  # pragma: no cover - defensive
        logger.error(f"[antiban] failed to persist migrated binding to routing_config: {e}")

    source_url = source.get("proxy_url")
    target_url = target.get("proxy_url")
    _unbind_node_account(token, source_url)
    _bind_node_account(token, target_url)

    logger.warning(
        f"[proxy][migrate] anon_id={anon_id(token)} reason={reason} "
        f"from={_redact(source_url)} to={_redact(target_url)}"
    )
    return target_id


def _move_account(token: str, target_id: str, *, now: float, reason: str) -> Optional[str]:
    identity = protection_state.key(token)
    siblings = [t for t in globals.antiban_bucket.get('account_index', {})
                if protection_state.key(t) == identity]
    result = None
    for sibling in siblings:
        moved = _move_single_account(sibling, target_id, now=now, reason=reason)
        if sibling == token:
            result = moved
    return result


def rebind_account_to_proxy(token: str, proxy_url: str, *, now: Optional[float] = None,
                            reason: str = "probe_failover") -> bool:
    """Move an account to a known healthy proxy after a probe-level failure.

    This is the narrow escape hatch used by fleet qualification.  A failed
    connection is evidence that the current egress is impaired, so the normal
    "healthy nodes must not migrate" rule no longer applies.  The target still
    passes the same health, capacity, plan and IP-reputation gates as ordinary
    migration.  Returning ``False`` is deliberately side-effect free when the
    target is not a managed bucket; callers may then keep the successful probe
    result without inventing a binding.
    """
    if not configs.enable_antiban or not token or not proxy_url:
        return False
    _ensure_structure()
    target_id = _bucket_id_for_proxy(str(proxy_url))
    target = globals.antiban_bucket["buckets"].get(target_id)
    current_id = globals.antiban_bucket["account_index"].get(token)
    if target is None or current_id == target_id:
        return current_id == target_id
    from utils.proxy_observations import admitted
    if not admitted(proxy_url):
        return False
    if node_health(target_id) != "healthy":
        return False

    cap = configs.bucket_max_accounts_per_ip
    size = len({protection_state.key(t) for t in target.get("accounts", [])})
    if size >= cap:
        return False
    plan_type = _account_plan_type(token)
    target_tier = target.get("plan_type")
    if (size and plan_type and _plan_family(plan_type) != "free" and target_tier
            and _plan_family(target_tier) != _plan_family(plan_type)):
        return False
    if _ip_blocked(target.get("proxy_url")) or not geo_compatible(token, target.get("proxy_url")):
        return False

    if current_id:
        # Persist the source degradation before moving so the normal routing
        # path cannot immediately hand a new account back to the bad exit.
        degrade_bucket(current_id, max(60, int(_grace_s())))
        moved = _move_account(token, target_id, now=now, reason=reason)
        return moved == target_id

    # An account without a bucket can still be attached to the exact successful
    # target.  This is mostly useful during import qualification when strict
    # bucket assignment was not enabled yet.
    if plan_type and (not target.get("plan_type") or not target.get("accounts")):
        target["plan_type"] = plan_type
    target.setdefault("accounts", []).append(token)
    target.setdefault("last_request_at", {})[token] = 0
    _record_binding(token, target_id, now=now)
    _bind_node_account(token, target.get("proxy_url"))
    _persist()
    update_single_binding(token, target.get("proxy_name", ""), target.get("proxy_url", ""),
                          target.get("group") or None)
    return True


async def migrate_account(token: str, reason: Optional[str] = None, *,
                          now: Optional[float] = None, probe=None) -> Optional[str]:
    """把一个账号迁到健康节点（§5）。返回落位后的桶 id；没迁返回 None。

    ``reason`` 是调用方声明的触发原因（roadmap W2-D 的形态），但**判定以状态为准**：
    实际执行与写进日志的原因都来自 ``migration_reason``。于是「节点健康时不得迁移」
    （§8 不变量 2）在这条路径上是执行级的闸门，而不是调用方的自觉——任何调用方都
    没法用一个 reason 字符串把账号从健康节点上搬走。

    ``probe`` 是测速用的探测器（``async callable(proxy_url) -> bool``，真实传输属于
    上层）；不给就不测速，直接按已有测量排序。
    """
    if not configs.enable_antiban or not token:
        return None
    _ensure_structure()
    ts = float(_now() if now is None else now)
    effective = migration_reason(token, now=ts)
    if effective is None:
        if reason:
            logger.warning(
                f"[proxy][migrate] anon_id={anon_id(token)} refused reason={reason}: "
                "current node is healthy (ALGORITHM_PROXY §8 invariant 2)"
            )
        return None

    current_id = globals.antiban_bucket["account_index"].get(token)
    source_url = (globals.antiban_bucket["buckets"].get(current_id) or {}).get("proxy_url")
    candidates = _candidate_bucket_ids(token, current_id, now=ts)
    if effective == REASON_PREFERRED_RECOVERED:
        # 这条边的目的地是确定的：迁**回** preferred。若落点交给排序决定，「preferred
        # 恢复」只会把账号送到第三个节点上——那既不是迁回，也白白多一次切换。
        preferred_id = account_location(token)["preferred"]
        candidates = [bucket_id for bucket_id in candidates if bucket_id == preferred_id]
    if not candidates:
        # 决策 2 的边界：没有健康落位点时不迁。账号保持绑定在原节点，由准入层按桶状态
        # 拒绝（§5）——这正是 STRICT_IP_BINDING 与迁移路径的协调方式：严格模式承诺的是
        # 「不用没分配的出口」，而不是「永远能有出口」。
        logger.warning(
            f"[proxy][migrate] anon_id={anon_id(token)} reason={effective} "
            f"from={_redact(source_url)} to=none: no healthy candidate"
        )
        return None

    # §4「当前账号数 = 分配记账」：选点函数读的是节点登记处，先把绑定镜像过去
    _mirror_accounts_to_node_registry()
    await _measure_round(candidates, now=ts, probe=probe)
    target_id = _pick_target_bucket(candidates)
    if not target_id:
        logger.warning(
            f"[proxy][migrate] anon_id={anon_id(token)} reason={effective} "
            f"from={_redact(source_url)} to=none: candidates all ineligible"
        )
        return None
    return _move_account(token, target_id, now=ts, reason=effective)


async def migrate_unhealthy_accounts(*, now: Optional[float] = None, probe=None) -> Dict[str, Any]:
    """定时入口：把该迁的账号都迁走（节点迁出 + 迁回 preferred）。返回本轮的摘要。

    逐号独立：一个账号迁不动（没有落位点/都在最短停留里）不影响其它账号。
    """
    if not configs.enable_antiban:
        return {"migrated": 0, "candidates": 0, "reasons": {}}
    _ensure_structure()
    ts = float(_now() if now is None else now)
    summary: Dict[str, Any] = {"migrated": 0, "candidates": 0, "reasons": {}}
    for token in list(globals.antiban_bucket["account_index"].keys()):
        reason = migration_reason(token, now=ts)
        if reason is None:
            continue
        summary["candidates"] += 1
        if await migrate_account(token, reason, now=ts, probe=probe):
            summary["migrated"] += 1
            summary["reasons"][reason] = summary["reasons"].get(reason, 0) + 1
    if summary["migrated"]:
        logger.warning(
            f"[proxy][migrate] sweep: migrated={summary['migrated']} "
            f"candidates={summary['candidates']} reasons={summary['reasons']}"
        )
    return summary


async def evacuate_node(proxy_url: str, account_ids, *, now: Optional[float] = None,
                        probe=None) -> List[str]:
    """节点迁出的钩子：``proxy_probe.probe_all(..., evacuate=...)`` 在节点转 unusable
    时调用一次（决策 2 的「迁出全部账号」）。

    参数是**节点登记处持有的匿名 id**：那里不需要真 token 才能工作，日志与运维视图
    也就不会多一份账号身份副本。解析不到绑定的 id 跳过（例如运营手工解绑过）。
    """
    if not configs.enable_antiban or not account_ids:
        return []
    moved: List[str] = []
    for account_id in list(account_ids):
        token = _token_for_anon(account_id)
        if not token:
            continue
        if await migrate_account(token, REASON_NODE_UNUSABLE, now=now, probe=probe):
            moved.append(account_id)   # 交还的是收到的那个匿名形式，不新增身份副本
    logger.warning(
        f"[proxy][migrate] evacuation of {_redact(proxy_url)}: "
        f"moved {len(moved)}/{len(list(account_ids))} account(s)"
    )
    return moved
