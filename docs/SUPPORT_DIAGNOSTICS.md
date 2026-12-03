# 按用户 ID 排查故障

目标：用户提供本站用户 ID 和问题描述后，运营可以查到其近期入口、授权、初始化、上游响应和生成结束记录，不要求用户先提供开发者工具截图。以下记录从安装本次版本后开始生效，不能补回过去未记录的信息。

## 日志覆盖现状

完整覆盖表、生产留存核验和待补齐项见 [核心链路日志覆盖审计](OBSERVABILITY_AUDIT.md)。现有记录尚不能证明客户端非空回复或端到端成功；14 天清理条件也不保证保留完整 14 天。

## 查询

在项目目录运行（仅依赖 Python 标准库，不读账号凭据）：

```sh
python scripts/support_trace.py 本站用户ID --hours 24 --limit 500
```

在当前服务器容器运行：

```sh
docker exec chat-mirror python scripts/support_trace.py 本站用户ID --hours 24 --limit 500
```

默认读取 `data/diagnostics`。自定义数据库目录时，使用 `--directory 数据库所在目录/diagnostics`。结果是按时间排列的 JSON 行；`ts` 是 UTC Unix 秒，可以转换为北京时间。默认返回最近 200 条，最多 10000 条；事件较多时缩小时间窗口或增加数量。没有结果会输出明确提示，不代表用户没有遇到问题。

## 看哪些字段

| 问题 | 证据 |
| --- | --- |
| 点入口后有没有到达服务器？ | `/chat/...` 的 `website_identity_bound`、`request_end`，随后镜像的 `identity_bound` |
| 是哪个权益、哪个上游账号？ | `user_id`、`entitlement_id`、`tier`、`account_id`；继续旧试用历史时保留切换前后的 identity 事件 |
| 同一次请求经历了什么？ | 按服务端生成的 `request_id` 关联。HTTP 响应也带 `X-Request-ID` |
| 是不是同一个浏览器页面？ | `page_id` 关联该页面 fetch 请求与 `browser_report`，仅作诊断线索，不能作为授权依据 |
| 慢在哪里？ | `ttfb_ms` 是响应头前耗时；`duration_ms` 是该事件耗时。`timing_*` 是授权、凭据、上游等已有阶段；长 SSE 的总时长不等于页面加载耗时 |
| 为什么失败？ | `reason` 区分授权拒绝、凭据不可用、历史访问拒绝、正常功能策略、socket 引用失效；`upstream_status` 和 `error_type` 指示上游状态或异常类型。应用抛出的异常还记录 `error_location` 文件名和行号，不记录异常文本或局部变量 |
| HTTP 200 但生成失败？ | 看 `generation_end.error_frame`、`network_kind`、`terminal`、`outcome`，不能单看 HTTP 状态。`usage_id` 对应已有用量记录 |
| 哪条网络出口？ | `proxy_id` 是代理配置摘要，同配置可关联。不是代理地址或密码；更换配置后摘要随之变化 |
| 浏览器有错、服务端却没看到对应请求？ | `browser_report` 的 `category`、`operation`、`related_request_id`；它是客户端报告，不是服务器确认的故障根因 |

建议先找错误或超慢的 `request_end`，再按其 request_id 看前面的身份、上游、生成事件。浏览器 HTTP 错误上报的 related_request_id 指向失败请求。`account_surface_policy` 通常是产品主动关闭功能，不能当作网络故障；WebSocket 403 必须结合 reason 判断。

## 记录边界

- 身份来自服务器已验证会话，客户端提交 user_id/account_id 不会生效。已失效但数据库仍有记录的同域会话标记 `rejected_session`，只用于归因，绝不放宽访问授权。
- 浏览器上报只接受已登录、同源请求；每用户每进程每分钟最多 30 次，body 最多 2 KiB。浏览器每页最多 24 次并去重，不重试失败上报。多 worker 的限额分别计算。
- 浏览器记录 HTTP 失败、fetch 网络失败、JS/资源错误和未处理 Promise 拒绝，不读取正文、不发送错误原文或堆栈。不改写响应内容，不缓冲流，不向第三方请求附加追踪头。
- 新结构化记录不收集聊天正文、邮箱、Cookie、AT/ST/RT、完整 URL、查询参数或 WebSocket capability。动态路径段统一替换为 `:id`。现有业务日志不是这份结构化存储的一部分。
- 公共静态文件不逐请求写诊断日志；页面内资源加载错误会尽可能上报。完全离线、上报也被阻断、JS 尚未运行、进程突然终止、会话映射已清理等情况仍可能缺证据。日志能定位故障环节，但不保证每次都直接得出上游内部根因。

## 存储与故障处理

诊断文件位于数据库旁的 `diagnostics/`，随现有 data 挂载保留，部署替换容器不会丢失。每 worker 使用独立文件，8 MiB 轮转，最多 3 个备份。每分钟按最近修改时间清理超过 14 天的旧文件和合计超过 128 MiB 的旧文件。当前写入文件不删除，所以多 worker 下总量允许短暂超出上限。保留窗口受容量约束，并非承诺保留完整 14 天。

写入使用容量 4096 的后台队列，不阻塞聊天。队列满或磁盘异常时丢弃诊断记录，stderr 每分钟最多提示一次 `support_diagnostics_dropped`。看到该提示先查磁盘、挂载权限及日志流量；不能把没有日志当成没有故障。强杀进程时尚在队列中的少量事件可能丢失。目录权限 0700，初始日志文件 0600；只向有运维权限的人开放查询。

## 报障用户的真实登录态回归

修复用户报障后，必须回到**该报障用户的短期诊断登录态**验证，不能只用管理员、测试账号或直接打开的 Plus/Pro 页面代替。默认从 Dashboard 出发，点击该用户实际拥有的套餐入口，重走发生故障的完整路径。验证可由运营手动操作，也可由 Codex 使用 browser-use 操作真实有头浏览器。

1. 在受限的工单或本地诊断记录中关联报障用户、报障时间、症状、根因与修复版本；共享文档不写用户邮箱、凭据或聊天正文。
2. 在授权范围内，使用现有服务端会话机制创建独立、可撤销的短期诊断会话（本次实践为 30 分钟），绑定报障用户原有身份和权益。不要重置密码、扩大权益或撤销用户自己的会话。凭据仅驻留内存，不写日志、截图或 Git。
3. 使用隔离浏览器上下文登录 `/dashboard`，确认没有跳回登录页、套餐入口属于目标用户。由 Dashboard 点击实际入口，检查页面与输入框是否完整加载，发送最小测试消息并确认非空回复，再刷新确认页面与历史可用。测试消息会写入用户历史，应仅在授权的诊断范围内发送；慢的问题记录入口到可用、发送到首字及完成耗时，必要时复现用户网络条件。
4. 交给运营手测时，将 Dashboard 窗口展示并保留，告知到期时间；代理自动验证时，用页面状态、必要的脱敏截图和关联请求日志留证。会话失效或跳转登录页时先确认原因，不能仅凭跳转就断定是自然到期。
5. 记录操作者、时间、修复版本、验证路径、结果与剩余问题。自动验证结束后撤销本次诊断会话、关闭任务浏览器；交接手测的窗口保留至用户结束，关闭后撤销，且保留短期过期兜底。不要影响用户原有浏览器或其他会话。

“已打开登录态”不等于“已完成操作验证”；一次正常回归也不能单独证明间歇性慢或空消息的根因已经消除。

### 2026-09-29 实践记录

- 第一位报障用户：运营先确认 Plus 正常，随后要求从同一用户 Dashboard 入口重走流程，并反馈手测无问题。
- 第二位反馈慢的用户：已交付独立的 Dashboard 短期登录态供运营手测；尚未收到结果，不能记为通过。
- 后续同类修复沿用以上流程，操作者可以是运营，也可以是使用 browser-use 的 Codex。用户身份与诊断会话细节仅保留在受限记录中。

## 自动化诊断测试

### 旧会话分类遇到上游 429

继续旧会话前的历史分类读取若收到上游 429，镜像返回 429 和 `Retry-After`，不再转成无法分类的 503。秒数和 HTTP 日期都会转成向上取整的等待秒数；缺失、过期或无法解析的等待时间使用 30 秒，有效的长等待时间不会被缩短。

同一上游账号、工作区、上游地址和会话在冷却期内不会重复发起分类读取，返回的等待秒数随剩余时间减少。到期后的用户请求会重新读取历史。冷却记录仅存在当前进程，最多 4096 项；重启、多 worker 或容量淘汰可能提前触发新的分类读取。这不是跨进程限流保证。成功的 Chat 分类继续使用原有短期证明缓存；Work、未知来源和授权失败不会获得 Chat 证明，原有历史归属检查仍然生效。

生成请求返回 429 时，页面显示等待秒数并保留草稿，是否携带自定义拒绝头不影响提示。等待结束后由用户检查记录并手动重试，页面不会自动重发生成请求，也不读取或缓冲生成流。该改动只处理历史分类的限流恢复，不证明真实上游可用或账号权限正常。

本地回归命令（浏览器用例会启动并关闭隔离的后台有头 Chrome）：

```sh
PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest tests/test_incident_recovery.py tests/test_work_policy.py tests/test_chat_ui_policy.py tests/test_incident_recovery_browser.py -q
```

### 刷新会话时历史详情受限

`/c/<UUID>` 返回 200 只表示页面已加载；侧栏来自本地记录，不代表上游详情可读。2026-09-29 的同用户、同会话对照确认：单数详情 `/backend-api/conversation/<UUID>` 可返回 200，而复数详情 `/backend-api/conversations/<UUID>` 返回无等待头的 429。原先共享冷却会把复数失败扩大到单数回退，现在两种端点分别冷却，同端点别名仍抑制重复读取。功能保护中的复数详情使用 `history_paginated`，管理员显示为“分页历史详情”。

首次 429 保留错误正文与状态，等待头转成正整数秒并覆盖实际功能冷却；有效长等待不缩短。未启用功能保护且没有可用等待头时，同端点重复读取抑制为 5 秒。旧持久 `history` 状态保留到原截止时间，随后由正常成功探针清除，未迁移或重置。排障时同时看 `X-History-Cache`（`miss`／`hit`／`coalesced`／`cooldown`）、`Retry-After` 和关联 `upstream_response`，区分真实上游失败与本地冷却返回。

当前 canonical 会话的详情 GET 返回 429 或带有效等待头的 503 时，页面保留“重新打开此会话”入口，即使官方界面退回首页也不消失。倒计时结束仅启用按钮，用户点击才重新打开原会话；同会话单数回退成功会清除旧提示。关闭、离页或进入另一条会话时清理提示。401／403／404、其他会话、非详情或跨源请求不使用此提示，不自动读取历史或重发生成请求。等待时间是最早重试时间，不保证上游届时恢复。

```sh
PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest tests/test_history_recovery.py tests/test_history_reads.py tests/test_chat_protection.py tests/test_history_recovery_browser.py -q
```

### 诊断链路

```sh
.venv/bin/python -m pytest tests/test_diagnostics.py tests/test_generation_feedback.py tests/test_request_timing.py tests/test_chat_access.py tests/test_chat_ws_sessions.py tests/test_ws_relay.py tests/test_chat_entry.py tests/test_chat_ui_policy.py tests/test_public_encoding.py -q
node tests/diagnostics_browser.cjs
```

浏览器验证用隔离的本地故障服务，后台有头运行，覆盖初始化 400、网络断开、JS 错误、原始响应可读及敏感内容不进入上报。它不等于真实上游聊天或部署后验收。
## 商业原席位单文件验收

商业镜像默认关闭。可在镜像现有 `MIRROR_STATE` 挂载设置 `support-download.key`（由镜像进程用户持有的 0600/0400 普通文件），再启动新版镜像；也可显式设置 `MIRROR_SUPPORT_DOWNLOAD=1` 和独立的 `MIRROR_SUPPORT_DOWNLOAD_OPERATOR_KEY`。先更新控制面再启用镜像功能。公开商业反代继续拒绝 `/internal/`，只允许运维从受控内网调用。启用前核对待验收版本和账号的实际运行实例。

1. 从工单核对 `case_id`、`account_id`、`seat`、`conversation` 及 `filename`。如果已有文件卡片实际请求的消息 ID，可加 `message` 缩小范围。工具只在该会话内识别 `/mnt/data/` 或 `/workspace/` 下唯一的同名文件链接，保留实际目录，有歧义即停止。
2. 受控操作端通过镜像内网 POST `/internal/support-download/verify`，请求体只包含上述字段，凭受控的 `x-chatshare-support-key` 鉴权。控制面核对活跃商业租约、绑定、原会话归属和实例；下载各跳及交付前重新核对。单次最多 30 秒，不挪用或释放用户的在席权益。
3. 以返回的审计号关联 `support_download.open`、`support_download.verified` 或 `support_download.failed`、`support_download.close`。`close` 只代表本次诊断访问结束，不代表用户的原席位被释放。

`verified=true` 表示该次请求拿到结构有效的 PPTX，结果包含字节数、幻灯片数和审计号。浏览器原生文件卡片与办公软件打开结果需分别记录。`424` 附带失败阶段及状态码，`429` 表示已有检查运行中。当前单次上限 32 MiB。无客服浏览器登录态，不回传原文件或签名链接。
