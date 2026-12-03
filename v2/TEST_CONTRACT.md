# TEST_CONTRACT

## Control

- Status: `APPROVED`
- Version: `TC-v1`
- Source: 用户的聊天页修复请求与原始验收；`work/HANDOFF-composer.md` 的浏览器断点证据。
- Architecture: 沿用 v2 分层、Gate、credentials/client/checks、名单、chat 结算与 diagnostics；不做架构重构。
- Approved by / at: 用户回复「可以继续」，明确回应批准 TC-v1 的问题；2026-09-30。
- Integration run: `composer-20260930`
- Baseline: `484e5242c1cf94bd0819457503336eaa879cfb52`

## Scope

### Delivery promise

真实聊天页能保留输入，点击发送后助手显示非空正文；浏览器对这次发送的结局上报写入当天诊断日志。上游凭据只在服务端使用，既有名单、隔离、出口和结算规则不放宽。

### Explicit exclusions

- 不扩充 `mirror/allowlist.py`，不迁移出口、不改账号状态卡或权益、不改测试账号口令。
- 不伪造 `guest → free`，不绕过 token 有效期；失效凭据不能被本次代码修复变成有效凭据。
- 不修复档位切换按钮、遥测跨域噪音或其他不影响本次发送的功能。
- 本契约批准不授权部署、生产数据操作或秘密文件读取；这些动作另行确认。

### Shared residual risks

- 当前测试号的换票曾返回 `token_expired`。已只读确认它与浏览器当前选中的 Free 号一致；若仍失效，需由原有凭据维护流程解决，不用绕过校验凑验收。
- 官方前端和上游协议可能变化。离线测试证明本地规则，真实浏览器证明本次上游兼容性，两者不能互相替代。
- 生产探测限制为有界实验；出现挑战、限流或自动重载立即关闭本任务标签，避免伤害同出口用户。

## Contract Items

### TC-001 — API 使用服务端认证，浏览器不能指定上游身份

- Blocking: `yes`
- Proof mode / layer: `Automated-RED` / 真实 `proxy.forward_api` 边界与上游适配器，网络替身。
- Normal: 有效租约凭据 → 名单内的 backend API 使用服务器取得且校验有效的 Bearer 和对应工作区。
- Boundary: 浏览器带大小写混合的 Authorization / chatgpt-account-id → 不覆盖服务器身份；无工作区声明时不继承浏览器工作区。
- Failure: 令牌过期、格式错误或换票失败 → 不继续匿名调用目标 backend API，不返回假成功，也不泄漏凭据。
- Oracle: 出网记录中的认证来自租约；响应正文与头没有 access/session/refresh token；失败通过既有 Gate 如实记账。
- Rerun: 独立测试 Worker 新增的认证回归测试；关闭修复后相同测试因缺少服务端认证而失败。
- Excluded here: 真实上游可用性。
- Residual risk: HTTP 200 仍可能是 guest，最终以 TC-005 判断。
- Verification status / evidence: `NOT_VERIFIED` / 尚未编写测试。

### TC-002 — 启动并发不反复换票，不跨号或出口复用认证

- Blocking: `yes`
- Proof mode / layer: `Automated-RED` / 服务端认证与并发转发。
- Normal: 同号同出口并发启动多个 API → 一次换票，多个 API 使用同一枚仍有效的认证。
- Boundary: 换号、换出口、凭据轮换或 token 到期 → 不再使用旧认证；不得复用其他事件循环的异步任务。
- Failure: 换票失败 → 不缓存成成功；后续独立合法尝试可以重新换票，不做内部无限重试。
- Oracle: 记录换票次数、认证来源与目标租约；使用可控时钟，无真实上游请求。
- Rerun: 认证回归测试中的并发、隔离与过期用例；移除复用/隔离修复后对应测试失败。
- Excluded here: 不改变健康检查要求的新鲜换票语义，不持久化 token，不新建公共配置。
- Residual risk: 进程重启后需重新换票。
- Verification status / evidence: `NOT_VERIFIED` / 尚未编写测试。

### TC-003 — 拒绝规则和凭据隔离保持原样

- Blocking: `yes`
- Proof mode / layer: `Automated-regression` / 代理、客户端、分层与安全测试。
- Normal: 已允许的功能按既有规则处理。
- Boundary: 未列明的页面/API、未归属的文件或 socket → 拒绝，目标 API 与换票请求都不得发出。
- Failure: 恶意调用方试图传 cookie、上游身份或别人的结局 → 不改变服务器凭据、归属、状态或账本。
- Oracle: 拒绝时出网调用数为零；名单文件无变化；既有安全和分层测试全绿。
- Rerun: `.venv/bin/python -m pytest -q`，并检查修复 diff。
- Excluded here: 不新增独立代码审查门。
- Residual risk: 现有规则只能覆盖已定义的威胁模型。
- Verification status / evidence: 基线 `VERIFIED`；整合后待重跑。2026-09-30 全量 exit 0，987 tests collected。

### TC-004 — 真实发送登记并由浏览器结局驱动日志与结算

- Blocking: `yes`
- Proof mode / layer: `Automated-RED` / 真实路由→发送记录→现有结局接口→diagnostics；浏览器注入脚本执行。
- Normal: 合法发送登记一个绑定当前用户/账号的 turn；浏览器观察到该轮助手非空正文后上报 succeeded → 当天诊断文件有该轮结局。
- Boundary: 同一轮重复上报不重复结算；旧正文不算新回复；取消、失败、离开不是 succeeded；别人的 turn 不可结算。
- Failure: 上游连接失败或空回复 → 不伪造成功、不扣成功次数；不记录消息正文或凭据。
- Oracle: 上报来自正常脚本调用，不手动调用内部钩子凑日志；日志与发送关联；既有 Free/付费/试用扣次和 Gate 并发规则保持。
- Rerun: 独立测试 Worker 的路由/脚本回归测试 + TC-005 的真实浏览器证据；关闭接线修复后新增测试失败。
- Excluded here: 不新增日志系统、不手写生产 events 文件，不改变结局口径。
- Residual risk: 前端 DOM/发送协议变化可能影响观察，需要真实浏览器复核。
- Verification status / evidence: `NOT_VERIFIED`。已确认源码只有两个钩子的定义，真实路由未调用 `chat.open_attempt`。

### TC-005 — 原始验收全部通过

- Blocking: `yes`
- Proof mode / layer: `Automated-RED` / browser-use 真实有界浏览器流程、生产日志与全链路脚本。
- Normal: 测试账号通过服务端专用 session 进入 → 输入一句短话 → 输入不消失 → 点击发送 → 本轮助手有非空正文。
- Boundary: 可以仍是 fallback，但必须真正接受输入并完成回复；不能用接口生成代替浏览器发送。
- Failure: 挑战、限流、重载循环、凭据过期或空回复 → 此项失败，停止该次探测，不修改权益/状态或迁出口。
- Oracle: 记录编辑器、输入保留、实际发送请求、助手正文非空（不保存正文）；当天 `/opt/chatshare-v2/logs/events-YYYYMMDD.jsonl` 有关联的浏览器结局。文件存在本身不足，必须关联本次发送。
- Rerun: 仅 browser-use，连接 `http://127.0.0.1:9222`，有头后台标签；全量 pytest exit 0；经单独授权运行 `.venv/bin/python scripts/acceptance_live.py /opt/chatshare-v2/data/chatshare.db` 全过。
- Cleanup: 撤销本次专用 session、清本任务 cookie、关本任务标签，保留原用户浏览器；未启动浏览器进程则不关闭现有实例。
- Excluded here: 不证明长期上游稳定性；不承诺增加线上探测次数。
- Residual risk: 必须先获得精确部署/生产验收授权，当前未部署。
- Verification status / evidence: `NOT_VERIFIED` / 尚未进行修复后浏览器验收。

## Approval Record

用户批准上述可观察承诺、判断标准、阻塞性、排除项与证明模式，不需要审查测试源码。该批准不替代最终实现接受或部署授权。

- Decision: `APPROVED`
- Evidence: 主线程询问「是否批准 TC-v1，让我继续独立 RED 测试 → 修复 → 变异验证？部署仍单独确认」，用户回复「可以继续」。

## Change Log

| Version | Change | Semantic reapproval required | Approval evidence |
|---|---|---:|---|
| TC-v1 | 原验收 + 已证实认证及发送结局缺口的回归约束 | yes | 2026-09-30 用户明确回复「可以继续」 |
