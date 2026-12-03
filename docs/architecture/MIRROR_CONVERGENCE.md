# 镜像代码收敛报告（Phase 2.1）

- 日期：2026-11-20
- 商业侧（唯一收敛基线）：`work/commercial-renewal-capacity/mirror/mirror`，HEAD `064e09b4`
- 公益侧（只读参考）：`work/public-release-immediate/mirror-mvp/mirror`
- 任务书给定的差异表只列了 7 个文件 + `breaker_signals.py`。实际对两棵树做逐文件比对后，
  **另有 16 个文件不同**（见 §4）。本报告以实际树为准：任务表覆盖的 7 个文件做逐 hunk 判定，
  多出来的文件单独给出范围与结论。
- 行号说明：公益侧是只读快照，行号稳定；商业侧 `app.py` 在本报告写作时正被另一个 Agent
  修改（N5/N8 安全修复），行号会漂移。因此商业侧锚点以「函数/注释名 + 当时行号」给出，
  函数名是权威锚点。

## 0. 结论摘要

| 判定 | 数量（按 hunk 组） | 含义 |
|---|---:|---|
| `port-to-commercial` | 7 | 公益侧有、商业侧缺，且不改变既有用户语义；已移植 |
| `needs-decision` | 8 | 属于 `port-to-commercial` 的候选，但会改变现有用户行为或需要跨文件功能决策；未移植 |
| `port-to-public` | 14 | 商业侧更新/更严，公益侧应反向吸收；公益树只读，本次未动 |
| `keep-both (adapter)` | 9 | 两套部署语义各有存在理由（公益站 header、breaker、carpool 命名等）；统一时需要适配层 |
| `obsolete` | 6 | 一方是另一方的旧版本或严格子集；不应合并 |

本次实际改动的文件：`mirror/mirror/app.py`、`policy.py`、`observability.py`、`tab_binding.py`
及对应测试。**没有**改 `mirror/control/**`、`tests/test_unification_isolation.py`、公益树，
没有新增依赖，没有部署，没有提交。

---

## 1. 任务表内的 7 个文件 + `breaker_signals.py`

### 1.1 `app.py`（商业 3094 → 公益 3184；diff 586 行，60 个 hunk）

差异不是「公益更新」，而是四类混在一起：**命名分叉**、**公益站专有功能**、**商业侧更新**、
**本次可移植的通用修复**。

| # | 内容 | 商业锚点 | 公益锚点 | 判定 | 说明 |
|---|---|---|---|---|---|
| A1 | `control_*` → `carpool_*` 全量改名 | `_forward` / `create_app` / `internal/probe` 内多处；`config.py:154-190` | 对应 `carpool_*`；`config.py:152-176` | `keep-both (adapter)` | 部署环境变量合同不同；改名会让现有部署全部失效，必须由运维决策 |
| A2 | `managed_sessions` → `public_benefit` | `config.py:100,287`：`managed_sessions=bool(control_origin)` | `config.py:100,267`：`public_benefit=MIRROR_PUBLIC_BENEFIT==1` | `keep-both (adapter)` | 商业的开关是「配了控制面就开」；公益是显式部署模式。不是重命名，是语义分叉 |
| A3 | 发送流：无 `idle_budget` 时也走心跳路径 | `_send_stream` `app.py:292-309` | `app.py:280-300` 仍用 `wait_for` | `port-to-public` | 商业侧修过「长时间静默导致 downstream_disconnected」；公益是旧实现 |
| A4 | 下游断开分类 | `app.py:352-358`（本次移植） | `app.py:326-338` | `port-to-commercial` | **已移植**：`GeneratorExit`/`CancelledError` 记 `cancel`，不再冒充上游失败 |
| A5 | `_file_stream` 文件传输计量 | — | `app.py:494-502` | `needs-decision` | 依赖 file binding / library 功能 |
| A6 | `SWITCH_NOTICE_COOKIE` | — | `app.py:754-755`、`1483-1487` | `keep-both (adapter)` | 公益站「换号提示」一次性 cookie；商业控制面无此语义 |
| A7 | `_attach_set_cookies(clear_existing=...)` | `app.py:168-190` | `app.py:788` 无此参数 | `port-to-public` | 商业侧避免静态资源清 cookie（Nginx 缓存考虑），公益是旧版 |
| A8 | `_no_pass` 的 `x-chatshare-denied` 条件化 | `app.py:1001-1022`（本次移植） | `app.py:984-1014` | `port-to-commercial` | **已移植**：无 pass 的 401 不再让标签页误判「席位失效」 |
| A9 | T3：cooldown 期间返回最后一次完整对话副本 | — | `app.py:1058-1102` 定义，`1161/1782/2128/2298` 使用；`tab_binding.py:238-248` | `needs-decision` | 把 429 变成 600 秒内的旧 200，改变用户可见语义与上游压力模型 |
| A10 | file binding 查询剥离与指纹 | — | `app.py:1401-1418` | `needs-decision` | 安全敏感的签名文件 URL；跨 app/seats/policy |
| A11 | 入口兑换 / 放座 / 读者接口的命名与语义 | `app.py:1450-1535` | `app.py:1446-1530` | `keep-both (adapter)` | 同一接口两套部署名；另外商业有 `request_resources.expires_at` 硬到期（`lifecycle.py`） |
| A12 | `auth/logout` 也走本地恢复页 | `app.py:1612-1621`（本次移植） | `app.py:1654-1660` | `port-to-commercial` | **已移植**：SPA 退出路由不再落到官方登出壳 |
| A13 | `/__chatshare/tab-binding` 响应头：account/quota/idle | `app.py:1670-1690` 只发 idle/running/recovery | `app.py:1679-1688` 另发 account-name/account-unavailable/quota | `keep-both (adapter)` | 公益额度与账号目录语义；商业控制面不产生这些值 |
| A14 | 按账号 `pool_policy` 选择策略（`for_account`/exclusive） | `app.py:1665-1675`、`policy.py:1137-1181` | `app.py:1694-1706` 仅按 plan | `port-to-public` | 商业的独享账号能力；公益没有该容量模型 |
| A15 | `authorize_share` / `authorize_preferences` | `app.py:1710-1725`、`policy.py:1325-1368` | 公益无这两道校验 | `port-to-public` | 商业侧更严：分享与偏好写入逐字段校验 |
| A16 | 上传/任务 admission 的 `public_tasks.Denied` | — | `app.py:1977/2142`、`public_tasks.py:116-129` | `keep-both (adapter)` | 公益站用 401/403 表达「席位/额度结束」；商业控制面不是这个协议 |
| A17 | 上传冷却按 endpoint 计费 + `rejection_code` | `app.py:2027-2032`、`upstream.py:524`、`upload_flow.py` 1 参接口 | `app.py:2111-2120`、`upstream.py:524`、`upload_flow.py` 2 参接口 | `needs-decision` | 改变冷却语义（不再跨 endpoint 共享）与请求量 |
| A18 | `breaker_signals` 的 401 / 匿名文档信号 | — | `app.py:2262-2267`、`2567-2580`；`breaker_signals.py` | `keep-both (adapter)` | 公益健康权威在站点；商业权威是 `mirror_control.account_health` |
| A19 | library 下载的重定向与响应头 | — | `app.py:2396-2430` | `needs-decision` | 新文件族，扩大授权面 |
| A20 | 沙箱 context 404 修复（`recover_context`） | `app.py:2665-2678`、`generated_files.py:98-169` | 公益已删除 | `port-to-public` | 商业侧能按本轮工具证据重放一次 GET；公益退化为 404 |
| A21 | 分享永久链接重写 | `app.py:2425-2427`、`rewrite.py:465-483` | 公益已删除 | `port-to-public` | 商业把 `/s/` 链接还原为官方可分享 URL |
| A22 | `producer_finished` 的字节/断连诊断 | `app.py:2748-2760` | 公益简化为 `release_resources` | `port-to-public` | 商业侧能区分消费端断开与上游失败 |
| A23 | 沙箱子域名的 WebSocket Origin | `app.py:2860-2890`、`_sandbox_label_origin` | 公益只接受 apex | `port-to-public` | 商业侧允许 `<label>.<apex>` 的 widget 订阅；仍是本机 socket |
| A24 | WS 中继的 pass 到期强制与结束归因 | `app.py:2955-3020`、`observability.py:145-184` | 公益删除了 `access_deadline` 与 `ended_by` | `port-to-public` | 商业侧在长连接内也执行 pass 到期；公益没有 |
| A25 | 有界 body 线程池 | `app.py:3093-3130`（本次移植） | `app.py:3076-3115` | `port-to-commercial` | **已移植**：`MIRROR_BODY_WORKERS`，默认 4，上限 16 |
| A26 | 入口文档成功率回报 + pass 续期 | — | `app.py:3157-3184`、`ledger_sync.py:213-220` | `keep-both (adapter)` | 公益站入口健康协议；商业控制面无对应端点 |

**app.py 中已移植的 4 组**：A4、A8、A12、A25。其余未移植项逐条见 §5。

### 1.2 `entry.py`（商业 186 → 公益 245；diff 107 行）

| # | 内容 | 商业锚点 | 公益锚点 | 判定 | 说明 |
|---|---|---|---|---|---|
| E1 | 深林品牌 `_PAGE_STYLE` + `_styled()` | 无；页面用内联旧样式 `_LANDED:123`、`_REFUSED:145` | `entry.py:122-145`、`190-191` | `needs-decision` | 这是品牌决策（象牙/森林/衬线），不是收敛修复；商业站当前品牌不同 |
| E2 | 落地页 `body class="landing"` | `_LANDED:123-143` | `_LANDED:153-170` | `needs-decision` | 与 E1 同属品牌 |
| E3 | 拒绝页 card 结构 + 空错误号省略 | `_REFUSED:145-160`、`refused:168` | `_REFUSED:175-187`、`refused:200-208` | `needs-decision` | 「空错误号不显示」是好细节，但需要 E1 的结构；整体随品牌一起决策 |
| E4 | `account_unavailable()` T1 本地页 | 无 | `entry.py:211-228` | `keep-both (adapter)` | 公益 T1 兜底；文案明确写「公益站」，不能直接给商业用 |
| E5 | `auth_recovery` 文案改为公益站 | `entry.py:174-186` | `entry.py:231-245` | `needs-decision` | 商业文案是通用「使用镜像无需登录」；公益文案不可直接复用 |

结论：`entry.py` 的差异几乎全部是品牌与公益文案。**没有任何 hunk 判为 port-to-commercial。**

### 1.3 `generated_files.py`（商业 293 → 公益 197；diff 248 行）

| # | 内容 | 商业锚点 | 公益锚点 | 判定 | 说明 |
|---|---|---|---|---|---|
| G1 | 沙箱下载的「错误 message_id」证据修复 | `producing_message:18-59`、`_context_cache:62-73`、`remember_contexts:76-95`、`recover_context:98-169`；`app.py:2665-2678` 调用 | 公益整体删除 | `port-to-public` | 商业侧按本轮工具输出重放一次 GET，只修 `{'detail':'Library file not found'}` 的 404；公益应吸收 |
| G2 | library 路由识别 | 无 | `_LIBRARY:14`、`library_file:17-19` | `needs-decision` | 新文件族；需同时改 `policy.py`、`capabilities.py`、`app.py`、`seats.py` |
| G3 | descriptor 中 library 文件认领 | `observe_descriptor:171-191` 只认 estuary | `observe_descriptor:22-49` | `needs-decision` | 与 G2 同一功能 |
| G4 | 实时图片预览注册（工具未完成状态） | `observe_image_message:194-240`（`live=True`，允许 `in_progress` 的 `multimodal_text`） | `observe_image_message:51-89` 要求 `finished_successfully` | `port-to-public` | 商业侧修过「首张图片下载失败变灰占位」；公益回退成旧行为 |
| G5 | `observe_images_stream` 的 `live` 参数 | `observe_images_stream:256-291` | `observe_images_stream:105-141` | `port-to-public` | 与 G4 配套 |
| G6 | 原生文件 URL 的签名绑定 | 无 | `BINDING_PARAM:145`、`file_resource:149-167`、`bind_url:170-183`、`verify_binding:185-197` | `needs-decision` | 安全敏感：给 iframe/原生下载加 `__cs_file` 签名；需 seats/policy/app 协同 |

结论：`generated_files.py` 的 +96 行不是三个小修，而是**两个跨文件功能**（library 下载、
签名文件 URL）加一处**旧行为回退**（live 预览）。没有可单独搬运的 port-to-commercial hunk。

### 1.4 `observability.py`（商业 737 → 公益 667；diff 162 行）

| # | 内容 | 商业锚点 | 公益锚点 | 判定 | 说明 |
|---|---|---|---|---|---|
| O1 | `route_template` 的已知路由词 | `route_template:97-106` | `route_template:97-108` 多 `library/download_redirect/interpreter/content/estuary` | `port-to-commercial` | **已移植**：纯日志可读性，无行为变化 |
| O2 | `boundary_error`（区分 policy/seat/capacity） | `boundary_error:137-142`、`decision:128` 使用 | 公益直接写 `stage` | `port-to-public` | 商业侧能把本地拒绝与上游登录失败分开 |
| O3 | `ws_ended` 的类型化签名与归因 | `ws_ended:145-184` | `ws_ended:133-167` 普通参数、注释更旧 | `port-to-public` | 商业侧记录 ended_by/关闭码/空闲时长 |
| O4 | 持久化去重（boundary 不重复计数） | `emit:221-258` | `emit:169-247` 无 `persist` 抑制 | `port-to-public` | 商业侧避免一次拒绝记两遍 |
| O5 | 流错误分类 `stream_error_class` + `Completion.failed/error` | `stream_error_class:327-339`、`Completion:342-383` | 公益无 | `port-to-public` | 商业侧把 rate_limit/auth_session/5xx 分开 |
| O6 | Middleware 的 WS 关闭码、客户端断开、异常类型 | `Middleware:558-700` | `Middleware:515-627` | `port-to-public` | 商业侧诊断更完整 |
| O7 | `error_class` 允许集合新增 policy/seat/capacity/origin/decode/request | `Reporter:441` | 公益无这些值 | `port-to-public` | 本地拒绝不应被重置成 `unknown` |
| O8 | `control_*` / `x-mirror-internal-key` vs `carpool_*` / `x-carpool-key` | `internal_headers:536`、`trusted_caller:548` | `internal_headers:499`、`trusted_caller:506` | `keep-both (adapter)` | 部署身份协议不同 |

结论：唯一可移植项是 O1（已移植）。O2–O7 是商业侧领先，应反向给公益。

### 1.5 `policy.py`（商业 1368 → 公益 1272；diff 124 行）

| # | 内容 | 商业锚点 | 公益锚点 | 判定 | 说明 |
|---|---|---|---|---|---|
| P1 | Closed 标签里的 Excel (XLSX) | `policy.py:58-61` | 公益缺少两行 | `port-to-public` | 商业侧界面文案更全 |
| P2 | `tools: frozenset | None` + `account_wide` | `Policy:208-209` | 公益 `tools: frozenset`，无 `account_wide` | `port-to-public` | 商业独享账号需要「关闭全部工具」与账号宽授权 |
| P3 | `for_account()` / `exclusive_restricted()` | `policy.py:1137-1181` | 公益无 | `port-to-public` | 商业的独占策略；与容量模型绑定 |
| P4 | `image_safety_preview` POST 白名单 | 本次移植 `Policy.match:237-242` | `policy.py:232-243` | `port-to-commercial` | **已移植**（并把 `file_` 放宽为 `file[-_]`，与商业文件 id 规则一致） |
| P5 | library 路由白名单 | 无 | `Policy.match:238-240`、`seat_content_id:1040-1043` | `needs-decision` | 与 G2/G3 同一功能 |
| P6 | `authorize_share()` / `authorize_preferences()` | `policy.py:1325-1368` | 公益无 | `port-to-public` | 商业侧对分享与偏好写入做逐字段校验 |
| P7 | 策略来源：账号 `pool_policy` vs plan | `policy.py:1137`、`app.py:1665` | `policy.py:1130` 仅 plan | `keep-both (adapter)` | 容量模型合并时再统一（任务 2.2/2.3） |

### 1.6 `tab_binding.py`（商业 176 → 公益 304；diff 206 行）

| # | 内容 | 商业锚点 | 公益锚点 | 判定 | 说明 |
|---|---|---|---|---|---|
| T1 | `authExit()`：拦截 SPA 的 `/auth/*` 路由 | 无 | `tab_binding.py:43-83` | `needs-decision` | 会改变商业 SPA 的路由行为；文案与「公益站无需登录」绑定 |
| T2 | `mountAccountName()` 侧栏账号目录 | 无 | `tab_binding.py:85-107` | `keep-both (adapter)` | 依赖 `x-chatshare-account-name`，商业控制面不发送 |
| T3 | `showQuota()` 额度条 | 无 | `tab_binding.py:113-145` | `keep-both (adapter)` | 依赖 `x-chatshare-quota`；公益额度模型 |
| T4 | `idleStatus()`：账号不可用 / idle 警告 | `taskStatus:46-49` 仅清任务恢复条 | `tab_binding.py:146-171` | `keep-both (adapter)` | 公益的 900 秒空闲释放语义 |
| T5 | `interact()`：可信输入续租 | 无 | `tab_binding.py:172-185` | `keep-both (adapter)` | 公益站空闲续租协议；商业是硬到期 |
| T6 | `notice()`：dialog + 草稿保留 → aside | `notice:58-79` 保留草稿、modal | `notice:194-205` 删掉草稿保留 | `obsolete`（公益侧） | 商业版本更完整；公益这里是回退，不应移植 |
| T7 | `uploadNotice()` 15 秒自动消失 | `uploadNotice:80-100` 不自动消失 | `uploadNotice:206-226` `shownAt` + 15s 移除 | `needs-decision` | 改变提示生命周期；属 UX 策略 |
| T8 | 上传成功后清除旧提示 | 本次移植 `inspect:104-110` | `tab_binding.py:230-233` | `port-to-commercial` | **已移植** |
| T9 | 历史副本年龄提示 | 无 | `tab_binding.py:238-248` | `needs-decision` | 依赖 T3/`x-chatshare-history-copy-age` |
| T10 | 历史响应守卫 `guardHistoryResponse` | `window.fetch:121-123` + `history_guard.js` | 公益无 | `port-to-public` | 商业侧对历史响应做额外保护 |
| T11 | 导航取消（auth 跳转） | `tab_binding.py:154-160` | 公益删除 | `port-to-public` | 商业侧阻止已标记的 409/401 后导航，保住草稿 |
| T12 | `verify()` 用 `taskStatus` vs `idleStatus` | `verify:144-150` | `verify:283-289` | `keep-both (adapter)` | 商业只做任务状态；公益做续租与额度 |
| T13 | SCRIPT 注入 `history_guard.js` | `tab_binding.py:181-183` | 公益只注入 `task_status.js` | `port-to-public` | 与 T10 配套 |

### 1.7 `upstream.py`（商业 916 → 公益 850；diff 158 行）

商业侧 mtime 更新（2026-11-19 11:58），公益快照更旧。

| # | 内容 | 商业锚点 | 公益锚点 | 判定 | 说明 |
|---|---|---|---|---|---|
| U1 | `PROBE_TIMEOUT_SECONDS=25` + 探活超时包装 | `upstream.py:54`、`Gate.probe:683-700` | 公益无 | `port-to-public` | 控制面收集器 40 秒断开前的部分诊断 |
| U2 | 静态/runner/sandbox 直连会话 | `_new_session(direct=...)`、`_session_for:325-355` | 公益无，全部走代理 | `port-to-public` | SOCKS5 对静态资源/runner/sandbox 回 curl:97；商业有实测 |
| U3 | WS keepalive 的取消等待 | `_ws_keepalive:337-352`（`asyncio.gather`） | 公益用 `contextlib.suppress` | `port-to-public` | 等价但商业版本对非 CancelledError 更稳 |
| U4 | 探活身份/套餐状态机（`identity_state`/`tier_state`/`probe_stage`/bearer） | `_probe:700-812` | 公益 `_probe:690-800` 更旧 | `port-to-public` | 商业侧修过「健康号被判 session_dead」 |
| U5 | `upload_flow.check(self)` | `upstream.py:524` | 公益 `check(self, path)` | `needs-decision` | 与 A17 的 endpoint 冷却绑定，见 `upload_flow.py` |

结论：`upstream.py` 没有 port-to-commercial；差异几乎全是商业侧领先。

### 1.8 `breaker_signals.py`（公益新增 88 行）

| 内容 | 公益锚点 | 判定 | 说明 |
|---|---|---|---|
| 匿名文档结构判定（`anonymous_document`） | `breaker_signals.py:46-78` | `keep-both (adapter)` | 基于 2026-11-03 的实测样本；商业侧健康权威是 `mirror_control.account_health` |
| core 401 信号（`observe_status`） | `breaker_signals.py:81-84` | `keep-both (adapter)` | 通过站点 durable outbox 上报；商业控制面无 `breaker/signal` 消费端 |
| `MIRROR_ANON_DOCUMENT_FALLBACK` 灰度开关 | `breaker_signals.py:30-31` | `keep-both (adapter)` | 默认关闭，避免误判健康号 |

**不移植。** 移植它需要同时移植 `ledger_sync.BEST_EFFORT`、站点 `/internal/breaker/signal`
和匿名文档回退，属于公益健康链路，不是镜像收敛。

---

## 2. 已移植的 hunk（7 组）

每组的公益来源都写进了代码注释。

| # | 文件 | 变更 | 公益来源 | 测试 |
|---|---|---|---|---|
| 1 | `mirror/mirror/app.py` | `_send_stream` 增加 `except (GeneratorExit, asyncio.CancelledError)`，记 `cancel` / `downstream disconnected`；`stream.source_end.detail` 增加 `cancelled` 分类 | `entry.py` 同批的 `app.py:326-338` | `test_consumer_disconnect_is_a_cancel_not_an_upstream_failure` |
| 2 | `mirror/mirror/app.py` | `_no_pass` 只在请求**携带过** pass 时发 `x-chatshare-denied: 1` | `app.py:985-1007` | `test_a_request_without_a_pass_does_not_claim_the_seat_expired` |
| 3 | `mirror/mirror/app.py` | `auth/logout` 与 `auth/login` 一样返回本地恢复页 | `app.py:1654-1660` | `test_valid_public_seat_gets_local_recovery_not_official_auth[/auth/logout...]`、`test_recovery_does_not_authorize_anonymous_or_auth_mutations` |
| 4 | `mirror/mirror/app.py` | `body_workers()` + lifespan 设置 `ThreadPoolExecutor` 默认执行器，退出时 `shutdown` | `app.py:3076-3095`、`3111-3115` | `test_body_worker_count_is_bounded` |
| 5 | `mirror/mirror/policy.py` | `Policy.match` 允许 `POST backend-api/files/file[-_]<id>/image_safety_preview` | `policy.py:232-237` | `test_image_safety_preview_is_the_only_post_under_a_file_id`、`test_image_preview_post_is_scoped_to_the_files_owner` |
| 6 | `mirror/mirror/observability.py` | `route_template` 已知词增加 `library/download_redirect/interpreter/content/estuary` | `observability.py:105` | `test_upload_stage_names_survive_without_resource_ids_or_query`（扩展） |
| 7 | `mirror/mirror/tab_binding.py` | 上传成功（2xx，无 upload-state，路径为 `/backend-api/files` 或 `/upload_reservations`）时移除旧上传提示并清 timer | `tab_binding.py:230-233` | `test_a_successful_upload_clears_the_stale_upload_warning` |

两点必要偏差（已在代码注释中说明）：

- Hunk 5 的公益正则只接受 `file_`，商业侧文件 id 同时存在 `file-`（`seat_content_id`、
  `generated_files._ROUTE` 均接受两种）。移植为 `file[-_]`，否则商业侧的 `file-...` 预览仍会被拒。
- Hunk 4 增加了 `executor.shutdown(wait=False, cancel_futures=True)`；公益版本未做，重复
  进程内启动会累积线程。这是清理，不改变请求语义。

---

## 3. 测试与计数

命令（任务书给定）：

```
cd mirror && PYTHONPATH=.:.. PYTHON_DOTENV_DISABLED=1 \
  /Users/Zhuanz/chat-mirror/.venv/bin/python -m pytest -q
```

| 时点 | 结果 |
|---|---|
| 基线（本次改动前） | `2 failed, 1650 passed in 94.52s`；两个失败都在 `tests/test_unification_isolation.py`（N5、N8），该文件由另一个任务所有，未改动 |
| 移植后 | `1660 passed in 98.95s` |

说明：运行移植后全量测试时，另一个 Agent 的 N5/N8 安全修复已经落进同一工作区，因此两个
基线失败消失了；新增的 8 个测试用例（含参数化展开）来自本次移植。目标测试子集
（`test_stream_delivery_diagnostics`、`test_public_auth_recovery`、`test_review_runtime`、
`test_policy`、`test_upload_route_diagnostics`、`test_tab_binding_script`、`test_proxy`）
单独运行为 `99 passed in 8.75s`。

每个移植 hunk 的测试都能在未移植时失败：

- Hunk 1：旧代码走 `except BaseException`，detail 是 `stream failed`。
- Hunk 2：旧代码无条件发 `x-chatshare-denied`，匿名 401 会带该头。
- Hunk 3：旧代码只认 `/auth/login`，`/auth/logout` 返回 401 或被转发。
- Hunk 4：`app.body_workers` 不存在，测试直接 `AttributeError`。
- Hunk 5：旧 `match` 返回 `None`；测试在移植前实测失败（`AssertionError: free`）。
- Hunk 6：旧 `route_template` 把 `library` 等替换成 `{segment}`。
- Hunk 7：旧 `inspect` 不清理上传提示，Node 断言失败。

未测试的 hunk：无（7 组均有对应测试）。

---

## 4. 任务表之外实际存在的 16 个差异文件

这些差异在任务书的「已测得」表里没有，但两棵树确实不同。**本次未修改它们**，只给范围与判定，
避免把「未列出的分叉」误当成「已收敛」。

| 文件 | 差异摘要 | 判定 |
|---|---|---|
| `config.py` | `control_*`→`carpool_*`；`managed_sessions`→`public_benefit`；删除 `entry_url`/`authorization_entry`；`quota_off` 在公益模式强制 `all` | `keep-both (adapter)` + `needs-decision`（环境变量合同） |
| `accounts.py` | 公益删除 `pool_policy` 字段 | `keep-both (adapter)`（容量模型） |
| `backfill.py` / `candy.py` / `mint.py` / `warm.py` | 仅容器名、环境变量名、文档名不同 | `obsolete`（命名分叉，随 A1 一起决策） |
| `capabilities.py` | 公益增加 library 重定向/下载的 `Codec.BYTES` 判定 | `needs-decision`（与 G2 同一功能） |
| `errorpage.py` | 公益改成深林品牌 + 居中卡片 + 条件错误号 | `needs-decision`（品牌） |
| `ledger_sync.py` | 公益增加 `BEST_EFFORT={'breaker/signal'}` 与 `entry_document()` | `keep-both (adapter)`（公益健康/入口协议） |
| `lifetime.py` | 商业增加 `Resources.expires_at`，流中断开与到期截断 | `port-to-public` |
| `pool.py` | 商业 `outcome` 去重、`push_titles` 过滤；公益 `account_wide=public_benefit` 默认 | `keep-both (adapter)` + `port-to-public`（去重） |
| `public_tasks.py` | 公益增加 `Denied`；商业增加 `received_bytes/yielded_bytes` | `keep-both (adapter)`（Denied）/ `port-to-public`（字节计量） |
| `research.py` | 商业允许空参数 `subscribe`（绑定到已证明关系） | `port-to-public` |
| `rewrite.py` | 商业增加 `public_share_permalink()` | `port-to-public` |
| `seats.py` | 公益增加 `BoundBook.knows()`、generated-library 证据保留、`scoped(account_wide=None)` 默认；商业增加 `deadline()` | `keep-both (adapter)`（文件证据模型）/ `port-to-public`（deadline） |
| `task_status.js` | 商业更新：resume 失败恢复读、流式 delta 重建、完成态清理 | `port-to-public` |
| `upload_flow.py` | 公益改为按 endpoint 的冷却 + `rejection_code()` | `needs-decision`（限流语义） |
| `history_guard.js` | 仅商业存在（历史响应守卫） | `port-to-public`（商业能力） |
| `__pycache__/*` | 解释器版本不同（3.12 vs 3.13） | `obsolete`（构建产物，不参与收敛） |

---

## 5. 明确未移植的 hunk 与理由

### 5.1 `needs-decision`（会改变现有用户行为或需要跨文件决策）

1. **T3 历史冷却副本**（公共 `app.py:1058-1102` 等）：把 429 改为最多 600 秒的旧 200。
   改变用户看到的错误语义，且会改变上游请求节奏。
2. **library 文件族**（`generated_files.py:14-19`、`policy.py:238-240/1040-1043`、
   `capabilities.py:133-149`、`app.py:1698/2396-2430`、`seats.py:404/440`）：
   新增可下载的文件家族，扩大授权面；必须一次改五处，不能只搬 `generated_files`。
3. **签名文件 URL 绑定**（`generated_files.py:145-197`、`app.py:1401-1418/1620/
   2398-2412/2632-2641`、`seats.py:421-440`）：安全敏感；错误实现会把文件授权
   扩大成账号级。需要与任务 2.4 的席位隔离一起评审。
4. **按 endpoint 上传冷却 + `rejection_code`**（`upload_flow.py`、`app.py:2027-2032/
   2174-2180`、`upstream.py:524`）：冷却不再跨 endpoint 共享，改变上游请求量。
5. **`image_safety_preview` 之外的 library 白名单**：与 2 同。
6. **`authExit()` + `/auth/*` 路由拦截**（`tab_binding.py:43-83`）：改变商业 SPA 的
   路由行为，文案绑定公益站。
7. **上传提示 15 秒自动消失**（`tab_binding.py:206-226`）：UX 生命周期策略。
8. **深林品牌与公益文案**（`entry.py:118-245`、`errorpage.py`）：品牌决策。

### 5.2 `keep-both (adapter)`（两套部署语义，统一时需要模式开关）

- 公益站专属响应头与 UI：`x-chatshare-quota`、`x-chatshare-account-name`、
  `x-chatshare-account-unavailable`、`x-chatshare-idle-seconds` 的消费
  （`tab_binding.py:85-187`、`app.py:1679-1688`）。
- `breaker_signals.py` 与匿名文档回退：公益健康权威在站点，商业在
  `mirror_control.account_health`。
- `public_tasks.Denied`、入口文档回报、`ledger_sync.entry_document`：公益站协议。
- `carpool_*` / `x-carpool-key` 与 `control_*` / `x-mirror-internal-key`：部署身份协议。
- `public_benefit` 与 `managed_sessions`：显式部署模式 vs 「配了控制面就开」。
- `account_wide` / `pool_policy` / `for_account`：商业容量模型，公益是账号宽 + 匿名 lease。

### 5.3 `port-to-public`（商业领先，公益树只读，本次不写）

- 沙箱 context 404 修复（`generated_files.py:18-169` + `app.py:2665-2678`）。
- 实时图片预览（`generated_files.py:194-291`）。
- 探活超时/直连会话/身份套餐状态机（`upstream.py:54/325-355/683-812`）。
- WS pass 到期与结束归因（`app.py:2955-3020`、`observability.py:145-184`）。
- 沙箱子域名 WebSocket Origin（`app.py:2860-2890`）。
- `history_guard.js` + `guardHistoryResponse` + 导航取消（`tab_binding.py:121-123/154-160`）。
- `task_status.js` 的恢复读与 delta 重建。
- `policy.for_account` / `exclusive_restricted` / `authorize_share` / `authorize_preferences`。
- `rewrite.public_share_permalink`、`research.subscribe`。
- `observability` 的 `boundary_error`、`stream_error_class`、`ws_ended`、`persist` 去重。

### 5.4 `obsolete`（不应合并）

- 公益的 `notice()` 删除了草稿保留与 modal（商业版本更完整）。
- 公益的 `observe_image_message` 要求 `finished_successfully`（商业已修实时预览）。
- 公益的 `os.cpu_count()` 默认线程池（商业已替换为有界池）。
- 容器名/环境变量名的旧拼写（`mirror-mvp`、`MIRROR_CARPOOL_*`）与 `__pycache__`。

---

## 6. 协作与未决事项

- **并发写入**：`mirror/mirror/app.py` 同时被另一个 Agent 修改（N5/N8 安全修复，涉及
  `route_of`、`_ws_*`、`_relay_websocket`）。本次所有 `app.py` 编辑均为完整、可编译的
  定向替换，没有半成品 hunk；协调者已要求暂停继续写 `app.py`，本报告之后不再改它。
- 行号漂移：`app.py` 的商业侧锚点会随该修复移动；以函数名/注释为准。
- 未提交：本次没有 `git commit`，也没有部署；改动留在工作区，便于与其他任务的 diff 合并评审。
- 下一步建议：先由容量/状态机任务（2.2/2.3）决定 `public_benefit` 与 `managed_sessions`、
  `for_account` 与 plan-only 的适配层，再处理 §5.1 的 8 个 `needs-decision` 项。
