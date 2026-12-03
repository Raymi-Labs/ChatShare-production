# 管理员控制台与日志体系规格（v1）

> 2026-10-18 槽位控制台 v2 更新：以本轮实现交付及 `deploy/linux-chrome/README.md` 为准。
> 仅映射 9 个付费号，Free 保留 direct 老号服务、不提供导入；车队合并 VM/账号双视图、
> 默认卡片，旧 slots 路由 303；5 分钟同步、15 分钟 stale；noVNC 新标签，15 分钟 TTL；
> OVH 宿主每 VM 独立 runtime，worker 使用 bridge + 私有 host relay。下文旧口径如有冲突，
> 以上述更新为准。实现未在本轮部署。

> 状态：2026-10-18 interview 定稿，交给实现 Agent。
> 范围：`carpool/`（后台、健康、任务、日志、设置）+ `mirror-mvp/`（trace 传播、糖果检测）。
> 本文件是**唯一口径**；与此前 `docs/` 下的后台/健康说明冲突时，以本文件为准。

---

## 0. 一句话目标

管理员打开后台，**一屏回答四个问题**：哪些号在伤人、容量够不够卖、交易是否异常、自动化是否卡住。
任何一个异常都能从「总览数字」一路点到「某个号的某一次上游请求」，并且**批量处置是安全的、可审计的**。

非目标（v1 明确不做）：

- RBAC / 多角色；只保留扩展位（`admins.role` 预留，不实现权限分支）。
- IM / 邮件 / 电话告警（只留设置页占位与静默规则）。
- Stripe / 微信支付、兑换码、`/v1/*` 对外 API。
- 移动端与深色主题（亮色、桌面优先；深色只留 CSS 变量位）。
- 自动换出口、自动重启 VM、自动停售、自动改档位。
- 保存 prompt / 回答 / 请求体 / cookie / token / 票据 / seat pass。
- 后台访问保护（IP 白名单、VPN、二次验证）——按既有决定不做。

---

## 1. 导航与页面

一级导航**顺序固定**（`routes_admin.ADMIN_PAGES` 为唯一来源）：

| # | slug | 标题 | 路径 |
|---|---|---|---|
| 1 | `admin` | 总览 | `/admin` |
| 2 | `admin_fleet` | 车队 | `/admin/fleet` |
| 3 | `admin_health` | 健康 | `/admin/health` |
| 4 | `admin_jobs` | 任务 | `/admin/jobs` |
| 5 | `admin_trade` | 交易与权益 | `/admin/trade` |
| 6 | `admin_logs` | 日志与审计 | `/admin/logs` |
| 7 | `admin_settings` | 设置 | `/admin/settings` |

- 默认落地页：`/admin`（总览）。
- 旧路径全部 **303 重定向**到新页面，不保留第二套界面：
  - `/admin/pool` → `/admin/fleet`
  - `/admin/pool?acc=<id>` → `/admin/fleet?open=<id>`
  - `/admin/egress` → `/admin/fleet?view=egress`
  - `/admin/orders` → `/admin/trade?tab=orders`
  - `/admin/users` → `/admin/trade?tab=users`
  - `/admin/audit` → `/admin/logs?tab=audit`
  - `/admin/ops` → `/admin`（待办在总览页）
- 顶栏：品牌、当前管理员用户名、全局搜索入口（`Cmd+K` / `Ctrl+K`）、退出。
- 页面布局：左侧窄导航（可收起）+ 主内容区；控制台密度，不做大卡片堆叠。
- 375px 以下不保证可用；桌面 1280px 起为设计基准。

### 1.1 总览 `/admin`

从上到下：

1. **四个数字卡**（每个都可点进对应筛选）：
   - 受影响面：当前有故障号影响的**付费/试用席位数**（不是号数）。
   - 健康率与趋势：`正常号 / 在用号`，附 24h 趋势（每 15 分钟一个点）。
   - 容量与余量：已售席位数 / 可售席位上限；按档位分组显示缺口。
   - 自动化健康：`sweep`、`health`、`candy`、`jobs`、`logs` 五个心跳中最旧的年龄；队列深度；stale 数。
2. **待办队列**：见 §4；默认按影响面降序，最多 20 条，可展开全部。
3. **车队速览表**：默认「需要处理」视图，列与 `/admin/fleet` 相同，最多 50 行，附「查看全部」。

四个问题各对应一块：
- 哪些号在伤人 → 受影响面 + 待办 + 车队「需要处理」。
- 容量够不够卖 → 容量卡 + 车队「容量视图」。
- 交易是否异常 → 交易异常待办 + 交易页。
- 自动化是否卡住 → 自动化健康卡 + 心跳详情。

### 1.2 车队 `/admin/fleet`

**默认紧凑表格**；右上角可切换卡片网格（视图偏好持久化到 `admin_settings`）。

表格列（默认，可配置、可排序）：

| 组 | 列 |
|---|---|
| 身份与状态 | 账号 ID（mono）、档位、用途、人工状态、维护中标记 |
| 影响面 | 已坐/可坐、待支付占位、受影响付费/试用席位、独享用户 |
| 依赖与新鲜度 | 出口（label + exit_ip）、槽位状态、凭据版本/年龄、档案是否生成、最近体检、最近糖果检测 |
| 标签 | 标签 chips |

- 服务端分页（默认 50/页），**禁止 N+1**：一次查询用聚合子查询取 occupants/holds/seat_cap。
- 默认排序：受影响面降序 → 人工状态（故障优先）→ 最近体检升序。
- 筛选：健康业务态（正常/繁忙/故障/未知）、档位、用途、人工状态、出口、槽位、标签、档案是否生成、是否有凭据。
- 内置视图（不可删）：`需要处理`、`全部在用`、`容量视图`、`配置不完整`。
- 保存个人视图：`saved_views(admin_id, page, name, query_json, created_at)`。
- 全局搜索：账号 ID、备注、用户邮箱、订单号、会话 ID、trace/request ID；结果按类型分组，每类最多 10 条。

**批量动作**（勾选后可执行）：

| 类别 | 动作 |
|---|---|
| 运维 | 现在探活、导出会话、换出口、暂停/启用 |
| 配置 | 绑定槽位、改档位、改用途、标记维护、加/删标签 |
| 导出 | 当前筛选结果导出 CSV（账号、状态、影响面、依赖、最近体检） |

- **不做**批量待办关闭。
- 勾选范围以**显式 ID 列表**为准。跨页/跨筛选「全选」是单独一步：点击后显示「将选中当前筛选下的 N 个号」，确认后才生效；服务端在执行时重新解析筛选并记录实际 ID。
- 所有批量动作走确认弹窗，弹窗必须显示**精确数量 + 动作名 + 不可逆提示**（仅暂停/导出类给出）。
- 每个动作入 `jobs`（`kind=fleet.batch`），不在 HTTP 请求里同步跑；页面立即返回 job_id 并跳任务中心。
- 乐观锁：每行提交 `revision`；服务端逐行比较，冲突行不执行并在结果里列出。
- 每个成功行写一行审计；整批再写一行汇总审计（动作、数量、job_id）。

**账号详情**：

- 从表格行打开右侧抽屉（URL 同步 `?open=<id>`），也可作为独立页 `/admin/fleet/{account_id}`。
- 内容顺序：摘要（身份、人工状态、业务态、影响面）→ 检查项（页面/API/身份/档位/糖果）→ 凭据（仅版本与时间）→ 槽位 → 出口 → 统一时间线（体检/凭据/槽位/配置/审计合并）→ 快捷处置。
- 快捷处置：补时、换号、通知（沿用现有动作，普通二次确认）；**配置类动作跳到独立高级配置页** `/admin/fleet/{id}/config`。
- 高级配置页：凭据（ST/access token/UA/jar/originator）、代理、槽位、档位/用途、维护窗口、标签。凭据永不回显；保存即整份替换；字段级错误就地标红；保存成功 `revision + 1`、凭据变化时 `serving_revision + 1`。

**出口视图** `/admin/fleet?view=egress`：

- 出口列表 + 挂了几个号 + 最近探活 IP + 时区 + 状态。
- 支持新增、启停、人工修正 IP/时区；每个出口显示关联账号数。

### 1.3 健康 `/admin/health`

顶部五个业务态 chips：`全部`、`故障`、`繁忙`、`正常`、`未知`。点击即筛选，数字实时来自查询结果。

业务态映射（技术态保留在详情）：

| 业务态 | 技术态 |
|---|---|
| 正常 | `ok` |
| 繁忙 | `soft_limited`、`rate_limited`、`upstream_error`、`probe_failed` |
| 故障 | `session_dead`、`anonymous_credential`、`cf_challenge`、`api_mismatch`、`egress_drift`、`unreachable`、`no_credential`、`degraded`、`slot_down`、`plan_mismatch` |
| 未知 | `unchecked`、`unknown`、`absent`、`paused`、`off` |

主表列：账号、档位/用途、业务态、技术态、糖果（健康/降智/未知/跳过/未跑）、受影响席位、连续不健康次数、持续时长、最近体检、出口 IP、建议、操作。

- 建议直接来自 `health.ADVICE`，新增状态必须补一句话。
- 操作：现在探一次、重启槽位（仅槽位号）、换出口（跳转并预选）、打开详情。
- 账号详情页展示最近 50 条事件 + 各项检查明细 + 统一时间线。
- 没有检查记录的号显示「还没检查过」，**不是绿色**；`stale` 在读时计算。

### 1.4 任务 `/admin/jobs`

统一任务中心，覆盖：健康巡检与糖果检测、槽位/身份导出、批量运维、批量导入、交易补救、日志聚合与清理。

- 列表：job_id、类型、状态（queued/running/done/failed/cancelled）、发起人、进度（done/total）、失败数、创建/开始/结束、耗时、说明。
- 筛选：类型、状态、发起人、时间范围。
- 详情：每个 item 的状态与错误；支持**取消**（协作式：pending 跳过，running 允许跑完）与**重试失败项**（新建 job，`retry_of` 指向原 job）。
- 顶部全局状态条（所有后台页可见）：五个心跳年龄、队列深度、失败数、stale 数；点击进任务页。
- `slot_jobs` 的旧记录在迁移时并入 `jobs`（保留原 ID 映射），旧 worker 在滚动发布期间继续可读；新 worker 只认新表。

### 1.5 交易与权益 `/admin/trade`

三个 tab：

- `orders`：订单号、用户邮箱、商品、金额、状态、渠道流水、席位/账号、创建/支付时间、健康标记（该席位所在号当前业务态）。筛选：状态、时间、档位、渠道、是否有健康异常。保留现有退款记账语义（钱在渠道后台手动退），详情页展示审计时间线。
- `entitlements`：两个视图——**按用户**（一个人有哪些权益、坐在哪个号/席位、到期时间）与**按车道**（一个号上有哪些权益/用户、剩余容量）。
- `users`：搜索、用户详情（权益、席位、订单、补时、待办）、封禁/踢设备。

交易异常待办来源：付款无座（`late_payment_no_seat`）、支付回调异常（金额不符/流水重放/未知订单/回调被拒）、权益不一致（有权益无席位、有席位无权益、档位不符）。

### 1.6 日志与审计 `/admin/logs`

两个 tab：`事件` 与 `审计`。

**事件 tab** 默认视图（下拉切换，也可保存为个人视图）：

1. `错误`：`ok=0`，最近 15 分钟。
2. `慢请求`：`duration_ms >= 2000`，最近 1 小时。
3. `发送链路`：`category in (send, upstream)`，按 trace 聚合。
4. `管理审计`：跳到审计 tab。

筛选条件（全部服务端）：

- 时间范围（预设 15m/1h/24h/7d + 自定义）
- 来源 `site/mirror/worker`
- 分类 `ingress/auth/seat/http/upstream/send/ws/health/candy/job/admin/order/security/system`
- 错误分类（固定枚举，见 §2.4）
- 结果 `ok=0/1`
- 邮箱、IP、账号、席位、槽位
- `trace_id`、`request_id`
- 路径包含、HTTP 状态、上游状态
- 慢于 N ms

列表列：时间、来源、分类、事件、结果、错误分类、HTTP/上游状态、耗时、邮箱/IP、账号/席位、trace、request、说明。默认每页 100，虚拟滚动或分页均可；只能向前翻，不做深分页。

- **实时 tail**：打开时默认窗口最近 15 分钟、tail 开启；切换历史范围自动关闭。`GET /admin/logs/stream` 用 SSE，每 2 秒推一次新事件（最多 200 条/次），断线指数退避，页面切后台暂停。tail 只对当前筛选生效。
- **链路详情** `/admin/logs/{trace_id}`：瀑布图，按 `seq` 显示每一跳（carpool 入口 → 鉴权/席位 → mirror 请求 → 上游请求 → 发送流），显示耗时条、状态、错误分类、原始码；缺失跳显示「未上报」。
- **CSV 导出**：`GET /admin/logs.csv` 带同样筛选，最多 50,000 行，流式写出；导出动作写审计。
- **图表**：最近 24h / 7d 的错误数、p95 耗时、发送成功率，按 1 分钟/1 小时桶。
- 审计 tab：动作、对象、管理员、时间、理由（可空）；保留 1 年；只存轻量字段，不存 before/after。

### 1.7 设置 `/admin/settings`

四个分区：

1. **管理员账号**：改密码（成功后吊销其他会话）、当前会话列表（IP/UA/最近活动/创建时间）、吊销其他设备、管理员列表（只读，新增走命令行）。
2. **日志与界面偏好**：默认日志窗口、tail 默认开关、每页行数、表格密度、默认列、默认视图、时区显示。
3. **告警与静默**：IM/邮件渠道占位（禁用状态，显示「v1 不启用」）；维护窗口（期间不生成新待办，但仍体检）；按账号/标签静默到指定时间（静默不隐藏健康状态，只抑制待办）。
4. **安全策略**：允许批量暂停（默认开）、批量动作冷却（默认 0 秒）、危险动作二次确认（固定开，不可关）、管理员会话空闲/绝对时长（只读展示：12h / 7d）。

设置写 `admin_settings(admin_id, key, value_json, updated_at)`；`key` 用固定枚举，未知键拒绝。

---

## 2. 日志体系

### 2.1 原则

1. **只记元数据**：动作、结果、耗时、状态码、身份键。绝不记请求体、响应体、prompt、回答、cookie、token、ST/RT、seat pass、session id。
2. **身份用明文**：邮箱与 IP 按用户决定明文存储（便于客服与审计检索）；仍不得与凭据同列。
3. **写入不阻塞请求**：事件写入异步队列 + 批量落库；进程被杀最多丢 2 秒。审计和资金事件**同步写**，不可丢。
4. **可关联**：`trace_id` 从 carpool 入口贯穿 mirror 与上游日志；`request_id` 面向用户。
5. **异常才展开**：正常请求每跳一行汇总；错误、慢请求（≥2s）、糖果/健康/任务才写 span 明细。
6. **永不把内部头转发上游**：`x-cs-trace`、`x-cs-hop` 在 mirror 出站前删除。

### 2.2 标识

- `trace_id`：16 位小写十六进制，carpool 中间件生成；内部头 `x-cs-trace`。
- `request_id`：沿用现有 `ids.request_id()`，浏览器响应头 `X-Request-Id`；mirror 通过 `/internal/log` 回传时带上。
- 响应同时返回 `X-CS-Trace`（可给用户报障，但页面只展示 request_id）。
- mirror 收到没有 `x-cs-trace` 的请求时自己生成，保证事件仍可查。
- `seq`：同 trace 内单调递增（每个进程内计数器），span 用 `seq` 排序；时钟只用于展示。

### 2.3 事件分类与动作名

固定枚举，禁止自由字符串：

| category | 典型 event |
|---|---|
| `ingress` | `http.request`、`http.response` |
| `auth` | `login.ok`、`login.fail`、`session.revoke`、`admin.login`、`admin.login_fail` |
| `seat` | `seat.enter`、`seat.release`、`seat.refuse`、`seat.reclaim` |
| `http` | `upstream.open`、`upstream.redirect`、`upstream.copy` |
| `upstream` | `upstream.request`、`upstream.response`、`upstream.refresh_token` |
| `send` | `send.start`、`send.first_byte`、`send.complete`、`send.fail`、`send.cancel` |
| `ws` | `ws.open`、`ws.close`、`ws.refuse` |
| `health` | `health.probe`、`health.classify`、`health.skip` |
| `candy` | `candy.start`、`candy.answer`、`candy.unknown`、`candy.skip`、`candy.error` |
| `job` | `job.enqueue`、`job.claim`、`job.done`、`job.fail`、`job.cancel`、`job.retry` |
| `admin` | `admin.action`（审计镜像；详细信息在 `audit_events`） |
| `order` | `order.create`、`order.paid`、`order.refund`、`order.callback` |
| `security` | `security.deny`、`security.csrf`、`security.secret_leak_blocked` |
| `system` | `system.start`、`system.heartbeat`、`system.purge` |

### 2.4 错误分类（固定）

`error_class` 只能是：

| 值 | 判据 |
|---|---|
| `network_proxy` | DNS/TCP/TLS/代理连接失败、curl 传输错误、socket 重置 |
| `auth_session` | 上游 401/403（非挑战）、令牌刷新失败、会话失效 |
| `cf_challenge` | 响应带 `cf-mitigated: challenge`、`just a moment`、challenge-platform 标记 |
| `rate_limit` | 429（且不是本地额度拒绝）、`Retry-After` |
| `upstream_5xx` | 上游 5xx、502/503/504 网关错误 |
| `timeout` | 连接/读/流空闲超时 |
| `quota` | 本地额度/试用/并发上限拒绝；上游明确的额度耗尽标记 |
| `invalid_request` | 4xx 请求格式、越权资源、白名单拒绝、CSRF 拒绝 |
| `internal` | 未捕获异常、数据库错误、配置缺失 |
| `unknown` | 以上都不匹配 |

`error_raw` 存原始 HTTP 状态/curl code/上游错误码，截断 120 字符；**不存响应正文**。挑战页只存分类标记（沿用 `rejections.markers`），不存 HTML。

### 2.5 表结构

新增迁移 `0014_admin_v2.sql`（只增不改，滚动发布安全）：

```sql
CREATE TABLE log_events (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  at            INTEGER NOT NULL,
  trace_id      TEXT NOT NULL DEFAULT '',
  request_id    TEXT NOT NULL DEFAULT '',
  source        TEXT NOT NULL,              -- site|mirror|worker
  category      TEXT NOT NULL,
  event         TEXT NOT NULL,
  ok            INTEGER NOT NULL,
  error_class   TEXT NOT NULL DEFAULT '',
  error_raw     TEXT NOT NULL DEFAULT '',
  email         TEXT NOT NULL DEFAULT '',
  ip            TEXT NOT NULL DEFAULT '',
  account_id    TEXT NOT NULL DEFAULT '',
  seat          TEXT NOT NULL DEFAULT '',
  slot_id       TEXT NOT NULL DEFAULT '',
  method        TEXT NOT NULL DEFAULT '',
  path          TEXT NOT NULL DEFAULT '',
  status        INTEGER NOT NULL DEFAULT 0,
  upstream_status INTEGER NOT NULL DEFAULT 0,
  duration_ms   INTEGER NOT NULL DEFAULT 0,
  detail        TEXT NOT NULL DEFAULT ''   -- 已脱敏，<=300
);
CREATE INDEX idx_log_at        ON log_events(at DESC);
CREATE INDEX idx_log_trace     ON log_events(trace_id, id);
CREATE INDEX idx_log_request   ON log_events(request_id);
CREATE INDEX idx_log_bad       ON log_events(ok, at DESC);
CREATE INDEX idx_log_class     ON log_events(error_class, at DESC);
CREATE INDEX idx_log_account   ON log_events(account_id, at DESC);
CREATE INDEX idx_log_email     ON log_events(email, at DESC);
CREATE INDEX idx_log_category  ON log_events(category, at DESC);
CREATE INDEX idx_log_slow      ON log_events(duration_ms DESC, at DESC);
```

```sql
CREATE TABLE log_spans (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  at          INTEGER NOT NULL,
  trace_id    TEXT NOT NULL,
  seq         INTEGER NOT NULL,
  hop         TEXT NOT NULL,     -- carpool|mirror|upstream|stream|worker
  phase       TEXT NOT NULL,     -- connect|request|headers|body|stream|parse
  status      INTEGER NOT NULL DEFAULT 0,
  duration_ms INTEGER NOT NULL DEFAULT 0,
  error_class TEXT NOT NULL DEFAULT '',
  error_raw   TEXT NOT NULL DEFAULT '',
  detail      TEXT NOT NULL DEFAULT ''
);
CREATE INDEX idx_span_trace ON log_spans(trace_id, seq);
```

聚合表（直方图 JSON，避免在 SQLite 里算分位数）：

```sql
CREATE TABLE log_rollup_1m (
  bucket     INTEGER NOT NULL,   -- 分钟起点 epoch
  source     TEXT NOT NULL,
  category   TEXT NOT NULL,
  error_class TEXT NOT NULL DEFAULT '',
  n          INTEGER NOT NULL,
  fail_n     INTEGER NOT NULL,
  total_ms   INTEGER NOT NULL,
  max_ms     INTEGER NOT NULL,
  histogram  TEXT NOT NULL DEFAULT '{}'  -- {"50":n,"100":n,...}
  , PRIMARY KEY(bucket, source, category, error_class)
);
CREATE TABLE log_rollup_1h (LIKE 1m, bucket = 小时起点);
```

直方图桶边界固定：`50,100,200,500,1000,2000,5000,10000,30000,+inf`（ms）。

保留：

| 数据 | 保留 |
|---|---|
| `log_events`（普通 category） | 7 天 |
| `log_events`（`order`/`security`/`admin`） | 365 天 |
| `log_spans` | 7 天 |
| `log_rollup_1m` | 30 天 |
| `log_rollup_1h` | 90 天 |
| `audit_events` | 365 天 |

清理与聚合由任务中心统一调度（`jobs.kind=log.rollup` / `log.purge`），写 `heartbeat(name='logs')`；每 60 秒聚合上一分钟，每小时聚合上一小时，每天 03:10 清理。保留期可被设置页读取但 v1 不允许改。

### 2.6 写入路径

- carpool：中间件生成 trace，写 `http.request`/`http.response` 两行；业务错误写 `error_class`；审计仍写 `audit_events`，同时写一行 `category=admin` 的 `log_events` 便于统一检索。
- mirror：每个上游请求写一行汇总；错误/慢请求写 `log_spans`；发送链路写 `send.start/first_byte/complete/fail`；通过 `/internal/log` 批量回传（一次最多 100 行，失败重试 3 次，退避 1/5/15 秒，丢弃时本地 stderr 记一行）。
- worker：作业生命周期写 `job.*` 与 `category=system` 心跳。
- `detail` 统一经过 `log_safe()`：截断 300、去除控制字符、拒绝包含 `sk-`/`Bearer `/`__Secure-next-auth`/`oai-did=`/`seat=` 等模式的片段（命中则整体替换为 `[redacted]`，并写 `security.secret_leak_blocked` 事件）。
- stdout：每条事件同时输出一行 JSON（`{"ts":...,"trace":...,"cat":...,"evt":...}`），便于未来采集；stdout 与 DB 内容一致。

### 2.7 逐跳

- 正常请求：carpool 一行入口汇总；mirror 一行上游汇总；不写 span。
- 以下情况写 span：
  - 任一跳失败或 `>= 2000ms`；
  - `send`、`candy`、`health`、`job` 链路（全量写 span）；
  - 管理员手动打开某 trace 时不做补采（无数据就显示「未上报」）。

---

## 3. 健康检测 v2

### 3.1 检查项

每个在用、有凭据的号按周期执行：

1. 页面：`GET /`（账号自己的 Gate），判断是否带账号数据。
2. 会话：`GET /backend-api/me`，200/401/403/5xx。
3. 出口：`/cdn-cgi/trace` 取 `exit_ip`。
4. **身份一致性**：档案 UA 族/版本 ↔ `fingerprint` ↔ 平台 ↔ 屏幕；`client_profile.timezone` ↔ `egress.timezone`；`oai-did` ↔ `client.device_id`。
5. **档位一致性**：页面 `planType` ↔ `accounts.tier`。
6. **糖果检测**：仅 Plus/Pro，见 §3.4。

前置失败的处理：页面或 API 已判为 `session_dead` / `cf_challenge` / `rate_limited` / `upstream_error` / `unreachable` / `no_credential` 时，**不跑糖果检测**，在健康详情显示「前置检查未通过，跳过糖果检测」；不生成糖果相关待办。

### 3.2 状态与业务态

技术态沿用现有集合，新增：

- `degraded`：糖果检测判定降智。
- `plan_mismatch`：档位不符。
- `identity_mismatch`：身份档案不自洽。
- `slot_down`：槽位不可用。

业务三态映射见 §1.3。`degraded` / `plan_mismatch` / `identity_mismatch` 都算「故障」，但**只标红 + 建议，不停售**。

### 3.3 调度

- 页面/API 体检：沿用现有节奏——白天 08:00–24:00 每 2 小时，夜里每 6 小时，按号抖动最多 15 分钟，同号最小间隔 90 分钟，并发 2。
- 糖果检测：每 6 小时一次，按号抖动最多 30 分钟，并发 2；与页面体检错开至少 10 分钟。只跑 Plus/Pro，且页面/API 最近一次结果正常。
- 每次运行写 `heartbeat(name='health')` 或 `heartbeat(name='candy')`；任务中心可见。
- 探活仍走 mirror 的 `POST /internal/probe`；不新开第二条出网路径。

### 3.4 糖果检测（固定题）

固定题面（代码常量 `CANDY_PROMPT`，不得改写、不得随机化）：

```text
一个黑色袋子里有三种口味（苹果、桃子、西瓜）、两种形状（圆形、五角星形）的糖果。
形状可以靠手感分辨，味道不能。糖果数量如下：
圆形：苹果 7 颗、桃子 9 颗、西瓜 8 颗；
五角星形：苹果 7 颗、桃子 6 颗、西瓜 4 颗。
问：最少取出多少颗糖果，才能保证手中同时拥有不同形状的苹果味和桃子味糖果
（即：圆形苹果 + 五角星桃子，或 圆形桃子 + 五角星苹果）？
请不要使用任何工具或联网，直接作答，并简要说明理由。
```

判定（服务端 `candy.py`）：

1. 先把全角数字转半角，去千分位。
2. 用词边界匹配独立数字 `21` 与 `29`；同时识别中文「二十一」「二十九」。
3. 规则：
   - 同时出现 21 和 29 → `healthy`（双答案一律健康）。
   - 只出现 21 → `healthy`。
   - 只出现 29 → `degraded`。
   - 都不出现，或出现其他数字 → `unknown`；**重试一次**（新会话、同题）；仍无法判定 → `unknown`，记 `candy_detail="无法判定"`。
4. 回复文本**不落库、不进日志**；只存判定结果、耗时、token 用量（如有）与 `candy_answer`（`21`/`29`/`both`/`unknown`）。
5. 若发送被限流/额度/挑战拒绝，不重试，记 `candy_state=skipped`，`candy_detail` 写原因，等前置体检恢复。

执行方式：

- mirror 新增 `POST /internal/candy`（carpool key 保护），入参 `account_id`；用该号现有 `Gate`（同一 cookie、出口、UA、指纹）发送一次**新会话**的真实消息。
- 发送前走与浏览器一致的 sentinel 流程：`/backend-api/sentinel/chat-requirements/prepare` → 解 PoW → `finalize` → 发送。PoW 求解器可移植仓库内旧实现 `chatgpt/proofofWork.py`（注意：该实现含硬编码 host 与旧配置，只能取算法，传输、cookie、身份必须用 `Gate`；上游 host 必须用配置值）。
- 请求体按当前浏览器实测形状构造（参考 `mirror-mvp/tests/test_consecutive_turns.py` 的字段：`messages[].author.role/content.content_type/content.parts`、`parent_message_id`、`conversation_id=null`）；模型按档位选最高档：Plus 用最高推理档，Pro 用 Pro 最高档；无法确认模型 slug 时不要猜，先抓一次真实请求体，再把字段固化为常量并写测试。
- 等待流完成，最长 150 秒；超时记 `candy_state=error`，不改业务态。
- 由一个 spike 先证明：**在真实 Plus 账号上通过 Gate 发出一题并拿到 21**。spike 不通过就不接生产调度，先把阻塞点写进报告；不允许用浏览器点击冒充服务端 Gate，也不允许伪造结果。

### 3.5 处置

- 槽位号：`session_dead` / `anonymous_credential` 自动排一次 `slot.export`；同号 30 分钟内只自动导一次（沿用 `slots.RECOVERY_GAP`）。其他情况只给建议。
- 非槽位号、换出口、重启 VM、改档位、停售：只给建议，不自动执行。
- 降智只标故障 + 待办，**不禁售**。

### 3.6 健康数据

`account_health` 增加：

```sql
business_state TEXT NOT NULL DEFAULT '',
candy_state    TEXT NOT NULL DEFAULT '',   -- healthy|degraded|unknown|skipped|error|''
candy_answer   TEXT NOT NULL DEFAULT '',   -- 21|29|both|unknown|''
candy_detail   TEXT NOT NULL DEFAULT '',
candy_at       INTEGER NOT NULL DEFAULT 0,
identity_state TEXT NOT NULL DEFAULT '',   -- ok|mismatch|unknown
identity_detail TEXT NOT NULL DEFAULT '',
tier_state     TEXT NOT NULL DEFAULT '',   -- ok|mismatch|unknown
plan_seen      TEXT NOT NULL DEFAULT '',
impact_seats   INTEGER NOT NULL DEFAULT 0
```

`account_health_events` 增加 `business_state`、`candy_state`、`candy_answer`、`impact_seats`。

---

## 4. 待办队列

### 4.1 来源与去重

待办来源：健康、交易异常、任务失败、安全事件。每条待办：

- `dedupe_key`：稳定键，例如 `health:<account_id>:<state>`、`order:<order_id>:<kind>`、`job:<job_id>:failed`。
- 同一 `dedupe_key` 只保留一条 `open`：重复出现时更新 `last_seen_at`、`occurrences + 1`、刷新 `detail`。
- 用户要求：**只手动关闭**。健康恢复不自动关闭；但重复条目不再新增。

### 4.2 影响面与排序

- `impact_seats` = 该问题影响的**付费 + 试用席位数**（按该号上 active/retained 席位计数；非账号类待办按关联用户数）。
- 严重度权重：故障 3、繁忙 1、交易/安全 2。
- `priority = impact_seats * weight`；排序 `priority DESC, first_seen_at ASC`。
- 影响面为 0 的待办仍显示，但排在后面；不隐藏。

### 4.3 生成条件（健康类）

双条件同时满足才生成：

1. 受影响付费/试用席位 > 0；
2. 连续失败 ≥ 3 次，或同一问题持续 ≥ 6 小时。

交易/安全类不受此限制，直接生成。

### 4.4 关闭

- 按钮：`已处理`、`忽略`。
- `忽略`必须选原因（`已迁移`、`已知问题`、`观察中`、`其他`），并把 `ignored_until` 设为 7 天后；该 `dedupe_key` 在期间不再生成，到期后若条件仍在则重新生成。
- 关闭写审计（动作、对象、人、时间、原因）。
- 不提供批量关闭。

### 4.5 展示

- 总览页待办队列：标题、业务态、影响面、持续时长、出现次数、来源链接（账号/订单/日志 trace）、建议、快捷动作。
- 每条待办可直接跳到账号详情或订单详情；健康类附「现在探一次」。

---

## 5. 任务与并发

### 5.1 表

```sql
CREATE TABLE jobs (
  job_id        TEXT PRIMARY KEY,
  kind          TEXT NOT NULL,
  state         TEXT NOT NULL DEFAULT 'queued',
  created_by    TEXT NOT NULL DEFAULT '',
  created_at    INTEGER NOT NULL,
  started_at    INTEGER NOT NULL DEFAULT 0,
  finished_at   INTEGER NOT NULL DEFAULT 0,
  lease_owner   TEXT NOT NULL DEFAULT '',
  lease_until   INTEGER NOT NULL DEFAULT 0,
  attempts      INTEGER NOT NULL DEFAULT 0,
  cancel_requested INTEGER NOT NULL DEFAULT 0,
  total         INTEGER NOT NULL DEFAULT 0,
  done          INTEGER NOT NULL DEFAULT 0,
  failed        INTEGER NOT NULL DEFAULT 0,
  detail        TEXT NOT NULL DEFAULT '',
  payload_json  TEXT NOT NULL DEFAULT '{}',
  retry_of      TEXT NOT NULL DEFAULT ''
);
CREATE TABLE job_items (
  job_id    TEXT NOT NULL,
  idx       INTEGER NOT NULL,
  ref       TEXT NOT NULL DEFAULT '',
  state     TEXT NOT NULL DEFAULT 'pending',
  attempts  INTEGER NOT NULL DEFAULT 0,
  detail    TEXT NOT NULL DEFAULT '',
  updated_at INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (job_id, idx)
);
CREATE INDEX idx_jobs_state ON jobs(state, created_at);
```

### 5.2 租约与恢复

- worker 认领：`UPDATE jobs SET state='running', lease_owner=?, lease_until=?, attempts=attempts+1 WHERE job_id=? AND (state='queued' OR (state='running' AND lease_until < ?))`，用条件更新保证只有一个认领者。
- 租约 60 秒，心跳续租；崩溃后 60 秒可被其他 worker 接管。
- 单 job 最多重试 3 次；每次重试只处理未完成 item。
- 取消：置 `cancel_requested=1`；worker 在 item 之间检查，pending 标 `cancelled`，running 允许完成。

### 5.3 作业类型

`health.sweep`、`health.candy`、`slot.export`、`slot.lifecycle`、`fleet.batch`、`import`、`order.remediate`、`log.rollup`、`log.purge`。

---

## 6. 管理员登录与安全

- 继续使用独立 `admin_sid`（与 `cs_sid` 完全隔离）。
- 会话：**空闲 12 小时过期，绝对上限 7 天**。
  - `admin_sessions` 增加 `absolute_expires_at`。
  - 登录时 `expires_at = now + 12h`、`absolute_expires_at = now + 7d`。
  - 每次请求若 `now - last_seen >= 5min`，刷新 `expires_at = min(now + 12h, absolute_expires_at)`。
  - 任一条件过期即失效；失效不区分原因，跳 `/admin/login`。
- Cookie：`HttpOnly`、`Secure`（按配置）、`SameSite=Lax`、`Path=/`。
- 登录限流沿用现有 IP + 用户名双键；失败不区分「无此人/密码错」。
- **CSRF**：复用 `codex/reviewfix` 已实现的管理 POST CSRF 机制（精确 `Origin`
  + 当前管理员会话的 token），不要另建一套并行方案。若现有机制没有 per-session
  secret，则在其上补齐；所有 POST 表单带 `_csrf`，常量时间比较；失败写
  `security.csrf` 事件并 403。
- 退出：吊销当前 sid；改密码：吊销该管理员全部会话。
- 审计 actor 保持 `admin:<username>`。

---

## 7. 数据库迁移与兼容

> 迁移号注意：`codex/reviewfix` 分支已占用 `0014_binding_identity.sql` 与
> `0015_slot_leases.sql`。本规格的迁移必须排在合并后的**下一个可用号**
> （预计 `0016_admin_v2.sql`），不得复用已占用的号。实现前先以合并后的
> `v3` HEAD 为准，并阅读 `REVIEW_FIXES.md`；以下新表/新列若已被 review-fix
> 以等价形式加入，直接复用，不建第二套。

迁移 `0016_admin_v2.sql` 只做加法：

- 新表：`log_events`、`log_spans`、`log_rollup_1m`、`log_rollup_1h`、`jobs`、`job_items`、`saved_views`、`admin_settings`。
- `admins`：`role TEXT NOT NULL DEFAULT 'owner'`（预留，不实现权限）。
- `admin_sessions`：`absolute_expires_at INTEGER NOT NULL DEFAULT 0`、`csrf_secret TEXT NOT NULL DEFAULT ''`；回填现有会话 `absolute_expires_at = expires_at`。
- `accounts`：`revision INTEGER NOT NULL DEFAULT 0`、`maintenance_until INTEGER NOT NULL DEFAULT 0`、`tags TEXT NOT NULL DEFAULT '[]'`、`updated_at INTEGER NOT NULL DEFAULT 0`；回填 `revision = serving_revision`。
- `account_health` / `account_health_events`：见 §3.6。
- `ops_queue`：`dedupe_key`、`impact_seats`、`priority`、`occurrences`、`first_seen_at`、`last_seen_at`、`ignored_until`、`reason`；把现有 `open` 行回填 `first_seen_at=created_at`、`occurrences=1`。旧 CHECK 若限制状态，需按 SQLite 重建表流程更新（迁移开头加 `-- migrate:foreign_keys=off`）。
- `slot_jobs` 保留原表；review-fix 已加租约/worker token 的字段，直接复用。
  新 worker 写 `jobs` 时不得绕过既有租约与绑定版本校验；旧数据在任务页只读展示。

滚动发布顺序：

1. **carpool**：先上迁移与新表；旧页面仍工作；日志双写（`request_log` + `log_events`）。
2. **mirror**：先接受并生成 trace，写本地事件并回传；旧 carpool 没有新表时 `/internal/log` 仍走旧字段（兼容分支）。
3. **worker**：切到新 `jobs` 租约；旧 `slot_jobs` 继续可读。
4. **后台切换**：新页面全部通过验收后，改 `ADMIN_PAGES` 与路由；旧 URL 303。
5. 稳定 24 小时后停止 `request_log` 双写（保留表与历史 7 天）。

回滚：迁移只增不改，旧镜像可直接回滚；回滚后新表保留但不再写。糖果检测可用设置 `candy_enabled` 关闭（默认开，生产首日建议先关，spike 通过后再开）。

---

## 8. 性能与规模

验收规模：**400 个在用账号**、每号 1–8 席位、日志 1 万条/日（峰值 10 万）。

- 总览首屏（服务端渲染）< 1.0s；车队页 < 1.0s；筛选/翻页 < 500ms。
- 禁止 N+1：车队、健康、交易列表每页固定 1–3 条 SQL。
- `log_events` 写入批量提交（每 200ms 或 100 行）；查询必须命中索引；tail 每次最多 200 条。
- 聚合任务在独立线程/进程执行，不阻塞请求循环；单轮超过 5 秒记 `job.fail` 并告警到待办。
- 前端不引入构建链；沿用现有 Jinja 模板 + 少量原生 JS；交互（抽屉、tail、批量选择、Cmd+K）用原生 JS。

---

## 9. 验收（部署后真机）

必须逐条留证据（截图/命令输出/测试名）：

1. **后台可用**：管理员用户名密码登录；总览四卡 + 待办 + 车队表；`/admin/fleet` 400 号规模下首屏 < 1s。
2. **四个问题一屏可答**：用现有数据分别指出受影响面、容量余量、交易异常、自动化心跳。
3. **单号追根因**：任选一个故障号，从健康页 → 账号详情 → 时间线 → 日志 trace，能看到具体失败跳与错误分类。
4. **批量安全闭环**：勾选 3 个号执行暂停；确认框显示 3；任务页可见进度；审计 3 条 + 汇总 1 条；并发冲突行被拒绝并显示原因；再批量启用恢复。
5. **糖果检测**：
   - 单测：21 → healthy；29 → degraded；21+29 → healthy；其他 → unknown 重试一次；前置故障 → skipped。
   - 假上游：完整发送链路、超时、429、挑战、流中断。
   - 真机：在一个 Plus 和一个 Pro 上各跑一次，返回 21 并记 healthy；**跑真机前先向用户确认额度消耗**。
   - spike 失败时，报告必须写清阻塞点，不得伪造 healthy。
6. **日志**：
   - 一次公网发送的 trace 在 carpool 与 mirror 都有行，`trace_id` 一致。
   - 注入 6 类失败（代理不可达、401、CF 挑战、429、500、超时），`error_class` 分别正确。
   - 全库扫描无 token/ST/RT/cookie/pass/prompt/answer；`log_safe()` 命中测试。
   - tail、筛选、CSV、瀑布图、聚合清理各走一遍。
7. **会话与 CSRF**：空闲 12h/绝对 7d 的单测；缺少/错误 `_csrf` 的 POST 被 403 且写安全事件；改密码吊销其他会话。
8. **回归**：carpool 全量测试 + mirror 全量测试全绿；旧 `/admin/pool` 等 URL 303 到新页面；现有用户侧路径不受影响。
9. **部署**：无停机切换；镜像 tag 可回滚；迁移前后备份；`X-Request-Id` 仍返回。
10. **变异测试**：健康分类、糖果解析、CSRF、乐观锁、日志脱敏各至少 1 个变异能被测试抓住。

---

## 10. 给实现 Agent 的交付约束

- 在**新 worktree** 实现，不直接改主工作区；主 Agent 只做合并与部署。
- 允许读写、运行测试、启动本地服务；**不允许删除文件**（`rm`、`git clean`、`git reset --hard` 一律禁止）；不允许部署、改 DNS/防火墙、打印任何凭据或票据。
- 每个改动配测试；不能一次做完的，报告里逐条写「未做 + 原因 + 阻塞点」，不得静默跳过。
- 完成后提交（英文 message、说明 why、不带 Claude 作者），报告写到 `/tmp/codex-admin-report.md`，包含：
  - 逐项需求 → 实现文件 → 测试名；
  - 迁移与滚动发布说明；
  - 真机验收结果与证据路径；
  - 未完成项与风险。
- 参考文件：
  - `carpool/carpool/routes_admin.py`、`admin.py`、`health.py`、`ops.py`、`admins.py`、`audit.py`、`requestlog.py`
  - `carpool/carpool/templates/admin_*.html`
  - `mirror-mvp/mirror/app.py`、`upstream.py`、`rejections.py`
  - `chatgpt/proofofWork.py`（仅取 PoW 算法）
  - `/tmp/review-full.md`（现有缺陷清单，避免新代码重复踩坑）

---

## 11. 已定口径速查

- 管理员：单人或少数内部人员；无 RBAC；独立登录；会话 12h 空闲 / 7d 绝对。
- 导航：总览 → 车队 → 健康 → 任务 → 交易与权益 → 日志与审计 → 设置；默认总览。
- 车队：紧凑表默认，可切卡片；默认按影响面排序；内置四个视图；批量 + 任务中心；乐观锁 + CSRF + 普通二次确认。
- 待办：影响面优先；只手动关闭；忽略需原因、7 天后可重生成；健康类双条件。
- 健康：业务三态 + 技术详情；6 小时糖果；只标故障不禁售；槽位号只自动重导出，其余只建议。
- 日志：元数据，不存内容；邮箱/IP 明文；trace 贯穿；7 天原始 / 30 天分钟 / 90 天小时 / 1 年审计；15 分钟 + 实时 tail；固定错误分类；CSV 与图表。
- 上线：一次性替换旧后台，无停机切换，可回滚。


最终复审补充：mirror 的 request.denied / response.failed / client.complete 输出
trace_id、origin_class、host、route_template、method、stage、reason、upstream_status 和 status。
路径只保留模板，不记录 query/正文；stage 区分 policy、seat、origin、upstream、decode。
本地解码 502 的 upstream_status 可以是 200，不能计作上游 502。metadata detail 保留简短原因，
不含认证材料。WS 在 accept 前的拒绝也有同样字段；乘客账号级 pubsub 保持关闭。
