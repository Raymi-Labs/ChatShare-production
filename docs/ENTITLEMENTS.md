# 用户与档位权益账本

`utils.entitlement_store` 为每个稳定 `user_id + tier` 保存唯一 `entitlement_id`，分别支持 Plus 与 Pro。账本保存身份与交付记录；Dashboard 与支付完成路径可同步身份，显式 activation 为两个档位独立分配正式 Seat。网关尚未改为按权益选路。

数据库使用三张增量表：

- `user_entitlements`：稳定权益 ID、用户 ID、档位及旧绑定的交付状态；账号引用稳定 `account_id`，凭据轮换不改变引用。
- `entitlement_seats`：显式交付的权益、稳定账号 ID、来源订单、密度、绑定代次与释放标记。每个权益最多一条当前 Seat；仅记录交付，不复制金额或付费截止时间。
- `entitlement_orders`：该权益所有已发现的已支付源订单关联。订单 ID 唯一归属一个权益，保存关联时的邮箱和套餐用于检测移属或非法修改。

金额、付费状态、起止时间不复制到新表。读取时按关联订单的当前状态及现有 `_order_window` 规则计算，多个同档订单取最大到期时间，不把窗口再次相加。退款后回落到其他有效源订单；全部退款为 `revoked`，付费窗口到期为 `expired`。新订单必须先同步才会进入账本。

## 同步与读取

应用正常 `store.init_db()` 时安装增量表。操作人员可在正常项目环境中执行：

```python
from utils import store
from utils.entitlement_store import sync_user_entitlements, list_user_entitlements

store.init_db()
result = sync_user_entitlements(customer_email)
assert all('code' in conflict for conflict in result['conflicts'])
current = list_user_entitlements(customer_email)
```

`customer_email` 由调用者传入，示例不包含真实客户资料。两个接口返回 `{'entitlements': [...], 'conflicts': [...]}`；每项权益含 `entitlement_id / user_id / tier / source_order_id / expires_at / account_id / status`，不返回凭据。冲突只返回固定 `code`，不包含邮箱、seed 或 token。

同步在一个 `BEGIN IMMEDIATE` 中读写：发现合法已支付订单、关联源订单、首次确证旧绑定、投影交付状态；中途失败全部回滚。重复同步保持权益 ID，不改原 orders、trial_grants 或 users。读取使用单个只读事务，不建表、不发现新订单、不更新失效标记；数据库缺表时明确报错，不能伪装为空权益。

## 旧绑定吸收边界

只在首次创建某档权益时尝试吸收旧绑定。必须是唯一用户持有该 seed、认证用户与旧用户均 active、用户档位与真实账号档位一致、该档仍有有效已付窗口，账号持久健康状态为 healthy 且 Memory 已验证关闭。同一个旧绑定只会进入匹配档位，另一档为 `pending_activation`。

之后每次读取仍验证账号存在、稳定 ID、当前旧绑定、档位、用户状态与账号持久健康条件。用户停用时为 `suspended`；其他不可交付状态为 `pending_activation`，不返回可用账号。订单退款或到期优先显示财务状态。没有在首次同步被确证的绑定，不能由重复同步自动补发。

账号身份与当前服务资格分开判断。对于已 adopted 的原账号，Memory 证据过期或 accounts.status 为 unhealthy 时，读取与同步均暂时返回 pending_activation，不提供 account_id；持久绑定仍为 adopted。原账号恢复 healthy 且 Memory 证据重新合格后，可以直接读出 active，稳定权益 ID 与账号 ID 均不变。

真正的绑定更换、账号删除重建、档位冲突、用户归属歧义、人工停用或用户冻结，仍在同步时把旧交付标记 invalidated；全部退款或期限到期也保持原来的撤销处理。恢复字段、换号或新订单续费不能借临时恢复逻辑重新采纳新账号，需后续明确 activation / binding 流程。首次同步时从未确证的 pending 绑定也不自动补发。只读投影不能记住未经过同步的短暂身份变更，不能替代持久任务状态机。

源订单被移属、删除、改套餐或窗口损坏时不再提供权限；同步将该来源标记无效，恢复原字段也不自动复活。不同用户不能接管已经关联的订单。源关联保存的邮箱是迁移校验锚点；邮箱变更需要未来显式协调迁移，不由本模块猜测。已退款但在首次同步前从未关联的订单不自动创建权益身份。

账本的 active 表示存在已确证且持久状态合格的旧交付，不代表实时路由已准入。熔断、冷却与上游可用性仍由实际请求路径判定；读取接口不导入可能 eager 写账号的 fleet / globals 模块。

## 显式正式席位分配

新增 `activate_entitlement(customer_email, entitlement_id, now=None)`。调用者先同步已支付订单，再在明确的进入/交付动作调用；普通 GET、列表和同步不会给未交付权益分配新账号。接口返回本人权益投影，未知或他人的权益 ID 返回 `None`。过期、撤销、冻结和无合格容量时不制造交付。

```python
from utils.entitlement_store import activate_entitlement

# 由经过认证的调用者选取本人权益，不接受客户端账号 token。
selected = activate_entitlement(customer_email, entitlement_id)
if selected is not None and selected['status'] == 'active':
    account_id = selected['account_id']
```

选路与 Seat 写入在同一个 `BEGIN IMMEDIATE` 中，跨进程竞争也不能超售。复用 `seed_lifecycle` 原有账号资格与容量判据：健康且 Memory 合格、同档，优先原已交付账号/本人订单预占，再优先填已有拼车号。正式 Seat、旧绑定和已消费订单 Hold 去重；池容量查询、池总览和注销保留也读取 Seat。试用不写 Seat，也不减少共享容量；独享遇其他正式席位或试用在途请求不可分配，正式独享建立后试用不得挂载。

显式 Seat 不依赖旧 `users.current_account` 的单绑定，因此同用户 Plus 与 Pro 可持有不同账号，重复激活和同步均不改变已交付账号。账号临时 unhealthy、Memory 证据失效或账号身份冲突时停止展示可用入口，保留正式占位；不能借重试 activation 静默换号。旧 adopted 绑定首次转为 Seat 时，也只能使用该稳定账号。凭据轮换保持 account_id，不增加席位或绑定代次。

Seat 保留期仍由其合法源订单和既有保留算法推导。已关联续费即使在停机期间完成，读取容量也先解析连续续期链，再判断是否释放，不把延迟同步当成用户断订。到期停止服务，保留内续费接续原 Seat；保留结束即不计容量，不依赖 sweeper。同步记录释放后，续费必须经过显式 activation 再分配。Seat 的 `generation` 在释放/重绑时递增，同一绑定的重试、续费或凭据轮换不递增；后续多域会话和任务可以用它校验原绑定。`utils.seat_store.get(conn, entitlement_id)` 返回内部不可变 `Seat`；账号令牌不进入该记录。

范围边界：这是当前配置的共享上限下的分配核心，不是完整的按商品版本人数 N 划车、支付事件时间重建、自动换号或网关双域切换。保留边界仍沿订单窗口，支付模型更新必须一起接入。当前旧单无不可变 paid_at，只能用 created_at/updated_at 均早于上一保留截止，证明该 paid 单在边界前已知；时间缺失或较晚的旧单不能据此证明连续，不猜测付款时刻。订单置 paid 后尚未关联的窗口也不由普通只读接口自动发现，支付结算路径必须原子关联权益并同步，后续支付事件模型需覆盖这条边界。没有执行生产批量迁移，不更改原支付金额或截止时间，也不更改会话路由与归属。

## 首次交付自动恢复

`activate_pending_entitlements(now=None)` 是异步后台写任务。应用启动时注册每 30 秒一次的 `pending_entitlement_delivery` 调度，单实例不重叠；它不依赖用户刷新 Dashboard。Memory 验证或账号容量恢复后，仍在有效期内的首次未交付权益会重试既有 activation 事务。

任务只扫描有持久核实付款凭据、已确定付款时间、`paid/pending` 且源关联有效的订单；用户必须 active，权益必须尚无账号和任何 Seat 记录。无付款时间、退款、过期、停用、失效来源及曾交付后释放的 Seat 不在此自动恢复范围。已绑定故障账号仍等待原账号恢复或管理员确认换号，不能借后台重试自动迁移。

付款结算已原子关联权益；任务不重新推算或延长服务起止时间、不改金额、不补偿等待时长，也不由 GET 触发。每项使用现有 `BEGIN IMMEDIATE` 容量检查与 Seat 写入，重启或并发扫描不会增加第二个占位。单项失败只记录异常类型并继续其他权益，下个周期会再次尝试；任务取消仍向上传播。返回 `checked/active/deferred/failed` 数量供本地检查，SQLite 工作在线程中执行，避免阻塞异步请求。

手动验证同一任务（仅在预期本地数据库中运行）：

```python
import asyncio
from utils.entitlement_store import activate_pending_entitlements

result = asyncio.run(activate_pending_entitlements())
print(result)
```

## 合成数据验证命令

```sh
PYTHON_DOTENV_DISABLED=1 python -m pytest -o addopts= -q \
  tests/acceptance/chatshare/test_tc_005_seat_activation.py \
  tests/test_seat_activation.py \
  tests/acceptance/chatshare/test_tc_016_entitlement_ledger.py \
  tests/acceptance/chatshare/test_tc_016_entitlement_recovery.py \
  tests/test_entitlement_store.py tests/test_stable_identity.py \
  tests/test_order_settlement.py tests/test_order_capacity_reservations.py \
  tests/acceptance/chatshare/test_tc_006_pending_delivery.py tests/test_pending_delivery.py
```

测试覆盖双档独立 Seat、来源关联、只读投影、退款/到期、保留续费、凭据轮换、歧义旧绑定、来源移属、健康失效、试用与独享、容量去重、6 个独立进程争最后席位以及事务回滚；不连接真实上游或生产数据。
