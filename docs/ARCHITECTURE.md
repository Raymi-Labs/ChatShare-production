# 当前架构与数据边界

2026-11-08 新增统一管理入口 `/manage`：四个逻辑空间对应三个现有数据所有者，业务站通过专用连接器访问公益及商业号池，不直接写它们的数据库。管理协议校验 owner、管理员、版本和操作编号；新增审计表只保存安全摘要。运行 worker 未接通时不开放异步动作。当前为本地实现，详见 [统一管理范围与验收](commercial/UNIFIED_ADMIN.md)。

核对基线：2026-10-27，`feature/commercial`，业务/控制代码 `170e971bfbb20bfc4a6e5ba37abf166e15a400ba`。本文描述仓库实现；部署证据单独维护于 [RELEASE_PLAN](archive/root/RELEASE_PLAN.md)，风险/验证缺口见[路线图](commercial/LEADER_ROADMAP.md)。

商业控制服务的跨站分配使用独立的 `pool_leases` 记录公益借用，商业租约仍由商业开通路径写入 `pb_leases`。两边并行记账，分配器合计有效占用；排障以各自账本及关联遥测为准，不靠账号在线状态推断来源。详见[席位账本设计](architecture/LEDGER_MERGE_PLAN.md)与[客诉关联诊断](../.agents/notes/implemented/feature/2026-11-23-support-case.md)。

## 目标与边界

Android在线客户端位于`android/`，复用现有网页和服务端数据归属，不新增计价或支付协议。系统文档选择器上传，精确origin主文档WebMessagePort保存blob，普通HTTPS下载逐跳限制同origin；两者写MediaStore并限制32MiB。正式包关闭调试，只有INTERNET权限，签名材料不进入仓库。验收边界见[客户端说明](../android/README.md)。

购买入口复用业务站本人的有效权益：同档同共享方案进入显式续费核对，旧新购链接先说明现有服务，不自动转换订单。WebView APK消费相同页面，无原生计价或平行下单协议；GET不预占，POST继续校验所有权、当前权益和原账号续费容量。见[入口决定](../.agents/notes/implemented/bug-fix/2026-11-17-purchase-renewal-entry.md)。

面向个人用户提供按时长购买的 Plus/Pro Webchat，销售 5 人、3 人车；商品配置是 [catalog.py](../site/chatshare_site/catalog.py) 的 12 个组合，独享仅保留历史账务兼容。业务站处理身份、商品、收款事实与服务权益；镜像保管上游账号、凭据、内容归属和执行资源。Work/Codex/API 售卖不在当前产品范围。公益应用独立维护，品牌首页仅提供入口。

```mermaid
flowchart LR
  B[浏览器] --> E[Nginx 边缘与源站]
  E --> S[业务站 FastAPI / Jinja2]
  S --> SD[(独立业务 SQLite)]
  S --> C[mirror-control HTTP API]
  P[易支付签名回调] --> S
  S --> M[SMTP 邮件服务]
  C --> CD[(控制 SQLite)]
  C --> W[槽位 worker / 健康与观察任务]
  W --> R[Linux Chrome runtime]
  E --> X[镜像 HTTP / WebSocket]
  X -->|内部认证：授权与任务| C
  X --> L[(镜像本地归属与恢复状态)]
  X -->|绑定账号及出口| U[上游 Webchat]
```

业务站返回短期入口，浏览器经反向代理直接访问镜像；流程图不意味着聊天流经过业务站。控制库与镜像本地状态需要各自备份，不能只备份商业数据库。

## 组件和依赖方向

| 组件 | 实现与启动入口 | 责任/约束 |
|---|---|---|
| 业务站 | `site/chatshare_site/{__main__,web,service,db}.py`；FastAPI/Uvicorn/Jinja2、轻量 JS | 单实例、SQLite WAL，HTTPX 调控制 API，SMTP 发验证码；生产凭据经受限 env 注入 |
| 镜像控制 | `mirror/control/mirror_control/{run,web,db,commerce,access}.py` | 管理账号/代理/槽位，库存事务和授权；`Db` 将异步调用的 DB 操作放到线程，写事务 `BEGIN IMMEDIATE` |
| 镜像转发 | `mirror/mirror/{serve,app,pool,upstream}.py` | FastAPI、curl_cffi、WebSockets；复用绑定连接/身份，隔离历史与文件，执行预算、截止和恢复 |
| worker/runtime | `mirror/control/worker`、`mirror/control/runtime` | 槽位操作与受控浏览器生命周期；runtime 独立权限；控制 API 不需挂 Docker socket |
| 观察/部署 | `deploy/commercial-production/observe_inventory.py`、两套 commercial 配置 | 读库存观察与反向代理；测试/生产各有独立 env/state，不能互相改名充当迁移 |

业务入口以 `PYTHONPATH=site` 导入 `chatshare_site`，不能 `import site`（Python 标准库同名）。业务只通过 `adapters.MirrorClient` 访问控制接口；控制服务与转发进程属于同一镜像系统，其内部协议与业务 client API 权限不同。

## 核心流程与不变量

释放后的商业续费由控制端核对原账号可服务性及容量，业务不得读控制库。付款前复用900秒预占，0006映射将预占绑定原grant；授权仍占位时不重复计数。满员引导同档新订阅，未知不收款；激活恢复原grant，迟到付款失去容量则退款待处理。见[续费决定](../.agents/notes/implemented/bug-fix/2026-11-13-renewal-capacity.md)。

生成文件下载的 `message_id` 不一定等于最终回答消息。原 descriptor 精确返回 `404 Library file not found` 或 `404 File not available` 时，镜像在已授权会话中沿该回答祖先链查找本轮成功 Python 或 `container.exec` 输出里的完整路径，再用工具消息 ID 单次请求描述。历史读取共用账号预算和冷却，优先复用页面已读取的历史证据。短期索引每 Gate 最多 64 条，TTL 60 秒，仅保留引用。下载仍须通过文件归属检查。

生成流和续接流在交付已归属会话的完整文件卡片前登记其归属，使预览或下载不用等待会话详情。文件请求仍核对席位，不把卡片文案或下载请求当成归属证据。见[文件下载说明](../mirror/notes/2026-10-20-generated-file-download.md#live-file-cards-before-history)。

商业原席位单文件验收由运维通过内网发起。控制面校验原商业租约、会话归属和当前实例，镜像在单次请求中沿普通下载链路检查指定 PPTX。内部接口只返回完整性摘要和审计号，不签发用户登录态，也不修改租约。见[操作边界](SUPPORT_DIAGNOSTICS.md#商业原席位单文件验收)。

1. **认证**：`security.py`、`Service.send_code/consume_code` 复用统一身份；挑战保存带密钥摘要、期限、尝试次数，消费一次；登录轮换 token/CSRF，重置撤销旧 session。匿名申请的泛化响应不能披露某邮箱是否注册。页面通过用途说明、常驻状态与登录/注册入口解释发送资格，不新增匿名邮箱查询接口。SMTP 返回成功不等于收件箱送达。
2. **购买**：本地持久化订单身份/价格快照 → 镜像原子保留库存 900 秒 → `pending_payment`。重复请求使用稳定幂等键，冲突拒绝；价格以服务端分为单位，前端不能决定金额。
3. **收款与开通**：`epay.verify` 对原始字段验签，再校验商户、渠道、状态和金额（支持整数及一/两位小数的 ASCII 十进制表示，精确换算分） → 事务保存 payment event 与 `paid_pending` → 有界 reconciler 调 activate/renew → 确认 grant 后保存权益/截止。浏览器 return 不发权益。每轮最多 25 单，失败退避 15–900 秒；终止性 403/404/409 进入 `refund_pending`，不是无限重试。
4. **进入镜像**：校验本用户权益 → client-scoped grant entry → 单次、最长 60 秒 ticket → 镜像验票与标签绑定。业务只校验受信镜像 origin；ST/AT 留服务端。
5. **续期、到期、回收**：按原账号/原池续期，预期截止比较和稳定请求键防重复；有效/保留/预约均计库存。访问到期立即失效，保留期只保席位；HTTP/WS 输出受签名截止控制。普通撤销拒绝后续请求，已建立输出仍受原签名截止约束。
6. **执行与恢复**：上传、聊天、研究有独立资源和有界收尾；历史预算、共享冷却、缓存和公平扫描复用现有模块。未知生成不自动重发，HTTP 200/keepalive 不证明任务成功。`abandoned_unknown` 不等于上游已取消。
7. **人工操作**：补时先落 `compensation_intents` 再以同一 request key 调镜像；超时保持 pending，不能换 reference 重试。退款 CLI 只记已发生退款，不执行付款。账号迁移/历史归属必须按独立批准和演练执行。

## 持久化模型

| 所有者/来源 | 关键实体和关系 | 一致性边界 |
|---|---|---|
| 业务 `db.py` | users → sessions；challenges 按 email/purpose；users → orders → payment_events；users → entitlements（grant_id 唯一）；products、audit、migration_rows、manual_adjustments | 独立 SQLite，外键、WAL、短写事务；订单 `(user_id, request_key)` 和支付交易/订单唯一约束 |
| 运维/迁移模块 | `compensation_intents`、`legacy_imports`、`legacy_ledger_batches/rows` | 目前由相应工具按需建表；不能认为 `schema_versions=1` 覆盖了所有辅助表 |
| 控制 migrations 0001 | accounts/credentials、egress、槽位/观察序号、access_grants、pb_leases/tickets/owners/content/tasks、恢复/执行观察表 | `access_grants` 绑定授权接入方/主体；`pb_*` 是现行恢复与内容协议的历史名称 |
| 控制 migrations 0002/0003 | commerce_policies/reservations/grants/requests；exclusive_owners/hygiene_checks | 全部调用方持有事务；幂等请求和库存同事务落库；独享移交需卫生检查，不自动删除历史腾位 |
| 控制 migration 0004 | commerce_inventory、commerce_reservation_assignments | 注册未分配账号；首笔预占原子锁型，同型按占用降序填满；授权、保留、预占及任务均排空后解锁；代次拒绝过期预占误开通 |
| 转发状态 | `isolate.py`、`ledger_sync.py`、`public_tasks.py`、`generated_files.py` | 本地归属/任务/文件状态与控制系统同步；证明归属才能暴露内容，不能用 seat 相同推定同一用户 |

跨业务库和控制库没有分布式事务，依靠稳定幂等键、持久化待处理记录和重启恢复实现最终一致。不得为“同步更快”跨库直写、提前发权益或在支付回调内运行无界开通队列。

## 演进方式

运维日报复用现有遥测和只读数据库，不修改订单/权益事实。HTTP 请求只有一个 terminal boundary 参与入口计数；拒绝决策保留 stdout 和同 trace span。WebSocket 关闭独立为 `ws.close/refuse`，握手状态与 close code 分开。健康探测沿唯一 Gate，身份与套餐仅保存枚举、HTTP 状态和布尔量；未知/不匹配不扩张可售库存。日报脚本源码位于 `tools/ops_bot`，通知配置留在宿主，不纳入仓库。

日报发送端先原子生成有界、脱敏的日期快照。QQ 只发行动摘要和日期链接；商业 site 的统一后台通过专用只读挂载读取快照，沿用管理员鉴权，不访问采集库或通知凭据。群摘要按上一成功发送比较；未确认的采集单列，不算正常。

内部 QQ 自然语言查询由独立 `hermes-ops` 的五个 MCP 只读工具提供：目录、记录、跨表分析、服务快照、日期日报。四工作区37类资源复用管理 GET API，登录秘密不进入模型；大表只读取宿主每分钟生成的固定非秘密投影，过期拒绝。容器不挂载生产数据库、不提供 Shell 或业务写工具。沿用运维群 allowlist、禁用私聊、按成员隔离会话。实现与边界见[查询决策](../.agents/notes/implemented/feature/2026-11-13-qq-readonly-query.md)。

数据库明细扩展另外增加3工具，通过私有Unix socket访问宿主只读代理。代理只打开9个固定现行库的mode=ro连接，将非秘密列映射成 `database__table` 临时视图；自由文本/JSON在SQL执行前脱敏，作者器禁止原始列、写入、ATTACH、PRAGMA及文件函数，保留索引字段过滤性能。全保留范围的SQL聚合与有界结果分页分开，超时拒绝；不复制34GB遥测库。升级仅刷新内部QQ旧提示缓存，保留消息与路由。详见[数据库探索决策](../.agents/notes/implemented/feature/2026-11-13-ops-database-exploration.md)。

[Skill 与 Bot 分权](commercial/UNIFIED_ADMIN.md#skill-与-bot-分权)：新版本的 Bot 令牌不是管理员登录，Skill 独立身份只能调用明确授权的处置路径，人工后台对应原管理员。商业短时验收通过固定用途 socket 交付给验收站 WY，不将镜像凭据交给业务站或 CLI。

健康初始化10秒、实际探测25秒总时限小于采集端40秒，超时保留部分结果及固定阶段，不把探测超时当成死号。本地权限、席位和容量拒绝与上游授权失败分别归类；HTTP终态同时记录端到端实际耗时。

固定本地错误类别在 mirror wire 与 control Event/Span 白名单保持一致，以sender→receiver→SQLite回归验证持久化，不只验证stdout。兼容滚动更新先control后mirror，历史unknown不重写。

先从[功能地图](FEATURE_MAP.md)确认模块归属；接口变化同时检查业务 adapter、控制端、镜像消费者和商业集成测试。重要变化在[决策笔记](AGENT_NOTES.md)保留取舍及回滚边界。保持当前单实例约束；多副本、数据库更换、统一 schema 迁移或异步 I/O 改造均需先有负载/故障证据与方案，不能作为本次文档接入的附带重构。

## 长任务状态与恢复

生成流的 DONE 只表示传输终结；普通任务还需最终 assistant/end_turn/finished_successfully（含 v1 增量补丁）才能记完成。托管流心跳不续业务期限；断流交给原生 resume 和既有受限历史核验，不重发生成。实时 producer 不同时轮询历史。当前轮 UI 元数据有界保存在镜像进程，tab-binding 的 task_id 查询沿用授权/绑定校验，重启返回 unknown；不新增业务库读取或迁移。见[决定与验证边界](../.agents/notes/implemented/bug-fix/2026-10-27-long-task-stream.md)。

当前轮恢复默认静默；30秒后的必要反馈严格绑定原回复，复用原生精确会话 query 只读取回结果，不刷新页面/重复生成。见[静默恢复](../.agents/notes/implemented/bug-fix/2026-10-27-quiet-task-recovery.md)。

历史响应在原生queryFn内部安装状态之前执行页内防回退：仅保护同消息的短期完成证据，不扩展服务端ACL，不改写非成功响应、不补造删除节点。后台明确完成且下游失败时只自动读回一次，持续失败仍可人工读取。源流终态、后台producer字节统计和恢复错误分类沿用原trace，不输出正文/游标，也不把后台完成算作页面交付。决定见[回答交付与历史回退](../.agents/notes/implemented/bug-fix/2026-11-05-stream-delivery-history-regression.md)。

## 动态共享库存与当前服务选择

商业库存只开放 shared_3/shared_5。先填同型未满账号，再从未分配池取号；业务展示两种场景容量，同一空账号不能按3+5累加。晚付只能同商品补位，观察过期保持待开通；续费/补时不得复活已换型或被新权益替代的授权。历史归属跟用户主体保留，不随座位复用而移交。

Dashboard 通过 `Service.current_services` 按 active、retained、expired 选当前服务，再按更新时间/截止/稳定ID排序；订单和旧权益仍完整保存。迁移使用 `mirror_control.inventory_migration` 的 plan/apply/rollback，回退只恢复兼容映射，不用旧数据库覆盖新付款。公益请求频率分配算法保持原实现。

## 支付通知与主动查单共用收款事务

通知保持原文验签；独立后台查单只信任配置的HTTPS渠道，核对商户/订单/金额/方式/成功状态/交易号，不跟随重定向。两条入口共用 `Service.record_payment` 与唯一索引，持久化后仍由原开通任务处理。浏览器返回不确认收款，手动查询只触发服务端核验。`payment_checks` 为加法新表，保存租约与查询结果；旧应用继续使用当前数据库可兼容回退，不恢复旧收款快照。自动窗口七天，过窗口可由本人/管理员显式查单。决定见[主动对账](../.agents/notes/implemented/bug-fix/2026-11-06-payment-query-recovery.md)。

托管槽位的导入就绪状态要求运行时路由与快照一致；ST 在解析凭据前复查时区及运行时要求的代理编号，不自动替换出口或修改账号服役状态。见[路由一致性决定](../.agents/notes/implemented/bug-fix/2026-11-16-managed-import-route.md)。

首购与邀请数据由业务库独立campaign表拥有；赠时通过镜像原有compensate完成，不新增镜像库存时长。新月卡3800/6800分只影响新报价，历史订单快照不变。关闭活动仅停止新增，后台仍结算既有承诺。
