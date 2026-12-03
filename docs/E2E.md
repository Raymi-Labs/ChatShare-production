# E2E 提速（2026-10-18 interview 结论）

> 现状：每个走查都 `setCacheDisabled(true)` + `clearBrowserCookies`，每次冷加载
> 20+ MB 资源；大量固定 `sleep`；每步断言、反复 `goto`；单浏览器串行。
> 目标：Agent 做端测时，功能验证从「分钟级」降到「十秒级」，且失败可定位。

## 一、已定口径

1. **快档断言粒度**：起点 + 终点断言，中间动作只记**轨迹**（动作名/耗时/结果），
   失败时回放轨迹定位。**但等待不是瞎等**：每到一个关键点（页面打开、消息发出、
   订单提交）做一次轻量检查；错误气泡、关键请求失败、挑战/匿名页、控制台错误
   任一出现就**立即中止**并报出具体信号。发布前/夜间仍跑**严格档**。
2. **两层**：`smoke`（每次改动，2–3 条关键路径）+ `strict`（发布前/夜间全量）。
3. **功能 E2E 在跳板上跑**（headless Chrome 打本机 443，覆盖 TLS/缓存/WS/SSE）；
   **性能/大陆真实网络**仍用本机 Chrome 跑少量场景。
4. **并行**：允许 2–3 条互不相干的 journey 并行，**不同席位/账号**；同号同席位
   绝不并发（文件锁）；跑完关标签页（避免 SPA 轮询污染测量）。
5. **缓存**：快档用持久浏览器 profile + 静态资源缓存；HTML 用版本参数或
   no-store 保证是新部署；严格档冷缓存。
6. **前置状态**：用 CLI/内部接口/测试账号布置（权益、席位、测试用户），
   UI 只走关键路径。
7. **smoke 覆盖**：乘客聊天（进入→发送→回复）、登录/概览、
   **下单+付款页渲染**（不付真钱，只断言支付入口；订单要立即关闭，不能占座）。
8. **轨迹**：`/tmp/e2e-runs/<时间>/` 存动作日志/截图/控制台错误/网络失败，
   保留最近 20 次，不进仓库。

## 二、基础设施（`carpool/tools/`，新）

### `fastlib.py`

- **会话与缓存**：持久 profile 目录（按账号/席位命名，0600），不每次清 cookie；
  `Network.setCacheDisabled(false)`；文档请求加 `?_e2e=<ts>`（或先取一个
  no-store 的版本探针）保证 HTML 新鲜；失败后才回退到冷缓存重试一次并报告。
- **事件等待**：`wait_until(expr, timeout)` 代替 sleep；只保留已知的输入防抖
  （≤0.5s）。
- **真正的输入框**：只往 `#prompt-textarea` 的 **contenteditable** 里打字。
  新 UI 在脚本水合前先渲染一个 `name="prompt-textarea"` 的 `<textarea>`，它在
  原生 `<form>` 里——往里打字再回车是 GET 提交，文字会跑进 URL
  （实测 `/?prompt-textarea=Reply+with...`），页面重载，什么也没发出去。
  `walklib.COMPOSER` 把 textarea 当兜底，快档不能沿用它。
- **席位是否真的生效**：进聊天后先 `fetch('/backend-api/me')`，200 才算数。
  镜像重启会让已签发的票据失效（`seats._LOCAL_KEY` 是进程级的），而页面那时
  和「未登录」长得一样；再叠加 `document.body.innerText.includes("免费注册")`
  判断匿名版（账号软限流时上游就发这一版，发送必失败）。这两条都是**发之前**
  的断言，避免白等 60 秒。
- **轨迹**：`trace.step(name)` 记录 `t/耗时/结果/URL`，**每一步都落盘**
  （命令被外层超时杀掉时也能看到最后完成到哪一步）；失败时额外写
  `failure.png`、`console.txt`、`failed_requests.txt`。
- **失败信号监视（立即中止）**：`FailureWatch` 只看**新出现**的信号（计数增量，
  避免上一轮残留的错误气泡误伤）：页面错误气泡（Something went wrong /
  Failed to fetch / 不属于当前席位）、`/f/conversation` 一族的失败请求
  （含 responseStatus 0 的中断流）、Cloudflare 挑战页/匿名页、非噪声控制台错误
  （Datadog / React #418 / MISSING_TRANSLATION 视为噪声）。
- **心跳**：等待期间每秒打一行「正在等什么、已等多久」，人盯着终端就能判断
  卡在哪一步。
- **journey 运行器**：`journey(name, steps)`，起点/终点断言由调用方给；
  `--tier smoke` 跳过中间断言，`--tier strict` 打开它们。
- **服务端 oracle**：优先用 `/internal/*`、DB、API 断言结果（例如消息数、
  席位、健康状态），DOM 只用于「用户看得见」的关键点。
- **席位锁**：`/run/e2e-locks/<seat>.lock`（flock），同席位并发直接报错。
  锁由编排器在**起浏览器之前**获取（`run_e2e.run_journey`），包住整条
  「浏览器 + journey」；只写在 journey 里等于两条 run 各起一个 Chrome 后才互踩。
- **并行**：每个 journey 一个独立 browser context/tab；结束关闭；最多 3 个。

### `run_e2e.py`

```
python -m tools.run_e2e --tier smoke --browser jump|local \
  --scenario chat,site,order --parallel 2 --base https://chatshare.tv
```

- `--browser jump`：按需在跳板上拉起 headless Chromium（`--host-resolver-rules`
  把公网域名指到 127.0.0.1），SSH 隧道把 9222 映射到本地，browser-use 连本地
  9222；结束杀进程。**跳板上不常驻**。
- **浏览器必须按席位隔离。** browser-use 3.x 的 daemon 一旦连上默认浏览器，
  就不再理会 `BU_CDP_URL`；只设 URL 的话，journey 会跑进用户自己开着登录态的
  浏览器（实测 18 个标签，包括后台健康页），席位和缓存全都不是我们以为的那份。
  正确做法是每个席位一个 daemon 名：`BU_NAME=e2e-<seat>` + `BU_CDP_URL` +
  专用 `--user-data-dir`；跑完 `BU_NAME=... browser-use --reload` 停掉。
  严格档走查同理——`walk_login` 会 `Network.clearBrowserCookies`，**绝不能**
  直接跑在用户的浏览器上。
- 跳板浏览器安装脚本在 `deploy/e2e/install-jump-browser.sh`（官方 deb，
  ubuntu 24.04 的 `chromium-browser` 是 snap 壳，VPS 上跑不起来）。
- 输出：每条 journey 的 `PASS/FAIL/耗时` + 轨迹目录；失败时**完整打印**原因、
  全部步骤、console 尾部和失败请求，退出码非 0。
- 重试：**只在环境失败时重试一次**（`/backend-api/me` 401、座位票据被镜像重启
  作废）；产品错误不重试，避免掩盖第一次的真实失败。重试前清掉该席位的浏览器
  profile，是冷的重试。
- 等待预算：进聊天 30s、发送后首个响应 30s、回复稳定 60s；超时报告「卡在哪
  一步 + 已等多久」。
- 与现有 `walk_*` 并存：strict 档继续用它们（逐步断言、冷缓存）；
  smoke 用新 runner。

### 三条 smoke journey

1. `site`：匿名首页 → 登录（测试账号）→ 概览出现权益 → 退出。起点/终点断言，
   中间只记轨迹。
2. `chat`：用 staged 席位进入聊天 → **同一会话连发三条**（默认
   `pong` / `two` / `three`，`E2E_CHAT_TURNS` 可调）→ 每条断言回复里出现对应
   词、三条的会话 id 相同且 URL 是 `/c/<id>`。只发一条证明不了历史上出问题的
   “同一会话第二条消息”。轨迹记录每条发送与等待耗时。
3. `order`：测试账号 → 商品页 → 下单 → 付款页出现支付入口 → **立即关单**
   （不占座、不付款）。终点断言订单状态与席位未被长期占用。

## 三、部署与使用

- 跳板浏览器只在 `--browser jump` 时拉起；安装与隧道脚本放
  `deploy/e2e/`（等 `docs/JUMPBOX.md` 的跳板配置完成后再执行，避免与跳板
  Agent 争用）。
- 本机浏览器仍用于性能/大陆网络场景（`--browser local`）。
- 失败先看 `/tmp/e2e-runs/<ts>/trace.json` 的最后 5 个动作，再看截图/URL；
  不要靠猜。

## 四、验收

- 同一台机器上，`smoke` 三条路径的总耗时相对旧 `walk_*` 明显下降
  （记录 before/after 数字）；
- 人为制造一次失败（例如错误的断言值），确认轨迹能指出失败步骤，而其他
  步骤不中断；
- 并行两条不同席位的 journey 互不影响；同席位并发会被锁拒绝；
- 严格档仍然全绿（现有 walk 工具不改行为）。

## 五、实测（2026-10-18 凌晨，生产）

| 路径 | 结果 | 耗时 |
|---|---|---|
| 旧 `walk_login`（严格档，17 项，`clearBrowserCookies` + 冷缓存，专用 profile） | 17/17 | 15.5s |
| smoke `site`（匿名→登录→概览→账户→退出，冷 profile） | PASS | 6.6s |
| smoke `site`（同一个 profile 第二次） | PASS | 4.4s |
| smoke `order`（下单→付款页→立即关单，冷） | PASS | 5.6s |
| smoke `chat`（进入→发 pong→收到回复） | PASS | 44.5s / 17.8s（两次） |

三条并行（`--parallel 2`）：`site` 7.0s、`order` 4.8s、`chat` 17.8s，
墙钟 17.8s；三个席位互不影响，订单在 journey 结束前就被 SQL 关掉。

`chat` 的波动全部来自上游首 token：同一条 journey 有过 12.5s 才可输入、
23s 才出现助手节点的慢轮，也有 6.3s 可输入、0.6s 出现节点的快轮。框架开销
（Chrome 启动 + daemon + 页面）约 2s。提速的是**框架**，不是模型。

`walk_login` 原先有一项「普通用户进后台是 404」已经过期：后台现在有独立管理员
登录，正确行为是 303 到 `/admin/login`；判据已改成「看不到后台数据」
（404 或管理员登录页都算过），现在 17/17。

**失败注入**：把账户页的断言改成一段不存在的文本后重跑，4.8s 失败；
`trace.json` 的最后一步是「概览带票」，`url` 是 `/account?__e2e=…`，
不需要逐步断言就能指出失败发生在哪一页。

**立即中止**（2026-10-18 实测）：在一个空闲页面等回复时，1 秒后注入
`Failed to fetch`，`wait_reply` 在 **2.1s** 报「等待回复中止：页面报
Failed to fetch」，而不是等满 60 秒。

## 六、失败时怎么读轨迹

先看 `/tmp/e2e-runs/<ts>-<scenario>-<seat>/trace.json` 的最后 3–5 个动作和
`url`，再看同目录的 `failure.png`、`console.txt`、`failed_requests.txt`。
三个真实例子：

- 文字出现在 URL 里（`/?prompt-textarea=...`）→ 打进了水合前的 `<textarea>`，
  回车触发了原生表单提交；
- `403 /unauth-mweb/...` → 上游发了匿名版页面（账号软限流），或白名单没这一族；
- 标题「请稍候…」/正文 “Enable JavaScript and cookies to continue” → Cloudflare
  挑战页（2026-10-18 实测的形态；旧判据只认「请验证您是真人」，漏了它）；
- 所有请求都正常但 `/backend-api/me` 401 → 画像重启让 60 秒票据失效。

## 七、明确不做

- 不为提速删掉严格档；
- 不缓存 HTML/API/SSE；
- 不在跳板常驻浏览器；
- 不在 smoke 里付真钱。

### Review round 2 acceptance

Order scenarios require `--environment` even with `--sid-dir`. Cleanup uses the verified SSH host, container and database; exactly one pending order must become closed with both hold fields empty. Zero rows, SSH failures, timeouts or an unidentifiable order fail the run. Timeout paths attempt trace-based cleanup too.

Chat smoke now captures a fresh per-turn CDP request/stream proof before sending. It requires a semantic `message_stream_complete`/`[DONE]` event, no stream/transport error, the generation UI stopped and an exact fixed-word reply. Text stability and partial text at timeout cannot PASS. `drain_events` is required from browser-use. Real upstream E2E still requires explicitly authorized test identities and environment.
