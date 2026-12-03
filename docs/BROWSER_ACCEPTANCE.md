> **2026-10-21 最新最终验收规则：** 必须在用户本机活跃的常用 Chrome 内模拟真人操作；其他浏览器仅作辅助证据。详见 [操作与验收手册](MANUAL_ACCEPTANCE.md) 首节，本规则优先于下方历史浏览器流程。

> **当前总规格（2026-09-29）：** [发布验收规格](TEST_PLAN.md)。下文保留历史操作与证据供参考；“仅使用两个账号”限制已由用户批准放宽为按需准备、最小容量影响。旧产品规则和旧 PASS 不能替代新规格。具体脚本能力见 [执行器说明](../scripts/e2e/README.md)。

> **2026-09-24 当前执行入口：** [固定双账号验收](../scripts/e2e/README.md)。真实浏览器和部署后端到端只使用已有A/B两账号，覆盖Plus/Pro/Free与隔离；以下旧的随机注册、临时账号和前台启动方式仅作历史参考，不用于新生产验收。合成单元测试保持隔离。

# 浏览器验收规格（BROWSER_ACCEPTANCE）

> 本文后续内容是2026-09-15的历史界面验收规格，保留供定位旧场景；不作为当前ChatShare产品的总验收契约。
> 当前权威来源：`PRD.md` v0.19、`SOLUTION_DESIGN.md` v1.1、`archive/root/TEST_CONTRACT.md` v1.1、`UI_DIRECTION.md` A方向及 `LEADER_ROADMAP.md` 最新checkpoint。
> 当前本地入口和重放命令见 [完整人工验收](MANUAL_ACCEPTANCE.md)。用户要求暂时禁用子代理，由主代理独自执行；不沿用下方历史独立Agent要求。
> 历史5031/8790原型及旧单域截图不能代替8795多域真实系统证据。后文的清空临时目录命令也不是本轮启动步骤，不对已有运行数据执行。

---

## 0. 怎么用这份文档

### 0.1 这条规格要证明什么

代码层测试全绿不等于合格。本文的职责是证明**功能对真人可用**：页面能打开、元素能找到、点击有响应、文案与设计一致、视觉不违规、控制台不报错。

**本文的设计来源是 `INTERFACE_DESIGN.md`，不是现有模板实现。** 现有界面有大量待改之处（紫渐变、字符图标、CDN 依赖），从现有实现反推的预期会把缺陷冻结成规格。任何「现有页面就是这么写的」都不构成豁免理由。

### 0.2 判定规则

| 规则 | 内容 |
|---|---|
| 单项失败即整体不合格 | 38 个场景中任何一项 FAIL，本轮整体不合格 |
| BLOCKED 也是不合格 | 因前置失败而无法执行的场景记为 BLOCKED，**不计为 PASS** |
| 一个场景失败不终止整轮 | 继续跑完全部场景，一次性拿到完整缺陷清单 |
| 未验证必须显式标注 | 因环境或工具限制无法判定的子项，标 UNVERIFIED 并写明原因，不得静默跳过 |
| 证据 | 每场景的断言原始输出 + 失败时的可访问性树片段；全程 `start_recording` 录制 |
| 判定粒度 | 一个场景内的每条「失败判据」都是独立判据，命中任意一条即该场景 FAIL |

**修复后只重跑失败场景**，但重跑必须包含该场景的全部步骤（不得只重跑失败的那一步）。

### 0.3 场景总表

| 组 | 数量 | 编号 | 覆盖 |
|---|---|---|---|
| A 用户主链路 | 12 | A1–A12 | 注册 / 超市 / 结算 / 支付 / Dashboard / 订阅 / 订单 / 会话 / 通知 / 帮助与状态 / 空状态 /（补充）会话过期保留原目标 |
| B 管理链路 | 14 | B1–B14 | 登录 / 总览 / 号池列表·导入·导出·批量·测试 / 代理列表·导入·测速 / 迁移记录 / 访问保护 / 容量规划 / 参数配置 |
| C 视觉与工程约束 | 7 | C1–C7 | 无紫渐变 / 导航图标是 SVG / 关键路径零外部 CDN / 同一主题 / 管理页统一 layout / 无控制台 error /（补充）客服入口每页可见 |
| D 算法可视 | 5 | D1–D5 | 账号 OPEN 双侧可见 / 节点降级可见 / 保留中态可见 / `ENABLE_ANTIBAN` 生效 |

**合计 38 个场景。** A12 与 C7 是本文补充的场景——任务清单未列，但 `INTERFACE_DESIGN.md` §3.9 与 §3.8 以「必须」措辞写明，属漏检风险最高的一类。

### 0.4 场景模板

每个场景写清四件事：

```
起点 URL        进入场景的完整 URL（用 $BASE 变量）
操作序列        每一步：找什么元素（可访问性树 role + name）→ 做什么动作
预期结果        可断言的具体值（URL / 可见文本 / 元素状态 / 计数）
失败判据        命中任意一条即 FAIL
```

### 0.5 场景间的顺序约束

按 A1→A12→B1→B14→C1→C7→D1→D5 顺序执行。以下依赖必须遵守，否则会产生假失败：

| 依赖 | 原因 |
|---|---|
| A1 先于 A2–A11 | 后续场景用 A1 注册的账号登录 |
| A3、A4 先于 A7、A9 | 订单详情与通知中心需要有真实订单与事件 |
| A3、A4 先于 B6 的「有活跃席位」子场景 | 席位绑定由支付后的分配产生（或由夹具 F8 提供） |
| B4（导入）先于 B6（批量）、B7（测试） | 批量与测试需要号池里有条目 |
| B9（代理导入）先于 B10（测速）、B11（迁移） | 测速与迁移需要代理条目 |
| D 组最后执行 | D 组的夹具会改变账号状态，会污染 A/B 组的基线 |
| D5 单独一轮 | `ENABLE_ANTIBAN` 需要在另一台服务实例上验证（见 D5） |

---

## 1. 执行前准备

### 1.1 起服务

验收服务与开发服务隔离：独立端口、独立数据库、独立运行时目录。

```bash
# 1) 运行时目录（一次性）
BA=/tmp/browser-acceptance
rm -rf "$BA" && mkdir -p "$BA/runtime/data"
ln -sfn /Users/Zhuanz/chat-mirror/templates "$BA/runtime/templates"

# 2) 参数文件（口令写在这里，不进命令行）
read -s -p "admin password: " ADMIN_PASSWORD; echo; export ADMIN_PASSWORD   # 不落 shell 历史
cat > "$BA/ba.env" <<EOF
FLEET_DB_PATH=$BA/runtime/data/chat2api.db
SESSION_DB_PATH=$BA/runtime/data/sessions.db
ENABLE_GATEWAY=true
APP_ENV=development
ENABLE_ANTIBAN=true
PAYMENT_PROVIDER=mock
REQUIRE_EMAIL_VERIFICATION=false
INIT_APPLY_ON_EMPTY=false
SCHEDULED_REFRESH=false
ADMIN_IP_WHITELIST=127.0.0.1
ADMIN_PASSWORD=$ADMIN_PASSWORD
EOF
chmod 600 "$BA/ba.env"

# 3) 启动（前台；另开一个 shell 跑浏览器）
cd "$BA/runtime"
set -a && . "$BA/ba.env" && set +a
PYTHONPATH=/Users/Zhuanz/chat-mirror \
/Users/Zhuanz/chat-mirror/.venv/bin/python -m uvicorn app:app --host 127.0.0.1 --port 5031
```

**口令不进命令行**：`ADMIN_PASSWORD` 只经由环境文件注入（`chmod 600`），不得出现在启动命令、`ps` 输出或 shell 历史里。跑浏览器脚本的 shell 同样 `set -a && . "$BA/ba.env" && set +a`，脚本内用 `os.environ["ADMIN_PASSWORD"]` 读取。

约定：

- `$BASE` = `http://127.0.0.1:5031`（端口可换，全文用 `$BASE` 指代）
- **`API_PREFIX` 不设置**（留空）。设了前缀会让全部路径多一层，本文所有路径断言都会失效
- **不设 `TURNSTILE_SITE_KEY` / `TURNSTILE_SECRET_KEY`**：未配置时人机校验自动通过（`utils/turnstile.py`），这是管理登录可被脚本执行的前提
- `ADMIN_IP_WHITELIST=127.0.0.1`：本机访问必须被放行，否则管理页全 403，B 组会整体 BLOCKED
- `APP_ENV=development` + `PAYMENT_PROVIDER=mock`：走演示支付通道（`utils/payment.py` 的 `MockProvider`），下单后立即视为支付成功，A3/A4 因此不需要真实支付渠道。**注意**：`payment_settings` 的运行时快照优先于环境变量——若该数据库里已有支付设置记录，需先在 `/admin/payments` 把渠道改为 mock
- `ENABLE_ANTIBAN=true`：单 Worker 下可用（uvicorn 默认单 Worker）。若服务启动时报「多 Worker + 无共享协调层」而退出，先确认没有设置 `WEB_CONCURRENCY` / `UVICORN_WORKERS` / `GUNICORN_WORKERS` / `WORKERS`

**启动后前置检查**（任一不成立就不要继续，先修环境）：

```bash
curl -s -o /dev/null -w '%{http_code}\n' "$BASE/landing"        # 期望 200
curl -s -o /dev/null -w '%{http_code}\n' "$BASE/admin/login"    # 期望 200
```

### 1.2 浏览器会话与录制

```bash
BU_NAME=ba-acceptance browser-use <<'PY'
BASE = "http://127.0.0.1:5031"          # 与 §1.1 的端口保持一致
print(start_recording("browser-acceptance", title="ChatMirror 界面终验"))
PY
```

- 保留 `start_recording` 返回的**目录原文**，验收结束时 `stop_recording()`；不要用 `recordings --latest` 反查
- 全程复用一个标签页：首次 `new_tab(BASE + "/landing")`，之后不再新建；导航后 `wait_for_load()`
- 标签页失效时 `ensure_real_tab()`
- 关键节点截图：每个场景至少 1 张（通过态）或失败时的现场（失败态）

**注意**：`browser-use` 的脚本走 `<<'PY'` 引号 heredoc（不做 shell 展开），所以外部 shell 变量 `$BASE` 不会进去——每个脚本里显式写 `BASE = "..."`，或从环境变量 `os.environ["BA_BASE"]` 读。

**helper 可用性自检（第一件事）**：不同 harness 版本的 helper 集合不同。先跑一次：

```bash
BU_NAME=ba-acceptance browser-use <<'PY'
print(sorted(n for n in dir() if not n.startswith('_')))
PY
```

期望至少包含：`new_tab` `goto_url` `page_info` `js` `cdp` `click_at_xy` `wait_for_load` `list_tabs` `switch_tab`。缺哪个就按能力等价替换，**并在报告里记明替换**——不得因为 helper 名字不同而跳过场景。同理，若 `start_recording` 不存在，改用 `browser-use recordings enable` + 截图序列，并在报告中标注录制降级。

### 1.3 通用 helper 配方

以下代码在每个场景脚本开头执行一次（同一进程内可复用）。

```python
# --- 前置：启用所需 CDP 域
cdp("DOM.enable"); cdp("Accessibility.enable"); cdp("Page.enable"); cdp("Runtime.enable")

# --- 在可访问性树里找元素：role + name 精确/包含匹配
def ax_nodes(role=None, name=None, contains=None):
    out = []
    for n in cdp("Accessibility.getFullAXTree")["nodes"]:
        if n.get("ignored"):
            continue
        r = (n.get("role") or {}).get("value")
        nm = (n.get("name") or {}).get("value") or ""
        if role and r != role:
            continue
        if name is not None and nm != name:
            continue
        if contains is not None and contains not in nm:
            continue
        if not n.get("backendDOMNodeId"):
            continue
        out.append({"role": r, "name": nm, "backendNodeId": n["backendDOMNodeId"]})
    return out

# --- 点击：AX 节点 -> 取盒模型中心 -> click_at_xy
def ax_click(node):
    nid = node["backendNodeId"]
    cdp("DOM.scrollIntoViewIfNeeded", backendNodeId=nid)
    q = cdp("DOM.getBoxModel", backendNodeId=nid)["model"]["content"]
    x, y = sum(q[0::2]) / 4, sum(q[1::2]) / 4
    click_at_xy(x, y)
    return (x, y)

# --- 断言素材
def body_text():
    return js("document.body.innerText")

def url_now():
    return page_info()["url"]

# --- 控制台捕获：钩子挂在「新文档」上，导航/刷新后自动生效
CONSOLE_HOOK = r"""
window.__acc = {errors: [], warnings: []};
window.addEventListener('error', e => { window.__acc.errors.push('error: ' + (e.message || '') + ' @ ' + (e.target && e.target.src ? e.target.src : '')); }, true);
window.addEventListener('unhandledrejection', e => { window.__acc.errors.push('rejection: ' + String(e.reason)); });
['error','warn'].forEach(k => { const orig = console[k].bind(console);
  console[k] = (...a) => { window.__acc[k === 'error' ? 'errors' : 'warnings'].push(
      k + ': ' + a.map(x => { try { return String(x); } catch (_) { return '[unserializable]'; } }).join(' '));
    orig(...a); }; });
"""
cdp("Page.addScriptToEvaluateOnNewDocument", source=CONSOLE_HOOK)

def console_errors():
    import json
    return json.loads(js("JSON.stringify(window.__acc)"))["errors"]

# --- 资源来源断言（真实加载过的资源）
def cross_origin_resources(base):
    import json
    return json.loads(js(
        "JSON.stringify(performance.getEntriesByType('resource').map(e => e.name)"
        f".filter(u => !u.startsWith({base!r})).map(u => u.slice(0, 200)))"))

# --- 声明式外部引用（含 preconnect，这类不出现在 performance 里）
def external_refs():
    import json
    return json.loads(js(
        "JSON.stringify([...document.querySelectorAll('link[href],script[src],img[src],iframe[src]')]"
        ".map(e => e.href || e.src).filter(u => u && !u.startsWith(location.origin)))"))
```

要点：

- 找元素**用可访问性树，不要靠截图猜**。AX 树节点数是千级，先在 Python 侧过滤再打印
- 点击坐标必须是视口内的正值；为负或超大说明元素不在视口，先 `DOM.scrollIntoViewIfNeeded`
- 长文本用 `fill_input(selector, text)` 一次写入，**不要逐字符敲**；写完必须读回 `textarea.value.length` 与行数确认页面收到了完整值。若页面依赖 `input` 事件，补一次 `js("el.dispatchEvent(new Event('input',{bubbles:true}))")`
- 页面包含 iframe 时，坐标点击在合成层穿透，通常可直接用；AX 树缺元素时才回落 `js()` 读 DOM

### 1.4 凭据处理规约（硬约束）

| 项 | 规则 |
|---|---|
| 管理口令 | 只从环境变量读：`os.environ["ADMIN_PASSWORD"]`。**绝不 print、绝不写进命令行参数、绝不写进文档或报告** |
| 管理会话 cookie | 该 cookie 的值**就是管理口令原文**（`ADMIN_COOKIE_NAME="admin_auth"`，见 `gateway/admin.py`）。因此：不得 dump `document.cookie`、不得调用 `Network.getAllCookies`、不得打印管理请求的请求头或请求体 |
| 口令输入 | 表单字段是 `type=password`，渲染为掩码，录入过程可被录制；**不要为了确认输入而把字段改成 text** |
| 测试账号 | A1 用运行时生成的邮箱与密码（例：`ba-<epoch>@example.test` / 16 位随机串），不是秘密，可写入报告 |
| 导出文件 | B5 的「全量含凭据」导出文件读完后**立即删除**，只保留计数、字节数与脱敏档；含凭据文件的内容不得进入证据目录 |
| 证据 | 报告中出现的账号标识一律用匿名摘要（前 8 位）；不得出现完整 token、代理 URL、代理凭据 |

### 1.5 夹具需求（由建设方提供，验收方不实现）

以下夹具按需注入到验收数据库。夹具缺失时对应子场景标 BLOCKED 并写明缺失项。

| 编号 | 夹具 | 用途 |
|---|---|---|
| F1 | 一个已支付、席位已分配的测试账号（A1–A4 自然产生） | A5 / A6 / A7 / A8 / A9 |
| F2 | 一个从未购买过的账号（A1 再注册一个即可） | A11 空状态 |
| F3 | 号池 ≥3 条 Plus 账号 + ≥1 条 Pro 账号 | A2 容量、B3 列表基线 |
| F4 | 1 条处于 OPEN 的账号（`CIRCUIT_OPEN_THRESHOLD=3`：连续记录 3 次 429 类错误） | D1 / D2 |
| F5 | 1 条处于 HALF_OPEN 的账号（OPEN 到期后探针在飞） | D1 补充断言 |
| F6 | 1 个 degraded 节点（探测连续失败 `NODE_DEGRADE_THRESHOLD=3` 次） | D3 |
| F7 | 1 个已到期但仍在保留期的席位（`expires_at < now < hold_until`） | D4 |
| F8 | 1 条账号上有活跃席位绑定 | B6 删除拒绝 |
| F9 | 1 条 `pending` 状态订单 | A4 待支付态 |
| F10 | 1 条失败/已退款订单（可选） | A4 失败态 |
| F11 | 一个本机 HTTP 订阅源（`python -m http.server` 提供一份代理列表文本） | B9 订阅增量 |
| F12 | 一组指向不可达地址的代理（`127.0.0.1:1` 之类） | B10 timeout 展示 |

**夹具不得由验收 Agent 直接改数据库实现**——本轮验收测的是界面，绕过界面写库会让「界面能否完成这件事」失去证据。需要夹具的场景，若夹具未提供，按 BLOCKED 处理。

**注入机制（2026-09-15 补，实现期发现的口径缺口）**：夹具分两类，注入方式**不同**，不能混为一谈。

| 类别 | 夹具 | 能被外部脚本注入吗 | 原因与做法 |
|---|---|---|---|
| **持久态** | F1 / F2 / F3 / F7 / F8 / F9 / F10 / F11 / F12 | 可以 | 状态存在 SQLite 或配置文件里。站在**应用自己的接口**上写（`utils.store` / `utils.seed_lifecycle` / routing 配置），与界面走同一条数据路径 |
| **进程内态** | F4 / F5 / F6 | **不可以** | 熔断态、探针占用、节点三态都是**进程内**字典。外部脚本在另一个进程里改它，服务端根本看不见；直接写库也没有用——这些状态本来就不落库 |

F4 / F5 / F6 只有两条可行路径。**已选定路径 1**（进程内注入钩子），实现为
`utils/acceptance_fixtures.py`，由 `api/chat2api.py` 在启动时按需加载：

```bash
# 夹具规格（JSON）。三个 kind：circuit_open / circuit_halfopen / node_degraded
cat > /tmp/acc-fixtures.json <<'JSON'
{"fixtures": [
  {"kind": "circuit_open",   "token": "<种子账号的 token>", "times": 3},
  {"kind": "circuit_halfopen","token": "<另一个账号的 token>"},
  {"kind": "node_degraded",  "proxy_url": "socks5h://u:p@203.0.113.250:1080", "times": 3},
  {"kind": "node_degraded",  "proxy_url": "socks5h://u:p@203.0.113.251:1080",
   "times": 3, "unusable": true}
]}
JSON

PYTHON_DOTENV_DISABLED=1 APP_ENV=development ENABLE_GATEWAY=true \
FLEET_MAX_SHARED_SEEDS_PER_ACCOUNT=5 ACCEPTANCE_FIXTURES=/tmp/acc-fixtures.json ENABLE_ANTIBAN=true \
  .venv/bin/python -m uvicorn app:app --host 127.0.0.1 --port 5031
```

**两道闸门缺一不可**：`ACCEPTANCE_FIXTURES` 必须指向规格文件，且 `APP_ENV != production`。
生产环境永不注入 —— 这不是配置项，是硬编码的分支。启动日志会打印
`[acceptance] fixture applied: <kind> -> <state>`；**看不到这一行就说明夹具没生效**，
此时 D1/D2/D3 按 BLOCKED 处理，不得因为「页面上看起来对」就记为通过。

D5 可在 `circuit_open` 之后添加同 token 的 `{"kind":"admission_attempt","token":"<合成账号>"}`。
它调用真实 `guard.acquire_context` 并释放资源，计数由准入路径产生；日志记录实际拒绝类别。
B7 可添加 `{"kind":"pool_probe_latency","tokens":["<合成账号>"],"seconds":2}`，
只延迟所列账号的手动探针（0.5–5 秒），随后执行原探针，既不替换结果也不伪造计数。

**依赖 ANTBAN**：`ENABLE_ANTIBAN=true` 是前提。三个 kind 全部走算法自己的对外函数
（`handle_response_error` / `admission_gate` / `probe_all`），不绕过去改内部字段。

**路径 2（由真实上游故障自然产生）本轮不采用**：需要可控的上游故障注入，本轮没有。

#### 持久态夹具：`scripts/acceptance_seed.py`

F3 / F7 / F8 / F12 需要的是**落库的状态**（账号行、订单、席位绑定、代理条目），由建设方
提供的播种脚本注入，验收方不写库：

```bash
# 在启动服务之前跑一次。与 F4/F5/F6 不同，这批是持久态，服务重启不影响。
PYTHON_DOTENV_DISABLED=1 APP_ENV=development \
SESSION_DB_PATH=... FLEET_DB_PATH=... AUDIT_DB_PATH=... \
  .venv/bin/python scripts/acceptance_seed.py
```

它会创建：

| 夹具 | 产出 |
|---|---|
| F3 | 3 条 Plus + 1 条 Pro 号池账号（`acc-pool-*`） |
| F7 | 一个已到期但仍在保留期的席位（`acc-holding@example.test`，`holding_until > now`） |
| F8 | 一个有生效席位绑定的账号（`acc-active@example.test`） |
| F12 | 2 条指向不可达地址的代理（`127.0.0.1:1` / `:2`） |

**F1 / F2 / F10 不播种**：注册、下单和支付仍须走真实产品流程。mock 支付立即完成时，
可通过 `ACCEPTANCE_PENDING_EMAIL` 为已注册的合成用户补充 F9 待支付订单，以验证继续支付。
重复验收可指定新的 `ACCEPTANCE_PENDING_ORDER_ID=acc-ord-pending-2`；已有订单不会被重置。
`ACCEPTANCE_USER_PASSWORD` 可设置 F7/F8 的合成登录口令（至少 8 字符）；仅通过本地环境注入，
不写入验收报告。服务与播种必须使用同一套隔离数据库路径，并固定合成 `USER_SESSION_SECRET`。
从隔离运行目录启动时，将仓库加入 `PYTHONPATH`，并提供指向仓库 `version.txt` 的符号链接；
不要读取真实 `.env`，保持 `PYTHON_DOTENV_DISABLED=1`。

两道安全闸门：`APP_ENV=production` 时**拒绝运行并 exit 2**（它会创建账号与代理条目，
绝不能碰生产库）；幂等，重复运行是覆盖而不是堆积。保留期长度取自
`seed_lifecycle.retention_days`，不是脚本里写死的数字，所以策略变了 F7 仍然对。

### 1.6 验收锚点（本文固定，实现须照此命名）

设计文档规定了文案与语义，但没有逐一规定 DOM 结构与可访问名。为了让断言可执行，**本文固定以下锚点；实现侧必须满足**。锚点若与已有实现冲突，以本文为准。

| 锚点 | 固定值 | 来源 |
|---|---|---|
| 超市页组合区主按钮 | 可访问名**包含「结算」**（如「去结算」），点击进入 `/checkout` | §3.1 |
| 结算页提交按钮 | 可访问名**包含「支付」** | §3.1 |
| 支付结果页入口 | `/payment/result?order_id=<订单号>`（同时接受 `/payment/result/<订单号>`，二者任一命中即可） | §3.1 |
| 订单详情页 | `/orders/<订单号>` | §3.0 |
| 管理导航容器 | 每张管理页有且仅有一个导航容器，其 `href` 集合 ⊇ §4.0 的 11 个目的地 | §4.0 |
| 号池列表页 | `/admin/pool`（旧路径 `/admin/routing` 的处置设计未规定，不作判据） | §4.0 |
| 代理列表页 | `/admin/nodes` | §4.0 |
| 状态指示字形 | `●` `○` `◐` `■` `⊗` 是设计规定的语义字符，**出现在状态文本里是合规的**；C2 禁的是它们在**导航图标**位置的使用 | §2.3 |
| 行内操作按钮名 | 列表行操作列使用名词性可访问名：`测试` / `刷新` / `编辑` / `删除`（号池）、`测试` / `编辑` / `禁用` / `删除`（代理） | §4.2.2 / §4.3.2 |

### 1.7 已知歧义与处置

执行时遇到下列歧义，按「处置」列办理，并在报告中记录实际观察值。

| # | 歧义 | 处置 |
|---|---|---|
| 1 | 号池导入上限：§4.2.3 写「粘贴 5000 行 / 文件 4 MiB」，§5.1 写「粘贴 500 条 / 文件 2 MB」 | **不为上限数值设判据**。判据是：超限输入必须被明确拒绝并提示上限，不得静默截断。实际数值记入报告 |
| 2 | 代理列表列数：任务简报写 13 列，§4.3.2 表列 12 列 + 4 个可折叠进阶列 | 以 §4.3.2 为准：断言 **12 个必需列**；「最后使用时间」等进阶列按可折叠处理，折叠态缺失不判失败 |
| 3 | `/admin/routing` 旧路径去留 | 设计未规定，不作判据；只断言 `/admin/pool` 可用 |
| 4 | 全量含凭据导出的 step-up 形式（重输口令 / 别的形式） | 不作形式判据；判据是「必须存在一次额外的身份再验证，未通过则不能开始下载」 |
| 5 | 「全部下线」是否包含当前会话 | 只断言其他会话失效；当前会话是否被登出两种都合格 |
| 6 | 过期 JWT 的导入结果 | 不作硬判据（设计未规定）。硬判据是：过期只允许降级为警告，**不得计为格式失败** |

---

## 2. A 组 · 用户主链路

通用前置：除 A1、A12 外，A 组场景均要求处于登录态。登录态由 A1 建立，后续场景直接复用同一标签页。

---

### A1 · 注册（自建账号）

**起点** `$BASE/register`

**操作序列**

1. 找 `role=textbox` name 含「邮箱」→ `fill_input` 写入唯一邮箱 `ba-<epoch>@example.test`
2. 找 `role=textbox`（或 `textbox` 但 `type=password`）name 含「密码」→ 写入 16 位随机密码
3. 找 name 含「确认密码」的输入框 → 写入同一密码
4. 找 `role=button` name 含「注册」→ `ax_click`
5. `wait_for_load()`

**预期结果**

- 注册前：页面含 3 个可编辑字段（邮箱 / 密码 / 确认密码）
- 注册后：URL 变为 `$BASE/dashboard`（303 跳转；`REQUIRE_EMAIL_VERIFICATION=false` 时直接进 Dashboard）
- 导航区出现该邮箱（登录态已建立）
- 注册后 `/dashboard` 呈现空状态或套餐区，不出现 5xx

**失败判据**

- 提交后仍停在 `/register` 且无错误提示（静默失败）
- 提交后 URL 为 `/dashboard` 但导航区没有邮箱（会话未建立）
- 出现任何 4xx/5xx 页面
- 控制台出现 error

---

### A2 · 超市选档（12 组合 + 售罄态）

**起点** `$BASE/store`

**操作序列**

1. 找三个选择组：档次（Plus / Pro）、密度（独享 / 拼车）、时长（1 天 / 1 周 / 1 月）→ 断言各组的可选项数为 2 / 2 / 3
2. 断言组合总数为 12（页面显式给出 12 个可选组合，或 2×2×3 个选项的组合可全部被选中）
3. 对全部 12 个组合逐一：选中该组合 → 读组合价与单日成本
4. 售罄子场景（需 F3 使某档位容量为 0）：找该组合的选项 → 读其状态与文案
5. 点击一个可售组合的主按钮（可访问名含「结算」）

**预期结果**

- 12 个组合每次都能读出**非空**的组合价与单日成本
- 单日成本 ≈ 组合价 ÷ 天数（1 天 / 7 天 / 30 天），允许四舍五入误差 ≤ 0.01
- 售罄组合：控件为 `disabled` 或 `aria-disabled=true`，且其可见文本含 **「暂时售罄」**（§3.1）
- 点击可售组合的主按钮 → URL 变为 `$BASE/checkout`

**失败判据**

- 可选项数不是 2 / 2 / 3
- 任一组合的价格或单日成本为空、非数值、或与天数关系明显不符
- 容量不足的组合仍可点击并进入结算页
- 售罄组合没有「暂时售罄」字样
- 主按钮点击后 URL 未变化

---

### A3 · 下单结算

**起点** `$BASE/checkout`（从 A2 点入）

**操作序列**

1. 读订单确认区：断言可见文本含周期、天数、单价、应付、订单号
2. 读页面文本：断言含 **「一次付费，到期不自动扣费」**（§3.1）
3. 找支付方式选择控件 → 断言至少有一个可选项（演示支付 / 支付宝 / 微信支付 / Stripe 任一）
4. 选一个支付方式
5. 找主按钮（可访问名含「支付」）→ `ax_click` → `wait_for_load()`

**预期结果**

- 订单确认区五项齐全，订单号为非空字符串
- A3 补充（2026-09-16）：GET 不创建订单、不预留席位；POST 容量校验后保存同一订单号。切换周期更新金额与签名；重复提交不得重复调用支付渠道。预览过期或价格变化要求刷新，已有 pending 单经继续支付恢复原单。
- 明文出现「一次付费，到期不自动扣费」
- 金额快照：提交前后页面显示的应付金额一致（记下提交前的金额文本，提交后订单详情中为同一值）
- 提交后**必须落在 `/payment/result`**（§3.1：付款后必须有确定感的落点），且呈现为成功态；落到 `/dashboard` 即视为落点缺失（这正是 W5-A 要修的行为）

**失败判据**

- 缺少订单号，或「一次付费，到期不自动扣费」未出现
- 无任何支付方式可选
- 主按钮点击后无响应（URL 不变且无错误提示）
- 提交后进入 4xx/5xx
- 提交后直接落到 `/dashboard`（没有支付结果落点）
- 提交前后金额不一致（价格快照被改写）

---

### A4 · 支付结果页（三态 + 待支付可恢复）

**起点** A3 提交后的落点，以及 F9 提供的 pending 订单

**操作序列**

1. 成功态：直接沿用 A3 的落点，断言 URL 与内容
2. 待支付态：导航到 `$BASE/payment/result?order_id=<F9 的订单号>` → 读标题与正文与按钮
3. 失败态（若 F10 存在）：导航到 `$BASE/payment/result?order_id=<F10 的订单号>` → 读标题与正文与按钮
4. 恢复支付：在待支付态点主按钮 → 观察是否回到支付流程（URL 或状态变化）
5. 从 `/orders/<F9 的订单号>` 复用同一恢复入口

**预期结果**

| 态 | 标题必须出现 | 正文必须含 | 按钮 |
|---|---|---|---|
| 成功 | 「支付成功」 | 订单号 + 套餐 + 有效期 | 主「进入 ChatGPT」；次「查看订单」 |
| 待支付 | 「等待支付」 | 订单号 + 金额 + 剩余有效时间 | 主「继续支付」；次「取消订单」 |
| 失败 | 「支付未完成」 | 原因（有界枚举，不是上游原文）+ 订单号 | 主「重新支付」；次「联系客服」 |

- 成功态点「查看订单」→ URL 变为 `/orders/<订单号>`
- **待支付订单可恢复**：`/payment/result` 与 `/orders/{id}` 两个入口都能带出同一张待支付订单并继续支付（§3.1）
- 页面上不出现原始错误码、不出现 token、不出现账号标识

**失败判据**

- 任一态的标题或按钮文案与上表不符
- 待支付态没有显示剩余有效时间，或该时间不随时间递减
- 从 `/orders/{id}` 无法恢复待支付订单
- 页面出现原始错误码、token 串或账号摘要

---

### A5 · Dashboard 进聊天

**起点** `$BASE/dashboard`（A1 的账号，席位已分配）

**操作序列**

1. 找套餐卡：断言卡片可见文本含套餐名（形如「ChatGPT Plus · 拼车」）、状态指示（`●`）与「有效期至 <日期>」
2. 找卡片内主按钮，可访问名含「进入 ChatGPT」→ 断言其**不是** `disabled`
3. `ax_click` → `wait_for_load()`
4. 读落地页

**预期结果**

- 正常态卡片：`●` + 「有效期至 YYYY-MM-DD」+ 可用按钮
- 点击后 URL 离开 `/dashboard`，进入聊天入口（`/?token=...` 形态）
- 落地页属于两种合法落点之一：镜像页外壳，或 `/chat-unavailable`；两者都算通过
- 落地页不是 404/403/500，也不是被弹回 `/signin`

**失败判据**

- 卡片缺少状态指示或有效期
- 正常态按钮处于禁用（`disabled` / `aria-disabled=true`）
- 点击无跳转
- 跳转到 4xx/5xx，或被弹回登录页

**范围说明**：本场景只验「入口可达且不是错误页」。真实发起一轮对话需要可用上游账号与住宅代理，**不在本轮验收范围**（本轮对象是界面层）。若环境有真实账号，追加断言「对话输入框可聚焦并接受输入」；无则标 UNVERIFIED 并写明原因。

---

### A6 · 订阅详情（叠加 / 并行语义）

**起点** `$BASE/subscriptions`

**操作序列**

1. 断言页面可访问且标题区含「订阅明细」
2. 找订阅条目：断言每条含套餐名、窗口起止（两个日期）、状态
3. 同档续费叠加的条目：断言出现 **「其中含续费叠加 N 天（原到期 YYYY-MM-DD）」** 一类标注（§3.3）
4. 跨档并行的条目：断言出现 **「独立窗口」** 标注
5. 找每条的操作按钮：断言含「续费」与「申请退款」
6. 点其中一个「续费」→ 观察是否进入续费路径（超市或结算，带出该档位）

**预期结果**

- 每个订阅条目都能讲清「这个窗口从哪到哪、是不是叠加来的」
- 叠加条目与并行条目在文案上可区分（这正是本页存在的理由：wallet 的平铺列表讲不清这个语义）
- 「续费」与「申请退款」两个入口都在
- 「续费」可将用户带到续费路径（URL 变化且带出对应档位）

**失败判据**

- 页面不存在（404）
- 只有套餐名，没有窗口起止
- 叠加与并行无法区分
- 缺少「续费」或「申请退款」入口
- 点「续费」无反应

**夹具依赖**：叠加条目需要一次同档续费（可现场制造：在 A3/A4 对同档再下一单），跨档并行需要两个不同档位的订阅（F3 提供 Pro 档容量）。

---

### A7 · 订单详情

**起点** `$BASE/orders/<A3 产生的订单号>`

**操作序列**

1. 断言页面可访问，且可见文本含：订单号、套餐、金额、时间、支付方式、状态
2. 找打印/凭证入口 → 断言存在（可打印凭证，§3.3）
3. 触发打印入口（点击或按 Ctrl+P 预览），断言页面进入可打印形态
4. 断言页面含客服入口（§3.8 要求订单详情可找到客服）

**预期结果**

- 六项信息齐全，订单号与 A3 页面显示的一致
- 金额与 A3 提交前锁定的金额一致
- 存在可打印凭证的入口
- 存在客服入口

**失败判据**

- 六项信息缺任意一项
- 金额与下单时不一致
- 没有打印凭证入口
- 没有客服入口

---

### A8 · 会话管理（列表 + 逐个下线 + 全下线 + 改密踢线）

**起点** `$BASE/settings`

**操作序列**

1. 断言页面含四个区块：身份、安全、通知偏好、危险区
2. 制造第二条会话：在第二个标签页打开 `$BASE/signin` 并用同一账号登录一次
3. 回到第一个标签页刷新 `/settings`，找会话列表 → 断言行数 ≥ 2
4. 断言每行含：设备、最后活跃时间、来源 IP 归属地（§3.6）
5. 找某一行（非当前行）的「下线」按钮 → `ax_click` → 刷新
6. 在第二个标签页访问 `$BASE/dashboard` → 观察是否被弹回登录页
7. 回到第一个标签页，改密（新密码 16 位随机）→ 提交
8. 在第三个标签页（改密前登录的）访问 `$BASE/dashboard`

**预期结果**

- 四个区块齐全
- 会话列表 ≥ 2 行，每行三要素齐全
- 逐个下线后：该行消失或标记为已下线；被下线的标签页访问 `/dashboard` 被弹回 `/signin`
- 改密成功后：**其它会话强制失效**（改密前建立的标签页被弹回登录页），当前会话仍可用
- 被踢下线的标签页落在 `/signin` 且页面给出解释性文案（不是静默跳转）

**失败判据**

- 没有会话列表，或行数始终为 1（会话表未落地）
- 行内缺设备 / 最后活跃 / 归属地任一
- 点「下线」无反应，或被下线会话仍可访问 `/dashboard`
- 改密后其它会话仍然有效
- 落回登录页时没有任何解释文案

**夹具依赖**：会话列表要求 session 表已落地（W5-C）。会话不存在时本场景 BLOCKED。

---

### A9 · 通知中心

**起点** `$BASE/notifications`

**操作序列**

1. 断言页面可访问，且存在通知清单
2. 找与 A4 支付对应的事件：断言清单中存在「支付成功」类事件，且其时间不早于 A3 的提交时间
3. 断言存在未读标记，且未读标记**只有一处**（§3.7：一个未读点，不做多重强调）
4. 找分类开关 → 断言「交易 / 权益 / 服务 / 安全」四类可单独关闭
5. 对某一类关闭开关 → 断言该类条目的呈现随之变化（隐藏或标注已关闭）
6. 断言清单中不含营销内容（无「推荐」「优惠活动」类条目）

**预期结果**

- 支付成功事件存在且时间正确
- 未读点唯一
- 四类开关存在且可独立关闭
- 无营销条目

**失败判据**

- 页面不存在
- 没有与支付对应的事件（触发源未接）
- 未读标记出现多处（多重强调）
- 分类不可单独关闭
- 出现营销内容

---

### A10 · 帮助中心与服务状态页

**起点** `$BASE/help`

**操作序列**

1. 断言 `/help` 可访问，正文问答条目数在 5–8 之间（§3.8）
2. 断言页面底部有固定客服入口，且它是**站内**链接（`href` 指向 `/help`）
3. 断言 `/status` 可访问，含三部分：组件状态、事件时间线、订阅更新渠道（§3.8）
4. 在 `/help` 点一次客服入口 → 断言落在站内页面且返回 200

**预期结果**

- FAQ 条目 5–8 条
- 客服入口为站内链接（`href="/help"` 或等价站内路径）
- `/status` 三部分齐全
- 客服链接可打开，不是 404

**失败判据**

- `/help` 或 `/status` 不存在（404）
- FAQ 条目少于 5 或多于 8
- 客服入口缺失，或指向站外 / `mailto:`（已锁定「客服与通知仅站内」，外链与邮箱都是被否决的形态）
- `/status` 缺少事件时间线或订阅渠道

---

### A11 · 空状态（从未购买）

**起点** `$BASE/dashboard`（使用 F2：从未购买过的账号）

**操作序列**

1. 用 F2 账号登录（若与 A1 同账号，先注册第二个账号并用它登录）
2. 断言页面对「从未购买」给出空状态，而不是纯空白
3. 断言空状态里给出下一步：**指向超市的入口**（§3.11）
4. 点该入口 → 断言进入 `/store`
5. 导航到 `$BASE/usage` → 断言记录为空时给出说明性文案（何时会有数据），不是空白表
6. 制造一次查询失败（可选：临时断掉服务或让接口返回错误）→ 断言页面明确告知是故障而不是「没有数据」

**预期结果**

- Dashboard 空状态含引导文案 + 去超市的链接
- 链接可用，点击进入 `/store`
- `/usage` 空态有解释性文案
- 故障与空数据在文案上可区分（§3.11 三类空状态）

**失败判据**

- 页面纯空白，或只有「无数据」三个字而无下一步
- 没有去超市的入口
- `/usage` 空态是空白表
- 故障被表述为「没有数据」

---

### A12 · 会话过期保留原目标（补充场景）

**起点** 未登录状态，直接访问 `$BASE/settings`

**操作序列**

1. 先清掉登录态（在同一标签页执行登出，或等 A8 的全下线使会话失效）
2. 导航到 `$BASE/settings`（受保护页）
3. 记录跳转后的完整 URL
4. 在该页完成登录（邮箱 + 密码）
5. 观察最终落地 URL

**预期结果**

- 未登录访问受保护页 → 被重定向到 `/signin`，且跳转 URL 中**保留了原目标**（形式由实现决定，本文只断言结果）
- 登录成功后落在**原目标页**（`/settings`），而不是统一落到 `/dashboard`

**失败判据**

- 登录后落在 `/dashboard`（原目标丢失，§3.9 明确称这是最常被漏的细节）
- 未被重定向，直接渲染了受保护页内容（越权）

---

## 3. B 组 · 管理链路

通用前置：

- 管理登录态由 B1 建立，后续场景复用同一标签页
- 每个管理页都要额外跑一次 C6 的控制台检查（见 C6）
- **任何管理页出现 404 都是 FAIL**：`/admin`、`/admin/pool`、`/admin/nodes`、`/admin/antiban`、`/admin/capacity`、`/admin/config` 是 `INTERFACE_DESIGN.md` §4.0 规定的目标态页面，不存在即未完成

---

### B1 · 管理登录

**起点** `$BASE/admin/login`

**操作序列**

1. 断言页面含一个 `type=password` 的输入框（name=`password`）与一个提交按钮
2. 断言页面上**没有**人机校验控件（本环境未配置 Turnstile）
3. 从环境变量取口令写入口令框（见 §1.4，绝不打印）
4. 提交 → `wait_for_load()`
5. 记录落地 URL
6. 导航到 `$BASE/admin/pool` → 断言可访问

**预期结果**

- 提交后落地 `$BASE/admin`（§4.0 的系统总览）
- `/admin/pool` 可访问（登录态生效）
- 落地页是统一 layout（见 C5），不是裸 Tailwind 页面

**失败判据**

- 口令正确但被拒（返回 401 / 停在登录页）
- 落地不是 `/admin`
- 落地是 4xx/5xx
- 登录后访问 `/admin/pool` 仍被弹回登录页

---

### B2 · 系统总览

**起点** `$BASE/admin`

**操作序列**

1. 断言四组计数区存在：账号 / 节点 / 席位 / 请求
2. 逐组读可见文本
3. 找告警区 → 断言存在「需要立即处理」的呈现方式（有告警时显示具体条目）
4. 断言三块看板存在：实时吞吐、拒绝原因分布、近期事件
5. 断言近期事件流最多 20 条
6. 读一次页面 → 等 30 秒 → 再读一次 (可选，验证不是静态页)

**预期结果**

- 账号行含「正常 / 退避中 / 挑战 / 死号」四类计数（§4.1）
- 节点行含「健康 / 降级 / 不可用」三类计数
- 席位行含「已售 x/y」与「空置」计数，且 x ≤ y
- 请求行含通过率与拒绝率，二者之和约等于 100%（允许 ±0.5 的四舍五入误差），且标注时间窗
- 告警区存在（无告警时显示「无告警」类文案）
- 三块看板都存在，事件流条目 ≤ 20

**失败判据**

- 任一组计数缺失
- 席位 x > y（口径错误）
- 通过率与拒绝率之和明显偏离 100%
- 三块看板缺任意一块
- 页面数据全部为 0 且无任何说明（在 F3/F4 已注入数据的库上）

---

### B3 · 号池列表

**起点** `$BASE/admin/pool`

**操作序列**

1. 读表头集合（归一化：去空白与「/」「·」后比较）
2. 断言必需列齐全：账号、档位、凭据形态、熔断状态、退避剩余、席位数、当前节点、分组、标签、最近错误、最后验证、操作（§4.2.2）
3. 断言脱敏：全部单元格文本不得匹配 `eyJ` / `sess-` / `rt_` / `sk-` / `Bearer ` / 长度 ≥ 32 的十六进制串
4. 断言筛选项存在：档位、熔断状态、退避级别、分组、标签、启用状态、是否有绑定席位（共 7 类控件）
5. 选「熔断状态 = OPEN」→ 断言结果集非空（F4 提供）且每行熔断列含 `OPEN`
6. 清空筛选 → 用行内「编辑」给某条账号设置唯一备注与分组（形如 `ba-remark-<epoch>` / `ba-group-<epoch>`）→ 保存
7. 在搜索框输入该备注 → 断言结果含该行（**验证搜索范围含备注，不只搜名字**）
8. 在搜索框输入该分组名 → 断言结果含该行
9. 在搜索框输入 `plus` → 断言结果非空且每行档位为 Plus
10. 点「最后验证」列头排序 → 断言行序变化；再点一次 → 断言反向
11. 切换分页大小为 20 / 50 / 100 → 断言每页行数 ≤ 所选项，且总数文本不变
12. 找列显隐控件 → 关掉一列 → 断言该列头消失；读 `localStorage` 断言存在带版本号的键（形如 `pool-hidden-columns` 与配套 `-version`）
13. 找全选控件 → 断言存在两级：本页全选 / 全选筛选结果
14. 勾选若干行 → 改变筛选条件 → 断言已选数量归零（筛选一变即清空选择）
15. 切换自动刷新档位 5/10/15/30s → 断言控件可切换（静默窗断言见下）

**预期结果**

- 12 个必需列齐全（分组 / 标签允许合并为一列，归一化后匹配即算通过）
- 无任何明文凭据泄漏
- 7 类筛选控件齐全，筛选结果与条件一致
- 搜索命中备注、分组与档位
- 排序可切换且方向正确
- 分页档位为 20 / 50 / 100，切档不改总数
- 列显隐可用且持久化键带版本号
- 两级全选存在；筛选变化清空选择
- 自动刷新档位存在

**失败判据**

- 缺任一必需列
- 出现明文凭据（这是硬性安全判据）
- 搜索只命中名字（输入备注搜不到）
- 筛选或搜索变化后仍保留跨条件的选中项
- 点列头排序无反应
- 缺任一筛选控件

**软断言（不判失败，需记录）**：自动刷新命中 `304`、行内操作后 15 秒静默窗。判据实现方式：用 `performance.getEntriesByType('resource')` 的 `responseStatus` 与时间戳统计，读不到就标 UNVERIFIED。

---

### B4 · 号池导入（解析 → 预览 → 确认 → 结果计数 + 失败清单）

**起点** `$BASE/admin/pool` → 导入入口

**夹具**：样本由下面的片段现场生成，不依赖外部账号。

```bash
mkdir -p /tmp/ba && /Users/Zhuanz/chat-mirror/.venv/bin/python - <<'PY'
import base64, json, time
def b64u(b): return base64.urlsafe_b64encode(b).rstrip(b'=').decode()
def jwt(payload):
    h = {"alg": "RS256", "typ": "JWT"}
    return ".".join([b64u(json.dumps(h, separators=(',', ':')).encode()),
                     b64u(json.dumps(payload, separators=(',', ':')).encode()),
                     b64u(b"acceptance-signature")])
exp = int(time.time()) + 7200
auth = lambda uid: {"chatgpt_account_id": "acc-ba-0001", "chatgpt_user_id": uid, "user_id": uid}
j1 = jwt({"email": "ba-a@example.test", "plan_type": "plus",
          "https://api.openai.com/auth": auth("user-ba-0001"), "exp": exp})
j2 = jwt({"email": "ba-b@example.test", "plan_type": "plus",
          "https://api.openai.com/auth": auth("user-ba-0002"), "exp": exp})
rt = "rt_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0U1v2W3x4Y5z6a7B8C9"  # 61 字符，够 RefreshToken 阈值
lines = [
    "# 这是注释行，必须被跳过", "",
    j1,                                                     # 1 裸 JWT（含 email/档位/账号标识）
    "sess-ba-session-token-0001",                            # 2 Session Token
    rt,                                                      # 3 Refresh Token
    json.dumps({"access_token": j2}, ensure_ascii=False),    # 4 单对象 JSON，字段名变体
    json.dumps([{"tokens": {"access_token": "sess-ba-nested-0002"}}]),  # 5 数组 + 嵌套展平
    '{"access_token": "sess-ba-jsonl-0003"}\n{"access_token": "sess-ba-jsonl-0004"}',  # 6 JSONL
    "  sess-ba-spaces-0005  ",                               # 7 首尾空格
    "sess-ba-crlf-0006\r",                                   # 8 CRLF
    j1,                                                      # 9 与第 3 行重复（去重）
    "这不是一个凭据 %%%",                                      # 10 无法识别
]
open("/tmp/ba/pool-import-sample.txt", "w", encoding="utf-8").write("\n".join(lines) + "\n")
print("written", len(lines), "lines")
PY
```

**操作序列**

1. 打开导入入口，断言三种方式都在：粘贴文本 / 上传文件 / 采集器导入（§4.2.3）
2. 把 `/tmp/ba/pool-import-sample.txt` 的内容用 `fill_input` 一次写入粘贴框 → 读回 `value.length` 与行数确认完整
3. 触发「解析 / 预览」
4. **在预览态验证未写入**：另开一个标签页打开号池列表，记录当前账号总数 N0；回到导入标签页，断言列表总数仍是 N0（预览不落库）
5. 读预览分桶：断言四类桶齐全（SessionToken / RefreshToken / AccessToken / 无法识别），并记录各自计数
6. 断言预览中存在**逐条结果**，每条含行号与判定
7. 点「确认导入」→ `wait_for_load()`
8. 读结果报告：断言四类计数齐全（新增 / 跳过重复 / 格式失败 / 已存在但有差异）
9. 断言存在失败清单下载入口 → 下载 → 读文件断言含**行号 + 原文 + 失败原因**三要素
10. 回号池列表核对：账号总数 = N0 + 新增数
11. **去重守卫**：第 12 行与第 3 行是同一 token → 断言只产生 1 个账号；**冲突守卫**：第 6 行与第 3 行同 `chatgpt_account_id` 但 `user_id` 不同 → 断言产生 **2 个独立账号**，不是 1 个
12. **幂等**：对同一批再次提交 → 断言账号总数不变（第二次 `created=0`）
13. **草稿保护**：重新粘贴样本进入预览态 → 清掉会话 cookie（或让服务端返回 401）→ 断言页面提示文案含 **「密钥不会写入 URL 或日志」**，且 `sessionStorage` 中存在草稿键

样本的逐行预期（按文件行号，注释行与空行不计入）：

| 行 | 内容 | 预期 |
|---|---|---|
| 1–2 | 注释行、空行 | 跳过，不计入失败 |
| 3 | 裸 JWT（含 email / 档位 / 账号标识） | 新增账号 A |
| 4 | `sess-` Session Token | 新增 |
| 5 | `rt_` Refresh Token（61 字符） | 新增 |
| 6 | 单对象 JSON，字段名变体（`access_token`） | 新增账号 B（与第 3 行同 account 不同 user，**不得合并**） |
| 7 | 数组 + 嵌套展平 | 新增（展平后取出内层 token） |
| 8–9 | JSONL 两行 | 新增 2 条 |
| 10 | 首尾空格 | 新增（剥离后） |
| 11 | CRLF | 新增（归一化后） |
| 12 | 与第 3 行同 token | 跳过重复 |
| 13 | 无法识别的文本 | 格式失败 |

有效行（非空非注释）= 11：新增 9 / 跳过重复 1 / 格式失败 1 / 已存在但有差异 0。断言 `created + updated + skipped + failed == 11`。

**预期结果**

- 三种入口齐全
- 预览阶段不写库（步骤 4 为硬判据）
- 逐条结果而非整批成败（§4.2.3）
- 四类计数之和等于有效输入行数；注释行与空行不计入失败
- 失败清单可下载且三要素齐全
- 重复 token 不新建；`account:` 键冲突守卫生效（Team workspace 两个成员不被并成一个号）
- 重复提交不产生新账号
- 401 时草稿保留且文案正确

**失败判据**

- 预览即写库
- 只有整批成功/失败，没有逐条结果
- 四类计数缺失或与输入不符
- 失败清单不可下载，或缺行号/原文/原因
- 第 3 行与第 9 行产生两个账号（去重失效）
- 第 4 行与第 6 行被并成一个账号（冲突守卫缺失）
- 重复提交产生重复账号（幂等失效）
- 401 后草稿丢失

---

### B5 · 号池导出（三档 + 二次确认）

**起点** `$BASE/admin/pool` → 导出入口

**操作序列**

1. 打开导出 → 断言三档可选：全量含凭据 / 全量脱敏 / 当前筛选结果（§4.2.4）
2. 断言格式可选 CSV / JSON
3. 选「全量脱敏」→ 下载 → 读文件
4. 选「当前筛选结果」（先用一个筛选条件）→ 下载 → 断言结果只含筛选命中的行
5. 选「全量含凭据」→ 进入确认流程：
   a. 断言出现**额外的身份再验证**（step-up），未通过时不能开始下载
   b. 通过后再断言出现确认弹窗，文案含 **「导出的数据包含账号敏感信息，请妥善保存」**
   c. 断言存在「是否包含关联的代理配置」勾选项
   d. 断言提交前需要**输入式强确认**（输入数量或名称），输入不匹配时提交按钮不可用
6. 下载含凭据档 → 核对内容后**立即删除该文件**（见 §1.4）
7. 打开 `/admin/audit` → 断言出现导出审计记录（动作 / 匿名主体 / 数量 / 范围 / 是否含凭据）

**预期结果**

- 三档 + 两种格式齐全
- 脱敏档不含任何真实凭据（不含 `eyJ` / `sess-` / `rt_` 明文）
- 筛选档只含筛选结果
- 含凭据档必须经过 step-up + 风险文案 + 输入式强确认三道
- 审计落库

**失败判据**

- 缺档位或格式
- 脱敏档里出现明文凭据（硬性）
- 含凭据档没有 step-up，或没有风险文案，或没有输入式强确认
- 输入不匹配时仍可提交
- 审计表没有记录
- 筛选档包含筛选外的行

---

### B6 · 号池批量（影响面 + 输入式强确认 + 进度 + 刷新不丢）

**起点** `$BASE/admin/pool`

**操作序列**

1. 勾选 ≥2 条账号 → 找批量操作入口 → 断言批量项含：批量删除 / 批量改分组 /（若有）批量刷新
2. 选「批量删除」→ 读对话框：
   a. 断言出现影响面提示（将影响 N 个账号；对 F8 那条断言提示里出现「活跃席位」与席位数）
   b. 断言提交按钮在未输入确认内容前为禁用
   c. 输入错误的数量 → 断言仍不可提交
   d. 输入正确的数量 → 断言可提交
3. **有活跃席位默认拒绝**：对 F8 那条账号执行单条删除 → 断言被拒绝并给出原因（含活跃席位或席位数的说明）
4. **软删回收站**：删除一条无席位的账号 → 断言它出现在「回收站」视图，且标注保留 7 天与到期时间
5. **进度与不丢**：对较多的行发起批量删除 → 断言出现进度（进度条 / 已完成计数 / 任务条目）
6. 在任务运行中**刷新页面** → 断言任务仍在且结果最终可见（长任务落服务端，§5.6）
7. 断言任务可取消：对另一个批量任务点「取消」→ 断言任务状态变为已取消，已完成部分保留
8. **按筛选批量**：选「全选筛选结果」→ 提交一个批量操作 → 断言请求不是把全部 id 传到前端再传回（记录请求体大小与形态；软断言）

**预期结果**

- 批量入口与三项能力齐全
- 影响面提示存在，且含活跃席位数字
- 输入式强确认：不输入或输入错误都不能提交
- 有活跃席位的账号默认拒绝删除，并说明原因
- 软删且明确告知回收站位置与保留期（不是「删除不可恢复」的假承诺）
- 进度可见、刷新不丢、可取消
- 支持按筛选批量

**失败判据**

- 批量删除只有红色弹窗，没有输入式强确认（§4.2.5 明确要求强于此）
- 影响面提示缺失
- 有活跃席位仍被删除成功
- 删除后没有任何回收站入口，且文案声称不可恢复
- 刷新后任务与结果丢失
- 取消无效

---

### B7 · 号池测试（SSE 流式 + 三态）

**起点** `$BASE/admin/pool` → 某行「测试」

**操作序列**

1. 对一条账号点「测试」→ 断言出现终端风输出区与复制按钮（§4.2.6）
2. 观察输出区：在测试进行中多次读 `innerText` → 断言文本**逐步增长**（流式，不是一次性吐出）
3. 等待结束 → 断言最终状态属于三态之一：`passed` / `failed` / `inconclusive`
4. 断言输出区不出现上游原文回显，失败原因是有界枚举
5. 点复制按钮 → 断言剪贴板或按钮状态变化（复制成功的反馈）
6. 对 ≥3 条账号发起**批量测试** → 断言：排队执行、进度可见、**可取消**、**刷新页面不丢结果**
7. 断言批量测试存在服务端并发上限的可见证据（排队状态或并发数字；软断言）

**预期结果**

- 输出区流式增长
- 终态 ∈ {passed, failed, inconclusive}
- 失败原因是有界枚举（不出现上游报错原文）
- 复制按钮可用
- 批量测试排队 + 进度 + 可取消 + 刷新不丢
- 结果保留条数有上限（默认 50 的滑动窗口；若界面可见条数超过上限即失败）

**失败判据**

- 输出一次性出现（不是流式）
- 终态不在这三态内
- 回显上游原文或原始错误码
- 批量测试刷新后结果丢失
- 批量测试不可取消
- 并发无上限（一次性扇出全部请求）
- 单条测试因账号被限流而无法触发（§4.2.6 的死锁，手动测试须走专用令牌旁路）—— 观察点：被限流的账号点「测试」后应能跑起来，而不是立刻被生产调度资格拦掉

**夹具依赖**：`inconclusive` 分支需要上游超时或限流。若环境无法注入，浏览器层只断言三态标签体系存在与终态 ∈ 三态，`inconclusive` 的判定本身交给 pytest 层，并标注 UNVERIFIED。

---

### B8 · 代理列表（12 列 + 绑定数筛选 + timeout 展示）

**起点** `$BASE/admin/nodes`

**操作序列**

1. 读表头（归一化后）→ 断言必需列齐全：ID、别名、类型、协议、入口、国家、状态、延迟、成功率、绑定账号数、最后检测、操作（§4.3.2）
2. 断言进阶列（最后使用时间 / 检测次数 / 备注 / 供应商）以可折叠形式存在（折叠态缺失不判失败，见 §1.7 第 2 条）
3. 断言「绑定账号数」列**可筛选**，且筛选项里含「绑定数为 0」
4. 用 F12 的不可达代理做一次测速 → 断言延迟列显示 **`timeout`**，**不是 0 也不是空白**（§4.3.4 硬要求）
5. 断言可排序：延迟、成功率、绑定数、最后检测时间四个列头可点，点击后行序变化
6. 断言状态列取值 ∈ {healthy, degraded, unusable, disabled}，且人工停用（disabled）与上游不可用（unusable）可区分
7. 断言凭据默认打码（`user:••••` 形态），点「显示」才展开

**预期结果**

- 12 个必需列齐全
- 绑定账号数可筛选（含 0）
- 失败延迟显示 `timeout`
- 四列可排序
- 四种状态可区分；disabled 与 unavailable 不合并
- 凭据默认打码

**失败判据**

- 缺必需列，或没有「绑定账号数」列
- 绑定数不能筛选
- 失败显示 0 或空白
- 排序无效
- 凭据默认明文显示
- `disabled` 与 `unusable` 在界面上无法区分

---

### B9 · 代理导入（容错格式 + 四类计数 + 订阅增量）

**起点** `$BASE/admin/nodes` → 导入入口

**粘贴样本（逐行）**

```
socks5://ba_user:ba_pass@10.0.0.1:1080
http://10.0.0.2:8080:ba_user:ba_pass
10.0.0.3:8000
10.0.0.4:8000:ba_user:ba_pass
[2001:db8::1]:8000:ba_user:ba_pass
2001:db8::2:8000
http://ba_user:ba_pass@10.0.0.5:3128 {香港-住宅}
http：//ba_user：ba_pass@10.0.0.6：8080
  http://ba_user:ba_pass@10.0.0.7:3128
socks5://ba_user:ba_pass@10.0.0.1:1080
```

**操作序列**

1. 断言三种导入方式：粘贴 / 上传文件（CSV；Excel 先另存为 CSV）/ 订阅 URL（§4.3.3）
2. 断言页面顶部有「默认协议」选择（无协议头的行按它补齐）
3. 粘贴上述样本 → 解析 → 断言出现预览与逐条结果
4. 读结果：断言四类计数齐全（新增 / 跳过重复 / 格式失败 / 已存在但有差异）
5. 断言 IPv6 未加方括号的那行（`2001:db8::2:8000`）进入**格式失败**，且原因提示了正确写法 `[host]:port`
6. 断言全角冒号行（第 8 行）被归一化后**导入成功**，不是失败
7. 断言行尾 `{香港-住宅}` 被解析为备注字段（在该行详情里可见）
8. 断言第 10 行（与第 1 行同 scheme/host/port/username）被计入**跳过重复**（去重键 `(scheme, host, port, username)`）
9. 断言存在失败清单下载入口 → 下载 → 断言含行号 + 原文 + 原因
10. **订阅增量**（需 F11）：在订阅 URL 填入本机 HTTP 源 → 点「立即拉取」→ 断言产出差异报告 **「新增 X / 移除 Y / 变更 Z」**
11. 让订阅源移除一条仍有绑定账号的节点 → 再次拉取 → 断言该节点进入**「待处理」**列表，而不是被静默删除

**预期结果**

- 三种导入方式齐全
- 默认协议选择存在
- 四类计数齐全且与样本一致（预期：多行成功、1 行格式失败、1 行重复、1 行去重命中）
- IPv6 无方括号 → 失败并提示正确写法
- 全角冒号被容错
- 行尾备注被解析
- 失败清单三要素齐全
- 订阅增量产出差异报告，且被移除的仍有绑定的节点进入待处理

**失败判据**

- 缺导入方式或缺默认协议选择
- 全角冒号行被判失败（容错缺失）
- IPv6 无方括号未报错
- 行尾备注丢失或混进主机名
- 重复行被新建
- 失败清单不可下载
- 订阅拉取静默覆盖，无差异报告
- 有绑定的节点被静默删除

---

### B10 · 代理测速（排队 + 进度 + 刷新不丢 + timeout）

**起点** `$BASE/admin/nodes`

**操作序列**

1. 对 F12 的一条代理点「测试」→ 断言立即执行并展示延迟或 `timeout`
2. 勾选 ≥5 条（含不可达的 F12）→ 发起批量测速
3. 断言：排队可见（排队数 / 进行数）、进度可见
4. 断言可取消：点「取消」→ 任务状态变为已取消
5. 重新发起批量测速 → 在运行中**刷新页面** → 断言任务与进度仍在，且最终结果可见（服务端任务）
6. 断言可重测：对已完成的一条再点「测试」→ 断言可再次执行
7. 断言失败项显示 `timeout`（不是 0 / 空白）
8. 断言存在定时测速的证据（设置项或最近一次自动检测时间；软断言）

**预期结果**

- 单条测速立即执行
- 批量测速：排队 + 进度 + 可取消 + 刷新不丢 + 可重测
- 失败显示 `timeout`
- 定时测速配置或时间戳可见

**失败判据**

- 批量测速是纯前端扇出（刷新即丢）
- 不可取消
- 刷新后进度与结果全部丢失
- 失败显示 0 或空白

---

### B11 · 迁移记录与换绑影响面

**起点** `$BASE/admin/nodes` → 迁移记录；以及换绑入口

**操作序列**

1. 打开迁移记录（`/admin/nodes/migrations` 或列表页内的迁移记录区块）
2. 断言记录表存在，且列含：谁（匿名主体）、何时、哪些账号、从哪到哪、原因（§4.3.5）
3. 断言时间倒序（或可排序）
4. 对一条有绑定账号的代理发起**批量换绑** → 断言先出现**影响面预览**：将解绑 N 个账号、目标节点将承载 K 个账号
5. 断言预览中的 N 与实际绑定数一致
6. 断言存在「最短停留时间内不得二次迁移」的保护（对刚迁移过的账号立即再迁移 → 被拒或提示等待）

**预期结果**

- 迁移记录表五要素齐全
- 换绑前有影响面预览，数字正确
- 最短停留时间保护生效

**失败判据**

- 没有迁移记录表（§4.3.5 称这是今天完全缺失的观测面）
- 记录缺要素
- 换绑直接执行、没有预览
- 预览数字与实际不符
- 无最短停留保护

---

### B12 · 访问保护

**起点** `$BASE/admin/antiban`

**操作序列**

1. 断言块 1「熔断状态」存在：CLOSED / OPEN / HALF_OPEN 三态分布 + 计数
2. 断言块 1 有「当前 OPEN」明细列表，每条含：匿名摘要、剩余时间、level、原因
3. 断言块 2「请求分析」存在：通过率 / 拒绝率趋势
4. 断言块 2 含拒绝原因分解：`cooldown` / `concurrency` / `bucket_degraded` / `bucket_dead` / `no_healthy_bucket` / `account_dead` / `unclassified`
   （判据以 `utils/antiban/guard.py` 的 `BOUNDED_DENIAL_REASONS` 为准——那是有界词表本身，文档不另抄一份）
5. 断言块 2 含 **`Retry-After` 来源占比：上游值 vs 梯度值**
6. 断言块 3「429 归因分布」存在：`account` / `node` 两个维度的计数，且 `endpoint` 维度显示为**不可用并写明原因**
7. 断言块 3 含 challenge 事件计数：arkose / turnstile / pow
8. 断言自动刷新间隔为 10s：读一次 → 等 12s → 读一次，断言数据时间戳或刷新标记变化
9. **跨页一致性**：把块 1 的 OPEN 计数与 B3 步骤 5 的 OPEN 筛选结果条数比对

**预期结果**

- 三块看板齐全，各子项齐全
- OPEN 计数与号池列表筛选结果一致
- 10s 刷新生效

**失败判据**

- 缺任一块
- 缺 Retry-After 来源占比（§4.4 称这是调参的主要依据）
- 缺 429 归因（account / node）或缺 challenge 分解
- 两侧 OPEN 计数不一致
- 页面不刷新（静态快照）
- 缺词表内的某个拒绝原因（零填充要求：没出现过的原因也要占一行）

**两处口径修订（2026-09-15）**：本场景原先写死 `node_open` 与 429 的 `endpoint` 三维，
与实现词表不符 —— `node_open` 从来不存在（节点一侧是 `bucket_degraded` / `bucket_dead` /
`no_healthy_bucket`），而 `endpoint` 是 `utils/antiban/metrics.py` **刻意不占位**的：
本轮的 `classify_429` 不产该作用域（见 `ALGORITHM_ANTIBAN.md` §7 的阶段二说明）。
按「设计文档没规定就不许发明」的原则，页面把 `endpoint` 如实标成不可用并写明原因，
判据也随之改写 —— 而不是逼实现去产出两个不存在的维度。

---

### B13 · 容量规划

**起点** `$BASE/admin/capacity`

**操作序列**

1. 断言容量矩阵存在且是**档位 × 密度**（Plus/Pro × 独享/拼车），每格显示「已用/容量」
2. 断言售罄预警区存在（某组合无空位时给出提示）
3. 断言采购建议区存在（按售出速率给出缺货时间预估）
4. 断言容量拒绝记录区存在，最多 50 条，列含时间 / 档位 / 密度 / 拒绝原因
5. **跨页一致性（关键）**：找出容量为满的组合 → 打开 `/store` → 断言该组合正是「暂时售罄」置灰态（§4.5：容量判定与下单校验共用同一判据函数，本页只做展示）

**预期结果**

- 矩阵、预警、建议、拒绝记录四部分齐全
- 拒绝记录 ≤ 50 条
- 容量满载的组合在超市页确实是售罄态（跨页同一口径的可见证据）

**失败判据**

- 缺任一部分
- 容量满但超市页仍可下单（两套口径）
- 超市页售罄但容量页显示有空位

---

### B14 · 参数配置（二次确认 + 审计）

**起点** `$BASE/admin/config`

**操作序列**

1. 断言参数按分组展示，每组含参数名、当前值、说明
2. 断言包含本轮的算法参数（抽查 3 个：`CIRCUIT_OPEN_THRESHOLD`、`NODE_PROBE_INTERVAL_S`、`retention_days_max` 或它们的界面化名称）
3. 修改一个可改参数 → 断言出现二次确认，且展示 **「当前值 → 新值」** 对比
4. 在确认前取消 → 断言值未变
5. 再次修改并确认 → 断言新值生效（列表里的当前值已更新）
6. 断言密钥类配置不在此页（页面不得出现 `epay_key` / `stripe_secret_key` 等密钥字段，§4.9 边界）
7. 打开 `/admin/audit` → 断言出现该参数修改的审计记录（键 / 旧值 / 新值 / 时间）
8. 尝试改白名单外的参数（若界面可表达）→ 断言被拒绝

**预期结果**

- 分组 + 当前值 + 说明齐全
- 二次确认含「当前值 → 新值」
- 取消不生效，确认生效
- 密钥字段不出现
- 审计落库且四要素齐全

**失败判据**

- 修改无二次确认，或确认框不显示新旧对比
- 取消后值仍被改
- 页面出现密钥类字段
- 审计无记录
- 白名单外参数可改

---

## 4. C 组 · 视觉与工程约束

C 组不是逐页手工检查，而是**一次脚本化扫描**：遍历采样页面集合，每页跑同一组断言。页面集合（共 31 个）：

```
公开/认证   /landing /register /signin /forgot-password /reset-password /verify-email
用户登录态  /dashboard /store /checkout /subscriptions /wallet /usage /settings
            /notifications /help /status /orders/<实际订单号>
管理        /admin/login /admin /admin/pool /admin/nodes /admin/antiban /admin/capacity
            /admin/users /admin/orders /admin/payments /admin/logs /admin/audit /admin/config
错误页      /chat-unavailable  /ba-404-not-exist
```

**范围声明**：C3（零外部 CDN）与 C6（无控制台 error）**不覆盖聊天镜像页**（`/?token=...` 按设计反代上游页面，其资源来自上游）。其余 C 项对全部 31 个页面生效。

---

### C1 · 无紫渐变

**起点** 采样集合逐页

**操作序列**

1. 每页执行下面的检测（IIFE 返回 JSON）：

```javascript
(() => {
  const HIT = [];
  const isPurple = (r, g, b) => (b - Math.max(r, g) >= 24) && b >= 96 &&
                                (Math.max(r, g, b) - Math.min(r, g, b) >= 40);
  const parse = (s) => { const m = s.match(/rgba?\(([^)]+)\)/); if (!m) return null;
    const p = m[1].split(',').map(x => parseFloat(x)); return p.length >= 3 ? p : null; };
  for (const el of document.querySelectorAll('*')) {
    const cs = getComputedStyle(el);
    for (const prop of ['color', 'backgroundColor', 'borderTopColor', 'borderLeftColor', 'outlineColor']) {
      const c = parse(cs[prop]);
      if (c && isPurple(c[0], c[1], c[2])) HIT.push([el.tagName, prop, cs[prop]]);
    }
    const bi = cs.backgroundImage;
    if (bi && bi !== 'none' && bi.includes('gradient(')) {
      HIT.push([el.tagName, 'backgroundImage', bi.slice(0, 160)]);
    }
  }
  const cssText = [...document.querySelectorAll('style')].map(s => s.textContent).join('\n');
  const grad = (cssText.match(/gradient\([^)]*\)/g) || []).slice(0, 20);
  return JSON.stringify({ purple: HIT.slice(0, 40), gradientsInCss: grad });
})()
```

2. 断言 `purple` 为空数组
3. 断言 `gradientsInCss` 为空（§2.2 的审美反模式里，渐变整体属于禁用项）

**预期结果**：每个采样页面的 `purple` 与 `gradientsInCss` 都为空。

**失败判据**

- 任一页面出现紫色系颜色（紫渐变、紫色按钮、紫色文字）
- 任一页面存在 `gradient(` 背景
- 已知历史违例页：`/login`（已决定移除，§3.13）、`/tokens`、`/admin/orders`、`/admin/pool` 旧实现（`account_proxy_bindings.html`）——这些页面若仍在线且命中，同样判 FAIL

---

### C2 · 导航图标是 SVG，不是字符

**起点** 采样集合中的全部**有导航的页面**

**操作序列**

1. 定位导航容器（用户侧为页面顶部 `nav`；管理侧为左侧导航条，见 §1.6 的锚点）
2. 提取导航容器的 `innerText` 与其中的图标元素：

```javascript
(() => {
  const cands = [...document.querySelectorAll('nav, aside, [data-admin-nav]')];
  const nav = cands.sort((a, b) =>
    b.querySelectorAll('a[href], button').length - a.querySelectorAll('a[href], button').length)[0];
  if (!nav) return JSON.stringify({ found: false });
  const banned = ['⌂', '▣', '⇅', '⇄', '◎', '¥', '☷'];
  const svgs = nav.querySelectorAll('svg');
  const itemCount = nav.querySelectorAll('a[href], button').length;
  return JSON.stringify({
    found: true,
    text: nav.innerText,
    bannedHits: banned.filter(c => nav.innerText.includes(c)),
    svgCount: svgs.length,
    itemCount,
    svgWithoutViewBox: [...svgs].filter(s => !s.getAttribute('viewBox')).length,
    imgIcons: nav.querySelectorAll('img').length
  });
})()
```

3. 断言 `bannedHits` 为空 —— **两侧导航都适用**，这是本项的核心不变量
4. 断言 `svgWithoutViewBox == 0`（凡有图标，必是矢量、可缩放）
5. 断言 `imgIcons == 0`（不得用位图冒充图标）
6. **仅管理侧导航**断言 `svgCount >= itemCount`（每个可点击导航项都有自己的内联 SVG）

**预期结果**：两侧导航都不出现字符图标；管理侧导航每项都有内联 SVG 图标。

**失败判据**

- 导航文本里出现 `⌂ ▣ ⇅ ⇄ ◎ ¥ ☷` 中任意一个（两侧）
- 管理侧导航项数量多于 SVG 数量（有项没有图标）
- 存在无 `viewBox` 的 SVG，或用 `<img>` / emoji 当图标

**范围澄清（2026-09-15 修订）**：`●` `○` `◐` `■` `⊗` 是 §2.3 规定的**状态语义字符**，
出现在状态文本里是合规的，不构成失败。C2 只针对导航图标位置。

**为什么 `svgCount >= itemCount` 只约束管理侧**：`INTERFACE_DESIGN.md` §4（第 384 行）
「导航：左侧固定导航条……图标一律内联 SVG」这条写在**管理界面**规格里；§2.2 把
「管理后台导航用 `⌂ ▣ ⇅ ⇄ ◎ ¥ ☷` 字符当图标」列为反模式，指的也是管理侧。用户侧导航
规格里没有要求图标，且 Swiss 黑白方向下 8 项纯文字导航是刻意的排版选择。原条款把管理侧
的要求套到了两侧，会在用户侧导航上产生一个永远失败的断言 —— 而**为了让它通过去给用户
导航加 8 个图标，是让产品去迁就一条写宽了的判据**。核心不变量（不得用字符当图标）两侧都保留。

---

### C3 · 关键路径零外部 CDN

**起点** 采样集合（不含聊天镜像页）

**操作序列**

1. 每页导航完成后执行两条检测：

```javascript
// (a) 实际加载过的跨源资源
JSON.stringify(performance.getEntriesByType('resource').map(e => e.name)
  .filter(u => !u.startsWith(location.origin)).map(u => u.slice(0, 200)))

// (b) 声明式外部引用（preconnect / dns-prefetch 不出现在 performance 里）
JSON.stringify([...document.querySelectorAll('link[href],script[src],img[src],iframe[src]')]
  .map(e => e.href || e.src).filter(u => u && !u.startsWith(location.origin)))
```

2. 断言两者都为空
3. 额外断言：`document.querySelectorAll('script[src*="tailwind"], link[href*="fonts.googleapis"], link[href*="fonts.gstatic"], script[src*="jsdelivr"], script[src*="unpkg"], script[src*="cdnjs"]').length == 0`

**预期结果**：所有采样页面的跨源资源与声明式外链均为空。

**失败判据**

- 任一页面加载了外部资源（Tailwind Play CDN / Chart.js / Google Fonts / 任何 CDN）
- 存在指向外部主机的 `preconnect` / `dns-prefetch`
- 页面在离线环境（断网）下样式或图表失效

**补充**：本项与 C6 相关——外部资源拉取失败会在控制台留下错误。两项同时通过才算真正解耦。

---

### C4 · 全页面同一主题

**起点** 采样集合

**操作序列**

1. 每页读取主题指纹：

```javascript
(() => {
  const cs = getComputedStyle(document.body);
  const h = document.querySelector('h1, h2');
  const btn = document.querySelector('.btn, button');
  const card = document.querySelector('.cards > *, .auth-card, table');
  const root = getComputedStyle(document.documentElement);
  const pick = (el, prop) => el ? getComputedStyle(el)[prop] : null;
  return JSON.stringify({
    bodyBg: cs.backgroundColor,
    bodyColor: cs.color,
    headingFont: h ? getComputedStyle(h).fontFamily : null,
    btnRadius: btn ? getComputedStyle(btn).borderRadius : null,
    cardRadius: card ? getComputedStyle(card).borderRadius : null,
    paper: root.getPropertyValue('--paper').trim(),
    line: root.getPropertyValue('--line').trim(),
    black: root.getPropertyValue('--black').trim()
  });
})()
```

2. 断言所有页面的 `bodyBg` 取值一致，且 ∈ {`rgb(255, 255, 255)`, `rgb(250, 250, 250)`}
3. 断言所有页面的 `bodyColor` 一致，且 ∈ {`rgb(0, 0, 0)`, `rgb(10, 10, 10)`}
4. 断言 `btnRadius` 与 `cardRadius` 都是 `0px`（§2.2 锐利直角）
5. 断言 `--black` / `--line` / `--paper` 三个变量的值在所有页面一致且非空
6. 断言 `headingFont` 的**第一个**字体族不是 `Inter`（§2.2 禁止 Inter 当 display 字体）

**预期结果**：31 个页面共享同一套主题变量与同一组几何值。

**失败判据**

- 任一页面背景/文字色与其它页面不同
- 出现圆角（`borderRadius` 非 `0px`）
- 主题变量缺失或不一致
- `Inter` 出现在 display 字体的首位

---

### C5 · 管理页继承统一 layout

**起点** 全部管理页（12 个）

**操作序列**

1. 每页提取导航容器的 `href` 集合与结构标记：

```javascript
(() => {
  const cands = [...document.querySelectorAll('nav, aside, [data-admin-nav]')];
  const nav = cands.sort((a, b) =>
    b.querySelectorAll('a[href], button').length - a.querySelectorAll('a[href], button').length)[0];
  if (!nav) return JSON.stringify({ found: false });
  return JSON.stringify({
    found: true,
    hrefs: [...nav.querySelectorAll('a[href]')].map(a => a.getAttribute('href')),
    itemCount: nav.querySelectorAll('a[href], button').length,
    isInlineSvgOnly: nav.querySelectorAll('svg').length > 0
  });
})()
```

2. 断言每页都 `found: true`
3. 以 `/admin` 的 `hrefs` 为基准，断言其余管理页的 `hrefs` 集合**完全一致**（同组、同序）
4. 断言基准集合 ⊇ `/admin`、`/admin/pool`、`/admin/nodes`、`/admin/antiban`、`/admin/capacity`、`/admin/users`、`/admin/orders`、`/admin/payments`、`/admin/logs`、`/admin/audit`、`/admin/config`（§4.0 的 11 个目的地）
5. 断言不存在任何一页使用旧式页面内 tab 切换（`data-page-target` 之类的单页多视图导航）替代统一 layout

**预期结果**：12 个管理页共用同一导航结构，11 个目的地齐全。

**失败判据**

- 任一管理页没有导航
- 各页导航项不一致（有页缺项）
- 缺任一目的地
- 页面结构仍是旧式单页内嵌视图（导航在同一页上切 tab，而不是真正的多页）

---

### C6 · 无控制台 error

**起点** 采样集合（不含聊天镜像页）

**操作序列**

1. 在同一标签页装好 §1.3 的控制台钩子（`Page.addScriptToEvaluateOnNewDocument`）
2. 逐页导航 `wait_for_load()` → 读 `window.__acc`
3. 断言每页的 `errors` 为空
4. 有 error 时把完整内容与页面 URL 记入报告

**预期结果**：31 个页面的 `errors` 全为空。

**失败判据**

- 任一页面出现 JS 异常、未处理的 Promise 拒绝、`console.error` 调用，或子资源加载失败
- 白名单默认为空；确有必要放行时（如与验收无关的 favicon 404），必须在报告中逐条列明并单独裁定，**不得静默忽略**

**注意**：钩子只作用于主框架。跨源 iframe 内的错误不在本项范围（写入报告的范围说明）。

---

### C7 · 客服入口每页可见（补充场景）

**起点** 采样集合

**操作序列**

1. 每页执行：

```javascript
(() => {
  const els = [...document.querySelectorAll('a[href], button')];
  const hit = els.filter(e => ((e.innerText || '') + (e.getAttribute('aria-label') || '')
    + (e.getAttribute('href') || '')).match(/客服|联系|support|help/i));
  return JSON.stringify(hit.map(e => ({
    text: (e.innerText || '').trim().slice(0, 40),
    href: e.getAttribute('href') || '',
    inFooter: !!(e.closest('footer') || e.closest('.footer'))
  })).slice(0, 10));
})()
```

2. 断言每个页面至少有 1 个命中项
3. 断言 `/help`、`/orders/<订单号>`、`/chat-unavailable` 三个页面命中项中含**站内**客服链接（`href` 以 `/` 开头且能打开）；`mailto:` 与外链均为不合格形态

**预期结果**：每个页面都能找到客服入口（§3.8「必须每个页面可找到」），且入口在站内可打开。

**失败判据**

- 任一采样页面没有任何客服入口
- 客服入口指向站外、`mailto:`，或指向一个返回 404 的路径

---

## 5. D 组 · 算法可视

D 组改变账号状态，**必须在 A/B 组跑完之后执行**。每个场景执行前记录一次基线，执行后记录现场。

---

### D1 · 账号 OPEN 在用户侧可见（含 30s 轮询）

**起点** `$BASE/dashboard`（席位绑定的账号处于正常态）

**操作序列**

1. 打开 Dashboard → 断言卡片为正常态：`●` + 「有效期至 …」+ 按钮可用
2. 在后台用夹具 F4 把该席位对应的账号打成 OPEN（连续记录 3 次 429 类错误）
3. **不做任何页面操作**，等待 ≤ 35 秒
4. 再读卡片文本与按钮状态
5. 连读两次（间隔 5 秒）倒计时文本

**预期结果**

- 步骤 3 之后卡片自动变为等待态，无需手动刷新（§3.2：页面每 30s 拉一次状态）
- 卡片出现 `⊗` 指示
- 文案匹配 **「账号休息中，{mm:ss} 后自动恢复」** 的形态（§1.2 状态 2）
- 按钮变为禁用，文案为 **「暂不可用」**
- 倒计时**递减**（两次读数不同且后一次更小），说明是 1s 本地倒计时而不是静态快照

**失败判据**

- 35 秒后卡片仍是正常态（轮询未生效）
- 出现 `⊗` 但文案是「线路维护中」一类（账号维度与节点维度混用，§1.2 明确要求两者文案不同）
- 倒计时不递减
- 等待态按钮仍可点击
- 页面出现账号标识、token 或上游错误原文

**补充断言（F5 存在时）**：HALF_OPEN 时应显示 **「正在检测恢复情况…」** 与脉冲指示，与 OPEN 态文案不同。

---

### D2 · 管理侧同步可见

**起点** `$BASE/admin/pool` 与 `$BASE/admin/antiban`

**操作序列**

1. 用 D1 的同一个 OPEN 账号，打开 `/admin/pool`
2. 用筛选「熔断状态 = OPEN」→ 读结果行
3. 记录该账号的匿名摘要前 8 位
4. 打开 `/admin/antiban` → 读块 1 的「当前 OPEN」明细
5. 比对两处的摘要与计数
6. 在 `/admin/antiban` 等 12 秒再读一次，断言退避剩余时间减少

**预期结果**

- `/admin/pool` 的熔断状态列为 `OPEN`，退避剩余列显示 `mm:ss` 且递减
- `/admin/antiban` 块 1 的 OPEN 明细包含**同一条账号**（摘要前 8 位一致）
- 两处的 OPEN 计数一致
- 倒计时递减

**失败判据**

- 任一侧看不到该账号的 OPEN 状态
- 两处摘要对不上（聚合口径不一致）
- 两处计数不一致
- 退避剩余显示为空白或非 `mm:ss` 形态
- 页面出现完整 token 或代理 URL

---

### D3 · 节点降级可见

**起点** `$BASE/admin/nodes` 与 `$BASE/admin`

**操作序列**

1. 记录基线：`/admin/nodes` 中该节点状态为 healthy
2. 用夹具 F6 使该节点连续探测失败达阈值
3. 打开 `/admin/nodes` → 读该节点行
4. 断言该节点**仍在列表中**（没有消失）
5. 打开 `/admin` → 读告警区

**预期结果**

- `/admin/nodes` 状态列变为 `degraded`
- 该行出现「已停止分配新账号」类标签（§4.3.4：降级的动作表现是标签，不是消失）
- 该节点仍在列表里，且仍可被查看/编辑
- `/admin` 告警区出现该节点（形态如「节点 xxx 已 degraded N 分钟」）
- 账号侧可见节点维度文案 **「线路维护中，正在切换」**（§1.2 状态 4）

**失败判据**

- 节点从列表消失（降级被实现成删除）
- 状态列没有变化
- 没有「停止分配新账号」的可见标签
- 总览页没有告警

---

### D4 · 保留中态可见

**起点** `$BASE/dashboard`、`$BASE/wallet`、`$BASE/subscriptions`、`$BASE/admin/pool`

**夹具 F7**：一个已到期但仍在保留期的席位（`expires_at < now < hold_until`）

**操作序列**

1. 用持有该席位的账号登录 → `/dashboard` 读卡片
2. `/wallet` 读套餐表状态列
3. `/subscriptions` 读该订阅条目
4. `/admin/pool` 读席位分布视图
5. 点卡片上的「续费」→ 断言进入续费路径

**预期结果**

- Dashboard 卡片：`○` 灰 + 文案 **「已到期，数据保留至 {YYYY-MM-DD}」** + 按钮 **「续费」**（§1.2 状态 9）
- `/wallet` 状态列显示「保留中（至 X 日）」并提供续费入口（§3.4）
- `/subscriptions` 能看到该窗口的历史与保留期
- `/admin/pool` 的席位分布视图中该席位为**半实心**（占用=实心 / 保留中=半实心 / 空置=空心，§4.2.7）
- 点「续费」进入续费路径，且带出原档位（§3.3：续费拿回原账号）

**失败判据**

- 卡片显示「已结束」或「已过期」（保留期语义丢失）
- 保留截止日期缺失或不可解析
- 没有续费入口
- 管理侧席位视图看不出保留中
- 点「续费」无反应
- 保留天数与 `retention_days = min(floor(days/7), 15)` 明显不符（记录实测值供核对）

---

### D5 · `ENABLE_ANTIBAN` 生效

**起点** 两台服务实例：实例 A（`ENABLE_ANTIBAN=true`，即 §1.1 的验收实例）、实例 B（同参数但 `ENABLE_ANTIBAN=false`，另起一个端口与数据库）

**操作序列**

1. 实例 A：打开 `/admin/antiban` → 断言三块看板有数据来源，且 OPEN 计数与 `/admin/pool` 的 OPEN 筛选结果一致（与 B12 步骤 9 相同的断言，这里作为 ANTIBAN 打开的基线）
2. 实例 A：制造一次拒绝（触发冷却或并发上限）→ 断言块 2 的拒绝原因分解里出现对应类别的计数
3. 实例 B：打开 `/admin/antiban` → 断言页面仍可访问，不出现 5xx
4. 实例 B：断言页面**不显示编造的计数**（全 0 允许，必须有明确说明「风控层未启用」类文案，或明确的全 0 且无 OPEN 明细）
5. 实例 B：`GET /api/user/health`（或 Dashboard）→ 断言席位状态退化为不依赖风控层的基本状态，且不报错
6. 启动期约束核对：在实例 A 的启动命令里加 `WEB_CONCURRENCY=2` 重启 → 断言启动**直接失败**并给出「多 Worker + 无共享协调层」的明确错误，而不是静默按 worker 数放行

**预期结果**

- ANTIBAN 打开时：三块看板有真实数据，且与号池列表口径一致
- ANTIBAN 关闭时：页面可访问、不造假数据、不 5xx
- 多 Worker + ANTIBAN 时启动失败且错误信息明确

**失败判据**

- 关闭 ANTIBAN 后页面 5xx 或显示编造的计数
- 打开 ANTIBAN 后看板数据与号池列表口径不一致
- 多 Worker 场景静默启动成功（这正是设计禁止的失败模式）

**执行说明**：步骤 6 会重启服务，放到整轮最后执行；重启后不需要恢复，但要确认实例 A 的原始配置在报告中留档。

---

## 6. 终验报告格式

报告由执行者产出，至少包含：

```
一、环境
    服务地址 / 启动参数（口令以 <redacted> 占位）/ 数据库路径 / ANTIBAN 状态 / 浏览器与录制目录

二、总判定
    38 个场景：PASS n / FAIL n / BLOCKED n / UNVERIFIED 子项 n
    出现任何 FAIL 或 BLOCKED → 本轮整体不合格

三、逐场景结果表
    场景号 | 结果 | 关键断言输出 | 证据（截图 / 录制时间点）| 失败描述与复现步骤

四、失败项详述
    每条含：预期（引用本文的失败判据行）/ 实际 / 最小复现步骤 / 可访问性树相关片段

五、未验证项
    子项 | 原因（环境限制 / 工具限制 / 设计歧义）| 建议的补验方式

六、歧义与偏差记录
    §1.7 各条的实测观察值；helper 替换记录；端口与参数的偏差
```

**报告本身也是证据**：不得出现管理口令、完整 token、代理凭据、含凭据的导出文件内容。账号一律用匿名摘要前 8 位。

---

## 7. 与实现侧的分工

| 谁 | 做什么 |
|---|---|
| 各界面工作项（W4/W5/W6） | 实现前先读本文对应场景，把「预期结果」当作验收条件；自验时跑本工作项相关场景 |
| 波次收口（leader） | 每个工作项完成时跑该工作项对应的场景子集，**不能替代终验** |
| 终验（独立 browser-use 子 Agent） | 跑完全部 38 个场景，产出 §6 的报告 |

**本文可修订**：实施中发现某个断言不可执行或与设计冲突时，修订本文并说明理由——但修订必须发生在对应工作项验收**之前**，不能在失败后回头改判据迁就实现。
