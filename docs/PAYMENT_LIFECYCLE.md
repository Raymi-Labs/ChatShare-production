# 付款事实与权益时间

`utils.payment.VerifiedPaymentReceipt` 是内部可信支付适配器的不可变事实类型。它不是接受客户端 JSON 的支付接口：真实渠道仍须先验签、查单及核实金额、币种、渠道和付款时刻。官网通用回调、易支付通知、Stripe webhook、自动查单对账以及本地演示支付均调用这条事实结算路径，再显式激活该订单档位的正式 Seat。

## 本地调用与状态

```python
from utils.payment import VerifiedPaymentReceipt
from utils import store

receipt = VerifiedPaymentReceipt(
    order_id=order_id,
    provider='epay',
    transaction_id=verified_transaction_id,
    amount_minor=200,
    currency='CNY',
    paid_at=verified_paid_at,
    time_source='provider_query',
)
recorded = store.settle_verified_payment(receipt)
fact = store.get_payment_receipt('epay', verified_transaction_id)
order = store.get_order(order_id, strict=True)
```

变量来自经过验证的适配器，不能把浏览器提供的金额或时间直接填入。`time_source` 可为 `provider_query`、`provider_callback`、`administrator_verified`；缺少可信付款时间时传 `paid_at=None, time_source=''`。

返回 `True` 表示第一次持久记录该款项，不表示已经分配账号。`False` 表示同一流水、相同内容的幂等重放。跨订单复用流水、同流水金额/币种/付款时刻等内容变化、同订单额外流水或与旧交易索引冲突均明确拒绝，不覆盖原事实。相同事实从 provider_query 与 provider_callback 两种途径重复核实视为幂等，保留第一次来源；改变来源不能掩盖付款时刻变化。

订单继续使用已有 `status='paid'` 表示付款，单列 `activation_status`：正常已知时间先为 `pending`，显式正式 Seat 交付后为 `active`。账号短暂故障与是否曾交付仍是不同状态。缺少可靠时间时，款项状态为 `pending_time_verification`，订单无假定起止时刻；包括旧 seed 生命周期在内的权限判断也不给访问。

数据库故障抛 `StoreError`，不能当成未找到款项。终态订单第一次收到新付款事实时将事实保存为 `exception_review`，保留原订单处置，不自动重开；已记录事实的退款后重放不改任何字段。

## 快照与时间规则

新订单创建时保存整数分金额、币种、档位、独享/拼车和期限秒数。结算使用这份快照，调价、期限修改或下架不改已购权益。未识别的旧商品与缺失快照不从当前目录猜测；迁移仅加可空列，不给既有行补假定付款时间。当前仍是原目录的独享/共享维度，完整商品版本和 N 人车辆由后续实现接入。

新购从核实的付款时刻起算。该时刻同档仍有效则从原截止顺延；已经到期（包括保留期）则从新付款时刻重新起算，保留期不吞新购买时长。旧 `settle_order` 的本地/兼容路径也修正为这一保留期规则，但它仍没有可信渠道事件时间。

同用户、同档的新付款事件按 `paid_at, order_id` 重建，不按回调到达顺序计算。真实付款记录、窗口物化、旧交易唯一索引以及权益来源关联处于同一个 `BEGIN IMMEDIATE`，多个连接并发不能重复延长或丢失续费。权益同步使用 `sync_on_conn` 复用事务；不分配账号，不依赖当前号池健康，因此无容量不能丢弃已核实收款。

原已展示的旧订单窗口作为固定边界，保留原行，不用当前时间重写。新模型保存上次未调整的窗口投影；管理员另行修改 `expires_at` 的差额在重建时保留。无法解释的起算时刻修改、已存在截止被清空或非法窗口不覆盖：新收款仍保存，标为 `window_reconciliation_required`，不给这笔款项造窗口，等待明确处置。已有退款/关闭记录不被普通重放重新解释。

这不是完整补时、退款或争议账本；差额保护不能代替带操作者、原因、操作号的审计模型。缺失时间的款项后续如何核实补齐，也需要专门的带审计操作，不能通过改变同一收据内容绕过幂等保护。

正式 Seat 的续期连续性优先使用 `verified_paid_at`，即使回调晚于旧保留截止也不会仅因为迟到而抛弃原绑定。旧单没有可信时间时仍沿已有保守上界规则，不伪称可完整重建历史。

## 验证

在项目工作区执行：

```sh
PYTHON_DOTENV_DISABLED=1 python -m pytest -o addopts= -q \
  tests/acceptance/chatshare/test_tc_006_payment_time.py \
  tests/test_holding_renewal.py \
  tests/acceptance/chatshare/test_tc_005_seat_activation.py \
  tests/test_payment_time.py
```

覆盖五种期限、目录变化、乱序与重复事件、多连接竞争、缺失时间、不匹配款项、无容量、旧窗口、退款后重放，以及源关联失败的完整回滚。使用合成隔离 SQLite，不进行真实支付或退款。真实付款时间来源、付款后的完整浏览器流程及完整 TC-006 仍需后续证据。


## HTTP、对账与演示支付

`ProviderCallback` 新增可空 `paid_at` 和 `time_source`，只允许验签/查单适配器提供。HTTP 表单里的同名字段完全不参与结算。`payment.verified_receipt(provider, callback)` 将可信适配器结果转换为整数分事实，结算再次核对快照；唯一流水索引由事实事务提交，避免先占交易号再失去收款记录。

`gateway.saas._fulfil_order(order_id, *, receipt, now=None)` 先保存款项，再显式激活本人对应档位权益。Plus 与 Pro 不覆盖彼此。分配失败不撤销付款事实、不把已收款改为 pending，也不要求支付网关为容量问题重投；相同事实重复投递可以幂等重试正式交付。缺付款时间不调用分配，结果页显示已收款待核实，不给出虚构到期日。

自动对账的注入接口是 `fulfil(order_id, *, receipt, now)`，返回原有 `settled/paid/allocated/reason` 字段。`now` 是本地核验时刻，不能代替 `receipt.paid_at`。原管理员确认补单仍使用独立已审计的兼容入口；本批没有把该确认补齐为完整付款时间审核流程。

目前易支付协议并未提供经过本项目核实的成功时间字段。Stripe Session 创建时间、事件创建时间与签名头时间也没有被当成付款成功时间。真实适配器因此如实返回未知时间；若后续接渠道查单的可信成功时间，应在适配器中填写，不能由 HTTP handler 猜测或读取用户表单。这意味着当前真实渠道可能已收款但仍等待时间核实，不宣称真实自动开通已完成。

本地 `MockProvider` 使用 `mock_server_time` 来源和稳定 `mock-<order_id>` 流水；只允许 development/test，正式渠道不能声明该来源。重复演示结算保留第一次服务器时间，不因重试再延长。演示支付仍拒绝所有外部支付回调。

HTTP 回归：

```sh
PYTHON_DOTENV_DISABLED=1 python -m pytest -o addopts= -q \
  tests/acceptance/chatshare/test_tc_006_payment_http.py \
  tests/test_payment_http.py
```
