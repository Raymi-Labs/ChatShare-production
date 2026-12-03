# 功能地图与复用入口

2026-10-27 按 `feature/commercial` 的业务代码 `4238142d` 核对。表中的“已实现”只指代码和相应测试存在，不等于每项已生产验收。当前验收缺口与优先级见[路线图](commercial/LEADER_ROADMAP.md)；本轮测试见[工作流决策](../.agents/notes/implemented/process/2026-10-27-project-engineering-workflow.md)。

完整路径相对仓库根；仅列文件名时相对该行所属组件（业务 `site/chatshare_site`、控制 `mirror/control/mirror_control`）。测试基名沿同格前一个目录。检索顺序：本表 → 代码/调用方/测试 → 活跃及历史笔记；新增能力前说明为何不能复用。

商业站的用户界面、统一管理和运维日报共用黑白产品馆主题 `static/gallery-tokens.css`；独立公益应用及上游聊天界面不使用该主题。见[产品馆决定](../.agents/notes/implemented/feature/2026-11-18-product-gallery.md)。统一后台客户页可[封禁并释放两站席位](../.agents/notes/implemented/architecture/2026-11-18-customer-ban.md)。

共享号池支持[按账号标记服役站和归档资源](../.agents/notes/implemented/architecture/2026-11-24-dedicated-public-pool.md)。启用后两站分别按标签分配，公益目录和入席共用每账号六席上限；归档保留记录，不直接改运行槽。
运行观察可只读自管 Chrome 槽；统一后台可[迁移原账号到已验的自管槽](../.agents/notes/implemented/architecture/2026-11-24-managed-chrome-pool.md)，保持现有权益和会话归属。迁槽仍拦截运行中的任务和有效公益借用，终态任务的恢复记录原样保留。

| 能力/状态 | 复用实现 | 权限、数据及依赖 | 代表性测试/依据 |
|---|---|---|---|
| Android在线客户端/主要真机路径已验 | `android/src/tv/chatshare/android/`、`assets/blob-download.js`、`build.py` | 复用Web身份/权益；精确HTTPS域名、系统选文件、同origin下载、32MiB上限；正式包关闭调试及独立签名 | Java URL/文件名/HTTPS边界测试、JS blob测试；Redmi聊天/文件/续费与隔离支付；[安装及未验范围](../android/README.md) |
| 四空间统一管理/本地实现 | `site/chatshare_site/management.py`、`static/management.*`、两所有者 `management.py` | `/manage`；管理员/CSRF、固定资源投影、owner 防串站、CAS/操作 ID、原领域写入；运行能力默认关闭 | 两侧 `test_management.py`；[范围与验收](commercial/UNIFIED_ADMIN.md)；尚未生产发布 |
| 品牌首页、FAQ、公告/已实现 | `site/chatshare_site/web.py`、`content.json`、templates/static | 首页16:9本地视频与封面，点击才加载，原生暂停/拖动/全屏，无自动播放和循环；首页不探测上游健康；公益独立入口 | `site/tests/test_brand_pages.py`；[视频展示决定](../.agents/notes/implemented/feature/2026-11-17-home-video.md) |
| 邮箱注册/密码与验证码登录/找回/已实现 | `site/chatshare_site/{security,service,adapters}.py`；`templates/components/code_feedback.html`、`static/site.js` | 统一 users；session/CSRF/验证码次数和期限；SMTP 泛化响应；用途说明和请求状态常驻，注册可直达 `/login#code`，验证码登录在申请前后均提供注册入口并保留回跳目标 | `tests/commercial_acceptance/test_site_http.py`、`site/tests/test_business_edges.py`、`site/tests/test_auth_feedback.py` |
| 18 商品、订单与续期/已实现 | `catalog.py`、`Service.create_order` | 服务端价格快照、用户所有权；不重复实现商品/库存 | `tests/commercial_acceptance/test_catalog.py`、`test_mirror_commerce.py` |
| 已有服务购买与续费入口/已实现 | `web.py`、`templates/{plans,checkout}.html`、`static/site.js` | 本人有效权益同档同方案显式续费；异方案说明不自动换车；旧链接和过期标签恢复，保留409防重复；Web与WebView APK共用 | `site/tests/test_purchase_renewal_entry.py`、`tests/commercial_acceptance/real_frontend_browser.cjs`；[入口决定](../.agents/notes/implemented/bug-fix/2026-11-17-purchase-renewal-entry.md)；上线证据见发布记录 |
| 易支付、待开通恢复/已实现 | `epay.py`、`Service.payment/reconcile_pending` | 原文验签/分单位金额/交易唯一；兼容渠道整数及一/两位小数金额；return 不开通；断网保持持久化事实 | `site/tests/test_business_edges.py`、`tests/commercial_acceptance/test_real_site_mirror_http.py` |
| 权益、入口与健康展示/已实现 | `service.py`、`adapters.MirrorClient`、`web.py` | 只读本人权益；mirror 认证 API；受信 origin；未知不伪装健康 | `site/tests/test_health_surface.py`、`test_entitlement_monotonic.py` |
| 业务后台、备份、退款记账/已实现 | `web.py`、`operator.py` | 已验证管理员；audit；退款只记录，不自动转账 | `site/tests/test_admin_migration.py` |
| 有审计补时/已实现 | `operator.py`、`mirror/control/mirror_control/commerce.py` | intent → 幂等 mirror → 本地确认；原账号、原池及截止比较 | site/control 的 `test_compensation.py` |
| 历史账本/权益导入/已实现 | `migration.py`、`legacy_ledger.py` | dry-run、来源摘要、冲突拒绝；不发送邮件/收款/复活旧权益 | `site/tests/test_migration.py`、`test_legacy_ledger.py` |
| 镜像账号/凭据/代理/槽位/已实现 | `mirror/control/mirror_control/{accounts,public_st_import,public_slots,slot_observability}.py` | 凭据由镜像拥有；runtime 执行隔离；托管槽位与 ST 导入核对代理编号/时区，冲突拒绝且保留明确错误；不可按页面假健康 | `mirror/control/tests/test_public_st_import.py`、`test_observation_sequence.py` |
| 故障 Plus 五人车换号/本地实现 | `mirror/control/mirror_control/replace_paid_account.py` | 操作者显式批准、独立暂存导入、无在途任务或预占，保留付费期限与原授权，历史留原账号 | `test_replace_paid_account.py`、`test_public_st_import.py` |
| 动态3/5库存、预约、保留期/已实现 | `mirror/control/mirror_control/{commerce,inventory_migration}.py`、migrations `0002/0003/0004` | 首单锁型、同型填满、完全排空解锁；active+reserved+retained 占位；独享仅历史兼容 | `mirror/control/tests/test_commerce.py`、`test_commerce_reference.py`、商业验收 |
| 接入授权和一次性票据/已实现 | `mirror/control/mirror_control/{access,access_web,entry}.py` | client + subject；单次 60 秒 ticket；业务不能调用内部管理员协议 | `mirror/control/tests/test_access_concurrency.py`、`test_independence.py` |
| 原账号历史交接/已实现 | `mirror/control/mirror_control/{legacy_handoff,legacy_bootstrap}.py` | 离线快照、所有权核对、dry-run；有歧义隔离，另行授权执行 | `mirror/control/tests/test_legacy_handoff.py`、`test_legacy_bootstrap.py` |
| HTTP/WS 转发与权限/已实现 | `mirror/mirror/{app,pool,upstream,boundary,policy,guard}.py` | 账号/出口绑定，shared/exclusive 来自可信 grant；Work/Codex 关闭 | `mirror/tests/test_commercial_policy.py`、`test_exclusive_webchat.py`、`test_websocket_transport.py` |
| 标签身份、会话及硬到期/已实现 | `mirror/mirror/{tab_binding,browser_session,seats,lifetime}.py` | 独立标签身份、签名期限与输出截止；refresh 不延长 | `mirror/tests/test_tab_binding.py`、`test_browser_session_context.py`、`test_hard_expiry.py` |
| 历史/文件归属隔离/已实现 | `mirror/mirror/{isolate,history_projection,ledger_sync,generated_files}.py` | 详情、SSR、签名下载、列表均核对所有权；商业对话可为精确单文件下载跳转派生归属，整库不开放；不建平行 ACL | `mirror/tests/test_rendered.py`、`test_signed_download_isolation.py`、`test_ledger_sync.py`、`test_generated_download.py` |
| 商业客服单文件验收/本地实现 | `mirror/mirror/support_download.py`、`mirror/control/mirror_control/support_download.py` | 运维按工单单次复验原席位会话中的指定 PPTX，内部接口返回校验摘要，不占库存 | `mirror/tests/test_support_download.py`、`mirror/control/tests/test_qa_seat.py`、[操作边界](SUPPORT_DIAGNOSTICS.md#商业原席位单文件验收) |
| 上传、下载和图片/已实现 | `mirror/mirror/{upload_flow,upload_admission,public_transfers,generated_files}.py` | 复用准入与传输；归属在下载和重开时仍生效；精确文件上下文404可据同轮成功工具输出修正一次，覆盖原生预览/下载布尔参数，不重新生成 | `mirror/tests/test_upload_transport_reliability.py`、`test_generated_download.py`、`test_generated_download_context.py`、`test_generated_images.py` |
| 研究、后台任务及失联恢复/已实现 | `mirror/mirror/{research,public_tasks,task_execution}.py`；control `public_recovery.py` | 不自动重发未知生成；恢复预算、截止与本地未知释放 | `mirror/tests/test_task_execution_lifecycle.py`、control `test_public_task_recovery_lifecycle.py` |
| 历史缓存、共享冷却/读取预算/已实现 | `mirror/mirror/{reader,history_budget,history_cooldown,history_projection}.py` | 多入口共用账号预算、429 退避；无证据不突破保护 | `mirror/tests/test_history_429_optimization.py`、`test_shared_history_cooldown.py` |
| 监测、日志和一致备份/已实现 | control `observability/`、`health_worker.py`、`backup.py`；mirror `observability.py` | 日志脱敏，快照/校验/恢复演练；healthz 只证明局部状态 | `mirror/control/tests/test_backup.py`、`test_health_worker.py`、`mirror/tests/test_observability.py` |
| 单账号主动体检 | 业务 `management.py`、各号池管理连接器及现有账号探针 | 管理员按精确账号触发；限频、审计、拒绝迟到结果；不改账号状态、代理或席位 | `site/tests/test_management.py`、控制面 `test_health_worker.py`、公益 `test_management.py` |
| 管理 Skill 常规处置和独立 QA | `site/chatshare_site/{skill_policy,qa_management}.py`、商业控制 `management.py`、`deploy/commercial-staging/qa_runner.py` | 独立操作者、只读 Bot、已付款补开通、受限号池操作、按原编号回查；WY 短时借位复用原运行实例 | `test_management_skill.py`、`test_qa_runner.py`、控制 `test_qa_seat.py`；[配置和验收](commercial/UNIFIED_ADMIN.md#skill-与-bot-分权) |
| 运维日报与健康诊断/范围部署见发布记录 | `tools/ops_bot/{report,metrics,contracts}.py`、`health.py`、mirror `observability.py` | 正常 WS 关闭不计 HTTP 失败；拒绝仅一个终态，本地/上游错误类别经wire落盘；实际入口耗时；探测初始化10秒+25秒总时限，超时保留阶段；过期不等于占座，采集失败为未知；本地备份不证明异地恢复 | `tools/ops_bot/test_reports.py`、`mirror/tests/test_log01_delivery.py`、`test_ws_observability.py`、`test_probe.py`、control `test_health.py` |
| QQ 运维日报与后台日期详情 | `tools/ops_bot/action_digest.py`、`site/chatshare_site/ops_reports.py`、`/manage/ops-report` | 群内汇总生产进展、用户链路、可分配席位、优先待办及昨日报收/注册；先写日期快照，再发同日链接；周报和实时告警不变 | `tools/ops_bot/test_reports.py`、`site/tests/test_management.py`；公网证据见发布记录 |
| 内部 QQ 自然语言只读查询 | `tools/ops_bot/query_mcp.py`、`query_snapshots.py`、`collect_services.py` | 四工作区37类资源、实时业务 API、分页统计/JOIN、大表一分钟投影且10分钟过期拒绝、日志最近10000条；只限既有运维群，无业务写工具或生产 DB 挂载 | `tools/ops_bot/test_query_mcp.py`；真实模型及群链路见发布记录 |
| 数据库级运维明细查询 | `tools/ops_bot/database_reader.py`、`refresh_query_prompts.py` | 9个现行库可发现表/字段/索引/外键，实时只读SQL及跨库JOIN，日志全保留范围；SQL前JSON脱敏、禁止秘密列及推断、10秒/200行/80KB显式边界；旧QQ提示刷新保留聊天 | `tools/ops_bot/test_database_reader.py`；旧会话副本及生产证据见发布记录 |
| 按邮箱或编号排查客诉 | `tools/ops_bot/database_reader.py`、`query_mcp.py` 的 `support_case` | 关联订单、支付、权益、两站席位和请求；新增商业预占/开通候选及占用依据、会话页/详情的指纹匹配；只查留存元数据，不把服务端完成当成浏览器呈现，不把 Work 快照当席位扣量 | `tools/ops_bot/test_support_case.py`、镜像 `test_observability.py` |
| 自管 Chrome 切换预检 | `deploy/commercial-production/check_chrome_cutover.py` | 按站点/明确槽清单检查账本、遗留中继和候选配置；默认只读，不切配置，不删除 VM2API | `deploy/commercial-production/test_check_chrome_cutover.py`、两站 `test_public_slots.py` |
| 公益跨站租约 | 控制面的 `pool_store.py`、`web.py`，公益站的 `public_borrow.py` | 共享控制面给出硬截止，公益按同一截止准入。归还意图与本地状态一起落盘，可重试 | `test_dedicated_public_pool.py`、公益 `test_public_control_alloc.py` |
| 商业镜像短时验收席位 | 控制面的 `qa_seat.py` | 原控制主机单次运维命令，检查运行归属与共享容量，独立测试绑定、10 分钟截止、主动归还 | `mirror/control/tests/test_qa_seat.py`、[运行说明](../deploy/commercial-staging/README.md) |
| 商业共享席位历史侧栏 | `mirror/mirror/sidebar.py` 与席位账本 | 按本席位分页；无标题会话不占列表位置，不改原链接或归属；上游只补经归属过滤的字段；限流或未列出不删除；日志仅记计数和来源状态 | `mirror/tests/test_commercial_sidebar.py` |
| 决策、能力核对与门禁/本次接入 | `.agents/workflow.py`、仓库 Skill、两份测试 workflow | 固定版本/摘要，笔记结构/链接/归档；不替代语义审查 | `python3 .agents/workflow.py verify`；来源及验证见 `AGENT_NOTES.md` |

## 已明确的缺口和复用约束

共享号池日常查询走 `/api/manage/commercial-pool/data/live-pool`，只读在役账号、槽位、出口；历史查 `archived-accounts`。三小时巡检候选复用相同筛选，可跨批探测；生产状态见运维发布记录。

商业旧席位续费：`renewal-availability` / `renewal-reservations` 复用commerce预占和activate；`test_renewal_capacity.py`、`test_renewal_capacity_http.py`覆盖恢复、满员、幂等、竞态和同档引导。原grant、商品和期限保持；公网及部署状态见发布记录。

- 独享已停止新售和续费，旧 OAuth/语音验收不再是当前在售商品承诺；Pro 公网验证仍以 PUBLIC_ACCEPTANCE 的具体范围为准。
- 自动扣费、自动套餐转换、优惠券、商业 API 售卖不在当前产品范围，不新增占位实现。
- `tests/commercial_acceptance` 是现有独立验收资产；扩 CI 直接调用，不复制断言，不删除或降低安全断言。
- 本分支不含公益业务应用，但 `public_*` 模块和 `pb_*` 表实际服务镜像恢复与隔离，沿调用链判断。

### 长任务诊断入口

`public_tasks.Completion` 识别工具/最终回答及增量进展；`app._send_stream` 报告不完整 EOF 并为托管任务提供传输心跳。`task_status.py` / `task_status.js` 在原有 tab-binding 查询下静默跟踪当前轮；仅持续恢复失败时在原回复旁补充提示，不创建新任务。检查 `test_long_task_stream.py`、`test_current_turn_script.py` 与既有恢复/隔离回归；本地通过不代替公网 PPT/多附件验收。

商业镜像让原生客户端处理会话内历史消息和分页，不改写历史响应、不把当前轮补读覆盖到已加载的历史缓存。公益原有 `history_guard.js` 不变：页内512KiB/64消息、10分钟TTL，不落盘正文或补回删除节点。`stream.source_end`、`stream.producer_end`、`stream.resume_result` 分开关联源流、后台续读与恢复结果，不参与发送成功率分母。回归见 `test_native_history_pagination.py`、`test_quiet_task_recovery.py`、`test_history_guard.py`。

- 长任务公网候选：8 附件 PPTX 字节验证与网络中断后原生 resume 已通过；CSV 预览下载精确菜单放行，文件权限不变。生产验收见 RELEASE_PLAN。

### 当前商业商品与服务卡

Plus/Pro × 三人/五人 × 日/周/月，共12款；旧独享URL与新单/续费均拒绝，历史收款回调不丢失。Dashboard 当前权益按有效优先，避免旧到期五人车覆盖新购三人车。控制回归见 `test_dynamic_inventory.py`；业务/跨服务验收及公网证据见 PUBLIC_ACCEPTANCE。

### 支付通知遗漏恢复（2026-11-06）

`payment_query.PaymentQuery` 通过既有HTTPS商户接口核对订单；`Service.record_payment/check_payment/reconcile_payments` 复用唯一收款和既有开通流程。`payment_checks` 只拥有业务查询调度与固定错误分类。后台自动核对七天内待付/取消订单，每轮十笔、并发二、单笔十二秒总时限；本人和管理员显式查询保留CSRF/所有权/三十秒冷却。订单页轮询仅查询本地状态，后台异常列表含渠道查单异常。代表测试 `site/tests/test_payment_query.py`；部署事实见 RELEASE_PLAN。

首购与邀请：`site/chatshare_site/campaign.py`、`/rewards`、`/manage/campaign`；默认关闭、显式绑定、7天结算、独立奖励账本，见[决定](../.agents/notes/implemented/feature/2026-11-17-first-purchase-invitations.md)。
