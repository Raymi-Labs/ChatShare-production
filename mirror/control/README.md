# 独立镜像控制服务

本组件拥有上游账号、ST、代理、槽位、授权、任务恢复及日志。无客户、订单、公益预约或业务数据库。与镜像转发进程共同组成一个镜像系统，业务站仅调用 `/v1/grants`。`pb_*` 表和 `public_*` 内部模块名称暂保留以减少成熟恢复算法的修改面，不提供公益业务路由。

## 本机启动

Python 3.12，在 `mirror/control` 运行。安装本目录与上级目录的锁定 requirements。设置 `PYTHONPATH=.:..`。

```sh
python -m mirror_control.environment --state-root /absolute/dedicated-state --public-origin https://control.example --mirror-origin https://mirror.example
python -m mirror_control.cli --db /absolute/dedicated-state/mirror.sqlite3 --username operator
```

管理员密码在隐藏提示中输入，禁止写入命令行。环境变量通过受限服务配置注入：

- `MIRROR_CONTROL_STATE`：上述独立状态目录；拒绝不匹配的环境标记。
- `MIRROR_CONTROL_ORIGIN`、`MIRROR_PUBLIC_ORIGIN`：控制台和镜像 HTTPS origin，与初始化一致。
- `MIRROR_INTERNAL_KEY`：随机内部密钥；业务接入方不可持有。
- `MIRROR_POOL_LOCK`：号池共用的绝对锁文件，必须放在所有调度器共享的文件系统。不能复用正在被公益服务调度的上游池。
- `MIRROR_CLIENTS_JSON`：可选接入方配置，默认 `{}`；每个接入方包含 `secret`（至少 32 字符）、`tiers` 和 `max_ttl` 秒。
- `MIRROR_CHROME_CONFIG`：可选 Linux Chrome 路由配置文件；也可由 worker 配置中的 `chrome_config` 明确指定。
- `SLOT_WORKER_CONFIG`：可选 0600 worker JSON 文件；配置后启动槽位执行器，缺省只启动控制服务。

```sh
python -m mirror_control.run
```

默认只监听 127.0.0.1；容器通过 `MIRROR_CONTROL_HOST=0.0.0.0` 监听容器网卡。TLS 由反向代理终止，`/internal/*` 仅向镜像进程开放。后台 `/admin/login`，独立创建授权 `/admin/access`。服务不包含购买、注册、公共选账号入口。

镜像转发进程设置 `MIRROR_CONTROL`（控制服务内网 origin）、`MIRROR_CONTROL_KEY`（与内部密钥一致）、`MIRROR_CONTROL_PUBLIC`（后台外网 origin）、`MIRROR_PUBLIC_ORIGIN`。配置控制服务会自动启用成熟任务/上传/历史恢复链路。禁止暴露测试 seat page；配置 `MIRROR_SEAT_PAGE=0`。内部请求头为 `x-mirror-internal-key`。

## 业务接入 API

认证头：`x-mirror-client: <client-id>`、`Authorization: Bearer <client-secret>`。不传上游 ST，不允许直接调用内部接口。

- `GET /v1/capabilities`、`GET /v1/capacity`：接入方可用能力及本地已验证账号数，不触发上游探测，也不承诺实时可生成额度。
- `POST /v1/grants`：`subject_ref`、`tier`、`expires_at`（UTC 秒）、`request_key`。同一幂等键同一请求返回同一授权，冲突返回 409。
- `GET /v1/grants/{grant_id}`：查询该接入方的授权。
- `POST /v1/grants/{grant_id}/entry`：返回单次、最长 60 秒的 `entry_url`；浏览器直接跳转镜像，不把聊天或文件经业务站中转。
- `PUT /v1/grants/{grant_id}`：传 `expected_expires_at`、`expires_at`，比较后续期；浏览器需重新领取 ticket。
- `DELETE /v1/grants/{grant_id}`：幂等撤销，拒绝之后的访问/新任务，不强制停止上游任务。

身份以接入方＋使用者划分。授权硬到期后不能继续读取，HTTP 输出及 WebSocket 在签名截止时间停止；已接受的后台任务继续有界收尾。生成请求不自动重发。业务站不可用不会延长也不会提前终止现有有效授权。

当前签名 Cookie 最长 30 天；长期授权需重新领取 ticket。普通撤销对后续请求生效，已建立输出仍受原签名截止时间约束。

## 测试、备份

```sh
PYTHONPATH=.:.. python -m pytest -q
python -m mirror_control.backup --db /absolute/dedicated-state/mirror.sqlite3 --dir /absolute/backups
python -m mirror_control.backup --db /absolute/dedicated-state/mirror.sqlite3 --dir /absolute/backups --drill
```

备份为 SQLite 一致快照＋哈希/行数清单，恢复检查外键、完整性与授权读取。生产凭据保存在数据库内，备份目录必须受限并另行配置异地副本。空库初始化不是公益数据库迁移，禁止对生产库运行。

构建上下文为 `mirror/`：`docker build -f control/Dockerfile .`。运行环境控制器保留独立权限和进程；控制 API 不需要 Docker socket。

## Commercial inventory (5 / 3 / exclusive)

Migration `0002_commerce.sql` adds explicit account policies, 900-second payment reservations and separate grant retention. Existing accounts remain `legacy` until an operator explicitly assigns `shared_5`, `shared_3`, or `exclusive` with `commerce.set_policy_on` in a DB write transaction. Changing occupied account policy is refused. Legacy grant creation excludes managed commercial accounts; legacy renewal refuses commercial grants.

Authenticated client additions:
- `POST /v1/reservations`: subject_ref, tier, pool_policy, duration_seconds (86400/604800/2592000), request_key.
- `GET/DELETE /v1/reservations/{id}`: query or cancel the caller's hold.
- `POST /v1/reservations/{id}/activate`: request_key; starts at successful activation, retries keep the original result.
- `POST /v1/grants/{id}/renew`: duration_seconds, expected_expires_at, request_key.
- `GET /v1/capacity?tier=plus&pool_policy=shared_3`: local seat availability; no upstream probe.

All writes use BEGIN IMMEDIATE. Holds, live grants and expired retained grants share one capacity calculation. Day/week/month retention is 0/1/3 days; retention never extends access. Late activation rechecks the original account capacity and health. Cancel/revoke and retry do not mint duplicate grants. Raw account IDs are omitted from external commerce responses.

Verification: `PYTHONPATH=mirror/control pytest -q mirror/control/tests/test_commerce.py` from the repository root. Test accounts and credentials must be synthetic; do not assign live production policies merely to run tests.

Operator UI: authenticated `/admin/commerce` selects the account pool with session CSRF and Origin checks. Before exclusive assignment, verify no other tenant data or connector session remains; no automatic data cleanup is performed.

Exclusive reuse has an additional hygiene fence. After first activation, `commerce_exclusive_owners` binds the account to its client/subject even after seat expiry. Another subject cannot see it in generic available capacity or reserve it. The same subject may renew subject to health and capacity. An operator must verify old history, files, Memory and connector authorizations are absent before releasing this fence; software does not delete them automatically.

After that external verification, use the audited local operator path (with the exact test/production DB explicitly selected):

```sh
PYTHONPATH=mirror/control python -m mirror_control.commerce --database /path/to/control.sqlite3 --account ACCOUNT_ALIAS --operator OPERATOR_ID --reason 'Verified prior tenant history, Memory and connector authorization removal' --confirm-no-tenant-data
```

This rejects active/retained/reserved seats and running tasks, records `commerce.hygiene`, and only clears the prior-subject fence. It does not modify credentials or erase history. Never use it solely to increase inventory.
# Scheduled account health

Commercial grant responses include `account_alias`, a stable opaque reference
scoped to the API client. Migration manifests must use this value to check the
original account binding; it is not an email or credential. The raw account UUID
remains excluded from the public commerce API.

Set `MIRROR_HEALTH_URL=http://mirror:8899` to the trusted internal mirror service
and use one control process per database. The collector authenticates with the
existing `MIRROR_INTERNAL_KEY`; `/internal/probe` must remain private at ingress.
Without this URL collection is disabled and missing observations remain unknown.
The single collector checks due accounts once a minute, at most four sequentially,
using the existing two-hour daytime/six-hour nighttime cadence and account jitter.
Each probe has a 45-second total bound and no automatic HTTP retry. Shutdown cancels
collection and closes its client. It records observations only, never changes ST,
disables accounts, reassigns seats or probes in response to customer page reads.

Verify with `PYTHONPATH=mirror/control python -m pytest -q mirror/control/tests/test_health_worker.py`
from the repository root; after startup check `account_health.checked_at` and the
authenticated customer's dashboard. An HTTP 200 alone is not an authenticated
account or functional acceptance result.

### Legacy history ownership handoff

Use `mirror_control.legacy_handoff` after the separately approved transfer of the
original accounts and grants. This is an offline operator command, not a runtime
link between business and mirror databases. It reads a consistent, read-only legacy
SQLite snapshot and imports only verified conversation IDs into mirror-owned
`pb_content`. It never copies titles, messages, passwords or upstream credentials.

A restricted JSON mapping is a list of objects with these exact fields:
`client_id`, `subject_ref`, `grant_id`, `source_user_id`,
`source_entitlement_id`, `source_account_id`. Use the original account ID; this tool
deliberately refuses remapped accounts. The grant must already match the intended
business subject, original tier, group size and at least the original paid expiry.

```sh
PYTHONPATH=mirror/control python -m mirror_control.legacy_handoff \
  --database /restricted/mirror.sqlite3 \
  --source-snapshot /restricted/legacy.snapshot.db \
  --mapping /restricted/history-mapping.json --actor migration-operator
```

Dry-run prints counts only and does not mutate either database. Back up the target,
review the source binding/user mapping, and stop mirror traffic before adding
`--apply --confirm-mirror-stopped`: ownership is hydrated once per account on startup.
Then start the mirror and verify original-user access plus same-account foreign-user
403 before publishing the business entry. Repeating the same import is harmless;
existing other-owner records are never overwritten, and a batch failure rolls back
all writes. Audit records contain counts and a metadata evidence digest.

Readonly/unavailable histories, stale/missing binding IDs, ambiguous ownership,
account remapping or unsupported old promises stop the import for reconciliation.
Do not remove these checks or set a manifest boolean to force a pass. The old mirror's
local ledger may contain records not yet persisted to the business DB: reconcile its
binding-scoped IDs with this snapshot before cutover. File ownership is recovered
only from authorized parent conversations through the existing mirror scanners;
unknown/orphan files require separate evidence and are not bulk-claimed.
Rollback before exposing the migrated entry restores the target backup and restarts
the mirror; do not restore over newly created customer data after opening traffic.

### 动态三人车 / 五人车库存

新商业账号先注册为未分配：管理员 `/admin/commerce` 选择 `unassigned`，或在
`Db.write_now` 事务中调用 `commerce.enroll_on(c, account_id, at)`。注册账号不再
进入旧 `/v1/grants` 分配路径。没有注册的账号不会被新商业销售自动占用。

首笔预占锁定 `shared_3` 或 `shared_5`；同车型优先填满，再使用未分配账号。
席位占用包含有效授权、日/周/月对应的0/1/3天保留期，以及15分钟未支付预占。
完全空闲且没有运行或待核验任务才解除车型；不删除内容归属或迁移有效用户。
`/v1/capacity` 保留 `available_seats/total_seats`，新增 `unassigned_accounts` 和
`capacity_kind: scenario`：两车型共享未分配底池，两种场景容量不能相加。
新独享预占、未完成独享开通和新续费拒绝 `product_retired`；已有授权、历史结果
与已完成幂等操作保持兼容。管理员公开表单也不能新设置独享。

迟到支付会重新核对账号、车型、分配代次和容量；不能兑现原预占时仅允许同商品
补位，绝不降档或超卖。只有观测过期时返回 `activation_pending`，不误判永久
无库存。业务站可通过只读
`GET /v1/grants/{grant_id}/renewals/{request_key}` 确认已完成续费，404表示该
幂等键尚未完成；响应限制在原接入方及原授权，不再次延长权益。

#### 上线迁移与应用回退

先停止新库存写入并备份，对生产的副本演练，再运行：

```sh
PYTHONPATH=mirror/control python -m mirror_control.inventory_migration \
  --database /state/mirror.sqlite3 --action plan
PYTHONPATH=mirror/control python -m mirror_control.inventory_migration \
  --database /state/mirror.sqlite3 --action apply \
  --migration-id dynamic-shared-20261027 --operator codex
```

`plan` 用只读连接，不执行schema迁移或业务写入。`apply`先安装附加表，再用
`BEGIN IMMEDIATE` 审计并注册现有付费账号：保留占用车型，空共享号取消预设；
混型、超额、未知非商业占用阻止提交。曾供独享的空号未完成卫生审计则隔离保留，
不会直接变成拼车。已应用的同一迁移ID可幂等重跑，不能用旧快照覆盖新订单。

```sh
PYTHONPATH=mirror/control python -m mirror_control.inventory_migration \
  --database /state/mirror.sqlite3 --action rollback \
  --migration-id dynamic-shared-20261027 --operator codex
```

回退同样要求库存写入停止。它保留上线后已有有效类型、权益和历史，只为当前
未分配空账号补齐旧版本能理解的静态三/五车型（优先原共享类型，否则五人车）。
完成后才回退应用。新增schema为独立表，不改变旧表列数；旧版本 INSERT VALUES
保持兼容。重新升级使用新的迁移ID重新审计，不删迁移账本。
