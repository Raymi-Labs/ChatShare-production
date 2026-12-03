# ChatShare 单池目标架构设计

- 状态：待评审（本文只做设计，不含实现、部署或生产写入）
- 日期：2026-11-21
- 目标：最终只有一个号池——商业站号池。付费用户正在用的账号、库存账号、公益站借用的席位，全部来自同一个池。
- 非目标：支付/订单模型、公益额度产品规则、上游风控策略、品牌与入口页视觉。
- 事实来源：`docs/architecture/HEALTH_PROBE_DIAGNOSIS.md`、`POOL_UNIFICATION_FINAL.md`、`LEDGER_MERGE_PLAN.md`、`PHASE3_EVIDENCE.md`、`MIRROR_CONVERGENCE.md`，以及两个 worktree 中的代码。证据锚点在附录。

---

## 0. 结论摘要

**推荐形态：A（单执行器、两个入口），落点为 A2「账号权威在控制面，运行态单写者，站点各自保留业务账」。**

理由不是"少一个进程好维护"，而是三条性质的结构性要求：

1. **只有 A 与"席位级共享"兼容。** 共享的单位是**席位**，不是账号。同一个账号需要同时承载一个付费席位和一个公益席位；B 的账号级归属会让公益借走账号后，付费用户无法由商业执行器服务（除非中途转移归属或代理转发），这与"商业用户到来不打断公益会话、且能用自己账号的空位"直接冲突。
2. **只有 A 能让"一个运行态写入者"成为结构事实。** 一个账号在一个进程里只有一个 `Worker`、一个 `Gate`、一个 cookie 罐；`CheckpointWriter` 的 `claim()` 在同一进程内阻止同一账号被两个 Pool 服务。两个进程、两个状态目录时，文件锁只锁各自的目录，拦不住跨进程双写（`mirror/mirror/cookie_checkpoint.py:42-54`、`mirror/mirror/pool.py:102-104`）。
3. **只有 A 能让"一条准入路径"落地而不制造转移成本。** 两个站都向控制面申请席位；控制面是唯一写 `pool_leases` 和事件日志的地方；镜像只接受控制面签发的票，不自己选号。

**最大的风险：收敛写入者时丢失或覆盖运行态 cookie checkpoint。** 上游只认最新的一份会话 token；DB 里的持久 jar 可能已经落后于 checkpoint（诊断中 `8b78269a` 的三份 token 就是实例）。一旦在切换时选错 checkpoint，付费用户会被上游当成匿名页，且不能靠"回滚容器"恢复——旧 token 已经被轮换掉。缓解必须以"逐账号冻结、候选探针、验活后再放行"的方式做，不能整批重启。

**本次设计新增的三个关键发现**（详见 §4.2）：

- **D. 席位命名空间在单进程下重新冲突。** 两端都用 `pb-<owner_id>` 派生席位，owner_id 来自各自的库；同一个账号同时有商业和公益席位时，`pb-5` 可能是两个人。M3 曾以"每个镜像只服务自己站点的席位"取消前缀；单进程让这个前提失效。
- **E. 公益侧仍有账号/凭据/健康的写入口。** 导入、槽位维护、公益健康循环都还能写本地 `accounts` / `account_credentials` / `account_health`。不关掉它们，"一个账号权威"只是镜像读控制面，账本仍有两份。
- **F. 控制面分配器的"可服务"判断不完整。** `borrowable` 会过滤 `serviceable_on`，但 `reserve` 的非 `preferred` 路径只看 `Candidate.healthy`；且 `_UNHEALTHY` 不含 `absent` / `probe_failed` / `stale_credential`。迁到控制面后可能把探针失败或不在镜像里的号分配出去。

---

## 1. 事实基线

### 1.1 部署与账号

| 项 | 商业 | 公益 | 锚点 |
|---|---|---|---|
| 镜像容器 | `commercial-production-mirror`（60561） | `chatshare-public-production-mirror-1`（60431） | `POOL_UNIFICATION_PLAN.md` §2 |
| 站点容器 | `commercial-production-site`（60563） | `chatshare-public-production-site-1`（60432） | 同上 |
| 镜像 | `chatshare-mirror:p3-unified7-1f99573` | 同一 tag | 用户已核实 |
| 账号权威 | 控制面 `mirror_control`（33 个账号） | 本地 `carpool` 仍是实际选号者；目标态降为只读投影 | 用户已核实；`LEDGER_MERGE_PLAN.md` §1 |
| 镜像 env 差异 | 控制面来源、状态目录、`MIRROR_PUBLIC_BENEFIT` | `MIRROR_PUBLIC_BENEFIT=1`、`/public-state` | `PHASE3_CUTOVER_RUNBOOK.md` §1；`MIRROR_CONVERGENCE.md` §1.1 A2 |
| 席位账本 | `pool_leases`（与公益共用表，`(site, lease_id)` 主键） | 本地 `pb_leases` 仍是运营账 | `pool_store.py`；`LEDGER_MERGE_PLAN.md` M2 |
| 准入 | 订单 → 权益 → 控制面 grant → ticket → `/enter` | 本地池选号 + 向控制面借商业盈余 | `public_web.py:466-509`；`public_directory.py:108-122` |

### 1.2 三条性质的现状判定

| 性质 | 现状 | 证据 | 判定 |
|---|---|---|---|
| 一个账号权威 | 控制面有 33 个账号与凭据；公益镜像仍可先从本地站点取凭据，公益侧还有导入/槽位/健康写入 | `public_web.py:674-691` 先问控制面、失败回落本地；`carpool/accounts.py` 的 `put_credentials_on`；`public_health.py`；`public_slots.py` | **部分成立**：库存搬了，写入口没关 |
| 一个运行态写入者 | 两个镜像进程、两个状态目录，各自为同一账号轮换 session token；商业侧丢失 `__oailb` / `_puid`，上游回匿名页 | `HEALTH_PROBE_DIAGNOSIS.md` §3；`cookie_checkpoint.py:42-54` 的锁只作用于单个 state_dir | **不成立** |
| 一条准入路径 | 公益"本地池优先，借不到再问控制面"；商业走 `commerce._choose_on`；控制面同时有 `allocator.reserve` | `public_web.py:466-509`；`public_benefit.py:157-215`；`commerce.py:164-176`；`allocator.py:116-156` | **不成立**：两条选择实现、两套可服务定义 |

### 1.3 运行态是怎么被写的

这是本设计的关键事实，不只是"cookie 会变"：

1. 控制面 `/internal/account/credentials` 返回持久 jar + session token（`mirror_control/accounts.py:102-180`）。
2. 镜像 `Pool._build()` 用这份 jar 建 `CheckpointJar`，并在 `CheckpointWriter` 里 `claim(account_id)`（`pool.py:305-318`、`cookie_checkpoint.py:57-68`）。
3. Worker 建好后立即 `Gate.prime()`：请求 `/api/auth/session`，上游常同时下发新 cookie，`CheckpointJar.learn()` 把它写回 checkpoint（`upstream.py` 的 `prime`；`cookie_checkpoint.py:189-201`）。
4. 之后的正常请求和探针也会 `learn` 并写回。
5. 因此**"探针"也是运行态写入者**。两个健康循环各自探同一个账号，就是在各自轮换 token，即使没有用户流量也会 split-brain。

推论：单写者不只要约束用户请求，还要约束 `prime`、探针、恢复探针。任何"只读探针"的说法在实现上都不成立，除非它使用独立的 scratch checkpoint。

### 1.4 准入链现状

商业：

```
订单/权益（site/chatshare_site）
  -> 控制面 /v1/reservations 或 /v1/grants/{gid}/entry
  -> commerce._choose_on（候选 = serviceability.eligible，按大类与占用排序）
  -> pb_leases + access_grants + ticket
  -> 镜像 /enter?t=... -> /internal/entry/consume
```

公益：

```
公益本地目录（public_directory.list_on -> public_benefit._eligible_on）
  -> 本地 pb.acquire_on（select_account_on：熟悉账号、近期流量、running、占用）
  -> 本地 pb_leases + 本地 pb_tickets
  -> 镜像 /enter?t=... -> 公益站 /internal/entry/consume
```

借用：

```
目录里"本地不可见"的号
  -> 控制面 /internal/alloc/reserve(preferred=account)
  -> 本地 pb.acquire_on(external_tier=..., lease_id=...)
  -> 本地 pb_tickets
  -> 镜像 /enter -> 公益站 consume
```

两条链的"谁选号""谁发票""谁验证"都不同；共用 `pool_leases` 只解决了容量可见性。

### 1.5 健康链现状

| 侧 | 调度者 | 探测目标 | 分类器 | 覆盖面 |
|---|---|---|---|---|
| 商业 | 控制面 `health_worker.cycle` | `commercial-production-mirror:8899/internal/probe`，头 `x-mirror-internal-key` | `mirror_control/health.py:196-263` | `health.due_on`：status=active 且有凭据，**不按档位过滤** |
| 公益 | 公益站 `public_health.tick` | 公益镜像 `mirror:8899`，头名历史上是 `x-carpool-key` | `carpool/health.py`，含 `bearer` / `hold_api_401` 分支 | `public_breaker.TIERS=('plus','pro')`，Free 不探 |

诊断中的 A/B/C 三类问题就是这条链的三种失败：A 是头名/403 被当成"不可达"，B 是两个探测者都写 checkpoint，C 是分类器对同一探针给出不同标签。

---

## 2. 候选形态与取舍

### 2.1 形态 A：单服务进程、两个入口

一个镜像进程同时服务 `mirror.chatshare.tv` 和 `chat.chatshare.tv`；Host 决定站点；账号池、`Pool`、状态目录、cookie 写入者都只有一份。

请求流程（目标态）：

```
Host = chat.chatshare.tv  -> 站点适配器 public
Host = mirror.chatshare.tv -> 站点适配器 commercial
        |
        v
一个 Pool（每账号一个 Worker / Gate / CheckpointJar）
        |
        +-- 账号/凭据/健康：控制面 mirror_control（唯一权威）
        +-- 准入：控制面 allocator（唯一选号与占座）
        +-- 公益额度/内容：公益站（只读/运营账）
        +-- 商业权益/内容：控制面（现状不变）
```

关键点：一个账号的付费席位和公益席位可以同时存在，因为它们共享同一个 cookie 罐，但有不同的 seat 与可见性策略；这正是"席位级共享"。

### 2.2 形态 B：账号级归属

一个账号同一时间只归一个镜像；公益要借，先把归属从商业镜像转到公益镜像。

它确实能满足"一个权威、一个写者、一条准入"（如果两个站都把选号交给控制面）。但归属粒度是**账号**，共享粒度是**席位**：

- 公益借走账号后，商业镜像不能服务该账号；付费用户到来时，要么等待公益租约结束，要么中途转移归属（需要移动 checkpoint，可能损失会话），要么商业镜像代理到公益镜像（退化成 C）。
- `R=1` 只保证"有座位"，不保证"这个座位能被商业执行器服务"——因为执行器不持有账号。
- 所以 B 要么牺牲付费体验，要么在每个借/还边界做一次有状态迁移。对 30 分钟一轮的公益租约，这个成本不可接受。

B 适合做**迁移期的安全护栏**（归属表 + 凭据端点拒绝非 owner），不适合做终态。

### 2.3 形态 C：代理转发

公益镜像不直连上游，把请求转给持有该账号的商业镜像。

它满足"一个写者"（只有商业镜像写），但：

- 如果公益站仍本地选号，仍是两条准入；如果公益站改为向控制面申请，控制面必须把席位指派给商业镜像，商业镜像必须能服务公益席位——这已经等于 A，公益镜像只是多了一跳。
- 长连接（SSE 发送、WebSocket）、沙箱子域名、文件下载都要穿过代理；任何一跳的超时/缓冲/头部改写都会变成新的故障面。
- 公益站故障会拖累商业镜像的入口；商业镜像故障会让两个站同时不可用。
- 回滚容易（切回直连），但代理层的正确性成本最高。

结论：C 是"用网络跳数换进程合并"，没有消除任何根因；不推荐。

### 2.4 对比表

| 维度 | A 单进程双入口 | B 账号级归属 | C 代理转发 |
|---|---|---|---|
| 性质 1：一个账号权威 | 满足（控制面唯一；需关掉公益写入） | 满足（控制面唯一；需关掉公益写入） | 满足 |
| 性质 2：一个运行态写入者 | 结构性满足（一进程一账号一 Worker） | 满足，但每次借/还都要转移归属 | 满足（商业镜像唯一写者） |
| 性质 3：一条准入路径 | 满足（两站都向控制面申请） | 满足（若两站都向控制面申请） | 不满足；除非公益也走控制面，而那已经是 A |
| 进程/网络改动 | 一个镜像容器、两个 vhost、允许 Host 集合 | 无进程合并；新增归属表与转移协议 | 新增反向代理/转发层，SSE/WS/下载全受影响 |
| 账本改动 | 控制面管容量与席位；公益 `pb_leases` 降为投影 | 同 A，另加归属表 | 同 A 或同 B，另加转发审计 |
| 鉴权改动 | 两个站点适配器（Host -> 控制面来源/密钥/文案） | 较小；主要是凭据端点加 owner 检查 | 大；pass/cookie/Origin/下载签名都要跨跳 |
| 席位号 | 需要一个跨站不冲突的公共席位号（见 D） | 同 A | 同 A |
| 对付费用户影响 | 可控；风险集中在 checkpoint 合并 | 借出账号期间付费用户可能被阻塞 | 延迟/流中断风险，但账号无迁移 |
| 回滚难度 | 中高；状态迁移后回滚有 token 轮换窗口 | 低到中；归属表可回退，checkpoint 仍需搬回 | 低；切回直连即可 |
| 结论 | **推荐** | 仅作迁移护栏 | 不推荐 |

### 2.5 推荐落点：A2

A 有两个边界选择：

- **A1 全账本合并**：把公益的 `pb_owners` / `pb_leases` / `pb_content` / `pb_tasks` 也迁进控制面。终态最整齐，但迁移面大，且会碰公益正在使用的额度/历史数据。
- **A2 账号权威合并**：控制面独占"账号、凭据、健康、容量、席位签发"；公益站继续拥有"额度、内容、历史、运营账"，镜像按站点适配器只读它们。终态仍是一个号池、一个写者、一条准入。

**推荐 A2**。理由：

1. 用户的三个性质只要求账号权威、运行态写者和准入路径，不要求内容账本同库。
2. 公益 `pb_leases` 是运营账（有 `visitor_hash`、额度关联、内容归属），把它搬进控制面会把"钱/额度"与"容量"重新耦合，违背既有边界（`AGENTS.md`：业务站拥有客户与权益事实）。
3. A2 的迁移可以逐站点、逐账号回滚；A1 一旦开始搬内容，回滚就要搬回，窗口更长。

A2 的边界必须写死：

| 数据/职责 | 权威 | 公益站 | 商业站 | 镜像 |
|---|---|---|---|---|
| 账号、purpose、tier、egress、slot 元数据 | 控制面 | 只读投影 | 只读 | 只读（经凭据端点） |
| `account_credentials` / 持久 jar | 控制面 | 不再写 | 不写 | 不写；只拿包 |
| `account_health` / 探针结论 | 控制面 | 只读 | 只读 | 产生观测，不写库 |
| 容量、`pool_leases`、席位签发、事件日志 | 控制面 | 不直接写 | 经控制面 API | 不写 |
| 公益额度 `pb_quota_*`、visitor、内容、历史 | 公益站 | 写 | 不读 | 按 public 适配器读 |
| 商业订单/权益 `site/chatshare_site` | 商业业务站 | 不读 | 写 | 不读 |
| cookie checkpoint / session token 轮换 | **一个镜像进程** | 不写 | 不写 | 唯一写者 |
| 每账号 `SeatBook` / `Usage` / outbox | **一个镜像进程** | 不写 | 不写 | 唯一写者 |

---

## 3. 推荐形态的迁移步骤

**总原则：先合并写入者，再合并准入。**

先合并写入者，是因为 split-brain 是正在发生的故障（付费用户已看到匿名页）；先合并准入，只是把两条选号逻辑合成一条，不能阻止两份 checkpoint 继续分叉。顺序反过来会让"一条准入"把流量送到一个仍在被另一个进程轮换 token 的账号上，故障更隐蔽。

前置：§4 的 P0 全部完成。每一阶段都可独立回滚；回滚点保留到最终验收后 7 天。

### 阶段 P0：止血与护栏（必须先做）

| # | 动作 | 验收判据 | 回滚 |
|---|---|---|---|
| P0.1 | 修 A：公益探针使用 `x-mirror-internal-key`；403 单独记为 `probe_auth_failed`，不再写成"镜像不可达"；部署后用生产头名做一次自检 | 两端各一次真实探针返回 200 且 `probe_stage=complete`；故意用错头名返回 403 并被标成 `probe_auth_failed`；自检失败 1 分钟内心跳变红 | 仅配置/代码回退，无数据影响 |
| P0.2 | 修 C：控制面 `health.classify` 成为唯一分类器；公益分类器的 `bearer` / `hold_api_401` 删除或映射为显式规则；明确 Free 是否探测；分配器的 `_UNHEALTHY` 纳入 `absent` / `probe_failed` / `stale_credential` | 一张探针字段矩阵（page/api/identity/signed_in/bearer/plan）在新旧分类器上产生相同结论，除文档化差异外为 0；生产 Free 账号不再是陈旧 `ok`；分配器在 `absent` / `probe_failed` 时返回 0 候选。P0.4 之前公益循环若仍在跑，必须改用同一分类器，且**不得与商业循环探同一账号** | 分类器开关切回旧实现；只影响标签，不影响已有席位 |
| P0.3 | 加归属护栏：控制面 `runtime_owners(account_id, instance_id, lease_until, heartbeat_at)`；镜像在 `_build` 前 claim；凭据端点拒绝非 owner；探针也走 owner | 用同一账号启动第二个镜像，它的凭据请求返回 409 且不建 Worker；原实例继续服务；释放后可被第二实例 claim；`runtime_owners` 无同账号双 owner | 关掉护栏（字段可空）并重启；无数据迁移 |
| P0.4 | 关公益的账号/凭据/健康写入口：控制面健康 worker 增加**按 owner 路由**，接管全部账号的探测；停 `public_health` 循环；导入/槽位路径改为只读或转发控制面；公益本地 `accounts` / `account_credentials` / `account_health` 进入只读期；凭据端点**不再回落本地包**，控制面不可达时返回 5xx/404。若 owner 路由尚未完成，公益循环只能探 public-owned 账号，且不得与商业循环重叠 | 24 小时审计：公益库对这三张表的写入为 0；镜像服务时加载的凭据版本等于控制面最新；公益 `account_health.max(checked_at)` 不再前进；控制面健康事件覆盖每个 active 账号；非 owner 实例的 `/internal/probe` 被拒绝；凭据端点从未返回本地-only 包 | 重新打开写入口；只读期内无数据丢失 |
| P0.5 | 解决重叠账号：诊断中的 4 个重叠账号逐个冻结，选一份 checkpoint 做 scratch 探针，指定唯一主站点；另一侧的 checkpoint 移出 glob 或归档 | 每个账号只有一个活 checkpoint；owner 探针 `identity=verified`（或明确判死并移出池）；非 owner 不能再建 Worker | 解冻并恢复原归属；归档 checkpoint 不删除，7 天后清理 |

**P0.5 的 checkpoint 选择规则（必须写成 runbook）**：

1. 冻结两侧：owner 表标记 `freezing`，镜像停止新请求，等待在飞流结束（有上限，超时则拒绝新流但不杀已有任务）。
2. 对每个候选（商业 checkpoint、公益 checkpoint、DB jar）在**独立 scratch state 目录**探一次；scratch 也走 `CheckpointJar`，所以探针的写入只落在 scratch，不污染候选。
3. 第一个 `identity_state=verified` 且 `account_id` 与记录一致的候选胜出；都失败则账号不进池，交人工重新登录，不猜。
4. 把胜出文件原子复制到目标 state 根，校验哈希；目标进程 claim 后再做一次生产探针；通过才 `active`。
5. 源侧文件重命名为 `.retired-<ts>` 并移出 `*.json` glob；**绝不保留第二份可被加载的 checkpoint**。

这条规则是"回滚也有成本"的原因：一旦新进程轮换了 token，旧 checkpoint 就过期；回滚必须在"新进程还没有轮换该账号"的窗口内完成，或接受重新登录。验收里必须写这个窗口。

### 阶段 P1：公益执行器换成"站点感知 + 控制面权威"

先升级公益侧（站点 + 执行器，爆炸半径小），商业镜像不动。

| 项 | 内容 |
|---|---|
| 代码 | 站点适配器：Host -> `{control_origin, control_key, public_origin, pass_key, policy}`；`LedgerSync` 按站点取源；`public_benefit` 不再决定进程级行为，改为每请求/每席位元数据 |
| 准入 | 公益目录仍可保留本地"偏好排序"，但每个新席位必须先调控制面 `/internal/alloc/reserve`（`preferred` 传本地选中的账号）；控制面拒绝则公益拒绝；控制面不可达则**新入场 fail-closed**，已有会话继续 |
| 票据 | 公益站不再本地 `pb.issue_on`；改为控制面签发 ticket（可在 `alloc/reserve` 响应里一并返回，或新增 `/internal/entry/issue`）；镜像仍在控制面 consume |
| 凭据 | 公益执行器直连控制面取凭据，不再经公益站代理；回落本地的分支删除 |
| 席位 | 公益新席位使用控制面签发的 `p-<request_id>`，不再派生 `pb-<owner_id>`；本地 `pb_leases` 增加/使用 `seat` 列存这个值 |
| 额度 | 公益额度仍在公益站；控制面租约 TTL 作为硬兜底；公益站必须在额度会话存活期间续租（新增 renew，或 activity 时续） |
| 借用 | 本阶段**暂停跨池借用**（公益只用自己拥有的账号），避免 B 的转移成本；这是短期容量下降，需运营确认 |
| 回滚 | 公益站 `CARPOOL_CONTROL_ALLOC=0` + 旧镜像；本地票据/租约代码保留到 P3 |

验收：

1. 每一个新公益席位在控制面 `pool_leases` 有同 `lease_id`、同 `account_id`、同 `seat` 的行，并有 `seat.reserved` 事件；本地 `pb_tickets` 新增为 0。
2. 控制面明确拒绝（`sold_out` / `unhealthy`）时，公益不落本地租约、不给票。
3. 控制面不可达时，新入场返回可读的拒绝页；已入场的发送不受影响（用真实长会话验证）。
4. 熟悉账号优先仍成立：同一访客释放后再进，若原账号有空位，仍落原账号（用脚本构造）。
5. 45 分钟公益会话在续租正常时不被 TTL 切断；杀掉公益站进程后，控制面 TTL 到期释放席位。
6. 付费侧零回归：商业镜像未换代码，付费 E2E 通过。

### 阶段 P2：商业执行器换成同一份站点感知代码

| 项 | 内容 |
|---|---|
| 代码 | 与 P1 同一镜像 tag；commercial 适配器指向控制面；`pass_key` 按 Host 选择（若两端密钥不同） |
| 验证 | 付费 E2E：进入、列表、发送、文件、研究（按现有 L1/L2/L3）；公共入口 E2E |
| 回滚 | 旧商业镜像 + 旧 env；状态目录不变 |

验收：

1. 付费用户 pass 继续有效（若 pass 密钥相同）；若密钥不同，按站点选择密钥后仍有效。
2. 两种 Host 的请求分别打到正确的控制面来源与文案，不串用；未知 Host 仍 444。
3. 与 P1 同一镜像 tag 运行，付费 L1/L2/L3 与公共入口 E2E 全绿。
4. 商业与公益同时运行时，`runtime_owners` 无同账号双 owner。

### 阶段 P3：合并执行器（一个进程、一个状态根）

| 项 | 内容 |
|---|---|
| 前置 | 跨池借用仍暂停；重叠账号已在 P0.5 解决；两边的 outbox 已排空或可重放 |
| 网络 | 两个 vhost 的 upstream 指向同一个容器端口；Host 允许集合显式包含两个 apex 及其 sandbox/runner 标签；未知 Host 仍 444 |
| 状态 | 建新状态根：复制商业账号的 checkpoint/ledger/usage；复制公益账号的对应文件；`public-transfers.json` 保留；`outbox.json` 不盲目合并（先排空，或按事件去重重放） |
| 启动 | 一个进程、一个 `Pool`、一个 `CheckpointWriter`；控制面 owner 表把所有账号指到该实例；公益健康循环保持关闭，控制面健康 worker 探测这一个镜像 |
| 席位 | 公益继续用 `p-<request>`；商业继续用 `pb-<n>`；同一账号两站席位不冲突 |
| 回滚 | 冻结全部账号 -> 按 P0.5 规则把 checkpoint 搬回旧状态根 -> 启旧容器 -> 恢复 owner；窗口受 token 轮换限制 |

验收：

1. `find <state>/cookie-checkpoints -name '*.json'` 按 `identity.account_id` 去重后无重复；旧状态根只读。
2. 每个账号恰好一个未过期 owner；`runtime_owners` 双 owner 查询为 0。
3. 付费与公益各一次真实浏览器 E2E；同一账号上一付费席位 + 一公益席位并发，互不串历史。
4. 混合压力 30 分钟：无 5xx、无探针 403、无 `AccountAlreadyServed`、429 不高于基线 2 倍。
5. 24 小时无 split-brain：同一账号在两个 state 根都不存在第二份活 checkpoint。
6. 回滚演练一次（在验收环境做，不在生产）：能把一个账号完整搬回旧执行器并恢复发送。

### 阶段 P4：恢复借用与收口

| 项 | 内容 |
|---|---|
| 借用 | 重新开放跨池借用；此时两个站在同一个进程里，公益借商业账号不再需要转移归属，只是同一 `Pool` 里的另一个 seat |
| 目录 | 公益目录改为控制面 `borrowable`/`view` 的投影；本地 `_eligible_on` 不再决定可服务集合，只保留展示与偏好 |
| 清理 | 删除公益本地发票代码、账号/凭据/健康写入代码；`accounts`/`account_credentials`/`account_health` 加只读约束；移除 `MIRROR_PUBLIC_BENEFIT` 进程级开关，改为按席位/账号元数据；下线旧公益镜像容器与旧 state 挂载 |
| 验收 | 一条准入、一个权威、一个写者三项不变量连续 7 天全绿；三层验收全绿；旧镜像不再有流量；`MIRROR_PUBLIC_BENEFIT` 不再影响任何生产行为；日志可按 `site` 维度查询 |

回滚：P4 的代码清理前保留旧镜像与旧状态根 7 天；清理后回滚只能靠镜像 tag 与数据库快照，需在变更单里写明。

---

## 4. 必须解决的前置问题

### 4.1 A/B/C 三类问题的映射

| 诊断类别 | 具体问题 | 为什么阻塞单池 | 放在哪一阶段 | 完成判据 |
|---|---|---|---|---|
| A 探针管道可达性 | 公益发 `x-carpool-key`，统一镜像只认 `x-mirror-internal-key`；403 被记成"镜像不可达"；旧结论被 hold 冻结 | 合并后控制面要成为唯一健康权威；探针不可达就无法证明"这个号现在能不能分配" | P0.1 | 两端真实探针 200；错头名返回 403 且被区分；自检心跳可用 |
| B 凭据/运行态分叉 | 两个镜像各自轮换同一账号的 session token；商业 checkpoint 丢 `__oailb` / `_puid`；DB jar 与两处 checkpoint 三份 token | 这是"一个运行态写入者"的直接反例；不先修，合并准入只会把流量送到分叉账号 | P0.3 + P0.5 + P3 | 每账号一个活 checkpoint、一个 owner；24h 无第二份写入 |
| C 判据统一 | 公益分类器依赖 `bearer`、有 `hold_api_401`、只探 Plus/Pro；控制面分类器没有这些分支；两套"可服务"定义 | 控制面成为健康权威后，分类差异会变成分配差异（该拒的放、该放的拒） | P0.2 | 字段矩阵差异为 0（除文档化项）；Free 有明确口径；分配器与目录用同一 `serviceable` 判据 |

**注意两处源码与诊断的差异**：诊断说"当前镜像的 `Gate.probe` 从不输出 `bearer`"，但当前工作区的 `mirror/mirror/upstream.py:756,849` 会输出 `bearer`（初始 False，带令牌时置 True）；诊断说公益探针发 `x-carpool-key`，但当前工作区的 `carpool/carpool/mirror.py:59-72` 已经同时发送 `x-mirror-internal-key` 和 `x-carpool-key`。这说明**部署版本与工作区源码可能不是同一版**。A/C 的验收必须以部署中的镜像实测为准，不能按源码推断；修复也必须同时覆盖"旧镜像"和"新镜像"两种输入。

### 4.2 本次设计新增的前置问题（D–J）

#### D. 席位命名空间在单进程下重新冲突

- 两端都用 `pb-<owner_id>` 派生席位：公益 `public_benefit.py:41-42`；控制面的公共租约模块 `mirror_control/public_benefit.py:26-31`；商业 `access.py:34-37`。
- `owner_id` 来自各自库的自增；同一个账号同时有商业席位 `pb-5` 和公益席位 `pb-5` 时，`seats.py` 的 `_SEAT_OK` 只校验字符形状（`seats.py:63`），不区分站点；`SeatBook` 按账号 + seat 记账（`pool.py:112-121`），两个乘客会被当成同一个 seat。
- `LEDGER_MERGE_PLAN.md` M3 取消席位前缀的理由是"每个镜像只服务自己站点的席位"；单进程让这个前提失效。这不是旧决策错误，是**前提变化**。

**建议**：公益新席位使用控制面分配器已经返回的 `p-<request_id>`（`pool_store.py:124-156`），不再派生 `pb-<owner>`；商业保留 `pb-<n>`。`binding_id` 可以继续 `b-<owner>`，因为它总是与 seat 成对使用，不单独作为身份。历史公益内容：
- `legacy` / `public_shared` 账号本来就是 `account_wide`（`policy.py:213-216`），换 seat 不影响可见性；
- 借来的商业账号 `public_history=false`，公益本来就不应看到旧内容；
- 因此不需要全量重写历史归属，只需要处理仍然有效的旧 pass（让其自然过期或强制重新入场）。

验收：同一账号上构造商业 `pb-5` 与公益 `p-<request>` 并发，两个 seat 的列表/文件/研究关系互不可见；`(account_id, seat)` 活跃唯一。

#### E. 公益侧仍有账号/凭据/健康的写入口

- `carpool/accounts.py` 的 `put_credentials_on`、`public_st_import`、`chrome_imports`、`public_slots` / `public_slot_worker` 都会写本地账号/槽位/健康。
- 只要这些路径还活着，控制面是"镜像读到的权威"，不是"唯一权威"；一次公益导入就能制造第二份凭据版本，和 B 同类。
- 已知证据：`b5d96623` 在公益本地是 `free`、控制面是 `pro`，目录靠 `register_external_on` 反向对齐（`public_directory.py:26-49`）。

**建议**：P0.4 起把公益 `accounts` / `account_credentials` / `account_health` 设为只读（SQLite trigger 或写入口下线）；导入/槽位维护只走控制面审计路径；本地目录只保留展示名与编号。验收：24h 写入为 0，版本差异为 0。

#### F. 内容/额度/验证的边界必须拆开

- 镜像每请求用 `LedgerSync.authorize` 验 seat（`ledger_sync.py:158-178`）；目前公益镜像是向公益站验，商业是向控制面验。
- 合并后如果只留一个 `control_origin`，公益的内容归属 `pb_content`、任务 `pb_tasks`、额度 `pb_quota_*` 都在公益库；控制面没有这些行，镜像的 `hydrate` / `snapshot_on` 会看不到公益历史。
- 反过来，如果为了省事把公益验证也指向公益站，控制面就不知道这个 seat 是否还有效，容量会漂移。

**建议（A2 的核心）**：
- **控制面验 seat/容量/到期**：`/internal/entry/validate` 只回答"这个 lease/seat/account/binding 还有效吗"。
- **公益站提供额度/活动/内容**：镜像按 public 适配器读 `activity`、`conversations`、任务；它不写公益账。
- 如果一个请求两个来源都要问，先问控制面（硬失效），再问公益站（软额度/内容）；公益站不可达时，已有 seat 可以继续按控制面租约服务，额度停止累加并告警，而不是静默接受。

验收：杀掉公益站后，已有公益 seat 在控制面租约到期前仍能发送；控制面租约到期后立即拒绝；内容列表/文件在公益站正常时可见。

#### G. 公益租约 TTL 与额度时长不一致

- `pool_store.PUBLIC_LEASE_SECONDS = 30 * 60`（`pool_store.py:28`）。
- 公益额度会话可以长于 30 分钟（`public_quota` 的预算量级 30–210 分钟）。
- 公益本地 `pb_leases` 没有 `expires_at`（`LEDGER_INVENTORY.md` §2.1.1），过去靠空闲 sweep + 额度 deadline；控制面租约是硬 TTL。

**建议**：公益站在 `activity` 时续租控制面 lease（新增 renew 或让 activity 带 `extend`），上限等于额度 deadline；公益站崩溃时 30 分钟 TTL 是刻意的 fail-safe。这是产品可见行为，需要拍板（见 §8）。

#### H. 一个进程需要"站点适配器"，不是一个 `public_origin`

- `config.public_origin` 是单值；`route_of` 只接受一个 apex（`app.py:220-258`）。单进程双域名时，另一个域名会被判 `deny`。
- `control_public` / `authorization_entry` 也是单值，决定"回到站点"的链接。
- `pass_key` 由单个 secret 派生（`seats.py:117-125`）；两端若密钥不同，合并后旧 pass 可能全部失效。
- `LedgerSync` 当前每个 Pool 一个（`pool.py:93-95`），只能指向一个 origin。

**建议**：引入 `sites` 配置：Host -> `{control_origin, control_key, public_origin, pass_key, policy}`；`route_of` 用站点集合；`LedgerSync` 按站点取源；`Pool` 仍只有一个。上线前必须核实两端的 pass 密钥是否相同；不同则按 Host 选 key，不能强制统一轮换（会让所有已登录用户掉线）。

#### I. 探针是写入者，不是只读观测

- `Gate.prime` 和 `Gate.probe` 都会 `jar.learn`，可能写 checkpoint。
- 因此健康调度必须与 owner 绑定：非 owner 不得探；同一账号只能有一个健康调度者。
- 合并后公益健康循环必须关闭，控制面 `health_worker` 是唯一调度者；`/internal/probe` 应在非 owner 实例上返回 404/409，而不是去建一个临时 Worker。

验收：对非 owner 实例发 `/internal/probe`，返回拒绝且不产生 checkpoint 写入；控制面健康事件是唯一来源。

#### J. 进程级 `MIRROR_PUBLIC_BENEFIT` 必须降级为请求/账号级

- `settings.public_benefit` 目前在入口、绑定、`account_wide`、`control_door`、任务、CSP 等处使用（`app.py` 多处；`config.py:108,289,311-313`）。
- 单进程双站点时，一个全局布尔无法同时描述两个入口。
- 已有 `policy.for_account(plan, pool_policy)` 的 `public_history` 是按账号的；可以扩展为按请求站点。

**建议**：站点由 Host 决定；每请求的可见性由控制面 validate 返回的 `site` / `pool_policy`（或 pass 中的站点）决定；`account_wide = policy.account_wide or (site == 'public' and policy.public_history)`。进程级 flag 只保留给本地开发，不再用于生产语义。

### 4.3 前置问题的修复顺序

```
P0.1 A  ->  P0.2 C  ->  P0.3 归属护栏  ->  P0.4 关公益写入口  ->  P0.5 重叠账号
   |            |               |                    |
   +------------+---------------+--------------------+--> P1 公益执行器
                                                            |
                                                            v
                                                       P2 商业执行器
                                                            |
                                                            v
                                                       P3 合并执行器
                                                            |
                                                            v
                                                       P4 恢复借用与收口
```

- A 和 C 先做：没有可信健康，就不能判断"这个号能不能分配"。
- 归属护栏先于任何准入合并：否则两个进程仍可能同时服务同一账号。
- 关公益写入口先于 P1：否则公益仍能制造第二份凭据。
- 重叠账号必须在合并状态根之前解决：否则两个 checkpoint 会争同一个文件。
- D/F/G/H/I/J 在 P1/P3 的实现里落地，但接口决策要在 P0 评审时定下。

---

## 5. 不变量与自动检查

### 5.1 不变量

| # | 不变量 | 违反后果 | 自动检查 |
|---|---|---|---|
| I1 | 账号/凭据/健康/egress/槽位元数据只有控制面可写 | 第二份凭据、第二套健康结论、分配错号 | 公益库三张表写入计数为 0；镜像服务时加载的凭据版本等于控制面最新；公益本地投影不得用于服务；SQLite trigger 记录违规写入 |
| I2 | 每个账号同一时刻只有一个运行态 owner；只有 owner 能读/写它的 checkpoint、ledger、usage、outbox | split-brain、token 互踢、用户被匿名 | `runtime_owners` 同账号未过期行数 = 1；`/internal/probe` 非 owner 返回拒绝；每账号 checkpoint 文件去重后 = 1 |
| I3 | 一个状态根只允许一个进程；`outbox.json` / `public-transfers.json` 不跨进程共享 | 读-改-写丢数据 | `.writer.lock` 持有者唯一；部署检查只挂一个可写 state 目录 |
| I4 | 每个新席位都由控制面 `allocator.reserve` 创建，并写 `pool_leases` + `seat.reserved` 事件 | 两条准入、容量漂移、超卖 | P3 之后新产生的每个活跃 lease 有同 `lease_id` 的控制面行与事件（存量商业租约可早于事件日志，单独列出）；本地 `pb_tickets` 新增 = 0；重放 `request_id` 不二次扣减 |
| I5 | `(account_id, seat)` 在活跃租约中全局唯一；seat 与 binding 成对使用 | 两个乘客共用 seat、串历史 | 跨 `pb_leases` / `pool_leases` 的 `(account_id, seat)` 重复查询 = 0 |
| I6 | 单账号 `商业占用 + 公益占用 + 预留` 不超过容量；公益只能借 `C - O - R` | 超卖、上游风控 | 每分钟容量 SQL（见 5.2）；`allocator.view` 与 `commerce.capacity_on` 对同一类给出相同数字 |
| I7 | 同一账号只有一个健康分类器、一个探测调度者；`absent` / `probe_failed` / `stale_credential` 不参与新分配 | 把死号/未知号发出去 | 分类器 fixture 矩阵；生产 Free 有新鲜结论或被明确标为"未覆盖"；分配器候选在未知健康时为空 |
| I8 | 席位可见性由该席位的站点/账号策略决定；商业席位不看公益数据，公益席位不看付费历史 | 跨站越权、隐私事故 | N1–N8 负例套件；同一账号双 seat 的列表/文件/研究关系隔离测试 |
| I9 | 回滚有界：每个阶段有书面反向步骤；旧状态根在切换后只读 | 回滚时二次写入、无法恢复 | 回滚演练；旧 state 挂载为 `:ro`；回滚窗口内 token 未轮换的账号清单 |
| I10 | 每个请求/租约带 `site`、`account_id`、`seat`、`lease_id`、`request_id` | 无法归因、无法对账 | 日志字段检查；抽样请求能还原完整链路 |

### 5.2 自动检查的落地方式

**生产定时检查（每分钟或每 5 分钟，只读）**

1. 容量守恒（**只统计控制面库**；公益本地 `pb_leases` 是投影，不能重复计入）：
   ```sql
   -- 每个 account 的活跃占用之和不得超过 capacity
   SELECT account_id, SUM(n) FROM (
     SELECT account_id, COUNT(*) n FROM pb_leases
      WHERE released_at IS NULL AND expires_at > :now GROUP BY account_id
     UNION ALL
     SELECT account_id, COUNT(*) FROM pool_leases
      WHERE released_at IS NULL AND expires_at > :now GROUP BY account_id
     UNION ALL
     SELECT account_id, COUNT(*) FROM commerce_reservations
      WHERE state = 'reserved' AND reserved_until > :now GROUP BY account_id
   ) GROUP BY account_id
   HAVING SUM(n) > :capacity_of_account;
   ```
   期望 0 行；有行即告警，不自动释放（自动释放可能掩盖超卖）。
2. owner 唯一：
   ```sql
   SELECT account_id, COUNT(*) FROM runtime_owners
    WHERE expires_at > :now GROUP BY account_id HAVING COUNT(*) > 1;
   ```
   期望 0 行。
3. checkpoint 唯一：扫描唯一可写 state 根下 `cookie-checkpoints/*.json`，取 `identity.account_id`；`sort | uniq -d` 必须为空；同时确认旧 state 根没有可写挂载。
4. 健康写入者唯一：公益库 `account_health.max(checked_at)` 在只读期后不再变化；控制面 `account_health_events` 对每个 active 账号在 24h 内有记录；探针 401/403 计数单独告警。
5. 准入对账：公益库的活跃 `pb_leases`（投影）与控制面 `pool_leases` 按 `lease_id`、`account_id`、`seat` 对得上；差集为空。P3 之后新产生的每个 `pool_leases` 有对应 `event_log` 的 `seat.reserved`；存量租约单独列出。
6. 席位冲突：跨表 `(account_id, seat)` 活跃重复查询为 0。
7. 凭据版本：镜像 `/internal/probe` 或专用只读端点回报的 `credential_version` 与控制面 `MAX(version)` 差异超过 TTL+grace 时告警；**不要比较 session token 值**，checkpoint 轮换是正常行为。
8. 镜像探针自检：控制面健康 worker 每轮用生产头名打通一次；失败立即心跳告警，不等到"一片红/一片绿"。

**CI / 发布门禁**

- N1–N8 越权负例。
- 分类器 fixture 矩阵（覆盖 `bearer` 有/无、401、Free、`probe_failed`、`stale_credential`）。
- 分配器候选测试：`absent` / `probe_failed` / `stale_credential` / 无 egress / 无 profile 时必须 0 候选；`preferred` 与非 `preferred` 两条路径使用同一个 `serviceable` 判据。
- 重放测试：同一 `(site, request_id)` 只产生一次占用。
- 站点适配器测试：两个 Host 的请求分别打到正确的控制面来源、pass key、文案；未知 Host 444。
- 部署检查：只有一个镜像容器、一个可写 state 根、两个 vhost 指向同一端口、旧镜像无流量。

**验收/演练**

- 真实浏览器 E2E：付费进入/发送/文件/研究；公益进入/发送/额度/释放；同一账号双 seat 隔离。
- 故障演练：杀公益站、杀控制面、杀非 owner 镜像、重复 ticket、重放 request_id。
- 回滚演练：至少一个账号完整搬回旧执行器并恢复发送。

---

## 6. 风险清单

按"影响面 × 概率"排序。概率是工程判断，不是统计值；依据写在"为什么"列。

| # | 风险 | 影响 | 概率 | 为什么 | 缓解 |
|---|---|---|---|---|---|
| R1 | 收敛 checkpoint 时选错/丢失会话 token，付费用户被上游当匿名 | 高 | 高 | 已有三份 token 的实例；上游只认最新；DB jar 不能兜底 | 逐账号冻结；scratch 探针选候选；验活后再放行；旧文件归档不删；回滚窗口写入 runbook |
| R2 | 迁移/回滚期间再次 split-brain | 高 | 中高 | 两个状态根都还在时，任何一侧启动/探针都会写 | 归属护栏 + 非 owner 拒绝探测；旧 state 只读；每分钟 checkpoint/owner 检查 |
| R3 | 单进程成为两站共同故障域 | 高 | 中 | 一个容器、一个事件循环、一个状态根 | 保留热备容器（无 owner）；先做容量/故障演练；后续按账号分片做 HA（独立变更） |
| R4 | 公益准入仍偷偷回落到本地选号 | 中高 | 中高 | 现有代码有"控制面不可达回落本地"的分支（`control_alloc.py` 文档） | 删除回落代码而不只是关开关；fail-closed；`CARPOOL_CONTROL_ALLOC=0` 告警；CI 断言无本地发票 |
| R5 | 席位号跨站冲突导致串历史 | 高 | 中 | 两端 `pb-<owner>` 同形；单进程让"各自镜像"前提失效 | 公益改用控制面 `p-<request>`；活跃 `(account, seat)` 唯一检查；旧 pass 自然过期/强制重入 |
| R6 | 分配器把 `absent` / `probe_failed` / 无 egress 的号发出去 | 中高 | 中高 | `_UNHEALTHY` 只有 4 个状态；非 preferred 路径不查 `serviceable_on` | P0.2 收紧健康集合；`reserve` 所有候选走同一 `serviceable`；borrowable 与 reserve 一致性测试 |
| R7 | 公益站/控制面单点故障导致新入场不可用 | 中高 | 中 | A2 把 seat 有效性放到控制面；公益额度仍在站点 | 已有会话按控制面租约继续；新入场明确拒绝页；控制面 SQLite 备份/快速重启；不做"账本挂了先放行" |
| R8 | 公益额度/TTL 不一致切断长会话 | 中高 | 中 | 控制面租约 30 分钟；额度可更长 | activity 续租；45 分钟 E2E；站点崩溃时 30 分钟 fail-safe 写入文档 |
| R9 | 公益导入/槽位路径继续写第二份凭据 | 中高 | 中 | 代码路径仍在；只读期靠人守会失守 | SQLite trigger/只读连接；24h 写入审计；控制面审计导入 |
| R10 | 混合付费/公益负载推高上游 429 | 中 | 中 | 同一账号两种流量叠加；容量上限未经混合负载实测 | `R=1`；单账号并发上限；429 闸门；上线前后 24h 对比；先测再加 |
| R11 | 单进程日志/指标丢失站点维度，故障难定位 | 中 | 中高 | 现有日志按账号/seat，站点是隐式的 | 每请求 `site` 维度；按站点/账号/seat 的看板；trace 上下文 |
| R12 | 合并后回滚受 token 轮换限制，无法无损回退 | 中 | 中高 | 新进程 prime/探针会轮换 token | 回滚窗口写入 runbook；回滚前冻结；保留 DB jar 与归档 checkpoint；必要时重新登录 |
| R13 | pass 密钥不同导致合并后已登录用户掉线 | 中 | 中 | 两端部署独立，密钥未必相同 | 上线前核实；不同则按 Host 选 key；禁止"统一轮换"式硬切 |
| R14 | 公益内容/任务账本不在控制面，镜像 hydrate 丢归属 | 中 | 中 | 公益 `pb_content`/`pb_tasks` 留在本地；`LedgerSync` 单 origin | A2 按站点取源；public 适配器读公益；不把公益内容伪装成控制面内容 |

### R1 的详细缓解（最高优先级）

1. 先做只读盘点：每个账号在两个 state 根各有哪些 checkpoint、版本、mtime、cookie 数；只记录元数据，不输出值。
2. 对每个账号建"候选集"：商业 checkpoint、公益 checkpoint、DB jar；各自复制到独立 scratch。
3. scratch 里串行探针；记录 `identity_state`、`tier_state`、`probe_stage`、`credential_version`、cookie 数；不把 scratch 结果写回候选。
4. 只接受"`identity=verified` 且 account_id 一致"的候选；否则账号标 `needs_login`，不进入分配。
5. 胜出文件原子复制到目标，校验 sha256；目标进程 claim 后做一次生产探针；`verified` 才解除冻结。
6. 失败账号单独列表，人工重新登录；不把"商业侧不可用但公益侧可用"当成"可以复制"——复制会制造第三份写入。
7. 每批账号数量小（建议个位数），批间观察；任何一批失败只回滚该批。

### R2 的详细缓解

- 归属护栏必须是**控制面拒绝凭据**，不是"镜像自觉"；镜像拿不到凭据就不会建 Worker。
- 旧实例在切走后不得再探针；探针入口检查 owner。
- 旧 state 根切后挂载为只读；如果必须保留写入能力用于回滚，则先停旧容器，再解冻。
- 监控"同一账号两份 checkpoint"、"同一账号两个 owner"、"旧 state 文件 mtime 在切后变化"三条信号。

---

## 7. 明确不做什么

1. **不迁移钱、订单、权益**：`site/chatshare_site` 的 `orders` / `entitlements` 继续是商业业务站的权威；单池只统一容量与账号。
2. **不改公益额度产品规则**：30 分钟单次、5 小时/7 天额度、排队与登录规则保持不变；本设计只改变"席位从哪里来"。
3. **不做超分**：`k ≡ 1`；空多少席就分配多少，`R=1` 继续成立；不实现放大因子。
4. **不重编商业席位号**：商业继续 `pb-<n>`；只让公益新席位改用控制面 `p-<request>`，避免影响已发出的商业 pass。
5. **不把公益 `pb_leases` 运营账并入控制面**（A2 边界）；它保留为投影/运营账，但不能创建控制面不存在的席位。
6. **不长期双写**：双写只是迁移工具，必须有截止时间；终态只有一个写者。
7. **不移植品牌/入口页/错误页差异**：两个站点各保留自己的文案与视觉；单进程只负责路由与策略。
8. **不启用已决定不做的功能**：breaker signals、公益 pass 续期/入场文档记账、资料库下载重定向、标题写回，不在本次范围。注意本设计的"控制面租约 activity 续租"是容量租约续期，不是已否决的 pass 续期，两者不要混为一谈。
9. **不改上游风控、出口、指纹策略**：同一账号仍走同一 egress；不因合并号池而放松或收紧指纹。
10. **不引入新的消息队列/微服务/外部依赖**：控制面仍是 SQLite；不为了"单池"新增 Redis/Kafka/K8s。
11. **不做多地域/自动扩缩容**：HA 是后续独立设计；本次只做到"一个执行器 + 可回滚的热备"，前置是 owner 表。
12. **不删除历史数据/旧镜像**：旧容器、旧镜像 tag、旧 state 根保留到验收后 7 天；清理必须单独变更。
13. **不做"控制面挂了先放行"**：新入场 fail-closed；已有会话按租约继续。放行等于制造第二条准入。

---

## 8. 待拍板问题

| # | 问题 | 建议 | 影响 |
|---|---|---|---|
| Q1 | 公益控制面租约 TTL 与额度时长 | 30 分钟 TTL + activity 续租；站点崩溃时 30 分钟 fail-safe | 长会话体验 vs 崩溃后占座时长 |
| Q2 | 控制面不可达时公益新入场 | fail-closed；已有会话继续 | 公益可用性 vs 一条准入 |
| Q3 | 公益席位号 | 用控制面 `p-<request>`，不再派生 `pb-<owner>` | 旧 pass 过渡；历史内容在 account-wide 账号上不受影响 |
| Q4 | 过渡期是否暂停跨池借用 | 暂停，直到单执行器合并完成 | 公益短期容量下降；避免 B 的转移成本 |
| Q5 | Free 账号是否纳入健康探测 | 纳入（控制面 `due_on` 已经无档位过滤）；至少不能显示陈旧 `ok` | 免费号可服务性更准确；探测成本略增 |
| Q6 | 商业 `_choose_on` 是否并入 `allocator` | 先保留但用影子比对钉住一致性；稳定后再并 | 一条路径的"实现唯一" vs 改动付费链路的风险 |
| Q7 | 单进程还是"单逻辑服务、多执行器分片" | 先单进程；HA 用账号分片，作为独立变更 | 故障域 vs 实现复杂度 |
| Q8 | pass 密钥是否两端一致 | 先核实；不同则按 Host 选 key，不做统一轮换 | 已登录用户是否掉线 |
| Q9 | 公益目录是否完全由控制面 `borrowable` 生成 | 是；本地只保留显示名与偏好排序 | 目录口径唯一；本地运营自由度下降 |

---

## 附录：证据索引

### 文档

- `docs/architecture/HEALTH_PROBE_DIAGNOSIS.md`：A/B/C 三类问题、四账号对照、checkpoint 分叉表、§8 修复建议。
- `docs/architecture/POOL_UNIFICATION_FINAL.md`：容量模型、R=1、I1–I8、迁移原则。
- `docs/architecture/LEDGER_MERGE_PLAN.md`：M1/M2/M3 现状、`pool_leases`、M3 取消席位前缀的前提。
- `docs/architecture/PHASE3_EVIDENCE.md`：同一镜像、两站切换、`account_wide` 回归。
- `docs/architecture/MIRROR_CONVERGENCE.md`：`public_benefit` vs `managed_sessions`、`account_wide`、`carpool_*` / `control_*` 差异。
- `docs/architecture/LEDGER_INVENTORY.md`：账号/凭据/健康/席位/内容表的写者与生命周期。

### 代码锚点

| 主题 | 位置 |
|---|---|
| checkpoint 单目录锁 | `mirror/mirror/cookie_checkpoint.py:42-68` |
| Pool 建 Worker / 选 checkpoint | `mirror/mirror/pool.py:102-104`、`285-343` |
| 凭据 TTL / 404 下线 | `mirror/mirror/accounts.py:165-195` |
| 镜像探针字段（含 `bearer`、`credential_version`） | `mirror/mirror/upstream.py:725-770`、`849` |
| 控制面凭据端点 | `mirror/control/mirror_control/accounts.py:102-180` |
| 控制面内部路由 | `mirror/control/mirror_control/web.py:246-360` |
| 控制面分类器 | `mirror/control/mirror_control/health.py:196-263` |
| 控制面健康调度 | `mirror/control/mirror_control/health_worker.py:10-33` |
| 分配器 | `mirror/control/mirror_control/allocator.py:116-156` |
| `pool_leases` / 可服务过滤 | `mirror/control/mirror_control/pool_store.py:28-156` |
| 商业占用含公益 | `mirror/control/mirror_control/commerce.py:62-80` |
| 商业选择 | `mirror/control/mirror_control/commerce.py:133-176` |
| 服务能力 vs 可销售 | `mirror/control/mirror_control/serviceability.py:52-132` |
| 公益本地选号 | `carpool/carpool/public_benefit.py:66-126`、`157-215` |
| 公益目录/借用 | `carpool/carpool/public_directory.py:108-122` |
| 公益进入与借用 | `carpool/carpool/public_web.py:466-509` |
| 公益凭据回落 | `carpool/carpool/public_web.py:674-691` |
| 公益健康循环 | `carpool/carpool/public_health.py:46-90` |
| 公益熔断档位 | `carpool/carpool/public_breaker.py:62-64` |
| 公益探针客户端（双头名） | `carpool/carpool/mirror.py:59-72` |
| 镜像只认 `x-mirror-internal-key` | `mirror/mirror/app.py:3276-3280` |
| seat/pass 形状 | `mirror/mirror/seats.py:63-75`、`117-180` |
| 商业 owner/seat 派生 | `mirror/control/mirror_control/access.py:34-37`、`public_benefit.py:26-31` |
| 公益 owner/seat 派生 | `carpool/carpool/public_benefit.py:41-42` |
| 控制面校验 | `mirror/mirror/ledger_sync.py:158-178` |
| 站点 flag 使用 | `mirror/mirror/app.py:1395`、`1462-1465`、`1609`、`1751`；`config.py:108,289,311-313` |
| 单值 origin/Host 路由 | `mirror/mirror/config.py:159,173`；`mirror/mirror/app.py:220-258` |

### 未确认项（必须在上线前用生产只读证据补齐）

1. 生产公益探针实际发送的头名，以及部署镜像是否已包含 `carpool/mirror.py:59-72` 的双头名修复。
2. 生产镜像是否输出 `bearer`；诊断与工作区源码不一致。
3. 两端 pass 签名密钥是否相同；若不同，合并后旧 pass 是否仍有有效路径。
4. 33 个账号中能在两侧同时拿到 checkpoint 的准确集合；诊断只列了 4 个样本。
5. 公益 `pb_content` / `pb_tasks` 的行数、活跃租约数与迁移成本；A2 不迁移它们，但必须确认镜像按站点读源不会丢归属。
6. 公益站当前 `CARPOOL_CONTROL_ALLOC` 的真实值；M2 文档说已开，但任务描述说仍本地优先。
