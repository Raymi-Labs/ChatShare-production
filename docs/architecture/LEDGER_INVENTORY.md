# 席位/账号账本事实清单（商业站 × 公益站）

状态：只读盘点，不含设计建议
日期：2026-11-20
范围：两个 worktree 的代码与迁移文件；未连接生产库，未运行迁移，未部署。

| 侧 | worktree | HEAD | 分支 |
|---|---|---|---|
| 商业 | `/Users/Zhuanz/chatgpt-mirror/work/commercial-renewal-capacity` | `7050ae49cf7ce17d0c7f9340055685386d891a5e` | `ops-alert-improvements` |
| 公益 | `/Users/Zhuanz/chatgpt-mirror/work/public-release-immediate` | `13da4e28f8227f3f166643d16c6be6b26e6fed6d` | `fix/public-task-admission-403` |

先说明一个贯穿全文的事实：两边不是“两套完全不同的表”。两边的控制面
（商业 `mirror/control/mirror_control/`、公益 `carpool/carpool/`）与镜像运行时
（`mirror/mirror/`、`mirror-mvp/mirror/`）来自同一套代码谱系。两边都使用
`accounts` / `account_credentials` / `account_health` / `slot_snapshots` /
`public_slots` / `pb_leases` / `pb_tickets` / `pb_tasks` / `pb_content` 这些同名结构
（商业：`mirror/control/mirror_control/migrations/0001_mirror_core.sql:16,37,99,187,286,307`；
公益：`carpool/carpool/migrations/0002_pool_and_ledgers.sql:62,89`、
`0011_health.sql:10`、`0018_linux_chrome_onboarding.sql:8`、
`0020_public_benefit.sql:9`、`0021_public_benefit_entry.sql:1`）。
真正的差异在**同一批表由谁写、按什么生命周期写、哪份库是权威**。

两边的部署入口不同，这一点决定“哪份账本是活账本”：

- 商业镜像运行时是 `mirror:8899`，由 `mirror/mirror/app.py` 提供；控制面是
  `mirror/control/mirror_control`；业务站是 `site/chatshare_site/`（README.md:10-18）。
- 公益站部署是 `carpool.public_web:application`（`deploy/public-benefit/compose.yml:6`；
  `carpool/carpool/public_web.py:1-4` 明确写 “No commerce routers or commercial cron”）。
  同一仓库里的 `carpool/app.py` 是旧商业/业务应用（演练脚本把它命名成
  `commercial`：`deploy/public-benefit/rehearse.py:68`），不是公益站当前入口。
  因此公益侧存在两套“权益”事实：`public_web` 的匿名 `pb_*` 账本是**现役**；
  `entitlements` / `seat_bindings` / `entry_tickets` 是旧业务应用与迁移/冻结工具仍
  读写的**遗留付费账本**。两者都在同一个 `carpool` 库里。

---

# 1. 商业侧

## 1.1 数据模型

### 1.1.1 控制面 SQLite（`mirror_control`，镜像自有库）

| 结构 | 位置 | 关键列/字段 | 生命周期 | 谁写 |
|---|---|---|---|---|
| 账号 | `accounts` 表（`0001_mirror_core.sql:16`） | `account_id` PK，`tier`、`purpose`(paid/free/off)、`status`(active/paused/off)、`egress_id`、`slot_id`、`slot_state`、`serving_revision`、`binding_revision`、`exclusive_user` | 长期；随导入/下线上线 | 运营导入 `accounts.add_on`（`accounts.py:41`）、槽位绑定 `slots.set_slot_on`（`slots.py:44`）、槽位维护 `public_slots.maintain_on`（`public_slots.py:97`） |
| 凭据版本 | `account_credentials`（`0001:37`） | `(account_id, version)` 唯一；`session_token`、`access_token`、`jar`、`user_agent`、`originator`、`binding_revision` | 追加式；每次导入 +1 版 | `accounts.put_credentials_on`（`accounts.py:69`）；只由槽位 worker / 导入器写 |
| 出口 | `egress`（`0001:2`） | `egress_id`、`url`、`max_accounts`、`state`、`exit_ip`、`timezone` | 长期 | 槽位/运营 `slots.ensure_relay_egress_on`（`slots.py:109`） |
| 健康（当前值） | `account_health`（`0001:99`） | `state`、`page_status`、`api_status`、`signed_in`、`exit_ip`、`consecutive_bad`、`checked_at`、`next_due_at`、`identity_state`、`tier_state` | 一行/号，覆盖更新 | 健康 worker 的 `health.record_on` / `record_probe_failed`（`health.py:221,290`） |
| 健康（历史） | `account_health_events`（`0001:115`） | `account_id`、`state`、`page/api`、`created_at` | 追加；按时间清理 | `health.record_on`（`health.py:268`） |
| 槽位观测 | `slot_snapshots`（`0001:187`） | `slot_id` PK，`vm_id`、`status`、`schedulable`、`chrome_ready`、`egress_id`、`exit_ip`、`proxy_timezone`、`last_synced_at`、`revision` | 一行/槽位，覆盖更新 | 槽位 worker / `slot_observability`（`public_slot_worker.py:36-51`、`.py:124-148`） |
| 槽位作业 | `slot_jobs`（`0001:126`） | `id`、`account_id`、`kind='export'`、`state`、`binding_revision`、`lease_until`、`worker_token`、`attempt` | 短作业；lease 300s | `slots.enqueue_on`（`slots.py:130`）、`claim_next_on`（`slots.py:154`）、`finish_on`（`slots.py:183`） |
| Chrome 导入锁 | `chrome_imports`（`0001:206`） | `id`、`slot_id`、`profile_id`、`state`、`expires_at`、`account_revision`、`binding_revision` | 有 TTL；未 committed/cancelled/expired 时占用 profile | 导入流程/worker |
| 商业库存资格 | `commerce_inventory`（`0004_dynamic_inventory.sql:1`） | `account_id` PK，`generation`、`enrolled_at` | 长期 | `commerce.enroll_on`（`commerce.py:80`）、`_set_type_on`（`.py:87`） |
| 车型/池策略 | `commerce_policies`（`0002_commerce.sql:1`） | `account_id` PK，`pool_policy` ∈ `shared_5/shared_3/exclusive` | 长期；空账号可未分配 | `commerce.set_policy_on`（`.py:96`）、`_set_type_on`（`.py:87`）、`release_empty_on`（`.py:115`） |
| 预留（占座） | `commerce_reservations`（`0002_commerce.sql:2`） | `reservation_id` PK，`client_id`、`subject_ref`、`tier`、`pool_policy`、`duration_seconds`、`account_id`、`reserved_until`、`state`、`grant_id` | 900s 占座（`reserved_until=at+900`，`commerce.py:196`） | `commerce.reserve_on`（`.py:174`）、`activate_on`（`.py:258`）、`cancel_on`（`.py:316`） |
| 预留→库存代际 | `commerce_reservation_assignments`（`0004:7`） | `reservation_id` PK，`generation` | 与预留同寿 | `commerce.reserve_on`（`.py:197`）、`activate_on`（`.py:293`） |
| 授权/租约 | `pb_leases`（`0001:307`） | `lease_id` PK，`owner_id`、`visitor_hash`、`account_id`、`tier`、`created_at`、`activity_at`、`released_at`、`release_reason`、`expires_at` | 硬到期；`sweep_on` 按 `expires_at` 释放 | `commerce.activate_on`（`.py:301`）、`access.create_on`（`access.py:37`）、`access.renew_on`（`.py:101`）、`access.revoke_on`（`.py:85`）、`commerce.renew_on`（`.py:346`）、`public_benefit.sweep_on`（`.py:75`） |
| 商业授权扩展 | `commerce_grants`（`0002_commerce.sql:4`） | `grant_id` PK→`pb_leases`，`pool_policy`、`retain_until` | 到期后保留容量到 `retain_until` | `commerce.activate_on`（`.py:306`）、`renew_on`（`.py:347`）、`compensate_on`（`.py:380`） |
| 续费预留 | `commerce_renewal_reservations`（`0006_renewal_reservations.sql:1`） | `reservation_id` PK，`grant_id`、`expected_expires_at` | 与预留同寿 | `commerce.reserve_renewal_on`（`.py:253`） |
| 独享归属 | `commerce_exclusive_owners`（`0003_exclusive_hygiene.sql:1`） | `account_id` PK，`client_id`、`subject_ref`、`assigned_at` | 独享期间 | `commerce.activate_on`（`.py:304`）；清理 `confirm_hygiene_on`（`.py:392`） |
| 独享卫生检查 | `commerce_hygiene_checks`（`0003:2`） | `account_id` PK，`operator`、`reason`、`checked_at` | 一次性证明 | `commerce.confirm_hygiene_on`（`.py:386`） |
| 主体封禁 | `commerce_subject_bans`（`0007_commerce_subject_bans.sql:1`） | `(client_id, subject_ref)` PK，`banned_at` | 长期 | `commerce.ban_subject_on`（`.py:37`） |
| 幂等请求 | `commerce_requests`（`0002:5`） | `(client_id, kind, request_key)` PK，`body`、`result_id`、`result_json` | 长期 | 所有 `*_on` 里的 `_record`（`.py:27`） |
| 访问授权（非商业独立授权） | `access_grants`（`0001:415`） | `grant_id` PK→`pb_leases`，`client_id`、`subject_ref`、`request_key`、`request_body` | 与 lease 同寿 | `access.create_on`（`access.py:38`）；`commerce.activate_on` 直接写（`.py:302`） |
| 票据 | `pb_tickets`（`0001:256`） | `ticket_hash` PK（SHA-256）、`lease_id`、`expires_at`、`used_at` | 60s；一次性 | `access.ticket_on`（`access.py:75`）；兑换 `public_benefit.consume_on`（`.py:125`） |
| 任务 | `pb_tasks`（`0001:248`） | `task_id` PK，`lease_id`、`kind`(chat/upload/research)、`state`(running/completed/failed/cancelled)、`started_at`、`finished_at`、`conversation_id`、`tool_id`、`message_id` | 任务生命周期，可跨 lease 到期 | `public_benefit.start_task_on`（`.py:93`）、`finish_task_on`（`.py:101`）、`observe_*`（`.py:209-266`）；`commerce.ban_subject_on` 会取消（`.py:49`） |
| 内容归属 | `pb_content`（`0001:262`） | `(account_id, content_id)` PK，`owner_id`（=lease owner） | 长期 | `public_benefit.claim_on`（`.py:171`） |
| 任务文件 | `pb_task_files`（`0001:270`） | `(task_id, file_id)` PK | 随任务 | `observe_upload_on`（`.py:266`） |
| 任务恢复 | `pb_task_recovery`（`0001:323`） | `task_id` PK，`lost_at`、`deadline_at`、`outcome`、`released_at` | 恢复窗口 | `public_recovery.snapshot_on/observe_on` |
| 恢复观测 | `pb_recovery_observer` / `pb_execution_observer`（`0001:317,338`） | 单行 `id=1`，`boot_at`、`seen_at` | 进程代际 | 镜像启动/心跳 |
| 公共槽位 | `public_slots` / `public_slot_operations` / `public_slot_paused_accounts`（`0001:286,294,302`） | 槽位声明、单操作互斥、暂停前状态 | 长期 / 操作期 | `public_slots.py:56-140`、`public_slot_worker.py` |
| 管理会话 | `admins` / `admin_sessions`（`0001:79,88`） | `admin_id`、`sess`、`expires_at`、`csrf_secret` | 30 天滑动 | `admins` 模块 |

商业侧还有一张**独立业务库**：`site/chatshare_site/db.py`。
它才是“钱/订单/权益”的权威：

| 结构 | 位置 | 关键字段 | 谁写 |
|---|---|---|---|
| 用户 | `users`（`site/chatshare_site/db.py:8`） | `id`、`email`、`password_hash`、`verified_at` | 业务站注册/登录 |
| 订单 | `orders`（`db.py:15`） | `id`、`user_id`、`request_key`、`product_id`、`tier`、`pool_policy`、`duration_seconds`、`retention_seconds`、`reservation_id`、`grant_id`、`status` | `service.create_order`（`service.py:160`）、`_reserve`（`.py:205`）、`reconcile_pending`（`.py:312`） |
| 支付事件 | `payment_events`（`db.py:17`） | `provider_txn` PK，`order_id`、`amount` | `record_payment`（`.py:241`） |
| 权益 | `entitlements`（`db.py:21`） | `id`、`user_id`、`grant_id` UNIQUE、`tier`、`pool_policy`、`expires_at`、`retain_until`、`account_alias`、`status` | `reconcile_pending` 用镜像返回的 grant 写入（`service.py:344`）；`entry` 读（`.py:357-361`） |
| 迁移/补时 | `migration_rows`、`manual_adjustments`（`db.py:23-24`） | 迁移与人工补时 | 迁移工具/运营 |

商业业务站对镜像的调用在 `site/chatshare_site/adapters.py:35-48`：
`/v1/reservations`、`/v1/reservations/{rid}/activate`、`/v1/grants/{gid}/renew`、
`/v1/grants/{gid}/entry` 等。

### 1.1.2 镜像运行时（进程内/文件）

| 结构 | 位置 | 关键字段 | 生命周期 | 谁写 |
|---|---|---|---|---|
| `Account` | 内存 dataclass（`mirror/mirror/accounts.py:79-107`） | `account_id`、`plan`、`pool_policy`、`cookies`、`proxy`、`seats`、`version`、`binding_version`、`binding_revision`、`client`、`slot_id` | 由 `CarpoolAccounts` 缓存；TTL 300s，最大陈旧 600s（`.py:49-50,165-195`） | 控制面 `/internal/account/credentials`（`web.py:233`）返回；运行时不读业务库 |
| `Worker` | 内存 dataclass（`pool.py:56-76`） | 每号一套 `Gate`、`Policy`、`Screener`、`SeatBook`、`Quota`、`prime` 任务 | 进程内，凭据/绑定版本变化时重建（`pool.py:206-239`） | `Pool.worker`（`pool.py:180`） |
| `SeatBook`（归属账本） | `<state>/ledger/<account_id>.json`（`pool.py:112-121,171-176`） | `owned: content_id→seat@binding`、`released: seat→ms`、`bindings: seat→b-N`、`research: [...]` | 进程启动加载，运行中每次 claim/evict/merge 原子写（`seats.py:218-257`） | `SeatBook.bind/claim/merge/evict`（`seats.py:259,288,314,354`）；claim 同时进 `LedgerSync` outbox |
| `BoundBook` | 每次请求的内存视图（`seats.py:393-446`） | `seat`、`binding_id`、`scope=seat@binding` | 请求/流生命周期 | 由 `SeatBook.scoped` 创建（`.py:270`） |
| `Usage`（额度计数） | `<state>/usage/<account_id>.json`（`pool.py:136-149`） | `feature → {expires, total, used:{seat:n}}` | 进程内 + 文件；重启加载 | `quota.Usage.add/observe/merge`（`quota.py:137,176,151`） |
| `Quota` | 内存，每 `Worker` 一个（`pool.py:341-342`） | `_seats`、`_cached`、`_usage` | 进程内 | `quota.Quota`（`quota.py:250`） |
| `Pass` | 签名 cookie `__chatshare_seat`（`seats.py:63,95-106`） | `account_id.seat[.b-N][.g-grant].issued_ms.expires.mac` | 到期或 ≤ `PASS_DAYS=30` 天（`seats.py:92,147-164`） | 镜像 `/enter` 签发（`app.py:1409`）；`read_pass` 验签（`seats.py:167`） |
| tab binding | HMAC 值 + `x-chatshare-binding` 头（`tab_binding.py:7-16`） | `HMAC(tab-binding/v1:[account,seat,binding])[:32]` | 页面文档生命周期；每 15s 复查（`tab_binding.py:144-166`） | 镜像注入脚本（`tab_binding.py:19-21`）；请求校验（`app.py:1549`） |
| 在飞生成计数 | 内存 `admission.Sends`（`admission.py:46-58`） | `(account, seat)` → 活跃数；上限 2（`admission.py:43`） | 进程内；流结束释放（`admission.py:33-40`） | `Sends.take/release`（`.py:61-86`） |
| 持久 outbox | `<state>/outbox.json`（`pool.py:93-95`；`ledger_sync.py:37-64`） | `[(path, body)]`，路径如 `conversations/claim`、`usage`、`log`、`tasks/finish` | 持久；200/409 才确认，否则指数退避 | `LedgerSync._put/_drain`（`ledger_sync.py:99-154`） |
| Cookie checkpoint | `<state>/cookie-checkpoints/`（`cookie_checkpoint.py:42-53`） | `.writer.lock` flock + 每号 JSON | 进程所有权；`AccountAlreadyServed` 防两个 Pool 服务同一号（`.py:12-15,42-53`） | `CheckpointWriter.claim/release` |
| 公共连接 | 内存 `Pool.public_gate`（`pool.py:262-283`） | 无凭据 `Gate` | 进程内 | `Pool.public_gate` |

## 1.2 准入路径（从“用户要进入”到“seat 绑定到 account”）

商业侧分两段：**先由业务站下单/支付换取 grant（创建 `pb_leases`），再由浏览器
一次性 ticket 换取 pass**。

### A. 下单→预留（占座，不进入）

1. `POST /enter/{eid}` 或购买页 → `site/chatshare_site/web.py:202-209`
   `checked_entry` → `service.entry(user, entitlement_id)`。
2. `service.create_order`（`service.py:160`）先做产品/续费预检；续费走
   `mirror.renewal_availability`（`.py:183`）。订单落 `orders`，状态 `reserving`
   （`.py:195-198`）。
3. `service._reserve`（`.py:205`）→ `mirror.reserve` / `reserve_renewal`
   （`.py:209-211`；`adapters.py:36,44`）→ 控制面
   `POST /v1/reservations`（`access_web.py:111`）/`/renewal-reservations`
   （`.py:145`）。
4. 控制面 `commerce.reserve_on`（`commerce.py:174`）在**一个 `db.run` 写事务**里：
   - `require_allowed_on` 查 `commerce_subject_bans`（`.py:32-34,175`）；
   - `_request` 幂等（`.py:180-181`）；
   - 已有同 `(client, subject, tier)` 有效预留则复用（`.py:182-186`）；
   - `active_grant_exists` 检查同 tier 已有有效 lease/retain（`.py:188-189`）；
   - `require_open_on` 检查部署排空标记（`.py:190-191`）；
   - `runtime.sweep_on` 先按 `expires_at` 到期释放（`.py:192`）；
   - `_choose_on`（`.py:152`）按 `commerce_policies` + `commerce_inventory` +
     `serviceability.eligible` 选号；容量判据 `occupied_on < LIMITS[pool_policy]`
     （`.py:154,61-71`；`LIMITS={shared_5:5,shared_3:3,exclusive:1}`，`.py:8`）；
   - 写 `commerce_reservations`（`reserved_until=at+900`）和代际（`.py:195-197`）。
5. 支付回调只改业务库订单状态（`service.record_payment`，`.py:241-258`）；外部
   activation 由持久 reconciler 做（`.py:312-356`）。

### B. 支付后激活（创建 lease/seat）

6. `service.reconcile_pending`（`.py:312`）认领 `paid_pending` 订单（`.py:317-318`），
   调 `mirror.activate(reservation_id, 'activate:'+order_id)`（`.py:332`）→
   控制面 `POST /v1/reservations/{rid}/activate`（`access_web.py:128`）。
7. 控制面 `commerce.activate_on`（`commerce.py:258`）在**一个写事务**里：
   - `get_reservation_on` 校验归属与幂等（`.py:259-266`）；
   - `_choose_on` 重新确认容量，`preferred` 只在代际未变时保留原号（`.py:274-291`）；
   - 再次检查 `active_grant_exists`（`.py:296`）；
   - 写 `pb_visitors`、`pb_owners`、`pb_leases`（`expires_at=at+duration`）
     （`.py:297-301）；
   - 写 `access_grants`（`.py:302`）；
   - 写 `commerce_grants(pool_policy, retain_until=expiry+retention)`（`.py:306`）；
   - 更新预留为 `activated`（`.py:307`）；`release_empty_on` 清理空车车型（`.py:309`）。
8. 业务站把 grant 结果写成 `entitlements`（`service.py:340-345`）；`entitlement_id`
   是业务站自己生成的（`.py:344`），`grant_id` 来自镜像。

### C. 进入（ticket → pass）

9. 用户点“进入聊天”：`service.entry(uid, entitlement_id)`（`service.py:357`）只查
   业务库 `entitlements`（归属、`expires_at`、`status`）（`.py:358-360`），然后
   `mirror.entry(grant_id)`（`.py:361`；`adapters.py:46`）→ 控制面
   `POST /v1/grants/{gid}/entry`（`access_web.py:195`）。
10. 控制面 `access.ticket_on`（`access.py:71`）：`get_on` 校验 grant 属于该
    `client_id`（`.py:43-46`），拒绝已释放/已到期（`.py:73`），生成随机 ticket，
    写 `pb_tickets(ticket_hash=sha256(ticket), lease_id, expires_at=min(now+60, grant.expires_at), used_at=NULL)`
    （`.py:74-75`），返回 `entry_url=mirror_origin/enter?t=...`（`.py:199`）。
11. 浏览器到镜像 `/enter?t=`：`mirror/mirror/app.py:1375-1385` 调
    `entry.redeem`（`mirror/mirror/entry.py:74`）。
12. `entry.redeem` 以共享 key 调控制面 `POST /internal/entry/consume`
    （`entry.py:90-96`；控制面路由 `web.py:160`）。
13. 控制面 `public_benefit.consume_on`（`public_benefit.py:117`）：
    - 先 `sweep_on` 按 `expires_at` 释放过期 lease（`.py:119,73-78`）；
    - 查 ticket+lease（`.py:120,112-114`），拒绝未用/已用/过期/lease 已释放/
      `serviceability.serviceable_on` 失败（`.py:121-124`）；
    - 原子 `UPDATE pb_tickets SET used_at=? WHERE ticket_hash=? AND used_at IS NULL`
      并检查 rowcount==1（`.py:125-128`）；
    - 返回 `Grant(user_id='', account_id, seat='pb-<owner_id>', ends_at=grant.expires_at,
      binding_id='b-<owner_id>', grant_id=ticket)`（`.py:129-131`）。
14. 镜像校验账号在池中：`pool.worker(who.account_id)`（`app.py:1390`；`pool.py:180`）。
    取不到就拒绝（`app.py:1391-1395`）。取到时 `pool.worker` 会经
    `CarpoolAccounts.get` 调控制面 `/internal/account/credentials`
    （`accounts.py:197-216`；`web.py:233`）。
15. 镜像 `pool.ledger(account).bind(seat, binding_id)`（`app.py:1396`；
    `seats.py:259`），把 `seat→b-N` 写进该号的 JSON 账本。
16. 镜像签发 pass：`seats.issue_pass(passes, account, seat, ends_at,
    binding_id, grant_id)`（`app.py:1409`；`seats.py:147`），写 HttpOnly/Secure
    cookie `__chatshare_seat`（`app.py:1411-1412`）。
17. 之后每个请求：
    - `seats.read_pass(passes, cookie)` 先验签/到期（`app.py:1534`；
      `seats.py:167-197`）；
    - managed_sessions 下校验 `x-chatshare-binding` 是否等于当前 (account,seat,binding)
      的 HMAC（`app.py:1540-1552`；`tab_binding.py:12`）；
    - `pool._hydrate(account)` 从控制面补归属/用量（`app.py:1554`；`pool.py:157-169`）；
    - `LedgerSync.authorize(candidate)` → `POST /internal/entry/validate`
      （`ledger_sync.py:158-178`；`web.py:165`）→ `public_benefit.validate_on`
      （`public_benefit.py:134-141`）再次比对 (account, seat, binding) 并检查
      account 可服务；
    - `read_pass(..., pool.ledger)` 再核对 release/binding（`app.py:1559`；
      `seats.py:193-196`）。

### 商业准入检查顺序（事实）

下单/预留：主体封禁 → 幂等 → 已有预留 → 已有有效 grant → 排空闸门 → sweep →
库存资格/池策略 → 容量（`occupied_on < LIMIT`）→ 写预留。
激活：预留归属/幂等 → 容量/代际 → `active_grant_exists` → 写 lease/owner/grant →
写权益。
进入：业务权益归属/到期/状态 → grant 归属/到期 → ticket 60s → lease 未释放 →
账号可服务 → 原子烧票 → 镜像账号在池 → 绑 ledger → 签 pass。
每请求：pass 验签/到期 → tab binding → hydrate → 控制面 validate（归属+可服务）→
ledger release/binding。

## 1.3 释放 / 到期

| 触发 | 代码 | 结果 |
|---|---|---|
| lease 硬到期 | `public_benefit.sweep_on`（`public_benefit.py:73-78`） | `UPDATE pb_leases SET released_at=?, release_reason='expired' WHERE released_at IS NULL AND expires_at<=?`；**即使有 running task 也释放访问**（`.py:74` 注释）。不取消任务。随后 `commerce.release_empty_on` 清理空车策略（`.py:76-77`；`commerce.py:115-118`）。 |
| 预留过期 | `commerce.get_reservation_on`（`commerce.py:165-172`） | 读取时把 `state='reserved'` 且 `reserved_until<=at` 映射成 `expired`；**不写库**。`reserve_on` 只会复用未过期的预留（`.py:182`）。 |
| 保留期 | `commerce_grants.retain_until`（`0002_commerce.sql:4`；`commerce.py:62`） | lease 到期后，`occupied_on` 仍把 `retain_until>at` 且 `release_reason IN ('','expired')` 的 grant 计入占用；续费可回到原号（`commerce.renew_on` `.py:342-347`）。 |
| 撤销 | `access.revoke_on`（`access.py:79-88`） | 写 `released_at`、`release_reason='revoked'`，调 `release_empty_on`。 |
| 封禁主体 | `commerce.ban_subject_on`（`commerce.py:37-59`） | 取消 `reserved` 预留；对每个 grant 调 `access.revoke_on`，把 `release_reason` 改成 `admin_maintenance`；对 `pb_tasks.state='running'` 调 `finish_task_on(...,'cancelled')`；把 `pb_task_recovery` 标 `admin_cancelled`。 |
| 槽位维护 | `public_slots.maintain_on`（`public_slots.py:97-103`） | 该槽位所有未释放 lease 置 `released_at`、`release_reason='admin_maintenance'`；账号 `status='paused'`。不取消 running task。 |
| 账号下线 | 控制面 `credentials_for_on` 过滤 `status/服务能力`（`accounts.py:102-121`）；镜像 `CarpoolAccounts.get` 收到 404 丢缓存（`accounts.py:184-195`） | 最长 TTL 300s（抖动时 600s）后镜像拒绝该号。 |
| 票据 | `consume_on` 原子 `used_at`（`public_benefit.py:125-128`）；`pb_tickets.expires_at=now+60`（`access.py:75`） | 一次性、60 秒。 |
| pass | `read_pass` 检查 `expires`（`seats.py:191`） | 到期即拒；`PASS_DAYS=30` 上限（`.py:92,155`）。 |
| 镜像重启 | `SeatBook._load`（`seats.py:218`） | 账本从 JSON 恢复；`Pool._hydrated` 每进程一次从控制面补（`pool.py:157-169`）。 |

**运行中的工作**：商业 lease 到期只回收“访问”，`pb_tasks` 继续跑；`finish_task_on`
仍能在释放后写入终态（`public_benefit.py:98-109`）。只有封禁/槽位维护/显式撤销会
取消任务；槽位维护只释放 lease，不取消任务（`public_slots.py:97-99`）。

## 1.4 归属与隔离

| 证明 | 函数 | 作用 |
|---|---|---|
| pass 签名 | `seats.pass_key`（`seats.py:123-134`）、`issue_pass`（`.py:147`）、`read_pass`（`.py:167`） | HMAC-SHA256 截断 18 字节；pass 内含 account、seat、binding、grant、issued/expires。 |
| pass 撤销 | `SeatBook.released_at` + `read_pass`（`.py:193`） | 签发时间 ≤ 该 seat 最近换手时间则拒绝；release 按 account 作用域查（`.py:178-183`）。 |
| 当前 binding | `SeatBook.current`（`.py:266-268`）、`bind`（`.py:259-264`） | `seat → b-N` 必须与 pass 一致。 |
| 归属 scope | `SeatBook.scope`（`.py:105-106`）、`BoundBook.scope`（`.py:398`） | `seat@binding`；`evict` 按 scope 删除（`.py:380-385`）。 |
| 内容归属 | `SeatBook.owns`（`.py:282-286`）、`claim`（`.py:288-312`） | 未认领内容默认归 `owner`；首次 claim 胜出。 |
| 请求绑定 | `BoundBook.owns/claim`（`.py:400-412`） | 晚到的流不能替后继绑定 claim；`current()` 失败即拒。 |
| tab 绑定 | `tab_binding.binding`（`tab_binding.py:12-16`）、请求校验（`app.py:1549`）、WS 校验（`app.py:2827`） | 同一浏览器标签与 (account,seat,binding) 绑定；文档升级/换座返回 409。 |
| 研究归属 | `research.authorize`（`research.py:114-171`）、`CreationScanner`（`.py:174-214`）、`filter_reports`（`.py:240-256`） | 只接受已证明的 `(conversation, tool, session)` 关系；`subscribe` 只允许空参数。 |
| WebSocket 过滤 | `_ws_keep`（`app.py:2740`，调用 `.py:2939`） | 按 seat 的 book 过滤实时事件。 |
| 控制面归属 | `public_benefit.claim_on`（`public_benefit.py:164-172`） | 用 `pb_leases` 的 `owner_id` 反查 `pb-<owner>`/`b-<owner>`，只允许活 lease claim。 |
| 控制面校验 | `validate_on`（`.py:134-141`）、`activity_on`（`.py:145-161`） | 每次请求比对 `(account_id, seat, binding_id)`，并检查账号可服务。 |
| 历史正文 | `reader.fetch` + 控制面 `/internal/conversations`（`web.py:240`） | 商业侧注释明确“归属权威在业务站 `conversations.user_id`”，镜像账本只是缓存（`app.py:1458-1467`）。 |

## 1.5 并发

| 位置 | 机制 | 事实 |
|---|---|---|
| 控制面写 | `Db.write`：进程内 `threading.RLock` + `BEGIN IMMEDIATE`（`mirror/control/mirror_control/db.py:140,162-181`） | 单进程内写串行；SQLite WAL + `busy_timeout=5000`（`.py:147-157`）。跨进程时由 SQLite 文件锁串行化，但**应用层 `_write_lock` 不跨进程**。 |
| 预留/激活 | 每个 `reserve_on` / `activate_on` 的全部读-判-写在一个 `db.run` 事务（`commerce.py:174-199,258-314`） | 容量判据 `occupied_on` 在同一事务内重算；`commerce_reservations` 900s 占座。 |
| 票据兑换 | 原子 `UPDATE ... WHERE used_at IS NULL` + rowcount（`public_benefit.py:125-128`） | 并发兑换只有一个成功。 |
| 槽位作业 | `BEGIN IMMEDIATE` + `worker_token` + `lease_until` 栅栏（`slots.py:154-191`） | 同一作业只有一个 worker 能完成；`claim_next_on` 回收崩溃 lease。 |
| 业务站订单 | `self._orders_lock`（`service.py:165`）+ 数据库 `UNIQUE(user_id, request_key)`（`db.py:15`） | 下单幂等；镜像 activation 由持久 reconciler 串行认领（`service.py:317-318`）。 |
| 运行时归属账本 | 每 `SeatBook` 一个 `threading.RLock`（`seats.py:209`），写 `tmp.replace` 原子替换（`.py:244-257`） | **没有跨进程文件锁**。两个进程共用同一 `<state>/ledger/<account>.json` 会互相覆盖（同一个 `.tmp` 路径、各自内存基线）。 |
| 运行时 outbox | `asyncio.Queue` + `_pending` + 文件（`ledger_sync.py:40-64`） | 同样没有跨进程锁；两个进程会各自重发。 |
| Cookie 所有权 | `flock` 在 `<state>/cookie-checkpoints/.writer.lock`（`cookie_checkpoint.py:42-53`） | 明确阻止同一 state 目录的第二个 writer；每号还有 `AccountAlreadyServed`（`.py:12-15,65-78`）。 |
| 每席并发 | 内存 `Sends` 上限 2（`admission.py:43,46-86`） | 进程内计数；两个进程会各放行 2 条。 |
| 账号缓存 | `CarpoolAccounts._cache` + 300s TTL/600s stale（`accounts.py:49-50,165-195`） | 下线生效最慢约 5 分钟（抖动 10 分钟）。 |
| 池构建 | `Pool._lock`（`pool.py:99`）+ `_hydrated`（`.py:92,157-169`） | 进程内只建一套 Worker；跨进程不共享。 |

**如果两个进程共享一份账本，会竞争的位置**：
`SeatBook._save`（同 tmp 路径）、`Usage._save`（同 tmp）、`LedgerSync._pending`
（同 outbox）、`Sends._live`（各算各的）、`Pool._hydrated`（各补一次，`merge`
只补不覆盖，见 `seats.py:314-352`/`quota.py:151-174`）。
控制面 SQLite 本身可跨进程串行，但 `mirror_control` 的 `_write_lock` 只在进程内
有效；真正的跨进程互斥来自 `BEGIN IMMEDIATE`。

---

# 2. 公益侧

公益站（`public_web`）不使用商业订单/权益路由。它的账本由两层组成：

1. **匿名容量账本**：`pb_visitors` / `pb_owners` / `pb_leases` / `pb_tickets` /
   `pb_tasks` / `pb_content` + 额度 `pb_quota_*` + 排队/登录/熔断辅助表。
2. **账号/槽位/健康账本**：`accounts` / `account_credentials` / `account_health` /
   `slot_snapshots` / `public_slots` 等，与商业控制面同形但独立库。

同一 `carpool` 库里还保留旧业务应用的付费账本
（`entitlements` / `seat_bindings` / `entry_tickets`）；`public_web.py:1-4` 明确
“No commerce routers”，`carpool/app.py` 才是使用它们的那套应用
（`deploy/public-benefit/rehearse.py:68` 把它标成 `commercial`）。

## 2.1 数据模型

### 2.1.1 公益控制面 SQLite（`carpool`，现役 `public_web`）

| 结构 | 位置 | 关键列/字段 | 生命周期 | 谁写 |
|---|---|---|---|---|
| 匿名访客 | `pb_visitors`（`0020_public_benefit.sql:2`） | `visitor_hash` PK（token 的 SHA-256）、`created_at` | 长期 | `public_benefit.create_visitor_on`（`.py:45-48`）；`access.create_on` 等 |
| 号主关系 | `pb_owners`（`0020:3`） | `id` AUTOINCREMENT PK、`visitor_hash`、`account_id`，`UNIQUE(visitor_hash,account_id)` | 长期 | `public_benefit.acquire_on`（`.py:173-176`） |
| 租约/席位 | `pb_leases`（`0020:9`；`0031_public_free_leases.sql:4` 重建后无 `expires_at`） | `lease_id` PK、`owner_id`、`visitor_hash`、`account_id`、`tier`、`created_at`、`activity_at`、`released_at`、`release_reason` | 空闲 900s 或显式/额度释放；**没有硬 `expires_at` 列** | `public_benefit.acquire_on`（`.py:178-179`）、`sweep_on`（`.py:185-189`）、`release_on`（`.py:192-208`）、`public_quota._release`（`public_quota.py:161-168`）、`public_signin.sweep_on`（`public_signin.py:103-108`）、`public_slots.maintain_on`（`public_slots.py:97-99`） |
| 票据 | `pb_tickets`（`0021_public_benefit_entry.sql:1`） | `ticket_hash` PK、`lease_id`、`expires_at`、`used_at` | 60s；一次性 | `public_benefit.issue_on`（`.py:249-256`）；`consume_on` 原子置 `used_at`（`.py:272-275`） |
| 任务 | `pb_tasks`（`0020:20`；`0024` 加 `message_id`） | `task_id` PK、`lease_id`、`kind`、`state`、`started_at`、`finished_at`、`conversation_id`、`message_id`、`tool_id` | 可跨 lease 释放；恢复器按 TTL 处理 | `start_task_on`（`.py:220-234`）、`finish_task_on`（`.py:237-246`）、`observe_*`（`.py:368-427`） |
| 内容归属 | `pb_content`（`0021:6`） | `(account_id, content_id)` PK、`owner_id` | 长期 | `claim_on`（`.py:323-331`） |
| 任务文件 | `pb_task_files`（`0026_public_upload_recovery.sql:1`） | `(task_id, file_id)` PK | 随任务 | `observe_upload_on`（`.py:408-427`） |
| 任务恢复 | `pb_task_recovery`（`0034_public_task_recovery.sql:2`） | `task_id` PK、`lost_at`、`deadline_at`、`outcome`、`released_at`、`read_paused` | 恢复窗口 | `public_recovery.snapshot_on/observe_on`（`public_recovery.py:10-71`） |
| 执行/恢复观测 | `pb_execution_observer`（`0034:16`）、`pb_recovery_observer`（`0032_public_recovery_observer.sql:1`） | 单行 `id=1`、`boot_at`、`seen_at` | 进程代际 | 镜像 `task_execution.tick`（`task_execution.py:41-54`）；`recovery_seen_on`（`.py:479-485`） |
| 额度档案 | `pb_quota_profiles`（`0042_public_quota.sql:1`） | `visitor_hash` PK、`registered_at`、`first_entered_at` | 长期 | `public_signin.establish_on`（`public_signin.py:60-62`）、`public_quota.start_on`（`.py:130-131`）、`document_on` 重置（`.py:113-115`） |
| 额度租约 | `pb_quota_leases`（`0042:6`） | `lease_id` PK→`pb_leases`，`visitor_hash`、`reserved_until`、`started_at`、`deadline`、`document_ok`、`refunded` | 预留 60s；开始后按预算截止（30–210 分钟量级，见 `public_quota.py:41-48`） | `reserve_on`（`.py:86-87`）、`start_on`（`.py:119-135`）、`_release`（`.py:161-168`）、`sweep`（`.py:138-158`） |
| 账号目录 | `pb_account_names`（`0039_public_account_directory.sql:2`） | `number` AUTOINCREMENT PK、`account_id` UNIQUE | 长期 | `public_directory.register_on`（`public_directory.py:18-23`） |
| 目录过渡 | `pb_directory_transition`（`0039:11`） | `visitor_hash` PK、`shown_at` | 一次性 | `transition_on`（`.py:56-69`） |
| 登录映射 | `pb_signin_accounts`（`0040_public_signin.sql:1`） | `subject` PK、`visitor_token`、`visitor_hash` UNIQUE | 长期 | `public_signin.establish_on`（`.py:53-58`） |
| 登录会话 | `pb_signin_sessions`（`0040:6`） | `session_hash` PK、`visitor_hash`、`expires_at`（24h） | 24h | `establish_on`（`.py:59-63`）；`sweep_on` 删除（`.py:105`） |
| 登录票据关联 | `pb_signin_tickets`（`0040:13`） | `ticket_hash` PK、`session_hash` | 随票据 | `public_web.enter_account`（`public_web.py:439-441`） |
| 登录 state 防重放 | `pb_signin_used_states`（`0040:18`） | `state_hash` PK、`expires_at` | 短期 | `establish_on`（`.py:50-52`）；`sweep_on`（`.py:104`） |
| 登录封禁 | `pb_signin_bans`（`0041_public_subject_bans.sql:1`） | `subject` PK、`banned_at` | 长期 | `ban_on`（`.py:67-88`） |
| 熔断器 | `pb_account_breaker`（`0037_public_breaker_affinity.sql:6`） | `account_id` PK、`state`(suspect/dead)、`shadow`、`tripped_at`、`ok_probes` | 到恢复探针成功 | `public_breaker.probe_result_on`（`public_breaker.py:114-142`） |
| 熔断信号 | `pb_breaker_signals`（`0037:15`） | `account_id`、`kind`(anonymous_document/core_401)、`seat`、`at` | 短窗口 | 镜像 `breaker/signal` + 站点 |
| 亲和处理原因 | `pb_affinity_misses`（`0037:24`） | `visitor_hash`、`tier`、`chosen_account`、`home_account`、`reason` | 长期 | `_miss_reason_on`（`.py:115-140`） |
| 排队 | `pb_queue`（`0029_public_queue.sql:1`） | `id` PK、`email`、`tier`、`state`、`created_at`、`confirmed_at`、`expires_at`、`account_id`、`mail_*` | CONFIRM 24h / WAIT 7d / HOLD 600s（`public_queue.py:11-13`） | `request_on`/`confirm_on`/`reserve_on`/`claim_on` |
| 排队限速 | `pb_queue_rate`（`0029:12`） | `bucket` PK、`started_at`、`count` | 窗口 | `rate_on`（`.py:30-38`） |
| 邮箱档案 | `pb_email_archive`（`0030_public_email_archive.sql:1`） | `(email,tier)` PK、提交/确认/取消时间 | 长期 | `request_on`（`.py:50-55`）、`confirm_on`、`cancel_on` |
| 反馈 | `pb_feedback` / `pb_feedback_images`（`0033_public_feedback.sql:1,10`；`0036` 加列） | 工单、图片 BLOB、`is_test` | 长期 | `public_feedback` |
| 历史标题 | `pb_conversation_titles`（`0035_public_history.sql:1`） | `(account_id, content_id)` PK、`title`、`activity_at` | 长期 | 镜像同步/站点 |
| 冻结/恢复（迁移工具） | `pb_freeze_batches` / `pb_frozen_entitlements`（`0022`）、`pb_restore_batches`（`0025`） | 批量冻结/恢复 | 迁移期 | `public_freeze*` |

账号/槽位/健康表与商业同形：

| 结构 | 位置 | 关键字段 | 谁写 |
|---|---|---|---|
| 账号 | `accounts`（`0002_pool_and_ledgers.sql:62`） | `account_id` PK、`tier`、`purpose`(paid/free/off)、`status`、`egress_id`、`exclusive_user`、`slot_id`、`slot_state`、`serving_revision`、`binding_revision`、`client_profile_source` | 导入/槽位/维护 |
| 凭据 | `account_credentials`（`0002:89`） | `(account_id,version)`、`session_token`、`access_token`、`jar`、`user_agent`、`originator` | `accounts.put_credentials_on` |
| 健康 | `account_health` / `account_health_events`（`0011_health.sql:10,29`） | 同商业字段（无 `identity_state/tier_state`；`business_state` 等由更高版本加） | `health.record_on`（`carpool/carpool/health.py:293`）、`public_health.probe_once`（`public_health.py:46-73`） |
| 槽位观测 | `slot_snapshots`（`0018_linux_chrome_onboarding.sql:8`） | 同商业 | 槽位 worker |
| 槽位作业 | `slot_jobs`（`0012_slots.sql` + `0015_slot_leases.sql`） | `kind='export'`、`binding_revision`、`lease_until`、`worker_token` | `slots.py`（与商业同源） |
| Chrome 导入 | `chrome_imports`（`0018:29`） | 同商业 | 导入流程 |
| 公共槽位 | `public_slots` / `public_slot_operations` / `public_slot_paused_accounts`（`0028_public_slots.sql:1,8,16`） | 同商业 | `public_slots.py`、`public_slot_worker.py` |
| 指纹/导入登记 | `public_chrome_profiles` / `public_st_requests`（`0027_public_st_import.sql:1,6`） | 槽位 profile 与 ST 导入幂等 | 导入流程 |

### 2.1.2 同库遗留付费账本（`public_web` 不写）

| 结构 | 位置 | 关键字段 | 现状 |
|---|---|---|---|
| 用户/会话 | `users` / `sessions`（`0001_baseline.sql:20,38`） | 业务用户、30 天滑动会话 | 旧业务应用 |
| 商品/订单 | `offers` / `orders`（`0001:83,94`） | `seats`、`days`、`hold_seat`、`hold_account_id`、`status` | 旧业务应用 |
| 权益 | `entitlements`（`0001:128`） | `entitlement_id`、`user_id`、`tier`、`seats`、`starts_at`、`ends_at`、`retained_until`、`state` | 旧业务应用；到期从订单重算（`0001_baseline.sql:5-10`） |
| 席位绑定 | `seat_bindings`（`0001:149`） | 追加式；`entitlement_id`、`seat`、`state`(active/retained/released)、`account_id`、`vehicle` | `allocate.assign_on`（`allocate.py:255-290`）、`seats.retain_on/release_on/revive_on`（`seats.py:108,116,148`） |
| 进入票据 | `entry_tickets`（`0001:174`） | `ticket` PK、`user_id`、`seat`、`account_id`、`binding_id`、`auth_version`、`used_at` | `entry.issue_on/consume_on`（`entry.py:57,126`）；路由 `/chat/enter`（`routes_shop.py:446-464`） |
| 旧会话台账 | `conversations` / `usage_counters`（`0002:108,125`） | 镜像写的归属/用量（旧设计） | 旧业务应用 |
| 镜像放座 outbox | `mirror_outbox`（`0014_binding_identity.sql:14`） | `binding_id` PK、`account_id`、`seat` | `seats.release_on`（`seats.py:133-134`）→ `mirror.flush_releases` |

**关键事实**：公益现役 `public_web` 的席位不来自 `entitlements`/`seat_bindings`；
它由 `public_benefit.acquire_on` 直接创建 `pb_leases`（`public_benefit.py:143-182`），
再由 `pb.issue_on` 发票据（`.py:249-256`）。`entitlements`/`seat_bindings` 只在旧
`carpool/app.py` 路由与迁移/冻结工具中使用。

### 2.1.3 公益镜像运行时

公益 `mirror-mvp/mirror/` 与商业 `mirror/mirror/` 的运行时结构相同，差异在：

| 结构 | 公益差异 | 锚点 |
|---|---|---|
| `SeatBook` | 构造时带 `account_wide=self.template.public_benefit`；`scoped()` 默认继承；`evict` 对 `file-*`/`generated-library:*` 改归 `OWNER` 而不是删除 | `mirror-mvp/mirror/seats.py:222,289,401-410` |
| `BoundBook` | 新增 `knows()`；`account_wide` 下文件类内容仍要求本账号证据；研究关系可按 account 宽放 | `seats.py:423-433,455` |
| pass | 新增 `renew_public_pass`：只有站点已授权的 lease 才能把临界过期 pass 续到 30 天 | `seats.py:200-214` |
| 配置 | `managed_sessions` → `public_benefit`；`control_origin/key` → `carpool_origin/key` | `config.py` diff（`mirror-mvp/mirror/config.py`） |
| 运行时额度 | `quota_off="all"` 当 `MIRROR_PUBLIC_BENEFIT=1`；`public_benefit` 下不按席分额度，额度由站点 `pb_quota_leases` 执行 | `mirror-mvp/mirror/config.py`（diff）；`quota.py` 与商业完全相同 |
| 任务 | `public_tasks.kind`、`TaskClient.start/finish/observe` 与商业同源；`task_execution.TTL={chat:900,upload:1800,research:7200}` | `mirror-mvp/mirror/public_tasks.py:17-27,161-224`；`task_execution.py:10-54` |
| 入口文档上报 | `LedgerSync.entry_document` 额外上报首文档成功/失败，供 `quota.document_on` 退款 | `ledger_sync.py:213-221`；`public_web.py:484-496` |
| 放座通知 key | 公益用 `x-carpool-key`；商业用 `x-mirror-internal-key` | `mirror-mvp/mirror/app.py:1505-1506`；`mirror/mirror/app.py:1429-1430` |

## 2.2 准入路径（公益 `public_web`）

### A. 身份

1. `public_web.identity()`（`public_web.py:215-218`）：
   - 有登录（`CARPOOL_COMMERCIAL_SIGNIN_*`）时，`public_signin.resolve_on`
     （`public_signin.py:91-95`）按 `pb_signin_sessions` 解析；
   - 否则 `public_benefit.resolve_visitor_on`（`public_benefit.py:51-55`）按
     `__Host-cs_public` visitor token 的 SHA-256 查 `pb_visitors`。
2. 登录入口 `GET /auth/start` → 商业站 `/public-signin?state=...`
   （`public_web.py:220-226`）；回调 `POST /auth/callback` 校验 HMAC assertion
   （`public_signin.check_assertion` `.py:29-44`），`establish_on` 写入
   `pb_signin_accounts`/`pb_signin_sessions`/`pb_quota_profiles.registered_at`
   （`.py:47-64`）。

### B. 选账号并占座

3. `POST /enter/account/{number}`（`public_web.py:417-447`），`same_origin` 依赖
   （`.py:202-204`）。在**一个 `db.run` 写事务**（`.py:425-444`）里：
   - 登录态校验 `signin.resolve_on` + `signin.sweep_on`（`.py:428-430`）；
   - `enabled = quota_epoch and at>=quota_epoch`（`.py:431`）；
   - 若启用额度：`directory._account_on(number)` 取目标账号，`quota.ensure_entry`
     （`.py:433-435`；`public_quota.py:72-83`）：
       * 同一 visitor 已有其它 account 的未释放 lease → 拒（`.py:73-75`）；
       * 已有本账号 lease → 直接返回（`.py:76-77`）；
       * `snapshot(...)[tier]['seconds'] < MINIMUM(300)` → 拒（`.py:78-79`，
         `public_quota.py:8`）；
       * 最近 300s 内 `started_at IS NULL` 的领席 ≥3 → 拒（`.py:80-83`）。
   - `directory.acquire_on`（`public_web.py:436`；`public_directory.py:81-90`）：
       * 账号必须存在于 `pb_account_names`（`.py:82-85`）；
       * 账号必须在 `_eligible_on` 的可服务集合（`.py:86-88`）；
       * 调 `pb.acquire_on(..., account_id=..., queue_enabled=False)`（`.py:89-90`）。
   - `pb.acquire_on`（`public_benefit.py:143-182`）：
       * `resolve_visitor_on`（`.py:144-145`）；
       * `sweep_on` 先释放空闲 900s 且无 running task 的 lease（`.py:147,185-189`）；
       * 同 visitor+tier 已有 lease：若指定 account 不同则拒，否则直接返回
         （`.py:148-153`）；
       * `require_open_on` 部署排空闸门（`.py:154-155`；`public_drain.py:21-29`）；
       * queue 被 `public_web` 强制关闭（`public_web.py:114`），不会 reserve；
       * `occupied` = 未释放 lease 数 + 队列预留（`.py:159-162`）；
       * 候选 = `_eligible_on`（健康/熔断过滤，`.py:58-65`）× 同 tier ×
         `occupied < SEATS_PER_ACCOUNT=3`（`.py:18,163-165`）；
       * 无候选 → `SoldOut`（`.py:166-167`）；
       * `select_account_on` 按“处理余量 → 熟悉账号 → 近期流量 → running → 占用 →
         account_id”排序（`.py:87-112,168-169`）；
       * 写 `pb_owners` + `pb_leases(tier, created_at, activity_at)`（`.py:173-179`）；
       * `queue_audit seat.assigned`（`.py:180-181`）。
   - 若启用额度：`quota.reserve_on` 写 `pb_quota_leases(reserved_until=at+60)`
     （`public_web.py:437`；`public_quota.py:86-87`）。
   - `pb.issue_on` 写 `pb_tickets(expires_at=at+60)`（`public_web.py:438`；
     `public_benefit.py:249-256`）。
   - 登录态下写 `pb_signin_tickets`（`public_web.py:439-441`）。
4. 返回 303 到 `mirror_origin/enter?t=<ticket>`（`public_web.py:447`）。

### C. 镜像兑换 ticket

5. 镜像 `/enter`：`mirror-mvp/mirror/app.py:1446-1465` → `entry.redeem`
   （`entry.py:74-115`）→ 控制面 `POST /internal/entry/consume`
   （`public_web.py:484-496`）。
6. 控制面 `consume`（`.py:486-495`）：
   - `signin.allows_ticket_on`（若启用登录）（`.py:488`；`public_signin.py:98-100`）；
   - `quota.sweep`（若额度启用）（`.py:489-490`；`public_quota.py:138-158`）；
   - `pb.consume_on`（`.py:491`；`public_benefit.py:264-278`）：
       * `sweep_on` 空闲释放（`.py:266`）；
       * ticket 存在、未用、未过期、lease 未释放、`serviceable_on` 通过
         （`.py:267-271`）；
       * 原子烧票（`.py:272-275`）；
       * 返回 `Grant(seat='pb-<owner>', ends_at=at+30*86400, binding='b-<owner>',
         grant_id=ticket)`（`.py:276-278`）。
   - `quota.start_on`（`.py:492-493`；`public_quota.py:119-135`）：
       * `pb_quota_leases` 必须存在（`.py:122-123`）；
       * 已开始：`deadline<=at` 拒，否则返回（`.py:124-126`）；
       * `reserved_until<=at` 拒（`.py:127`）；
       * 重算预算 `snapshot(...)[tier]['seconds']`，`<300` 拒（`.py:128-129`）；
       * 写 `first_entered_at`、`started_at=at`、`deadline=at+allowed`，并更新
         `pb_leases.activity_at`（`.py:130-133`）。
7. 镜像 `pool.worker`（`app.py:1461`）→ `pool.ledger(account).bind(seat,binding)`
   （`.py:1466`）→ `issue_pass`（`.py:1479-1482`）。pass 的 `ends_at` 是
   `at+30d`（`public_benefit.py:278`），但每个请求仍要过控制面 validate/quota。

### D. 每请求校验

8. 镜像 `read_pass`（`app.py:1610`）→ `public_benefit` 专属检查：
   - 文件绑定值校验（`.py:1617-1628`）；
   - 写请求必须有 `x-chatshare-binding`，GET/HEAD 也要求绑定；
   - HMAC 不匹配返回 409 `seat_changed`（`.py:1632-1640`）。
9. `pool._hydrate` + `LedgerSync.authorize`（`.py:1642-1646`）→ 控制面
   `POST /internal/entry/validate`（`public_web.py:498-506`）：
   - 登录态 `signin.allows_ticket_on`；
   - 额度启用时 `quota.ticket_live`（`public_quota.py:90-93`）；
   - `pb.validate_on`（`public_benefit.py:281-291`）：
       * ticket 已用、lease 未释放；
       * `(account,seat,binding)` 完全一致；
       * `activity_at > at-900` 或存在 running task；
       * `serviceable_on` 通过。
10. `activity`（`POST /internal/entry/activity`，`public_web.py:508-518`）：
    - 登录/额度闸门；
    - `pb.activity_on`（`public_benefit.py:295-320`）只在显式 `touch` 时更新
      `activity_at`；
    - 返回 `idle_seconds`、`running`、`account_name`、`recovery`、
      `account_unavailable`、`quota`（`public_web.py:516`）。
11. 镜像把首文档成功/失败上报给 `LedgerSync.entry_document`（`app.py:3160-3173`；
    `ledger_sync.py:213-221`）→ 站点 `quota.document_on` 可在 60s 内失败退款
    （`public_quota.py:103-116`）。

### 公益准入检查顺序（事实）

身份（登录或匿名）→ 同 origin → （登录）会话 → 额度 `ensure_entry`（一账号一席、
预算≥5 分钟、未进入次数<3）→ 目录账号存在/可服务 → 旧 lease 复用或新占座 →
容量 `SEATS_PER_ACCOUNT=3` → 额度预留 60s → ticket 60s → （登录）ticket↔session →
兑换时 sweep → ticket/lease/账号可服务 → 烧票 → 额度 start（预算截止）→ 绑 ledger →
签 30 天 pass；每请求 pass→tab binding→validate（ticket/activity/可服务）→ activity/quota。

## 2.3 释放 / 到期

| 触发 | 代码 | 结果 |
|---|---|---|
| 空闲 900s | `public_benefit.sweep_on`（`public_benefit.py:185-189`） | 释放 `released_at IS NULL AND activity_at<=at-900 AND 无 running task` 的 lease，`release_reason='idle'`。running task 会**钉住** lease。 |
| 额度截止 | `public_quota.sweep`（`public_quota.py:138-158`）→ `_release`（`.py:161-168`） | `deadline<=at` 或预留 `reserved_until<=at` 时释放；`_release` 把 running `pb_tasks` 置 `cancelled`，`pb_task_recovery` 置 `admin_cancelled/released_at`。 |
| 额度预留超时 | `public_quota.sweep`（`.py:155-158`） | `started_at IS NULL AND reserved_until<=at` → `release_reason='entry_timeout'`。 |
| 显式释放 | `public_benefit.release_on`（`.py:192-208`） | 默认不打断 running task；路由 `/release/{lease_id}` 用 `force=True`（`public_web.py:463-471`），此时 `cancel_lease_tasks_on` 取消任务（`.py:211-217`）。 |
| 登录会话消失 | `public_signin.sweep_on`（`public_signin.py:103-108`） | 无 `pb_signin_sessions` 且无 running task 的 lease 释放，`reason='signin_required'`；`ban_on` 释放并取消任务（`.py:76-88`）。 |
| 槽位维护 | `public_slots.maintain_on`（`public_slots.py:97-103`） | 该槽位所有 lease 释放，账号 paused。 |
| 账号移除 | `public_slots.remove_account_on`（`.py:128-139`） | `released_at`、`released_reason='admin_removed'`。 |
| 目录移除 | 迁移 `0039` 更新 `pb_queue`；目录 `_eligible_on` 过滤 | 账号不再出现在目录；已有 lease 仍可由本人释放。 |
| 任务恢复 | `public_recovery.snapshot_on`（`public_recovery.py:10-49`） | 镜像重启后，非 live 的 running task 进入恢复窗口（chat 900s/upload 1800s/research 7200s，`.py:5`）；到期置 `cancelled` + `abandoned_unknown`，并把 lease `activity_at` 推后一个空闲宽限（`.py:43-45`）。 |
| 运行时执行 TTL | `task_execution.TTL`（`task_execution.py:10`）、`tick`（`.py:41-54`） | 无进度超过 TTL 则 cancel 本地执行；取消不等于清理完成。 |
| 镜像重启 | `RECOVERY_BOOT_AT`（`public_tasks.py:13-14`） | 恢复快照用 boot 代际围栏。 |

**运行中的工作**：
- 空闲释放不会碰 running task（`sweep_on` 的 `NOT EXISTS`，`public_benefit.py:187-188`）。
- 额度截止会取消 running task（`public_quota._release`，`.py:163-166`）。
- 显式释放默认不取消；`force=True` 才取消（`public_benefit.py:195-204`）。
- 任务终态仍可在 lease 释放后写入（`finish_task_on`，`.py:237-246`；恢复器 `late_terminal`）。

## 2.4 归属与隔离

| 证明 | 函数 | 作用 |
|---|---|---|
| 匿名身份 | `resolve_visitor_on`（`public_benefit.py:51-55`）、`create_visitor_on`（`.py:45-48`） | visitor token 的 SHA-256 进 `pb_visitors`；cookie 名 `__Host-cs_public`（`.py:20`）。 |
| 登录身份 | `public_signin.resolve_on`（`public_signin.py:91-95`）、`allows_ticket_on`（`.py:98-100`） | 24h 会话把 commercial subject 映射到 visitor。 |
| 券/席位 | `pb.issue_on`（`public_benefit.py:249-256`） | ticket 绑定 `lease_id`；`consume_on` 原子烧票（`.py:272-275`）。 |
| lease 校验 | `pb.validate_on`（`.py:281-291`） | 比对 `(account_id, seat, binding_id)`、空闲/运行、可服务。 |
| claim 归属 | `pb.claim_on`（`.py:323-331`） | 用活 lease 的 `owner_id` 反查 `pb-<owner>`/`b-<owner>`，只允许活 lease 写 `pb_content`。 |
| 任务引用 | `observe_task_on`（`.py:368-385`）、`observe_chat_on`（`.py:389-405`）、`observe_upload_on`（`.py:408-427`） | 任务必须属于该 lease；会话/工具/文件引用不可变。注意公益 `observe_task_on`/`observe_chat_on` 只校验 `pb_content(account_id, content_id)`，不校验 `owner_id`（`.py:376-378,397-399`）；商业校验 `owner_id`（`mirror_control/public_benefit.py:217-219,237-239`）。 |
| 镜像 pass | `seats.read_pass`（`mirror-mvp/mirror/seats.py:167-197`） | 与商业同结构；`renew_public_pass` 只在站点已授权时续期（`.py:200-214`）。 |
| tab 绑定 | `tab_binding.binding`（`mirror-mvp/mirror/tab_binding.py:12-16`）、请求校验（`app.py:1632-1640`）、WS 校验（`.py:2907`） | 同商业；公益额外有 auth 退出页、账号名、额度时钟（`tab_binding.py` 新增段落）。 |
| 账号宽放 | `SeatBook(account_wide=True)`（`seats.py:222`）、`BoundBook.owns`（`.py:426-433`） | 公益允许同账号内跨席读取普通内容；文件类内容必须本账号证据（`.py:428-432`）。 |
| 熔断隔离 | `held_out_on`（`public_breaker.py:151-162`） | 已确认认证失败/熔断账号不参与 `_eligible_on`；已有 lease 不受影响（`public_benefit.py:63-65`）。 |
| 控制面 claim | `claim_on`（`.py:323-331`） | 同商业；`pb_content` 是 (account, content) 唯一，`owner_id` 区分访客。 |

## 2.5 并发

| 位置 | 机制 | 事实 |
|---|---|---|
| 控制面写 | `Db.write`：`threading.RLock` + `BEGIN IMMEDIATE`（`carpool/carpool/db.py:136,158-176`） | 与商业同一实现（diff 仅日志名/注释）。单进程写串行；跨进程靠 SQLite 文件锁。 |
| 准入事务 | `public_web.enter_account` 的 `issue(c)` 整段在一个 `db.run`（`public_web.py:425-444`） | 容量判据、额度预留、ticket 写入同一事务；失败整体回滚。 |
| 兑换事务 | `public_web.consume` 的 `take(c)` 在一个 `db.run`（`.py:486-495`） | `pb.consume_on` 原子烧票 + `quota.start_on` 同一事务。 |
| 后台 sweep | `public_web` lifespan 每 15s `db.run(sweep_seats)`（`.py:131-136`） | 与请求写串行；`sweep_seats` 顺序：signin → quota → pb（`.py:171-175`）。 |
| 健康循环 | `public_health.tick` 每 60s、并发 2（`public_health.py:35-36,76-114`） | 与请求共享 DB 写锁。 |
| 槽位操作 | `public_slot_operations` 部分唯一索引 + `public_slot_worker.execute` 的 `state='queued'` 条件更新（`0028_public_slots.sql:12`；`public_slot_worker.py:54-62`） | 同一槽位同时只有一个 queued/running 操作。 |
| 槽位作业 | `slot_jobs` + `worker_token` + `lease_until`（`slots.py:154-191`） | 同商业。 |
| 调度器所有权 | `PoolGuard` 对共享 flock 文件 `LOCK_EX|LOCK_NB`（`public_pool_guard.py:23-58`） | 明确设计为“整个池只有一个调度进程”；文件必须由两边挂同一宿主目录。 |
| 额度预算 | `snapshot` 在事务内读 `pb_quota_leases` + `pb_leases`（`public_quota.py:30-69`） | 读-算-写在调用方事务内；`start_on` 重算预算防止超额。 |
| 运行时归属 | 同商业：`SeatBook` RLock + 原子替换（`mirror-mvp/mirror/seats.py:209,244-257`） | 没有跨进程文件锁。 |
| 运行时每席并发 | `admission.Sends` 进程内上限 2（`mirror-mvp/mirror/admission.py:43-58`） | 不共享。 |
| 账号缓存 | `CarpoolAccounts` 300s TTL / 600s stale（`mirror-mvp/mirror/accounts.py` 与商业同） | 下线生效最慢 5–10 分钟。 |
| 执行快照 | `task_execution.run` 每 15s 上报（`task_execution.py:41-61`） | 单镜像进程假设；站点 `pb_execution_observer` 用 boot 围栏（`public_recovery.py:20-22`）。 |

**如果两个进程共享一份账本，会竞争的位置**：
`SeatBook._save`/`Usage._save` 的同一 `.tmp` 路径、`outbox.json` 的重复发送、
`Sends._live` 各算各的 2 条、`CarpoolAccounts` 缓存各自过期、`_hydrated` 各自补账
（`merge` 只补不覆盖）。`CookieCheckpoint` 的 flock 会直接阻止同一 state 目录的
第二个 writer（`cookie_checkpoint.py:42-53`）。

---

# 3. 同一概念、两种实现（合并相关差异）

| 概念 | 商业 | 公益 | 锚点 |
|---|---|---|---|
| 账号集合 | `mirror_control.accounts`，13 个（`docs/architecture/POOL_UNIFICATION_PLAN.md:37`） | `carpool.accounts`，33 个（同文档） | 两份独立库；同名表不同数据 |
| 账号健康权威 | `mirror_control.account_health`，由商业健康循环写 | `carpool.account_health`，由 `public_health` 写 | `mirror_control/health.py:221`；`carpool/health.py:229`；`public_health.py:46-73` |
| “可服务”定义 | 只有 `eligible` 看 `account_health`（`session_dead/anonymous_credential/api_mismatch/no_credential`，且要求健康观测比凭据新）；`serviceable` **不读 health** | `serviceable`/`eligible` **不读 health**；新售资格由 `public_breaker.held_out_on` 另加 | `mirror_control/serviceability.py:87-89`；`carpool/serviceability.py:74-99`；`public_breaker.py:151-162` |

> **2026-11-20 更正**：本行原写"`serviceable` + `eligible` 同时看 `account_health`"，与代码不符。
> 实测只有 `eligible` 读 health（`serviceability.py:51-73` 的 `serviceable` 完全不读）。这一条影响
> 接入后的行为变化评估：收敛到单一判定时，`serviceable` 一侧会**新增**一条它以前没有的拒绝。
| 席位创建 | 订单→`commerce_reservations`→`activate`→`pb_leases` + `commerce_grants` | `pb.acquire_on` 直接写 `pb_leases`（匿名） | `commerce.py:258-314`；`public_benefit.py:143-182` |
| 容量模型 | `LIMITS`: shared_5=5 / shared_3=3 / exclusive=1；按账号 `pool_policy` | `SEATS_PER_ACCOUNT=3`（`0031` 后含 free） | `commerce.py:8,144-162`；`public_benefit.py:18,68-80` |
| 占座/预留 | `commerce_reservations.reserved_until=now+900`；`commerce_renewal_reservations` | `pb_quota_leases.reserved_until=now+60`；排队 `pb_queue`（public_web 关闭） | `commerce.py:196`；`public_quota.py:87`；`public_web.py:114` |
| lease 到期 | 硬 `pb_leases.expires_at`；`sweep_on` 按它释放，不取消任务 | 无 `expires_at`；空闲 900s（running task 钉住）+ `pb_quota_leases.deadline`（到点取消任务） | `mirror_control/public_benefit.py:73-78`；`0020_public_benefit.sql:9`/`0031:4`；`carpool/public_benefit.py:185-189`；`public_quota.py:138-168` |
| 到期后保留 | `commerce_grants.retain_until` 计入 `occupied_on`，可续费回原号 | `retained` 概念只在旧 `seat_bindings`；现役匿名 lease 无保留期 | `commerce.py:61-71`；`seats.py:108-158` |
| 票据来源 | 控制面 `access.ticket_on`（grant→ticket） | `pb.issue_on`（lease→ticket）；登录时另有 `pb_signin_tickets` | `access.py:71-76`；`public_benefit.py:249-256`；`public_web.py:439-441` |
| 票据 TTL | `min(now+60, grant.expires_at)` | `now+60` | `access.py:75`；`public_benefit.py:255` |
| pass 到期 | `grant.expires_at`（≤30 天） | `now+30 天`，靠每请求 validate/quota 提前失效；`renew_public_pass` 可续 | `entry.py`/`public_benefit.py:131`；`public_benefit.py:278`；`seats.py:200-214` |
| 每请求授权 | `LedgerSync.authorize` → `validate_on` 比对 tuple + `serviceable_on` | 同左侧，另加 `quota.ticket_live` 和 `signin.allows_ticket_on` | `ledger_sync.py:158-178`；`public_web.py:498-506` |
| 归属 scope | `seat@binding`；`account_wide` 由 policy 决定（`app.py:1401,1636`） | `SeatBook` 在 `public_benefit` 下整体 `account_wide=True`；文件类仍按账号证据 | `mirror/seats.py:393-412`；`mirror-mvp/seats.py:222,423-433` |
| 任务内容校验 | `observe_task/chat` 校验 `pb_content.owner_id` | 只校验 `(account_id, content_id)`，不校验 `owner_id` | `mirror_control/public_benefit.py:217-219,237-239`；`carpool/public_benefit.py:376-378,397-399` |
| 放座通知 | `x-mirror-internal-key`；`LedgerSync` outbox | `x-carpool-key`；`mirror_outbox`（旧业务）+ 现役无放座通知 | `mirror/app.py:1426-1442`；`mirror-mvp/app.py:1502-1519`；`carpool/seats.py:133-134`；`carpool/mirror.py:55-91` |
| 账号宽放 | 默认不开；`policy.account_wide` 按账号 | `public_benefit` 下默认开 | `mirror/seats.py:270,395-406`；`mirror-mvp/seats.py:222,289` |
| 额度 | 控制面 `quota_cap_on` 返回 1；`quota_off=all`（控制面存在时），运行时不分摊 | 控制面 `quota_cap_on` 按车上限/免费 14；但运行时 `MIRROR_PUBLIC_BENEFIT=1` 仍 `quota_off=all`；额度由站点 `pb_quota_leases` 执行 | `mirror_control/accounts.py:97-99`；`carpool/accounts.py:97-112`；`config.py` diff；`public_quota.py:30-69` |
| 健康循环 | 商业健康 worker（`health_worker.py`） | 公益 `public_health` 只探 Plus/Pro（`public_health.py:76-84`），Free 永不探 | `mirror_control/health_worker.py`；`public_health.py:79-83`；`public_breaker.py:154-158` |
| 调度所有权 | 同样有 `public_pool_guard`（`owner` 枚举多一个 `'mirror'`） | `public_pool_guard`；部署文档明确用同一宿主锁包住 `public_web`/`public_worker` | `mirror_control/public_pool_guard.py:23-58`；`carpool/public_pool_guard.py:23-58`；`deploy/public-benefit/README.md:79,101-103` |
| 运行时状态目录 | 每镜像 `<state>/ledger/<account>.json`、`usage/`、`outbox.json` | 同左 | `mirror/pool.py:112-176`；`mirror-mvp/pool.py`（同构） |

---

# 4. 权威归属

## 4.1 账号健康

- **商业**：`mirror_control.account_health` 是唯一当前值；由 `health.record_on`
  写入（`mirror/control/mirror_control/health.py:221-287`），由
  `serviceability.serviceable/eligible`（`serviceability.py:51-106`）和
  `access.health_on`（`access.py:49-68`）读取。镜像运行时不写健康，只通过
  `/internal/account/credentials` 的 `serviceable_on` 过滤被动继承
  （`accounts.py:102-121`）。
- **公益**：`carpool.account_health` 是唯一当前值；由 `health.record_on` 写
  （`carpool/carpool/health.py:229`），由 `public_health.probe_once` 驱动
  （`public_health.py:46-73`）。但公益的**准入健康判据**不是直接读 `eligible`：
  `public_benefit._eligible_on` 先 `serviceability.eligible`，再减去
  `public_breaker.held_out_on`（`public_benefit.py:58-65`；`public_breaker.py:151-162`）。
  也就是说 `account_health` 是观察事实，`pb_account_breaker` 是准入裁决。
- **结论**：两份账本各自权威，且**互不覆盖**。合并后若只保留一份
  `account_health`，需要同时保留公益的 `pb_account_breaker` 裁决，否则公益的
  “已确认失效”会回退成商业的 `eligible` 判定。

## 4.2 权益

- **商业**：钱的权威是 `site/chatshare_site` 的 `orders` + `entitlements`
  （`site/chatshare_site/db.py:15,21`）。镜像侧的 `pb_leases` /
  `commerce_grants` 是**容量与席位的权威**，不是收款权威；业务站从镜像返回的
  grant 写 `entitlements`（`service.py:340-345`），`entry` 只认业务库
  `entitlements`（`.py:357-361`）再向镜像换 ticket。因此商业有两个权威：
  - 权益/到期：业务站 `entitlements`；
  - 席位/账号/容量：`mirror_control`（`pb_leases`、`commerce_grants`、
    `commerce_reservations`）。
- **公益（现役 `public_web`）**：没有购买权益。席位/额度权威就是
  `carpool` 的 `pb_leases` + `pb_quota_leases` + `pb_quota_profiles`
  （`public_benefit.py:143-182`；`public_quota.py:30-135`）。登录只把商业
  `subject` 映射成 `pb_signin_accounts` 并给 `pb_quota_profiles.registered_at`
  （`public_signin.py:47-64`），不产生 `entitlements`。
- **公益（旧 `carpool/app.py` 业务应用）**：`orders` + `entitlements` +
  `seat_bindings` + `entry_tickets`（`0001_baseline.sql:94,128,149,174`），
  由 `entry.issue_on`/`consume_on` 使用（`entry.py:57,126`），路由
  `/chat/enter`（`routes_shop.py:446-464`）。这套与现役公益入口不是同一条链。
- **结论**：如果问题问“权益账本是哪一份”，答案是：
  - 商业：`site/chatshare_site.entitlements`（业务权益）+ `mirror_control`
    （席位/容量）双写；
  - 公益：现役 `carpool.pb_leases`/`pb_quota_leases`（匿名容量），不是
    `carpool.entitlements`。
  两份账本之间**没有共同的主键或外键**：商业 grant 由业务站生成
  `entitlement_id`（`service.py:344`），公益 lease 由站点生成
  `lease_id`（`public_benefit.py:177`）。

---

# 5. 合并相关的事实性障碍（不含设计）

1. **同一 `pb_leases` 形状，两套生命周期与两套释放语义。**
   商业有 `expires_at` + `commerce_grants.retain_until`，按硬到期释放且不取消
   任务（`mirror_control/migrations/0001_mirror_core.sql:307`；
   `mirror_control/public_benefit.py:73-78`；`commerce.py:61-71`）。
   公益的 `pb_leases` 没有 `expires_at`（`0020_public_benefit.sql:9`；
   `0031_public_free_leases.sql:4`），靠 `activity_at` 900s 空闲释放且 running
   task 钉住（`carpool/public_benefit.py:185-189`），再由 `pb_quota_leases.deadline`
   到点释放并**取消任务**（`public_quota.py:138-168`）。同一张表没有一列能同时
   表达“硬到期”和“空闲到期 + 额度截止”。
2. **席位名 `pb-<owner_id>` / `b-<owner_id>` 是每库自增，跨库不唯一。**
   两边 `pb_owners.id` 都是 `INTEGER PRIMARY KEY AUTOINCREMENT`
   （商业 `0001_mirror_core.sql:241`；公益 `0020_public_benefit.sql:3`），
   `Lease.seat`/`binding_id` 直接由它拼出（商业 `public_benefit.py:25-31`；
   公益 `public_benefit.py:32-38`）。两个库的 `b-7` 指向不同的人；而 pass /
   tab binding / ledger scope 都以这个字符串为准（`seats.py:95-106,393-398`；
   `tab_binding.py:12-16`）。若不重新分配或加命名空间，同号段会串人。
3. **两份 `accounts` + 两份健康/资格裁决，且资格定义不同。**
   商业 `serviceability.eligible` 直接读 `account_health`
   （`mirror_control/serviceability.py:87-89`）；公益 `eligible` 不读 health，
   由 `public_breaker.held_out_on` 另行裁决（`carpool/serviceability.py:74-99`；
   `public_breaker.py:151-162`），并且公益健康循环只探 Plus/Pro
   （`public_health.py:79-84`）。同一个上游号在两边可以同时是“商业 eligible /
   公益 held out”；两份裁决不能直接合并成一个布尔值。
4. **商业权益在第三个库。**
   商业的 `entitlements` 在 `site/chatshare_site`（`db.py:21`），
   `mirror_control` 只存 grant/lease；公益现役没有 `entitlements`。合并号池时
   “这个席位是谁买的”不能从统一池里回答，必须跨库关联（商业 `grant_id` ↔
   `entitlements.grant_id`，`service.py:344`；公益 `lease_id`）。
5. **运行时账本是进程本地 JSON，没有跨进程锁。**
   `SeatBook` / `Usage` / `outbox` 只有 `threading.RLock` 和同路径 `.tmp`
   （`mirror/mirror/seats.py:209,244-257`；`quota.py:122-131`；
   `ledger_sync.py:51-64`）。`CookieCheckpoint` 用 flock 阻止第二个 writer
   （`cookie_checkpoint.py:42-53`），但 ledger/usage/outbox 没有。两个镜像
   进程共享一个 state 目录会丢 claim、重复发 outbox。
6. **pass / tab binding 的签名 key 与身份命名空间。**
   两边 pass 格式相同但 key 由各自 `MIRROR_CONTROL_KEY` /
   `MIRROR_CARPOOL_KEY` 派生（`seats.py:123-134`；`config.py` diff）。
   tab binding HMAC 也复用同一个 key（`tab_binding.py:12-16`）。一个 host
   同时服务两个站时，按 host 分流是运行时已有的 `route_of`/`public_origin`
   逻辑（`app.py:1354`；`public_origin`），但 key 与 cookie 名 `__chatshare_seat`
   是共享的（`seats.py:63`），跨站复用会互相覆盖。
7. **票据/授权的信任根不同。**
   商业 ticket 来自 `access_grants`+`pb_leases`+`commerce_grants`
   （`access.py:10-40,71-76`；`commerce.py:258-314`）；公益 ticket 来自
   匿名 `pb_leases`+`pb_quota_leases`+可选 `pb_signin_tickets`
   （`public_benefit.py:143-182,249-256`；`public_web.py:439-441`）。两者都写
   `pb_tickets`，但“谁有权发票据”的判据不同。
8. **任务内容校验的 owner 粒度不同。**
   商业 `observe_task/chat` 要求 `pb_content.owner_id` 匹配（`mirror_control/
   public_benefit.py:217-219,237-239`）；公益只要求 `(account_id, content_id)`
   （`carpool/public_benefit.py:376-378,397-399`）。统一后若沿用公益口径，
   同一账号上不同访客的任务引用会互相可见；若沿用商业口径，公益的
   `account_wide` 体验会变。
9. **两边都有单调度者 guard，但各自包的是自己的进程。**
   商业与公益都提供 `public_pool_guard.py`（`mirror_control/public_pool_guard.py:23-58`；
   `carpool/public_pool_guard.py:23-58`），机制是同一宿主锁文件上的
   `flock(LOCK_EX|LOCK_NB)`；公益部署文档明确用它包住 `public_web` /
   `public_worker`（`deploy/public-benefit/README.md:79,101-103`）。guard 只保证
   “一个调度进程持有锁”，不保证两个站的控制面共享同一份 sweep/健康/恢复循环；
   两边控制面 `Db` 仍只保证进程内写串行 + SQLite `BEGIN IMMEDIATE`
   （`db.py:158-176`）。若两个控制面进程各自跑循环且不共用同一 guard 与锁文件，
   会对同一库产生双重释放/双重恢复。
10. **排队与额度是公益独有的状态机。**
    `pb_queue`（`0029_public_queue.sql:1`）与 `pb_quota_leases`
    （`0042_public_quota.sql:6`）没有商业对应物；商业的对应概念是
    `commerce_reservations`（900s）和 `commerce_grants.retain_until`。
    两者对“占座多久、过期后是否取消任务、是否退款额度”的语义不同
    （`commerce.py:196`；`public_quota.py:138-168`）。

---

# 6. 明确未找到 / 边界

- 商业业务站对 `pool_policy` 的产品映射（哪个商品对应 `shared_3/shared_5/
  exclusive`）在 `site/chatshare_site/catalog.py` 与部署配置中，本次未展开；
  本清单只记录镜像侧 `LIMITS`（`commerce.py:8`）。
- 两边都提供 `public_pool_guard.py`。商业版的 `owner` 枚举多一个 `'mirror'`
  （`mirror_control/public_pool_guard.py:23-33`）；公益版部署文档明确用该 guard
  包住 `public_web`/`public_worker`（`deploy/public-benefit/README.md:79,101-103`）。
  本次未确认商业生产是否实际用该 guard 启动控制面。
- 公益现役 `public_web` 不使用 `entitlements`/`seat_bindings`/`entry_tickets`；
  这三张表由旧 `carpool/app.py`（演练中命名为 `commercial`）和迁移/冻结工具
  使用。若实际生产仍运行旧业务应用，需另行确认；本次只按部署文件
  `deploy/public-benefit/compose.yml:6` 与 `public_web.py:1-4` 判定。
- 两边的生产库文件、实际行数、当前 `pb_leases` 分布未读取；本清单不包含
  运行时数据快照。
