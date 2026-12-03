"""分层规则（方案 1.3）。

依赖只能往下走：site/mirror → commerce/pool → upstream。
反向引用会让「改一处不知道碰坏哪里」，这正是旧系统的问题之一。
这条规则交给机器守，不靠人记。
"""
import ast
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent.parent / "chatshare"

# 每一层允许引用的层
#
# `site → ops` 是有意开的：管理后台的页面属于站点界面，而运营逻辑（补时、换号、
# 退款、留痕）在 ops 里。反过来做（把 HTTP 路由塞进 ops）会让一个非 web 层持有
# 路由，而且 `site/app.py` 注册它们时会形成循环。
#
# `diagnostics` 的**写入**只有 mirror 一条路：诊断日志是另一个家（方案 7.5），
# 业务层往里写事件是它唯一的入口。诊断层不知道订单、席位、号池，只认「一条事件」；
# 反过来让日志去读业务表，就又把两个家混回来了。发送结局原来写在主库的永久表
# health_events 里，搬走的就是它（方案 7.6 约束二）。
#
# **读取**允许 site 与 ops：运营者要看的那 7 天请求轨迹在诊断日志里，
# 管理后台的报障查询必须读得到。这一条不违反「一个家」——写入仍然只有一处，
# 读取不是把内容抄到别处去。
ALLOWED = {
    "upstream": set(),
    "pool": {"upstream"},
    "commerce": {"pool", "upstream"},
    "diagnostics": set(),
    "mirror": {"commerce", "pool", "upstream", "diagnostics"},
    "site": {"commerce", "pool", "upstream", "mirror", "ops", "diagnostics"},
    "ops": {"commerce", "pool", "upstream", "mirror", "site", "diagnostics"},
}
CORE = {"config", "clock", "db", "errors", "ids"}  # 任何层都可以用


def _imports(path: pathlib.Path) -> set[str]:
    tree = ast.parse(path.read_text())
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            if node.module.startswith("chatshare."):
                found.add(node.module.split(".")[1])
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("chatshare."):
                    found.add(alias.name.split(".")[1])
    return found


def test_没有反向依赖():
    violations = []
    for layer, allowed in ALLOWED.items():
        base = ROOT / layer
        if not base.is_dir():
            continue
        for path in base.rglob("*.py"):
            for dep in _imports(path):
                if dep == layer or dep in CORE or dep in allowed:
                    continue
                violations.append(f"{path.relative_to(ROOT)} 引用了 {dep}")
    assert not violations, "反向依赖：\n" + "\n".join(violations)


def test_只有闸口能建网络客户端():
    """出网点必须唯一。旧系统有 15 个模块各自建连接，冷却规则互不相通。"""
    banned = ("curl_cffi", "requests", "httpx", "aiohttp", "urllib.request", "http.client")
    offenders = []
    for path in ROOT.rglob("*.py"):
        if path.name in ("client.py",) and path.parent.name == "upstream":
            continue
        text = path.read_text()
        tree = ast.parse(text)
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            for name in names:
                if any(name == b or name.startswith(b + ".") for b in banned):
                    offenders.append(f"{path.relative_to(ROOT)} 导入了 {name}")
    assert not offenders, "出网点不唯一：\n" + "\n".join(offenders)
