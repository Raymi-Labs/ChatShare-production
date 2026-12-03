# Commercial production

- Root/www: business frontend. `public.chatshare.tv`: existing public application;
  `chat.chatshare.tv`: unchanged public mirror. Commercial mirror:
  `mirror.chatshare.tv`, with approved research subdomains.
- Edge nginx uses the existing authenticated mTLS transport to origin port 19448.
  Origin routes loopback 60561 (mirror), 60563 (business), 60432 (public).
  Control 60562 is loopback only; external `/internal/` and control hostname deny.
- Public subdomain Origin compatibility maps **only** its exact HTTPS origin to
  the existing public application origin. Existing root public POST paths retain
  method/body forwarding. Commercial `/enter/{entitlement}` is not intercepted.
- The public worker remains VM lifecycle owner. `observe_inventory.py` reads an
  explicit slot allowlist and probes runtime; it never processes slot management
  or credential export jobs. The private worker configuration omits
  `slot_controller`. Commercial account inventory and grants are separate.
- Keep production state/env under `/opt/chatshare-commercial-production`; never
  reuse acceptance state. Config files are 0600. Never dump environment or SQLite
  contents into release logs. Bind state RW, private config RO.
- Import with target mirror stopped, validate both ledgers, then start the three
  service containers. Root routing changes last, after public alias and mirror
  HTTPS checks. Restore old edge config before reload to revert routing; retain
  new payment facts and do not overwrite databases after new business writes.
- `nginx -t` is mandatory before reload. Verify Chrome login, own Dashboard,
  original Plus entry and chat, public entry, catalogue and order visibility.
  TLS/HTTP 200 is not the completion criterion.
- Runtime cookie checkpoints are part of the account handoff: after source
  admission/leases/tasks are closed, stop the target mirror and copy only the
  exact account ID/current credential version/origin checkpoint. Preserve prior
  target checkpoints privately. A database credential copy alone can be stale.
- Observation generations initialize above imported snapshot generations; missing
  local sequence rows must not break the production inventory observer.
- The observer must also join the existing `chatshare` Docker management network
  (`docker network connect chatshare commercial-production-observer`): the VM
  panel at the bridge address resets HTTP requests from other networks. This
  grants network reachability only; the observer still has no lifecycle runner.

## 验证码邮件切换与回滚

2026-10-27，正式商业站验证码从 163 SMTP 切换至 AWS SES us-west-2 的 Mail Manager 认证入口。发件人 `ChatShare <no-reply@notify.chatshare.tv>`；端口 587、强制 STARTTLS。`notify.chatshare.tv` 的 Easy DKIM、自定义 MAIL FROM `bounce.notify.chatshare.tv` 及 SPF/DMARC DNS 已配置并完成投递验证。DNS 使用独立子域，不修改根域收信 MX。

环境文件 `/opt/chatshare-commercial-production/site.env` 保持 root/0600；仅修改 `CHATSHARE_SMTP_HOST`、`PORT`、`USER`、`PASSWORD`、`FROM`、`SSL` 六项（均有 `CHATSHARE_SMTP_` 前缀）。应从受限凭据文件读取到进程内存，通过加密 SSH 输入传递；不得将密码置于命令行、日志或仓库。

本次为配置发布，业务站继续使用 `v4.0.0-production.20261027.3` / `78ab7796`，镜像 `sha256:9d7ea2dd5b89475cf64157dbe86a1f4ff59667a2dcb8b37c0153ae2952d855b9`。复制原容器配置创建替代容器，保留原网络、端口、状态挂载及重启/日志策略。验收环境与公益站未切换。

回滚材料：

- 目录 `/opt/chatshare-commercial-production/releases/smtp-ses-20261027T090159Z`（0700）：原 `site.env.before`、`container.before.json`、一致性检查通过的 `business.before.sqlite3` 与不含凭据的 `manifest.json`。
- 旧容器 `commercial-production-site-before-ses-20261027T090159Z` 已停止并保留，原镜像仍存在。
- 若需回滚，先停止当前 `commercial-production-site` 并重命名保留；将 `site.env.before` 恢复为 root/0600 的 `site.env`，把旧容器重命名回 `commercial-production-site` 并启动。继续挂载当前 `business-state`，**不要用切换前数据库覆盖新注册、会话或订单**。
- 回滚后重新验证 `/healthz`、网页获取验证码、实际收件箱和验证码登录；仅 SMTP 认证成功不能证明投递。此次已验证配置切换和备份，未在生产故意执行回滚。

以后轮换配置仍应先检查凭据与入口匹配、发送到授权测试邮箱、核对 SPF/DKIM/DMARC，再切换容器并走公网 Chrome 验证码登录。不要在应用层对不确定的发送结果无界重试，以免重复邮件。

### Accounts on managed public slots

Commercially owned accounts can keep using their existing `pb-slot-*` runtime
without giving commercial control a VM lifecycle controller. Copy the required
`public_slots` observation metadata and Chrome route into commercial control,
but do not copy `slot_controller` configuration or queued lifecycle operations.
The existing observer's `sync_owned` path checks runtime health and egress only.
Keep each account enabled in exactly one pool; move its current matching cookie
checkpoint together with its account, credentials, egress and slot metadata.

For a fleet wholly managed by Linux Chrome, set `managed_only: true` and
enumerate its exact slot IDs in `slot_routes`. Observation then never queries
VM2API and rejects missing or legacy-relay slots. Install the matching Chrome
worker before exposing the unified admin `move_slot` action. It validates the
same account on the destination before changing its runtime binding; it does
not transfer or recreate commercial grants.

When the shared pool only needs to provision new empty slots, grant its
management connector `slots_create`, not `slots`. Queue creation through the
normal admin API with an authenticated direct proxy. Pass the returned
`job_id` to `worker/provision_slot.py` in the owning pool, with a protected
worker config that points to the host controller. The worker claims only that
new empty slot; it does not consume account jobs or existing-slot controls.

These managed Chrome health endpoints bind to the public production Docker
bridge. The commercial observer also needs that network after creation or
replacement:

```sh
docker network connect chatshare-public-production_default commercial-production-observer
```

Check `docker inspect` first: skip the command when already attached. This is
observer connectivity only; mirror/control containers do not need a restart or
that network attachment. Verify a fresh observer cycle reports `chrome_ready=1`,
`schedulable=1`, no `last_error`, and that commercial capacity includes the moved
accounts. A successful mirror login alone does not prove inventory is sellable.

### 自管观察切换门槛

在生产构建/重启前，用只读 `check_chrome_cutover.py --site commercial|public
--db <该站所属业务账本> --slot <计划观察的槽>`（每槽重复 `--slot`）对两站分别取证。
商业账本包括保留权益、有效预占、借位和在途任务；公益本地答复不等于共享租约归还，
跨所有者的活动记录必须查权威账本。只看 3 个付费槽不能证明整套运行无旧依赖。
选配 `--worker-config` 时在候选进程的挂载命名空间检查 0600 配置、账本和精确槽清单；
缺省仅检查数据库，不证明候选配置、实时出口或浏览器业务已通过。对待机、未观察、
含 legacy relay 的槽保持拒绝；先核实真实归属和占用，不为了门槛归档账号或改写租约。

验证顺序：独立测试站上的新构建 → 只读观察器候选和真实代理出口 → 后台发起受支持的
探测/维护操作并读回审计 → 两站各自真实浏览器入席、发送、刷新、历史取回和回收。
观测进程不拿生命周期权限；保留 Chrome 凭据续登的 `export` 队列。后台故障时应能
用页面的请求编号查到准入、失败边界和镜像结果。ASGI 完成仅是服务端证据，必须在
浏览器确认回复可见。没有授权空位时，真实链路标为受阻，不连接生产库供测试站写入。

保留旧镜像、容器、私有工作配置与当前数据挂载；切换失败时仅恢复旧进程和配置，按同一
业务检查复验，不回灌旧业务库。生产未切换前不停止旧观察器，不删除 VM2API 代码、配置、
数据库、数据或服务；独立负载不在本次范围。

For a live handoff, stop new public admission using `purpose=off` while keeping
`status=active`; wait until the account has no unreleased leases or running
tasks. Recheck both under the source write transaction before disabling the
source and enabling the destination. Never restore a whole database snapshot
over newer orders to undo a transfer; use the per-account handoff record and
recheck destination reservations, grants and tasks first.
