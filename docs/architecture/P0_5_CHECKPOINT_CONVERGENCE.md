# P0.5 重叠账号 checkpoint 收敛 Runbook

状态：已实施（2026-11-21）。规则来自
`docs/architecture/SINGLE_POOL_DESIGN.md` P0.5 节，本文件是它的可执行版本与
本次执行记录。

## 1. 问题与判据

同一账号在两个镜像状态根各有一份 `cookie-checkpoint`，各自轮换
session-token，上游只认最新一份（split-brain）。P0.5 的目标是每个账号只剩
**一个可被加载的 checkpoint**、**一个运行态写者**。

验收判据：

1. 两个状态根里按 `identity.account_id` 去重后，`*.json` 可加载文件恰好 1 份。
2. owner 探针 `identity_state=verified`（免费号 `tier_state=not_paid` 是正常
   结论；付费号才要求 `tier_state=verified`）。
3. 控制面 `runtime_owners` 该账号最多一个未过期 owner，无同账号双 owner。
4. 归档文件只改名、不删除；`*.json` glob 不再命中它们。

失败时的出口：候选全部探针失败 -> 账号不进池，交人工重新登录，不猜；
任一步骤失败 -> 停在该账号，回滚后不继续下一个。

## 2. 工具

路径：`mirror/tools/p0_5_converge.py`（不修改运行时代码）。

部署与调用（在 OVH 宿主上以 root 运行；工具内部调用 `sudo -n docker`）：

```bash
sudo python3 /tmp/p05/p0_5_converge.py inventory [ACCOUNT] [--json]
sudo python3 /tmp/p05/p0_5_converge.py scratch-probe ACCOUNT \
     [--candidate both|commercial|public|db] [--file /host/path/to/checkpoint.json]
sudo python3 /tmp/p05/p0_5_converge.py converge ACCOUNT [--apply] \
     [--from-stage PATH]
sudo python3 /tmp/p05/p0_5_converge.py verify ACCOUNT [--probe]
```

环境变量可覆盖路径（`P05_*`），默认值：

| 项 | 默认 |
|---|---|
| 商业状态根 | `/opt/chatshare-commercial-production/state` |
| 公益状态根 | `/home/ubuntu/chatshare-public-benefit/production/mirror-state` |
| 控制面库 | `<商业状态根>/mirror.sqlite3` |
| 公益站库（仅安全检查） | `/home/ubuntu/chatshare-public-benefit/production/site-state/public.sqlite3` |
| 商业镜像容器 | `commercial-production-mirror`（内部 `/state`） |
| 公益镜像容器 | `chatshare-public-production-mirror-1`（内部 `/public-state`） |
| 控制面容器 | `commercial-production-control` |

工具**绝不输出** cookie、token、密钥；只打印截断哈希、cookie 数量、版本和
时间。

## 3. 执行步骤

### 3.1 只读盘点（`inventory`）

读取两个状态根的 `*.json`（跳过 `.retired-*`、`.p05-*`），输出账号 id、
文件名、凭据版本、mtime、cookie 数、session-token 截断哈希。不加载、不写入。

### 3.2 Scratch 探针（`scratch-probe`）

同一侧可能存在多个历史版本文件，**候选按 mtime 选，不按版本号**：活跃写者
写的是它当前加载的那份；版本号更大的历史文件可能已经不再被当前凭据版本加载
（7106 的公益侧就有 ver1 当前文件与 ver2 旧文件并存的情况）。需要指定具体
文件时用 `--file`。

对每个候选（商业 checkpoint、公益 checkpoint、控制面 DB jar）在容器内
`/tmp/p05-scratch/<account>/<label>-<ts>/cookie-checkpoints/` 建立独立状态：

1. 把候选 cookie 写成 scratch checkpoint（文件名按
   `sha256({account_id, version, origin})` 计算，与生产一致）。
2. 用真实 `CheckpointWriter`/`CheckpointJar` + `Gate.probe()` 探一次；token
   刷新带来的 Set-Cookie 只写回 scratch。
3. 记录 `identity_state` / `tier_state` / `probe_stage` /
   `credential_version` / `page` / `api` / `plan_type` / 入口 `bearer`。
4. **不修改候选文件。**

胜出规则：第一个 `identity_state=verified` 且账号 id 一致的候选；顺序为商业
checkpoint -> 公益 checkpoint -> 控制面 DB jar。全部失败则账号不进池。

注意：探针本身可能让上游轮换 session-token。因此 converge 安装的是
**探针之后的 scratch 状态**，而不是探针前的候选文件；否则会装回一份已过期
凭据。这是 P0.5 所说“回滚也有成本”的窗口。

### 3.3 收敛（`converge --apply`）

前置只读检查（任一不满足就只报告、不写）：

| 检查 | 判据 | 不满足 |
|---|---|---|
| 控制面席位 | `pb_leases` 未释放且未过期 = 0，且 `pool_leases` 未释放且未过期 = 0 | 报告 `in_use_control_leases`，不执行 |
| 公益站席位 | 公益站 `pb_leases` 未释放且 `activity_at` 在 45 分钟会话 TTL 内 = 0 | 报告 `in_use_public_lease`，不执行 |
| 公益侧活写者 | 公益 checkpoint 最新 mtime 距今 >= `P05_LIVE_WRITER_SECONDS`（默认 900s） | 报告 `public_live_writer`，不执行 |
| 候选存在 | 至少一个可加载 checkpoint | 报告 `no_candidate_checkpoints` |

执行顺序：

1. **冻结**：在一个事务里原子接管 `runtime_owners`（必要时删除健康探针留下的
   活跃 owner），写入 `state='freezing'`，TTL 默认 600s。等待
   `P05_FREEZE_WAIT_SECONDS`（默认 10s），让在飞探针结束、让旧实例心跳失配后
   丢掉 Worker。
2. **探针**：三个候选各自 scratch 探针；verified 的候选把探针后的 scratch
   checkpoint 复制到该侧状态根下 `.p05-stage-*`（无 `.json`，不可加载）。
3. **安装**：把胜出 stage 原子写入**商业状态根**（控制面健康 worker 只路由到
   商业镜像，所以商业是唯一目标写者）。已存在的同 key 文件先改名为
   `.p05bak-<ts>`，再 `os.replace`，最后校验 SHA-256。安装前断言
   `identity.version == 控制面 account_credentials MAX(version)`；不一致会
   装成孤儿并被探针绕过，直接失败。
4. **退役**：两个状态根里该账号其余 `*.json` 全部改名为
   `<stem>.retired-<ts>`（无 `.json` 后缀，移出 glob）。不删除。
5. **单份校验**：安装后、生产探针前，`*.json` 恰好 1 份且等于目标文件。
6. **释放 + 生产探针**：释放冻结，等待 `P05_RELEASE_SETTLE_SECONDS`
   （默认 15s，跨过镜像 `OWNER_BLOCKED_SECONDS=10` 的 409 缓存），调用商业镜像
   `/internal/probe`。`identity_state=verified` 才算成功；否则回滚。
7. **后置校验**：`runtime_owners` 恰好 1 个未过期 owner；两个状态根
   `*.json` 恰好 1 份。

### 3.4 恢复路径（`--from-stage`）

如果生产探针因“释放冻结太早”返回 `{"state":"absent"}`，工具会回滚，但探针
可能已经轮换了上游 token。此时最新有效状态在回滚生成的 `.failed-<ts>` 文件
里（无 `.json`，不可加载）。用：

```bash
sudo python3 /tmp/p05/p0_5_converge.py converge ACCOUNT --apply \
     --from-stage <商业状态根>/cookie-checkpoints/<name>.failed-<ts>
```

它会重新做前置检查、冻结、安装该新鲜状态、退役其余文件、释放并重试生产
探针（默认最多 4 次、间隔 10s）。本次 `0851f4f7` 就是这样完成的。

## 4. 回滚

工具维护内存 journal（安装目标、备份、退役映射），失败时：

1. 已安装的目标改名为 `.failed-<ts>`（保留，不删）。
2. `.p05bak-<ts>` 恢复为原目标文件。
3. `.retired-<ts>` 恢复为原文件名。
4. 释放冻结（若仍持有）。

**成本**：一旦生产探针或 scratch 探针触发了 token 轮换，旧 checkpoint 已经
过期；回滚只能在“新进程尚未轮换该账号”的窗口内恢复原归属，否则必须使用
`.failed` 里的新鲜状态完成收敛，或人工重新登录。人工操作前先看
`.failed` / `.p05bak` / `.retired` 的 mtime 与 session 截断哈希，不要删除。

## 5. 本次执行记录（2026-11-21 UTC）

### 5.1 Inventory 事实表（脱敏）

session 列是 session-token cookie 的合并截断哈希；不包含任何值。

| 账号 | 侧 | 文件 | 版本 | mtime (UTC) | cookies | session_sha12 | 状态 |
|---|---|---|---|---|---|---|---|
| 8b78269a | commercial | d35f97b3aab5 | 1 | 06:59:14 | 15 | 3053cdb0a458 | 死（探针 anonymous） |
| 8b78269a | public | d35f97b3aab5 | 1 | 07:04:17 | 98 | ced95fa3aa9f | **在用**（公益活跃席位，未探针） |
| 0851f4f7 | commercial | 30372e06801c | 1 | 06:58:07 | 11 | 21a6a5c3c4fa | 死 |
| 0851f4f7 | public | 30372e06801c | 1 | 05:25:41 | 48 | 438d28f10066 | **有效（胜出）** |
| 71061c8a | commercial | 40db692cb128 | 1 | 07:05:18 | 13 | 1b2c080a545f | 死（API 401） |
| 71061c8a | public | ff1daff01e01 | 2 | 11-20 12:40 | 55 | d36481a0d5d1 | 旧版本，非当前 key |
| 71061c8a | public | 40db692cb128 | 1 | 07:05:58 | 17 | 0c4da00b2462 | 公共健康循环持续写入（未探针） |
| 34089f9c | commercial | 5471de160324 | 25 | 06:52:19 | 16 | 32b695e999c4 | 在用（5 个活跃席位） |
| 34089f9c | commercial | 旧版本 19–24 | 19–24 | 11-19~11-20 | 16–18 | — | 非当前 key |
| 34089f9c | public | 5471de160324 | 25 | 05:30:29 | 14 | 72a53dc243b3 | 旧 |
| 34089f9c | public | 旧版本 3–16 | 3–16 | 10-20~10-27 | 16–24 | — | 非当前 key |

### 5.2 Scratch 探针结果

| 账号 | 候选 | identity_state | tier_state | probe_stage | 结论 |
|---|---|---|---|---|---|
| 0851f4f7 | 商业 checkpoint | anonymous | account_missing | complete | 死 |
| 0851f4f7 | 公益 checkpoint | **verified** | not_paid (free) | complete | 胜出 |
| 0851f4f7 | 控制面 DB jar | anonymous | account_missing | complete | 死 |
| 8b78269a | 商业 checkpoint | anonymous | account_missing | complete | 死 |
| 8b78269a | 控制面 DB jar | anonymous | account_missing | complete | 死 |
| 8b78269a | 公益 checkpoint | — | — | — | **未探针（公益席位在用，避免轮换 token）** |
| 71061c8a | 商业 checkpoint | identity_missing | unverified | complete, api 401 | 死 |
| 71061c8a | 控制面 DB jar | identity_missing | unverified | complete, api 401 | 死 |
| 71061c8a | 公益 checkpoint ver1（当前写者使用） | anonymous | account_missing | complete | 死 |
| 71061c8a | 公益 checkpoint ver2（旧文件） | identity_missing | unverified | complete, api 401 | 死 |

### 5.3 收敛结果

| 账号 | 结果 | 原因 / 证据 |
|---|---|---|
| 0851f4f7-aaa3-45c9-bcb9-486c330093b2 | **已收敛** | 公益 checkpoint 胜出；安装到商业状态根；公益文件改为 `.retired-20261121T071208Z`；生产探针 `identity_state=verified`, `probe_stage=complete`, `instance_id=cebf4a4c60bd08e9`；`*.json` 恰好 1 份；`runtime_owners` 恰好 1 行 |
| 8b78269a-b0b8-4b42-8d8f-13d2e1318c3e | 未执行 | 控制面席位 0，但公益站有 1 个未释放、6 分钟内有活动的席位（seat pb-21524）；有效 token 在公益侧，收敛会打断在用户 |
| 71061c8a-62b1-4384-9d34-ba154006e62e | **判死并移出公益分配** | 零席位；先暂停公益站本地账号状态以停掉公共健康循环的写入，再探全部候选：商业 checkpoint、控制面 DB jar、公益 ver1、公益 ver2 全部失败（API 401 / anonymous / identity_missing）。按 P0.5 规则 3，不进池，交人工重新登录，不猜 |
| 34089f9c-03c4-4ee7-ae21-d14f287c0692 | 未执行 | 控制面 `pb_leases` 5 个未释放且未过期；`runtime_owners` 活跃 owner；已有在用席位 |

### 5.4 收敛后验证（0851f4f7）

- 可加载 checkpoint：`/opt/chatshare-commercial-production/state/cookie-checkpoints/30372e...json`，版本 1，48 cookies。session 截断哈希随 owner 的正常探针轮换：安装时 `2a03d18cd693` -> 生产探针后 `8d39430cc1e5` -> 后续 verify/健康探针又轮换（观察到的下一值为 `ffcf6d68f752`）。轮换本身是所有权生效的证据；文件始终只有这一份。
- 公益侧：只剩 `30372e...retired-20261121T071208Z`（无 `.json`），未复活。
- owner 探针：`identity_state=verified`，`page=200`，`api=200`，`plan_type=free`，`credential_version=1`，`instance_id=cebf4a4c60bd08e9`。
- `runtime_owners`：1 行，`instance_id=cebf4a4c60bd08e9`，无同账号重复。
- 归档不动：`.failed-20261121T070937Z`（探针后的新鲜状态）、
  `.p05bak-20261121T070937Z`（原商业旧状态）、
  `.retired-20261121T071208Z`（原公益状态）都保留，均不可被 `*.json` 加载。

### 5.5 源侧不再建 Worker（0851f4f7）

P0.4 尚未关闭公益写入口：公益站的 `/internal/account/credentials` 会优先向
商业控制面取包（`control_alloc.credentials`，不带 `instance_id`），因此只改
公益镜像状态根不够，公益侧仍可能凭控制面包重新建 Worker 并写出第二份
checkpoint。

本次做了两件事：

1. **控制面健康状态**：收敛后 owner 探针为 `identity_state=verified,
   tier_state=not_paid`（免费号）。控制面分类器把 `not_paid` 归为
   `api_mismatch`，而分配器 `_UNHEALTHY` 包含 `api_mismatch`；因此该号不会被
   公益分配器选中。这是现有分类器的行为，不是本次新增逻辑。
2. **公益站本地账号状态**：把公益库 `accounts.status` 从 `active` 改为
   `paused`（`revision` 2 -> 3）。公益健康循环的 `due_on` 过滤
   `status='active'`，本地凭据端点也只答 active 的号，因此公益侧不再主动探测
   或本地发凭据。备份：`/tmp/p05/public-0851-before.json`（只含
   account_id/status/purpose/tier/revision）。

回滚（仅在需要把 0851 还给公益侧时执行；先确认商业侧已释放）：

```sql
-- 公益库 /public-state/public.sqlite3
UPDATE accounts SET status='active', revision=revision+1
 WHERE account_id='0851f4f7-aaa3-45c9-bcb9-486c330093b2';
```

注意：控制面的 0851 仍是 `active`，商业镜像是它的唯一目标写者；不要把它在
控制面改成 paused，否则商业侧也拿不到凭据。

`71061c8a` 也做了同样的公益本地暂停（备份
`/tmp/p05/public-7106-before.json`，`revision` 5 -> 6），目的只是停掉公共健康
循环对死 checkpoint 的持续写入，以便做一次完整的候选探针。四个候选全部失败
后，按规则 3 判死、不进池；本地保持 `paused`，避免死号继续被分配。它**没有**
执行 `converge --apply`，两个状态根里的旧 checkpoint 仍在原位（都不可用）。

**残余风险（P0.4/P1 必须关闭）**：公益站的
`/internal/account/credentials` 仍会在不带 `instance_id` 的情况下向控制面取包
（`control_alloc.credentials`）。只要控制面账号是 `active`，一次**显式**的
凭据请求仍可能让公益镜像建 Worker。本次切断的是自动路径：公益健康循环按本地
`status='active'` 选人（已 paused），控制面分配器按 `healthy` 过滤
（0851/7106 都是 `api_mismatch` 或 `session_dead`）。P0.4/P1 把凭据路径改成
owner 路由后，这条残余路径才会真正关闭。

**是否有账号在收敛后探针失败**：有，且只发生在 `0851f4f7` 的第一次执行。
释放冻结后立即探测，镜像仍处于 10 秒 `OWNER_BLOCKED` 窗口，返回
`{"state":"absent"}`；工具按规则回滚，没有留下半收敛状态。随后用
`--from-stage` 安装探针后的新鲜状态并重试成功。该次失败没有留下第二份可加载
checkpoint，也没有把死号写回池子。

## 6. 未完成清单

1. **8b78269a**：等公益席位释放（`released_at` 非空或活动超过 45 分钟）后重跑
   `scratch-probe` + `converge`。当前不要动公益 checkpoint；它的有效 token 在
   公益侧，商业侧和 DB jar 已判 anonymous。
2. **71061c8a**：已判死并移出公益分配（本地 `paused`）。需要人工重新登录后
   导入新凭据；重新登录会生成新的 credential version，旧 checkpoint 不会再
   被当前版本加载。不要在此基础上猜 token。
3. **34089f9c**：等 5 个 `pb_leases` 释放/过期后重跑；它还有 7 份商业旧版本和
   13 份公益旧版本 checkpoint，收敛时会被一并改为 `.retired-*`（不删除）。
4. **24h 观察**：`8b/0851/7106/34089` 在两个状态根都不应出现第二份可加载
   checkpoint。0851 目前满足；8b/34089 在收敛前本来就有两份，7106 已判死但
   旧文件仍在，观察项顺延到各自收敛/重新登录之后。
5. **P0.4 依赖**：公益侧活写者是 P0.5 无法冻结的根因。在 P0.4 完成前，任何
   公益侧 mtime 在 900s 内的账号都只报告、不收敛；本次 7106 是先暂停公益本地
   账号状态停掉写者后才做的完整探针。
6. **0851 的可用性**：owner 探针是 `identity=verified`，但控制面分类器对
   `tier_state=not_paid` 给出 `api_mismatch`，公益分配器据此排除它。若希望
   免费号继续在公益侧分配，需要 P0.2 的分类器决定（Free 是否算健康），不属于
   P0.5 的 checkpoint 收敛范围。
