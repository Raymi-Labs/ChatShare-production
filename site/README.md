# ChatShare business service

Independent Python/FastAPI/Jinja2 service. Owns customers, payment facts, orders and entitlements. Calls the mirror HTTP API; never reads mirror/public-benefit databases or ST.

## Run

`python -m pip install -r site/requirements.txt`, then `PYTHONPATH=site python -m chatshare_site` (port8920).
Build from repository root: `docker build -f site/Dockerfile -t chatshare-site:<sha> .`.
Mount a dedicated `/state` owned by UID10001. Single-instance business deployment; SQLite WAL and short transactions, persisted reconciliation jobs. Do not mount public-benefit business state.

Application files are copied with ownership assigned to the runtime user, including templates and static directories. This is required even when the source archive is extracted with a restrictive umask. Container acceptance must request `/register` and `/static/site.css` as well as `/healthz`: database health alone cannot detect unreadable frontend assets.

All configuration uses `CHATSHARE_` environment variables. Use a protected env file; never pass secrets on command lines or commit them. No sample real credentials.

| Required setting | Meaning |
|---|---|
| DATABASE_PATH | Dedicated writable SQLite path, default /state/business.sqlite3 |
| BASE_URL | Business HTTPS origin, e.g. https://site.acceptance.chat.chatshare.tv |
| SESSION_SECRET | Random secret, at least32 characters |
| MIRROR_URL | Internal mirror-control origin reachable by this container |
| MIRROR_ENTRY_ORIGIN | Exact trusted browser mirror HTTPS origin |
| MIRROR_CLIENT_ID / MIRROR_SECRET | Existing authenticated business client |
| EPAY_URL / EPAY_PID / EPAY_KEY | Old compatible ePay gateway/merchant/key |
| SMTP_HOST / SMTP_PORT / SMTP_FROM | Email server, port465 default, sender |
| SMTP_USER / SMTP_PASSWORD | SMTP authentication when required |

`SMTP_SSL=true` (default) uses TLS; false uses mandatory STARTTLS. `SECURE_COOKIES=true` is mandatory outside tests. `EPAY_METHOD=alipay` default, supports wxpay. `RECONCILE_INTERVAL=15` defaults bounded pending processing (25 per cycle, exponential15–900s retry). `ADMIN_EMAILS` optional comma-separated verified emails for bootstrap; remove after initial admin creation if no longer needed.

### AWS 验证码邮件

正式商业站使用 Amazon SES（us-west-2）的 Mail Manager **认证 SMTP 入口**，发件人为 `ChatShare <no-reply@notify.chatshare.tv>`。现有 `SMTPMailer` 已支持该协议，无需修改应用或安装 AWS SDK。

- `CHATSHARE_SMTP_HOST` 使用该入口下载的 CSV 中的 `SMTP Endpoint`；端口 `587`，`CHATSHARE_SMTP_SSL=false`，表示强制 STARTTLS 并校验证书，不是明文发送。
- `CHATSHARE_SMTP_USER` / `CHATSHARE_SMTP_PASSWORD` 使用 CSV 的原始 `Username` / `Password`，不能使用 Base64 列。只写入服务器受限的 `site.env`，不得提交凭据文件。
- Mail Manager 凭据与传统 SES IAM SMTP 凭据不可混用。只有后者使用区域级 `email-smtp.<region>.amazonaws.com`；更换入口时必须核对配套凭据。
- SES 域名身份、DKIM 和自定义 MAIL FROM 必须验证成功；Mail Manager 入口应为认证类型，并关联 `send-to-internet` 规则。该模式除 SES 发信费外另有 Mail Manager 处理费，见 [AWS 定价](https://aws.amazon.com/ses/pricing/)。
- 修改 env 后必须重建业务站容器，单纯 restart 不会载入新环境变量。备份、验收与回滚见[生产部署说明](../deploy/commercial-production/README.md#验证码邮件切换与回滚)。

`TESTING=true` only relaxes localhost/explicit injected test collaborators and disables the background clock loop. It does **not** add fake payment, login or credential bypass endpoints. Public staging must use HTTPS and secure cookies even when configured with synthetic merchant credentials. For synthetic payment evidence, submit a standard correctly signed callback from a controlled fixture; no fake button enters production pages.

ePay notify and return URLs derive from BASE_URL, keeping staging separate from production. Notify validates signature, merchant, channel, status, order and exact cents; return does not grant service. The same provider transaction cannot acknowledge another order. Once paid, activation outages remain durable paid_pending and do not consume time. Do not log callback query strings at ingress because signatures are sensitive.

## Operator paths

`PYTHONPATH=site python -m chatshare_site.operator --database /state/business.sqlite3 <command>`

- `set-admin --email <verified-business-email> --actor <operator>` promotes only an already verified user; `--disable` revokes. No static admin password.
- `audit --object-id <order-id>` shows redacted business events.
- `backup --destination <new-path>` creates a consistent verified SQLite backup, refusing overwrite.
- `import-migration-review --csv <file> --actor <operator>` imports only source/user/order/account references, original promise and state; never creates entitlements or migrates credentials. Exact columns: source_id,user_ref,order_ref,account_ref,promise,state. State pending/verified/exception. Repeated identical rows are idempotent; conflicts abort.
- `record-refund --order-id <id> --cents <amount> --reason <text> --reference <external-ref> --actor <operator>` records an already executed external refund, validates total against collected funds and keeps an idempotent reference. Does not transfer money or mutate mirror grants.

Actual migration/account cutover and time compensation must use separately reviewed mirror-aware operations; do not silently edit local expiry only. Existing migration review display is not evidence of transferred legacy rights.

## Page/API boundaries

See docs/commercial/IMPLEMENTATION_CONTRACT.md. API writes require session CSRF, reject foreign Origin, and filter user ownership. Cookie Secure/HttpOnly/SameSite=Lax. Passwords scrypt, verification challenges keyed hashes, expiry/attempt limits, consumed once. No ST in HTML or JSON.

Frontend templates/static are separately authored. No missing-template fallback to prototype or mocked balances. After integration, run `PYTHONPATH=site pytest site/tests tests/commercial_acceptance` with mirror dependency path as configured by acceptance fixtures. `/healthz` checks local database only and does not prove payment or Webchat functionality.

## Verified legacy import

After a separately approved account/content handoff, `PYTHONPATH=site python -m chatshare_site.migration --manifest <restricted-json> --actor <operator>` defaults to dry-run. Add `--apply` only after reviewing the dry-run and verifying a backup. The manifest's exact required fields are in `migration.REQUIRED`; it contains password hashes and personal identifiers and must be mode0600, outside Git/logs. It never contains ST or clear passwords.

The importer reads each already-created mirror grant, checks original account alias, original tier/5-or3-or1 promise, unshortened absolute expiry/retention and no released grant. Unknown ownership/handoff, changed account, conflicting existing identity, unsupported original sharing count, or shortened rights abort the whole transaction. Identical source records are idempotent. Legacy pbkdf2_sha256 password hashes from the old commercial users module remain valid, while newly set passwords use scrypt. Records retain old paid amount and original order references without charging again. Account transfer and original content ownership verification remain separate operator prerequisites; a boolean in an unreviewed manifest is not proof by itself.

Payment notifications commit verified facts and return without waiting for the mirror. The persisted reconciler activates on subsequent bounded ticks; a status page may show paid_pending briefly. Never change this into callback-driven unbounded queue processing.

### Audited service-time compensation

Run with the same `CHATSHARE_*` environment as the business service (the configured database must match `--database`):

```sh
PYTHONPATH=site python -m chatshare_site.operator --database /state/business.sqlite3 compensate \
  --entitlement-id ENTITLEMENT_ID --seconds 3600 --reference incident-unique-reference \
  --actor operator-name --reason 'Confirmed service outage, one hour'
```

This adds 1–2,592,000 seconds to `max(now, expires_at)`, keeps the account/pool and original retention interval, and uses the authenticated mirror API `POST /v1/grants/{id}/compensate`. The body carries `seconds`, `expected_expires_at`, `request_key`, `operator`, and `reason`; the response is the public grant metadata, without account credentials. Revoked grants cannot be revived; expired/released grants must pass capacity and account eligibility checks. An active seat can be compensated while its account is being repaired.

The operator creates a durable `compensation_intents` journal before contacting mirror. On a timeout/error it leaves `pending`, does not change the local entitlement or report success. Re-run **the exact same command/reference** after recovery: mirror idempotency prevents duplicate time, and the local audit is applied once. Do not issue a fresh reference to bypass an uncertain result. A changed request for the same reference or a changed expiry is rejected; reconcile the intent against mirror before starting a new adjustment. This command does not transfer money, rotate credentials, switch accounts, or provide a new admin page. Inspect pending intents via a read-only database query and use the existing `audit --object-id ENTITLEMENT_ID` command for the audit trail. Back up the business database before operator changes.

### Customer account health

`GET /v1/grants/{id}/health` is client-scoped and reads mirror-owned account health records only. It returns a safe status, message and observation time without email, IP, account ID, raw diagnostics or credentials. Observations older than three hours are unknown. Dashboard, status page and entitlement JSON expose only the authenticated customer's grants; unavailable control service yields unknown rather than healthy. These reads never initiate an OpenAI probe, renew access, switch accounts or interrupt running tasks. Mirror operators remain responsible for scheduled health collection; missing observations are shown honestly.

Historical content is a separate, required handoff: use the mirror's documented
`mirror_control.legacy_handoff` dry-run/apply workflow against a reviewed legacy
snapshot, then check original-user and foreign-user access after mirror restart.
Do not mark `ownership_verified` merely because business rows imported successfully.
The tool rejects missing bindings, account changes and access-mode changes; reconcile
those exceptions and any unsynced legacy mirror-ledger IDs before production cutover.

### Brand homepage and announcements

`/` is the shared brand landing page; `/app`, `/plans`, `/orders` remain commercial routes. Public access links to `https://public.chatshare.tv/`; the existing public mirror stays at `https://chat.chatshare.tv/`. Production CSS/JS references have a version query so old immutable root-domain assets cannot replace the new frontend.

`chatshare_site/content.json` owns the approved eight FAQs, sourced showcase assets, and chronological announcement entries (newest first). Edit this versioned file and deploy the site to publish notices; there is no new admin editor. The group section stays above the timeline. The announcement dialog opens once per browser tab session on customer pages; closing, refresh and same-tab navigation do not repeat it. `/announcements` provides a manual open control. Admin pages do not auto-open announcements. The homepage reads local product prices without upstream health/capacity probes. Showcase assets are local and source links remain visible.

### Production legacy ledger handoff

`chatshare_site.legacy_ledger.import_ledger` imports all orders for customers with
positive paid orders from a read-only SQLite snapshot. It requires an exact mapping
of unexpired active Plus rights to already verified mirror grants. Expired/revoked
rights, Free trials and gifted Pro are archived, not reactivated. It strips old
admin authority, preserves password hashes and payment transaction IDs, and never
calls payment/activation/email APIs. The `apply=False` default rolls back all writes,
including helper schema; a changed source after apply is rejected. Run with the
same fixed snapshot and mapping for idempotent retries. Historical paid orders
use `legacy_paid`, never the reconciliation queue. Unknown late payments for these
orders are rejected for manual reconciliation rather than reopening rights.

Mirror-side original inventory is imported offline with
`python -m mirror_control.legacy_bootstrap --database TARGET --source SNAPSHOT
--inventory PUBLIC_DATABASE --mapping PRIVATE_MAPPING --client commercial`.
The default validates in a rolled-back transaction. Apply requires
`--apply --confirm-mirror-stopped`, an empty target, all five source accounts
removed from new public admission (`purpose=off`), and zero live leases/tasks.
Do not run a target mirror until both ledgers and historical ownership have been
verified. The mapping must stay on the server with mode 0600. Ambiguous historical
ownership is counted as quarantined, never granted on the basis of seat alone.

### Shared-only sales catalogue

New sales are limited to Plus/Pro × shared_3/shared_5 × day/week/month (12 products).
Exclusive pricing remains historical metadata only; public products, checkout,
new-order and renewal routes never sell it, and admin toggles cannot revive it.
Existing exclusive entitlements and historical orders remain readable and usable
until their original expiry. An old unpaid exclusive order has no payment URL.

Verified late payments are still committed and acknowledged. Reconciliation for
retired exclusive orders only reads an existing reservation/grant or the recorded
renewal result (`GET /v1/grants/{id}/renewals/{request_key}`): it never issues a new
exclusive activation/renewal. Proven prior completion repairs the local ledger;
no prior completion enters `refund_pending` for operator handling; unavailable
control observation stays `paid_pending` with bounded retries. Audit in-flight
orders before rollout and deploy the read-only renewal lookup on control first.

The two sharing products draw from one unassigned-account pool. Their individual
capacity estimates are alternative purchasing scenarios and must not be summed.
The customer page displays availability; atomic mirror reservation decides stock.

Regression: `PYTHONPATH=site:mirror/control python -m pytest -q site/tests/test_shared_catalog.py`.

Dashboard selects one service card per tier by active → retained → expired,
then newest `updated_at`, latest expiry and stable entitlement ID. It does not
remove historical rights or revive expired ones; entry authorization still checks
the selected entitlement's real expiry. Regression covers a new three-person
purchase after an expired five-person service.

## 漏通知主动核对

默认开启 `CHATSHARE_PAYMENT_QUERY_ENABLED=true`。独立后台每轮最多查十笔、并发二、每笔总超时十二秒；订单创建三十秒后开始，十五分钟内每分钟、一天内五分钟、七天内一小时。七天之外在订单页/后台显式核对，三十秒冷却且每用户每分钟十次。关闭配置只停自动查单，签名回调和显式核对仍可用。渠道错误不会伪造付款，也不阻塞原待开通任务。

`kind=payment` 日志包含回调拒绝分类、查单结果、收款去重和五分钟节流的 `payment.attention_required` 积压事件；无密钥/签名/响应原文。后台授权异常和首页待处理区显示查单错误及过自动窗口未付订单。该事件尚未接外发通知，不代表邮件或聊天告警已配置。
