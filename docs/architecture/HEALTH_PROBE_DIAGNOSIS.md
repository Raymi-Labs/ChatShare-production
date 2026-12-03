# 健康探针分叉诊断：同一账号，控制面判死、公益站判活

- 诊断时间：2026-11-21 05:20–05:40Z
- 范围：OVH 生产两套栈（商业 / 公益），只读
- 方法：SQLite `mode=ro` 读元数据；两路 `POST /internal/probe` 只读探针；读容器内已部署代码
- 未做：任何写入、重启、配置修改、凭据值输出。文中所有凭据只出现 version / created_at / originator / 长度 / 截断哈希。

## 0. 先纠正一个前提

三张凭据表里的 `session_token` 长度都是 0（71061c8a 商业侧 4803 除外），但这不代表"没有会话"。三个号的会话 cookie 都在 `account_credentials.jar` 里的 `__Secure-next-auth.session-token.0/.1`，探针实际用的也是 jar。用 `length(session_token)=0` 判断"凭据已死"会误导。真正需要比较的是 **每个镜像各自持有的运行时 cookie checkpoint**，见第 3 节。

## 1. 结论（每账号一行）

| 账号 | 类型 | 结论 | 锚点 |
|---|---|---|---|
| 8b78269a (plus) | **B（运行态凭据分叉）** | 两边持久凭据完全相同（v1 / 2026-10-20 13:40:36Z / jar 哈希相同），但两个镜像各自把 cookie checkpoint 轮换成了不同的 session-token：商业侧只剩 15 个 cookie 且丢了 `__oailb`/`_puid`，上游回匿名页；公益侧 96 个 cookie，上游回登录页。与网络、出口无关（两边出口 IP 都等于建档值）。 | 商业探针 `signed_in=false / identity=anonymous`；公益探针 `signed_in=true / identity=verified / plus`；checkpoint cookie 数 15 vs 96；session-token.0 截断哈希 `59e5ab82b8ff` vs `28b5d455a143`。 |
| 0851f4f7 (free) | **B + C** | 同 8b78269a：持久凭据相同，checkpoint 已分叉（商业 11 个 cookie / 匿名，公益 48 个 / 登录）。另外，公益 health 行里的 `ok` 是 **2026-10-31 17:36:04Z 的陈旧值**：公益健康循环只探 Plus/Pro，Free 账号从来不复探；按当前公益分类器，同样的探针结果会判 `probe_failed`（缺 `bearer` 字段），不是 `ok`。 | 商业 `identity=anonymous`；公益 `identity=verified / tier=not_paid`；公益 `checked_at=10-31`；`public_breaker.TIERS=('plus','pro')`、`public_health.tick(... tiers=...)`。 |
| 71061c8a (plus) | **B + C（公益侧另受 A 影响）** | 持久凭据真的分叉且方向相反：商业 v1（2026-11-21 02:33:18Z）比公益 v2（2026-11-15 03:47:41Z）新；商业拿到"登录页 + API 401"，公益拿到"匿名页 + API 200"。公益 `hold_api_401` 会把 `api_mismatch/401` 改写成 `session_dead`，商业没有这条规则，所以标签不同。公益该结论还是冻结值：11-20 12:40 之后所有公益健康探针都 403，未再更新。 | 商业探针 `page=200/api=401/signed_in=true/identity_missing`；公益探针 `page=200/api=200/signed_in=false/anonymous`；公益 `account_health_events` 最后一条 `11-20 12:40:15Z`；公益站点日志 04:57Z 起持续 `镜像拒绝了探活 71061c8a: 403`。 |
| 34089f9c (plus，工单新增) | **D（健康覆盖缺口 / 查询口径）** | 商业探针判 `verified`（plus），公益探针同样 `verified`。工单里"`/backend-api/me` 匿名、conversations 为空"的观测，与**不带 Bearer 的 cookie-only 请求**的已知行为一致，不能证明会话真的匿名；health 也没有覆盖 conversation 列表/乘客链路。 | 商业探针 `identity_state=verified / tier_state=verified / plan_type=plus`；代码注释 `mirror/mirror/upstream.py` 的 `_probe`：cookie-only 的 `/me` 也可能返回匿名 200；health 只做 page + `/me`(Bearer) + plan。 |

一句话总结：**三号都不是"探针够不到出口"；1、2 是两套镜像的运行态 cookie checkpoint 独立轮换造成的分叉，3 是持久凭据本身分叉 + 分类器口径不同，4 是 health 没覆盖真实聊天数据链路。** 公益健康管道自身还有一个独立的 403 故障（A），它让公益的 health 页面显示旧结论或 `probe_failed`，进一步掩盖了上面的差异。

## 2. 两路探针原始字段对照（脱敏）

探针执行时刻约 2026-11-21 05:20–05:35Z，全部 `probe_stage=complete`、无超时。商业路：控制容器 → `http://commercial-production-mirror:8899/internal/probe`，头 `x-mirror-internal-key`。公益路：公益镜像容器 → `http://127.0.0.1:8899/internal/probe`，头 `x-mirror-internal-key`（同一密钥值；公益健康循环用的是另一个头名，见第 6 节）。

### 8b78269a-b0b8-4b42-8d8f-13d2e1318c3e

| 字段 | 控制面 → 商业镜像 | 公益镜像 |
|---|---|---|
| page | 200 | 200 |
| api | 200 | 200 |
| signed_in | **false** | **true** |
| identity_verified | false | **true** |
| identity_state | anonymous | verified |
| tier_state | account_missing | verified |
| plan_status | 200 | 200 |
| plan_type | （空） | plus |
| probe_stage | complete | complete |
| probe_timeout | 无 | 无 |
| bytes | 749099 | 491593 |
| exit_ip 与建档一致 | 是（192.220.24.*） | 是（192.220.24.*） |

### 0851f4f7-aaa3-45c9-bcb9-486c330093b2

| 字段 | 控制面 → 商业镜像 | 公益镜像 |
|---|---|---|
| page / api | 200 / 200 | 200 / 200 |
| signed_in | **false** | **true** |
| identity_verified | false | false（Free 不是付费档） |
| identity_state | anonymous | verified |
| tier_state | account_missing | not_paid |
| plan_status / plan_type | 200 / （空） | 200 / free |
| probe_stage | complete | complete |
| bytes | 748509 | 492082 |
| exit_ip 与建档一致 | 是（191.102.129.*） | 是（191.102.129.*） |

### 71061c8a-62b1-4384-9d34-ba154006e62e

| 字段 | 控制面 → 商业镜像 | 公益镜像 |
|---|---|---|
| page | 200 | 200 |
| api | **401** | **200** |
| signed_in | **true** | **false** |
| identity_verified | false | false |
| identity_state | identity_missing | anonymous |
| tier_state | unverified | account_missing |
| plan_status | 401 | 200 |
| plan_error | upstream_http | （空） |
| probe_stage | complete | complete |
| bytes | 479338 | 748911 |
| exit_ip 与建档一致 | 是（93.157.29.*） | 是（93.157.29.*） |

### 34089f9c-03c4-4ee7-ae21-d14f287c0692（新增）

| 字段 | 控制面 → 商业镜像 | 公益镜像 |
|---|---|---|
| page / api | 200 / 200 | 200 / 200 |
| signed_in | true | true |
| identity_verified | **true** | **true** |
| identity_state | verified | verified |
| tier_state | verified | verified |
| plan_type | plus | plus |
| probe_stage | complete | complete |
| bytes | 493267 | 493265 |
| exit_ip 与建档一致 | 是（93.157.29.161） | 是（93.157.29.161） |

## 3. 凭据分叉表

持久凭据（`account_credentials`，只列元数据）：

| 账号 | 商业最新 | 公益最新 | 方向 / 说明 |
|---|---|---|---|
| 8b78269a | v1，2026-10-20 13:40:36Z，originator chatgpt.com，jar 哈希 `c1e4286db11dc568`，binding 1 | v1，同日同时刻，jar 哈希相同 | **持久层无分叉**。差异在运行态 checkpoint。 |
| 0851f4f7 | v1，2026-10-20 13:49:01Z，jar 哈希 `e8f25c6b38f3e18a`，binding 2 | v1，同日同时刻，jar 哈希相同 | **持久层无分叉**。差异在运行态 checkpoint。 |
| 71061c8a | v1，**2026-11-21 02:33:18Z**，jar 哈希 `b79e7a96b5c8fcd4`，binding 3 | v2，**2026-11-15 03:47:41Z**，jar 哈希 `7f9cae4991a7929f`，binding 3；另有 v1 2026-10-24 | **商业更新（新 6 天）**。公益只有 v1/v2，之后没有 v3：公益侧的导入/轮换停了，或从未收到 11-21 那份。 |
| 34089f9c | **v25**，2026-11-21 01:33:13Z（v16→v25 约每 6 小时一次） | **v16**，2026-10-20 10:53:09Z；公益账号 `status=paused` | **商业远新**。公益自 10-20 起没有再收到任何新凭据。 |

运行态 checkpoint（`cookie-checkpoints`，按 `account_id+version+origin` 命名；这是探针真正使用的 cookie 罐）：

| 账号 | 商业 checkpoint | 公益 checkpoint | session-token.0 截断哈希（商业 / 公益） | 关键 cookie |
|---|---|---|---|---|
| 8b78269a | v1，15 个 cookie | v1，96 个 cookie | `59e5ab82b8ff` / `28b5d455a143` | 商业缺 `__oailb`、`_puid`；公益有 |
| 0851f4f7 | v1，11 个 cookie | v1，48 个 cookie | `67dc7bcdbd2b` / `a519d5716abd` | 商业缺 `__oailb`、`oai-sc`；公益有 |
| 71061c8a | v1，13 个 cookie | v2，55 个 cookie | `5c0ab2f31193` / `6ab8d837e5e0` | 商业缺 `_puid`、`oai-sc`；公益有 |
| 34089f9c | v25，16 个 cookie | v16（最后更新 10-27） | 商业 v25 `63a57545877c`；其 DB v25 为 `1347b5d083f3` | 商业 checkpoint 比 DB 多了 `_puid`、`oai-sc`，session-token 已轮换 |

关键点：

1. 8b78269a、0851f4f7 的**持久 jar 完全相同**，但两个镜像各自把 session-token 轮换成了不同的值；连原始 DB jar 的 session-token 哈希（`c109c1cea638` / `78e79379a4b6`）也和两边 checkpoint 都不同。也就是说同一个账号在"DB + 商业镜像 + 公益镜像"三处存在三份不同的会话 token，上游只会认其中最新的一份。这是典型的 **两个写入者共享一个账号** 的 split-brain。
2. 商业 checkpoint 明显更"瘦"：丢掉了 DB jar 里本来有的 `__oailb`（OpenAI 负载均衡粘性 cookie），也没有 `_puid`；公益侧保留/学到了这些。上游因此给商业回匿名页、给公益回登录页。因果方向（是丢 cookie 导致匿名，还是上游先降级再删 cookie）仅凭只读证据无法完全定死，见"未确认项"。
3. 71061c8a 和 34089f9c 是持久凭据本身分叉：公益侧的版本停在 11-15 / 10-20，商业侧已经更新到 11-21。公益站不是"用旧的那份"，而是**没有再收到新的那份**（导入/轮换停机），这与公益 `slot_state=recovery_failed`、探针 403 同时出现。

## 4. 判据差异（代码锚点）

两边探针本身是同一个实现（两套镜像镜像相同：`chatshare-mirror:p3-unified7-1f99573`），所以 `page/api/identity_state/tier_state` 的**采集**口径一致；差异在**业务站如何把探针结果翻译成 health 状态**。

### 商业控制面 `mirror/control/mirror_control/health.py:144-175`

```python
if probe.get('identity_verified') is False and api == 200:
    identity_state = probe.get('identity_state')
    if identity_state == 'anonymous':
        return 'session_dead', '身份接口明确返回匿名用户'
    reason = probe.get('tier_state') if identity_state == 'verified' else identity_state
    return 'api_mismatch', '身份/套餐核验未通过：' + reason
```

- 只区分 `anonymous` 与"其他未核验原因"。
- **没有** `bearer` 字段检查。
- **没有** `hold_api_401`：`api_mismatch + 401` 仍是 `api_mismatch`。

### 公益 `carpool/carpool/health.py`（部署版本）

```python
if probe.get('identity_verified') is False and api == 200:
    if probe.get('bearer') is not True and probe.get('signed_in'):
        return 'probe_failed', '套餐验证没拿到令牌，结论不明'
    return 'session_dead', '会话身份或实际套餐未通过验证'
...
if hold_api_401 and state == 'api_mismatch' and int(probe.get('api') or 0) == 401:
    state, detail = 'session_dead', '账号探测 API 401，认证不可用，等待恢复验证'
```

实质差别有三条：

1. **Bearer 契约不一致**：公益分类器检查 `probe.get('bearer')`，但当前镜像的 `gate.probe` **从不输出 `bearer` 字段**（`mirror/mirror/upstream.py` 的 `_probe` 返回字段里没有它）。结果是：任何"页面登录、但 `identity_verified=false`"的结果（例如 Free 账号）在公益侧都会变成 `probe_failed`，而商业侧会变成 `api_mismatch`。
2. **401 的改写规则**：公益 `hold_api_401=True` 把 `api_mismatch/401` 改写成 `session_dead`；商业没有。这就是 71061c8a 两边标签不同的直接原因（同样的"API 401"，一边叫 `api_mismatch`，一边叫 `session_dead`）。
3. **探测范围**：公益 `public_health.tick` 只探 `public_breaker.TIERS=('plus','pro')`（`carpool/carpool/public_breaker.py:64`），Free 账号永远不进入健康循环。0851f4f7 的 `ok` 就是这样停留在 10-31 的。

### 镜像探针本身的判据（两边共用）

`mirror/mirror/upstream.py:726` 的 `Gate.probe`：

- `signed_in` 看页面里有没有账号自己的数据（`email` / `planType` / `id":"user-`）。
- `identity_state=verified` 要求 `/backend-api/me` 返回 email+id，且 `account_id` 与记录一致。
- `identity_verified=true` 还额外要求套餐检查 200、套餐是 `plus`/`pro`。
- `/me` 使用**正常链路维护的有效 Bearer**；代码明确写了 cookie-only 的 `/me` 也可能返回匿名 200（`_probe` 文档串）。这直接关系到第 7 节的工单账号。

## 5. 出口可达性

| 账号 | egress_id | state | 商业探针出口 = 建档值 | 公益探针出口 = 建档值 | probe_stage |
|---|---|---|---|---|---|
| 8b78269a | `g-slot-pb-slot-261801a508053e38` | active | 是 | 是 | complete |
| 0851f4f7 | `g-slot-pb-slot-924bd98ebf704287` | active | 是 | 是 | complete |
| 71061c8a | `g-slot-pb-slot-53b29bbda631293e` | active | 是 | 是 | complete |
| 34089f9c | `g-slot-vm-plus-pool-3` | active | 是 | 是 | complete |

结论：三个（四个）号的代理出口在商业镜像和公益镜像里都可达，出口 IP 与 `egress.exit_ip` 一致，没有 `egress_drift`。**分叉不是出口/网络造成的。** 公益侧唯一"够不到"的是**镜头的 `/internal/probe` 鉴权**，不是上游出口，见下节。

## 6. 公益健康管道的独立故障（A）

公益站点日志（2026-11-21 04:57Z 起，持续到 05:23Z）：

```
镜像拒绝了探活 71061c8a: 403
镜像拒绝了探活 6e00eeba: 403
镜像拒绝了探活 8b78269a: 403
```

原因已复现：

- 公益站点 `carpool/carpool/mirror.py:159-181` 发的是 `x-carpool-key`。
- 统一镜像 `mirror/mirror/app.py:3276-3280` 只认 `x-mirror-internal-key`。
- 两个密钥的**值相同**（`CARPOOL_ENTRY_KEY` 与 `MIRROR_CARPOOL_KEY` 的 sha256 相同，截断 `2a3c061007b6`），只是头名不同。所以这不是密钥错误，是**头名契约不匹配**。
- 直接验证：同一公益镜像，`x-carpool-key` → HTTP 403 `{"error":"denied"}`；`x-mirror-internal-key` → HTTP 200 + verified。

后果：

- `public_health.probe_once` 收到 `None`，记 `probe_failed`（"镜像不可达"），并且 `record_probe_failed` 对处于 `hold` 的状态只更新 `checked_at`、保留旧状态。
- 于是 71061c8a 停在 11-20 12:40 的 `session_dead`（冻结），8b78269a 从 `ok` 被覆盖成 `probe_failed`，0851f4f7 因 Free 不探而永远停在 10-31 的 `ok`。
- 公益 `account_health_events` 全局最后一条是 **2026-11-20 12:40:15Z**，与"11-20 12:40 之后公益健康循环没有成功过一次"一致；当前容器是 04:37/04:56 重启的，旧日志已不可见，所以无法确定 403 是从 11-20 12:40 还是更晚开始。

这条 A 是**健康管道**的故障，不是账号本身的状态。它让公益 health 页面既可能显示"活"（陈旧 ok），也可能显示"死"（冻结 session_dead），都不能直接采信。

## 7. 工单账号 34089f9c（绑定别名 account-3276b9534bd6812af53c76b0）

- 商业镜像探针：`page=200 / api=200 / signed_in=true / identity=verified / tier=verified / plan=plus`，出口与建档一致。控制面 `account_health=ok`（`checked_at=2026-11-21 04:32:21Z`）与探针一致。
- 运行时凭据：当前 checkpoint 是 **v25**（2026-11-21 01:33:13Z，16 个 cookie）；DB 最新也是 v25（13 个 cookie）。两者**不完全相同**：checkpoint 的 session-token 已轮换（`63a57545877c` vs DB `1347b5d083f3`），并多出 `_puid`、`oai-sc`。如果工单里的"现有运行凭据"取的是容器内 checkpoint，那么用的就是 v25；如果取的是 DB jar，也是 v25 但 jar 内容不同。**无法从工单描述确认它到底取了哪一份。**
- 关于"`/backend-api/me` 返回 `ua-...` 匿名、`/backend-api/conversations` 200 但 `total=0`"：
  - 这与**不带 Bearer 的 cookie-only `/me`** 的已知行为一致。`mirror/mirror/upstream.py` 的 `_probe` 文档明确写了：cookie-only 的 `/me` 可能返回匿名 200，所以镜像探针改用正常链路维护的有效 Bearer。
  - 因此这条直接查询**不能证明真实上游会话语义是匿名**；它只证明"那次查询没有带有效 Bearer"。
  - 如果那次查询**确实带了** `/api/auth/session` 换出来的 accessToken 仍然得到匿名，则探针与真实聊天链路不一致，属于需要进一步定位的 D 类问题。
- health 覆盖缺口：`Gate.probe` 只测文档页、`/me`、套餐；**不测 conversation 列表、不测发送、不测席位透传链路**。所以"health=ok 但用户会话卡死/列表为空"完全可以共存。健康绿灯只说明"这个号能渲染出登录态页面、身份/套餐对得上"，不说明"乘客的聊天数据链路可用"。

## 8. 修复建议（按类型，未执行）

### A. 探针管道可达性

1. 公益站 `carpool/carpool/mirror.py` 的探活请求头改为 `x-mirror-internal-key`（与商业 `mirror_control/health_worker.py:15` 对齐）；或者在统一镜像里同时接受 `x-carpool-key` 一个过渡版本，再删旧头。
2. `public_health` 把 HTTP 403 与"连接失败"分开记录（例如 `probe_auth_failed`），不要都写成"镜像不可达"；`record_probe_failed` 对 403 不应静默只更新 `checked_at`，否则旧结论会被无限冻结。
3. 部署后加一条自检：用真实头名打通一次 `/internal/probe`，失败则 health heartbeat 直接报错，而不是等运营从"一片红/一片绿"里猜。

### B. 凭据 / 运行态分叉

1. **一个账号同一时间只允许一个镜像写入其 cookie checkpoint。** 目前商业和公益两套 Pool 同时持有同一个 `account_id`，各自轮换 session-token，必然 split-brain。迁移账号时应先冻结源侧、再转移，最后只保留一个活跃写入者。
2. 迁移账号时把 `cookie-checkpoints/<account,version,origin>.json` 与持久凭据一起搬运，或者在目标侧重新做一次登录刷新；只复制 DB jar 不够，因为探针实际用的是 checkpoint。
3. 增加分叉检测：启动/探针时比较 checkpoint 的 session-token 哈希与 DB jar 的哈希，不一致就标黄并输出"本镜像的会话 token 与凭证库不同步"，而不是让它静默地以匿名页参与健康判决。
4. 71061c8a、34089f9c 的公益侧导入/轮换已经停滞（11-15 / 10-20 后无新版本）。需要先修公益的导入链路，再决定是否让它们继续留在公益池；不要直接把商业侧的新凭据复制过去（会造成第三份并发写入）。

### C. 判据统一

1. 把 `classify()` 抽成两边共用的模块，至少统一 `identity_verified=false + api=200` 和 `api=401` 两条分支；`hold_api_401` 要么两边都有，要么都删。
2. 修 `bearer` 契约：`Gate.probe` 要么显式返回 `bearer: true/false`，要么公益分类器删掉对这个字段的检查。当前"镜像永远不返回 bearer、公益分类器却依赖它"是一个确定的死分支。
3. 公益健康循环要么把 Free 纳入探测，要么在 health UI 上明确标"Free 不参与健康检查"，不能把 10-31 的 `ok` 当成今天的结论。
4. 对"用户报告卡死"这类症状，增加一条只读的 conversation 列表探针（带 Bearer、走账号自己的出口/UA），把"页面活着"和"聊天数据链路活着"分开；否则 health=ok 永远无法解释工单。

## 9. 未确认项

1. **工单那次直接查询到底用了哪份凭据、有没有带 Bearer。** 只能确认当前商业镜像的运行时 checkpoint 是 v25，DB 最新也是 v25，但两者 jar 内容不同（session-token 与 `_puid`/`oai-sc` 有差异）。没有带 Bearer 的话，匿名 `/me` 是预期行为，不构成"真实匿名"的证据。
2. **`__oailb` / `_puid` 缺失与匿名页之间的因果关系。** 只读证据只能说明商业 checkpoint 比公益/DB 少了这些 cookie，且同时商业得到匿名页；没有做 cookie 注入实验（受只读约束），不能把相关性写成因果。
3. **11-20 12:40 到 11-21 04:37 之间公益镜像的具体镜像版本与重启历史。** 旧容器日志已随容器重建丢失；当前只能确认 04:57Z 起 403 持续存在，以及健康事件在 11-20 12:40 后归零。
4. **34089f9c 在公益侧为何仍能 `verified`**：公益 DB 里它 `status=paused`、凭据停在 v16（10-20），但公益 checkpoint v16（10-27）仍能渲染登录页并通过套餐检查。这是否意味着公益池还在实际服务它，需要运营侧确认。
5. **71061c8a 公益侧的最新探针若不被 hold 冻结，应判什么。** 当前手动探针是"匿名页 + API 200"，按公益分类器是 `soft_limited`（`previous_bad<2`），不是 `session_dead`；但 `hold` 会保留 11-20 的旧 `session_dead`。这需要一次干净的、不受 hold 影响的复探才能定论。
