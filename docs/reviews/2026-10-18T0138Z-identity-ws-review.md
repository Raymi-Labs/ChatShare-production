# Codex review — identity / WS / seat isolation (2026-10-18)

- 模型：gpt-6-astra，reasoning=xhigh（`codex exec`，只读）
- 范围：427c5f08..5a78f272 + 当时未提交改动
- 原始输出：本文件下半部分，未经编辑
- 处置：P0 → P1 → P2 逐条核验；修法不唯一时先让 Codex 给出唯一方案

**结论：WS 主机确实转错了，但“WS 失败导致本次无法发送”尚未成立。当前能确定的是：前端停在调用 `/backend-api/f/conversation` 之前。与此同时，代码存在可复现的凭据泄漏和跨 seat 会话访问缺陷，优先级高于单独修通 WS。**

审查范围为 `427c5f08..5a78f272` 加工作区未提交改动。期间 HEAD 被外部推进，最终未提交文件为 `app.py`、`JUMPBOX.md`、`_e2e_journey.py`；核心审查文件未随该次 HEAD 推进改变。这是本地审查快照，不能等同于生产部署版本。全程未修改代码、部署或读取真实凭据。

**1. 当前发送链路的断点**

根据你提供的现场，请求序列是：

```text
登录页面正常
  → POST /backend-api/f/conversation/prepare       200
  → Sentinel chat-requirements prepare/finalize   200
  → Sentinel req/ping                            200
  → 前端发送前的异步准备/放行逻辑                  未确认完成
  ✕ POST /backend-api/f/conversation              浏览器未发出
```

WS 是另一条初始化路径：

```text
GET /celsius/ws/user
  → 读取 websocket_url
  → new WebSocket(url, protocols)
  → open/error/close 回调及可能的应用层等待
```

这里有三个必须区分的事实：

- `await q.safeGet(...)` 等的是 **URL 请求**；`new WebSocket()` 同步返回处于 `CONNECTING` 的对象，不自动等待连接成功。只有外围代码显式等待 `open`、订阅确认或某个共享 promise，WS 才会阻塞发送。给出的两行代码不能证明这种依赖。
- 仓库有反证：[V3-GOAL.md:1795](/Users/Zhuanz/chat-mirror/docs/V3-GOAL.md:1795) 记录该 WS 为账号级 pubsub，并记录拒绝 WS 时七次发送成功；[V3-IDENTITY.md:136](/Users/Zhuanz/chat-mirror/docs/V3-IDENTITY.md:136) 也记录 WS 504 时 HTTP SSE 正常。这是历史证据，不能保证当前 bundle、模型和功能分支都能降级，但足以否定“WS 一定是发送前置条件”。
- Sentinel HTTP 200 不等于挑战验证成功，也不等于前端已取得可用结果。响应字段、SDK promise、iframe/worker 消息交互仍可能失败、超时或被 CSP 阻止。

**真正已定位的阻塞区间，是最后一个已完成的准备请求之后、发送 fetch 被调用之前；具体卡在哪个 promise，目前证据不足。不能把它直接命名为 WS 故障或 Sentinel 故障。**

代码上，[app.py:1071](/Users/Zhuanz/chat-mirror/mirror-mvp/mirror/app.py:1071) 的发送体归一化、[app.py:1113](/Users/Zhuanz/chat-mirror/mirror-mvp/mirror/app.py:1113) 的生成并发控制、[app.py:1238](/Users/Zhuanz/chat-mirror/mirror-mvp/mirror/app.py:1238) 的 SSE 转发，都需要最终 POST 已到达镜像。因此，它们不能直接解释本轮“浏览器根本没有 POST”，也不能把此前第二条消息的上游 403 当作本轮相同根因。

要把断点收敛到具体函数，必须补当前 bundle 的发送调用链证据：记录发送入口、各 prerequisite promise 的开始/resolve/reject、最终 fetch 的调用/abort，以及 WS open/error 是否参与同一个 await；仅记录阶段、结果类型和错误类别，不记录 token、URL 验证参数或消息正文。对 Sentinel 检查响应字段形状及成功状态，不能只看 200。

另一个无 egress、空 jar、只有会话令牌的账号，应单独归类。它实际走服务器直连出口；会话令牌不等于完整浏览器状态或 Cloudflare 验证状态。若挑战来自上游响应，就不是镜像入站 Cloudflare 故障。现有代码中“换出口就能过、重新采凭据没有用”的注释没有普遍成立的依据。

**2. WS 正确实现及当前错误**

| 项目 | 正确行为 | 当前缺陷与修法 |
|---|---|---|
| 主机 | 使用返回 URL 的 `ws.chatgpt.com`；Host/SNI 与之匹配 | [app.py:1413](/Users/Zhuanz/chat-mirror/mirror-mvp/mirror/app.py:1413) 从 HTTP origin 推导出 `wss://chatgpt.com`，必然打错服务。200 SPA HTML 不是成功握手；504 也不能证明到达正确 WS 服务。 |
| 路径、query | 保留原始 `/pN/ws/user/...` 和 query 编码；不猜分片 | 通用换域抹掉了原 authority，之后无法正确还原。纯内存验证确认 `wss://ws.chatgpt.com/p13/...` 被改成镜像域名。应对 `websocket_url` 做专门结构化处理。 |
| 目标约束 | 只允许明确的 `wss` 主机、端口和路径族，不跟随任意重定向 | 推荐服务器保存原 URL，浏览器拿绑定 account、seat、binding version、有效期的 opaque reference，避免浏览器任意构造账号级能力 URL。 |
| Origin | 对上游应为页面 origin `https://chatgpt.com` | 当前这项方向正确；不能改成 `https://ws.chatgpt.com` 或 `wss://...`。 |
| 子协议 | 上行发送合法 offered protocols；下行仅返回上游实际选择且属于 offered 集合的协议 | 未提交修改在 [app.py:1432](/Users/Zhuanz/chat-mirror/mirror-mvp/mirror/app.py:1432) 只加上行头，随后 `accept()` 没传选择结果。不能随便选第一个，也不能声称“不回传任何协议就一定握手失败”；取决于上游选择与应用要求。 |
| Cookie | 按 WS 目标域、路径和 Secure 属性选取 | 当前 `gate.cookies()` 整包发送，无法区分 host-only `chatgpt.com` cookie 与 `.chatgpt.com` 域 cookie。 |
| Bearer | 按实际 WS 协议确定 | 浏览器 `new WebSocket(url, protocols)` 不能自行设置 Authorization。不能仅凭当前代码断言缺 bearer。必须确认 URL query、`s` 子协议及握手响应的作用；若其中含 stand-in，需要在服务器端受控转换，不能把真实 token 下发。 |
| 握手头 | Key、Version、Upgrade 由 WS 库生成；扩展由两端正确协商 | 不复用浏览器的 `Sec-WebSocket-Key`，不盲透传 `Sec-WebSocket-Extensions`。经典 Upgrade 使用 HTTP/1.1；不因此把普通 HTTP/SSE 全局降为 H1。 |
| 时间与资源 | 单独的握手 deadline、连接数上限、保活/idle 策略、关闭 deadline | 当前复用 HTTP session 的默认资源池与超时，长连接会占住 HTTP handle。建议握手 deadline 从 10–20 秒起按实测调整，池等待也必须有界。 |
| 关闭 | 正确识别 CLOSE/control frame；转发合法 code/reason；取消并 await 另一方向；finally 释放两端 | 当前把非 TEXT 一律当二进制，取消任务却不等待，正常返回路径没有完整的成对关闭。 |

**不能只改 WS host 就上线。** 当前连接是账号级通道，修通之后会启用尚未实现 seat 隔离的事件转发，详见下面第二项。

**3. 按严重度排序的代码缺陷与具体修法**

以下包括本批新增问题及与本批实现直接交互的存量缺陷；不把所有问题都归因于此次改动。

**P0-1：空初始 access token 会关闭响应脱敏，刷新后可泄漏真实 token。已合成复现。**

证据：

- [worker.py:145](/Users/Zhuanz/chat-mirror/carpool/deploy/chatshare-slot-worker/worker.py:145) 导出固定写入 `access_token=""`，之后由 Gate 获取。
- [pool.py:250](/Users/Zhuanz/chat-mirror/mirror-mvp/mirror/pool.py:250) 只有初始 access token 非空才创建 Screener。
- [app.py:1285](/Users/Zhuanz/chat-mirror/mirror-mvp/mirror/app.py:1285) 响应处理依赖该 Screener。
- 即便初始有 token，[screen.py:84](/Users/Zhuanz/chat-mirror/mirror-mvp/mirror/screen.py:84) 的快速判断只搜索旧 token/IP，不以敏感字段为依据，轮换后的新 token 仍可漏过。

使用真实 `_forward`、内存账号/seat、假上游返回合成 `accessToken`，确认空 token Worker 将其原样返回浏览器。

**修法：**所有账号无条件启用凭据过滤；按字段/schema 判断，不能依赖旧 token 字符串。覆盖 `/api/auth/session`、HTML bootstrap、转义 JSON 和错误响应。超过缓冲上限不能直接跳过安全过滤。

**P0-2：新 WS 中继只有连接身份校验，没有账号内的 seat 授权。**

[app.py:1399](/Users/Zhuanz/chat-mirror/mirror-mvp/mirror/app.py:1399) 只验证路径和 seat pass；[app.py:1440](/Users/Zhuanz/chat-mirror/mirror-mvp/mirror/app.py:1440) 双向透明转发，不验证 topic、会话归属或消息中的敏感字段，也不在 seat 撤销后主动关闭。

账号级 pubsub 的历史协议证据见前述 V3-GOAL。**已经确认缺少授权边界；当前生产实际泄漏了哪些事件，未验证。** 错误 host 暂时连不上，不能算隔离措施。

**修法：**连接能力绑定 seat/account/version；订阅请求和入站事件双向按 ownership 过滤，未知 topic 默认拒绝；禁止账号全量事件透传；seat 到期、释放、账号禁用时关闭连接。无法证明安全的 topic 不开放。

**P0-3：HTTP 发送体可引用其他 seat 的 conversation。已合成复现，属于存量权限洞。**

[app.py:1010](/Users/Zhuanz/chat-mirror/mirror-mvp/mirror/app.py:1010) 只检查 URL 中 `item` 规则的 ID；[policy.py:885](/Users/Zhuanz/chat-mirror/mirror-mvp/mirror/policy.py:885) 将发送归为 `claim`，发送体中的 `conversation_id` 没有前置 ownership 检查。返回流中的 ClaimScanner 是事后登记，不是授权。

合成复现中，seat-1 引用已归 seat-2 的会话，假上游仍被调用并返回 200。

**修法：**在 prepare、send、retry、分支及附件引用路径上，校验所有既有 conversation/file ID 的归属；真正新会话允许空 ID。授权必须在上游调用和额度消费之前完成。

**P1-4：备用域接收整包账号凭据，并能污染主账号 cookie jar。**

[app.py:1037](/Users/Zhuanz/chat-mirror/mirror-mvp/mirror/app.py:1037) 选择备用域后，[app.py:1047](/Users/Zhuanz/chat-mirror/mirror-mvp/mirror/app.py:1047) 仍按 `kind == "chat"` 添加 bearer；[upstream.py:283](/Users/Zhuanz/chat-mirror/mirror-mvp/mirror/upstream.py:283) 对目标无差别附整包 Cookie。`bzr.openai.com` 路径还沿默认 `learn=True` 学习响应 cookie。

**修法：**按目标 authority 明确凭据许可。公共备用域使用无凭据 header builder、`learn=False`；确需认证的协议单独声明最小凭据集合，不能用“都是 OpenAI 域名”替代 cookie 域边界。

**P1-5：WS 主机、协议协商、资源与关闭实现不完整。**

除上表的主机错误外：

- [upstream.py:184](/Users/Zhuanz/chat-mirror/mirror-mvp/mirror/upstream.py:184) 和 `ws_connect()` 共用同一 AsyncSession。本地安装版本默认 `max_clients=10`，WS 会长时间占有 handle；连接数达到上限后，HTTP、刷新和探针可等待池资源。请求 timeout 不等于池获取 timeout。
- [app.py:1452](/Users/Zhuanz/chat-mirror/mirror-mvp/mirror/app.py:1452) 把 CLOSE 当普通二进制。本地 curl_cffi 实现会把 CLOSE flag 放入接收队列，不能假定库必然替应用处理。
- [app.py:1462](/Users/Zhuanz/chat-mirror/mirror-mvp/mirror/app.py:1462) cancel 后未 await，异常和资源回收不闭合。
- [app.py:1473](/Users/Zhuanz/chat-mirror/mirror-mvp/mirror/app.py:1473) 新日志直接打印 subprotocols 和异常文本；协议值或异常 URL 可能携带认证能力。

**修法：**由同一个 Gate 管理身份一致、资源独立且有界的 HTTP/WS 传输。“同 Gate”不要求共用十个 handle。正确处理控制帧和双向取消；不向 wire 发送 1006 等保留关闭码。日志仅记录状态、异常类别、协议数量及安全枚举。

**P1-6：普通凭据刷新会重新定义“固定机器”，导出提交也没有防换绑竞态。**

[worker.py:135](/Users/Zhuanz/chat-mirror/carpool/deploy/chatshare-slot-worker/worker.py:135) 每次导出都重新生成并覆盖 profile；浏览器升级、设备 cookie 变化、导出字段缺失都会改变身份。写入时仅检查账号 active，没有确认导出期间 slot 绑定是否改变，也没有核验导出会话属于目标账号。

[worker.py:203](/Users/Zhuanz/chat-mirror/carpool/deploy/chatshare-slot-worker/worker.py:203) 给作业使用同一个 `config["relay_socks"]`；若多个 slot 实际出口不同，会把它们统一绑定到错误出口。

**修法：**普通刷新只更新认证材料，保留固定 profile；观测到身份变化时单独报告并走显式变更。提交使用 slot tuple＋binding revision 的 CAS，校验账号归属，将凭据、profile、出口原子发布。多出口部署必须有 slot→relay 映射或拒绝不匹配的作业。

**P1-7：版本重建遗漏配置变化，并存在旧版本覆盖、在飞流中断和禁用资源残留。**

[pool.py:167](/Users/Zhuanz/chat-mirror/mirror-mvp/mirror/pool.py:167) 在锁外取账号，入锁后仍用旧快照；晚到的旧结果可能覆盖新 Worker。只比较 `version/binding_version`，并不能保证所有有效配置都纳入版本。

- [accounts.py:60](/Users/Zhuanz/chat-mirror/carpool/carpool/accounts.py:60) upsert 改 tier/egress/fingerprint 不增加 serving revision。
- [slots.py:73](/Users/Zhuanz/chat-mirror/carpool/carpool/slots.py:73) 绑定、解绑没有增加文档宣称的 revision。
- seats 动态计算，但相同版本的 Worker 保留旧 quota。
- [pool.py:192](/Users/Zhuanz/chat-mirror/mirror-mvp/mirror/pool.py:192) 立即关闭旧 Gate，可能切断在飞 SSE；禁用时 `pop` 却不关闭 Gate。
- `_primed()` 直接 await 共享 task，一个请求取消可能取消共享初始化。
- [mirror/accounts.py:48](/Users/Zhuanz/chat-mirror/mirror-mvp/mirror/accounts.py:48) 有 300 秒缓存，多进程和滚动实例可以同时持有不同身份。

后台某条换 egress 路径会通过复制凭据、增加凭据版本触发重建，不能因此概括为“所有换代理都不生效”；问题是更新入口没有统一契约。

**修法：**所有影响出网身份的变化统一增加配置 epoch；policy/quota 独立刷新或纳入版本。每账号 singleflight，拒绝版本倒退；旧 Gate drain、禁用主动撤销；共享 prime 使用取消隔离和有界等待。身份切换期间协调所有实例，不能允许同号新旧机器同时出网。

**P1-8：滚动兼容是字段兼容，不是行为兼容；坏 profile 会静默恢复乘客身份。**

[mirror/accounts.py:108](/Users/Zhuanz/chat-mirror/mirror-mvp/mirror/accounts.py:108) 接受 `{}` 为有效 client；缺屏幕等字段会进入异常归一化。另一端 [carpool/identity.py:223](/Users/Zhuanz/chat-mirror/carpool/carpool/identity.py:223) 把损坏档案返回成 `None`，等同旧账号；部分类型异常还会逃逸。

TLS fingerprint 来自顶层字段，UA 等来自 client，缺少消费者侧整体一致性校验。[carpool/identity.py:176](/Users/Zhuanz/chat-mirror/carpool/carpool/identity.py:176) 将 Firefox UA 向下映射到已支持 fingerprint，验证却只检查同族，不检查版本匹配。

**修法：**版本化完整 schema，区分“未启用 legacy”和“已启用但损坏”；后者不能静默退回乘客身份。UA/TLS/platform 使用同一个权威配置并校验。先升级全部消费者，再按账号激活 profile；测试新旧生产者/消费者四种组合和回滚。新增字段可被旧端忽略，不代表旧端会执行身份归一化。

**P1-9：shim 没有实现所宣称的固定机器，而且存在直接语义错误。**

[mirror/identity.py:65](/Users/Zhuanz/chat-mirror/mirror-mvp/mirror/identity.py:65) 附近的问题已用合成 DOM 验证：

- 把 UA-CH 的 `macOS/Windows` 填进 `navigator.platform`，与 `MacIntel/Win32` 语义混淆。
- `Intl.DateTimeFormat` 只改 `resolvedOptions()`，未同步实际格式化行为；显式指定 UTC 也被报告成账号时区。
- `getTimezoneOffset` 固定为注入时的常数，不满足历史日期、DST 和长驻页面。
- `oai-did` 只在不存在时写入；换号后已有旧设备号不会覆盖，但 HTTP Gate 又强制新设备号，造成 JS/HTTP 分裂。
- UA-CH 高熵接口返回形状不完整；其他 realm、worker、部分 iframe 仍读取真实环境。

**修法：**先修平台字段、显式时区语义、按日期计算及设备状态切换，并用真实浏览器验证。必须收窄承诺：该 shim 只能统一部分声明式信号。若坚持“乘客只提供 prompt、所有客户端身份均固定”的强不变量，需要把相关客户端执行放到账号自己的固定浏览器环境；不能仅靠改请求字段和主页面 getter 宣称达成。

**P1-10：HTML 注入没有完整处理 CSP、文档用途及缓存身份。**

[identity.py:305](/Users/Zhuanz/chat-mirror/mirror-mvp/mirror/identity.py:305) 注入外链脚本但不带 nonce；[app.py:436](/Users/Zhuanz/chat-mirror/mirror-mvp/mirror/app.py:436) 只改 CSP 域名。外链不天然绕过 CSP：在 nonce/`strict-dynamic` 策略下仍可能被拒绝。此处是确定的兼容缺口，不代表已证明本次现场恰好被 CSP 拦截。

[app.py:1186](/Users/Zhuanz/chat-mirror/mirror-mvp/mirror/app.py:1186) 将非 sandbox 的所有 HTML 当聊天文档，包括安全 iframe、挑战页和异常 HTML；随后加入 guard 并调用 quota notes。静态路径返回 HTML 时还可能因 `allowances=None` 出错。

[app.py:1206](/Users/Zhuanz/chat-mirror/mirror-mvp/mirror/app.py:1206) 允许保留 HTML，却复用上游 validator；账号/profile 已改变时，上游 304 可能复用旧 shim。注入函数也不幂等，找不到 head 会插到 doctype 前。

**修法：**明确区分聊天文档、安全 iframe、挑战页和静态错误；只对合适文档做变换。正确处理 nonce、`script-src-elem`、多条 CSP 和 meta CSP，不取消 CSP 或加 `unsafe-inline`。身份 HTML 使用 `private, no-store`，或生成真正包含身份和变换版本的 validator；不能保留失效的上游 ETag/digest。

**P1-11：只改最终发送体不能统一挑战环境；现有重写还会改 prompt。**

[app.py:1071](/Users/Zhuanz/chat-mirror/mirror-mvp/mirror/app.py:1071) 只归一化最终 send，prepare/Sentinel 不走同一机制。挑战结果若基于乘客真实运行环境生成，随后改 UA、时区和屏幕不能使该结果自动证明另一台机器。opaque 签名证明本身也不能靠重写修正。

[identity.py:245](/Users/Zhuanz/chat-mirror/mirror-mvp/mirror/identity.py:245) 首字节不是 `{` 就跳过，带前导空白的合法 JSON 已确认绕过归一化。

[app.py:1057](/Users/Zhuanz/chat-mirror/mirror-mvp/mirror/app.py:1057) 对整个文本 body 做 sandbox 域替换；prompt 中恰好含该 URL 时，其内容也会改变，违背“乘客只贡献 prompt 且 prompt 保持原意”。

此外，HTTP、refresh、probe、limits、WS 各自构造身份头，仍可能不一致；`X-Real-IP` 等内部代理头也未被完整清除。

**修法：**按 JSON/schema 处理身份字段和明确的 URL 字段，保持消息内容语义不变；不要用首字节作为 JSON 判断。统一出站身份构造和代理头清理，并检查实际 wire headers。挑战执行环境的一致性要在生成挑战结果之前成立。

**P1-12：cookie 存储丢失域和生命周期，存在双份状态与分块过滤遗漏。**

[worker.py:134](/Users/Zhuanz/chat-mirror/carpool/deploy/chatshare-slot-worker/worker.py:134) 将 cookie 列表压成 name→value，丢失 domain/path/hostOnly/expiry，同名 cookie 相互覆盖。[cookies.py:50](/Users/Zhuanz/chat-mirror/mirror-mvp/mirror/cookies.py:50) 延续该模型；已确认 `Max-Age=0`、非空 value 的 cookie 不会删除。

自维护 Jar 与 AsyncSession cookie 状态并存；部分直接请求、WS 握手和普通代理请求的学习路径不同。[app.py:465](/Users/Zhuanz/chat-mirror/mirror-mvp/mirror/app.py:465) 只屏蔽裸 session cookie 和 `.0/.1`，后续分块仍可能下发。

**修法：**使用单一、保留 RFC 属性、按目标 URL 选取的 cookie authority；统一 refresh/probe/HTTP/WS 的更新语义。按完整认证 cookie 家族过滤所有分块；浏览器只保留必要 UI cookie。换账号时清理账号相关浏览器状态，或使用独立 origin。

**P1-13：SSE 的“成功、超时、释放”定义不正确，解压后的长度也可能错误。**

- [app.py:1178](/Users/Zhuanz/chat-mirror/mirror-mvp/mirror/app.py:1178) 收到 `<400` 响应头就记成功，200 HTML、流内 error、半途断流都会被误判。
- [app.py:333](/Users/Zhuanz/chat-mirror/mirror-mvp/mirror/app.py:333) deadline 只围绕 open；进入 stream 后没有对应的逐段 inactivity deadline。
- 超时后遗留上游任务、提前释放本地生成名额，可能让后台生成继续占用资源；不能盲目重试生成。
- [upstream.py:159](/Users/Zhuanz/chat-mirror/mirror-mvp/mirror/upstream.py:159) 吞掉 close 异常；安装库的 `aclose()` 会等待流任务，不能假定等于立即取消传输。
- 响应去掉 `Content-Encoding`，但非重写二进制分支可能保留压缩前 `Content-Length`，自动解压后会出现长度不符，影响 HTTP/2。
- [app.py:1261](/Users/Zhuanz/chat-mirror/mirror-mvp/mirror/app.py:1261) 先全部 read，再比较 MAX_BUFFER；它不是内存上限，且大响应跳过变换/脱敏。

**修法：**分别记录连接、首事件、流空闲、终结和错误；按协议终结事件及有效回复判定完成。取消必须到达真实传输并释放资源。解压/改写后删除旧长度和 digest；读取时实施大小限制，不能以绕过安全处理应对超限。SSE 不缓冲、不缓存，并验证两层代理下的 HTTP/2 行为。

**P1-14：健康判定不能证明发送可用，还会掩盖并发故障。**

[upstream.py:519](/Users/Zhuanz/chat-mirror/mirror-mvp/mirror/upstream.py:519) 的 probe 与真实页面请求认证头不同；API 只检查状态，不检查响应语义。[health.py:153](/Users/Zhuanz/chat-mirror/carpool/carpool/health.py:153) 在页面看似登录时，API 500 或无响应仍返回 `ok`。

[health.py:213](/Users/Zhuanz/chat-mirror/carpool/carpool/health.py:213) 用 `egress_drift` 覆盖 challenge/session_dead，可能使只识别原状态的恢复逻辑失效；比较对象是当前 egress 配置，不是不可变的 profile 建档锚点。

[profiles.py:65](/Users/Zhuanz/chat-mirror/carpool/carpool/profiles.py:65) 允许无 egress 建档，[accounts.py:133](/Users/Zhuanz/chat-mirror/carpool/carpool/accounts.py:133) 则默默直连。

**修法：**将认证、页面、生成、出口拆成独立状态，允许同时报告失败；漂移继续只告警，不覆盖 challenge。直连必须是显式策略并有固定锚点，不能把缺配置等同于固定出口。生成健康来自实际完整发送证据，不能从登录页或 HTTP 200 推导。

**P2：文档和验收工具正在强化错误结论。**

- [JUMPBOX.md:74](/Users/Zhuanz/chat-mirror/docs/JUMPBOX.md:74) 及后文回滚步骤将 DNS 与防火墙解锁顺序写得不一致。应先放通并验证回源，再切 DNS，避免回滚导致全站断流。
- [_e2e_journey.py:103](/Users/Zhuanz/chat-mirror/carpool/tools/_e2e_journey.py:103) 将 CF 挑战归为入站故障，会误诊本次上游挑战场景。
- 单条发送、强制要求 URL 变成 `/c/<id>`，不能证明同会话第二条/第三条正常；仓库已有成功后 URL 留在 `/` 的历史记录。
- 文档不能同时把 WS 写成必需通道，又记录 WS 拒绝时发送正常而不说明适用 build/功能分支。

**4. 必须补的测试断言**

| 领域 | 必须断言 |
|---|---|
| 当前发送断点 | 当前 bundle 中 WS 成功/拒绝的对照；Sentinel HTTP 200 但业务失败、promise reject/timeout 的对照；准确记录最终 POST 是否调用。真实验收为同一 conversation 连发至少三条，每条收到有效终结和 assistant 内容。 |
| WS 路由与认证 | HTTP 与 WS 使用两个不同假主机；p2/p3/p5/p13 均正确；query 编码保持；Host/SNI/Origin 正确；子协议选中与未选中；stand-in 不误传、真实凭据不下发、不进日志。 |
| WS 生命周期 | CLOSE、合法关闭码、ping/pong、分片、二进制、异常 UTF-8、握手超时、客户端断开、取消清理；长连接占满后 HTTP/refresh 仍能完成。 |
| seat 边界 | 他人 conversation/file 在 prepare/send/retry 中均于上游调用前拒绝；跨 seat topic 订阅及推送拒绝；seat 释放、过期、账号禁用后已有 WS 被关闭。 |
| 凭据防泄漏 | 空初始 AT、刷新后新 AT、再次轮换、HTML/转义 JSON/错误响应/超限响应；session cookie `.0/.1/.2/...`；备用域收不到未授权 bearer/cookie，也不能污染主 jar。 |
| profile 与版本 | 新旧 producer/consumer 四组合；缺失、空、坏 profile 区分；所有配置入口推进正确版本；并发旧结果不能覆盖新版本；刷新不改固定机器；slot 导出期间换绑被拒；多 slot 出口不串用。 |
| shim 与浏览器 | 在实际 CSP 下先于页面业务脚本执行且只执行一次；显式 UTC、DST/历史日期、platform/UA-CH 形状、换号设备 cookie、iframe/worker 的边界；切号/304 不复用旧身份。 |
| HTTP/SSE | gzip/br 二进制长度正确；HTTP/2 完整传输；慢首包、流中停顿、断连、200 内错误不判成功；取消后上游任务和名额都释放；超限不跳过安全过滤；prompt 含镜像 URL 仍不被改写。 |
| 健康与回归 | 登录页＋API 500 不为健康；200 错误 JSON 不为成功；challenge 与 drift 可同时存在；无 egress 显式分类；上游 CF 不误判为入站 CF。 |

现有 [test_ws.py:24](/Users/Zhuanz/chat-mirror/mirror-mvp/tests/test_ws.py:24) 使用 HTTP/WS 同主机的 echo 服务，天然隐藏了本次主机错误；只测文本往返也覆盖不了子协议、权限和关闭。身份测试主要验证字典和 HTML 字符串，无法证明浏览器实际执行，更无法证明固定机器。

**5. 本轮验证证据**

在 `mirror-mvp` 实际执行：

```bash
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B -m pytest \
  -p no:cacheprovider -s -q \
  tests/test_identity.py tests/test_policy.py \
  -k 'not 端到端 and not 两个号'
```

结果：**33 passed，3 deselected**。

另以纯内存、合成数据确认：空 AT Worker 的 token 泄漏、跨 seat conversation 进入上游、前导空白 JSON 绕过归一化、轮换 token 绕过快速过滤、cookie 删除语义错误、shim 时区/平台/设备残留问题。shim 经 `node --check` 语法通过，问题是机制和语义，不是 JavaScript 语法错误。

未运行生产请求、真实账号 E2E 或独立 `codex review`。当前现场精确到函数的根因，仍缺当前前端 bundle 的 await 链与脱敏阶段轨迹；**修正 WS authority 只能证明修正了一个确定错误，不能作为“发送已修复”的验收证据。**

