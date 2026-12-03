# 支付切生产上线 Runbook

本文用于取得渠道凭据后的配置与发布验收。本地演练先验证可模拟的支付路径；实际渠道的协议、权限、时间口径和资金结果仍须另行核实。

本文不包含任何密钥值。所有凭据字段名见第 3 节。

---

## 1. 当前状态

本页是后续发布时的操作说明，不是执行真实收付款或部署的授权。当前部署前产品进度以 `../LEADER_ROADMAP.md` 和 `../TEST_CONTRACT.md` 为准。

2026-09-18 已用当前集成代码重放本地渠道演练，**10/10通过**。覆盖真实适配器函数、签名/回调、重复与重放拒绝、主动查询掉单恢复、模拟渠道退款及日志脱敏；没有接触真实商户。运行方式和证明边界见 [演练记录](PAYMENT_SWITCHOVER_DRILL.md)。

早期记录的 `configs` 未导入和 `_stripe_client` 必填参数错误已经修复，不再作为当前阻塞。Stripe客户端可构造只证明本地SDK初始化；它不证明真实Stripe查询、权限、事件或退款成功。

仍待后续发布阶段：取得渠道测试/商户凭据、确认实际协议和时间口径、配置Webhook及进行经授权的渠道验收。

## 2. 发布前置条件

- 当前集成源码通过 `scripts/payment_switchover_drill.py`；该脚本只访问自己创建的回环HTTPS网关，使用临时数据库和合成凭据。
- 易支付网关必须能够查询交易完成时间 `endtime`；在后台支付设置中明确填写 `epay_timezone`，以渠道实际时区为准（本地演练网关使用UTC）。不能把下单时间、回调接收时间或服务器时区当成付款时间。
- 无法核实付款时间时，系统保留付款事实并等待核实，不擅自起算权益。该状态须通过渠道查询或已有的核实流程处理，不引导用户再付一次。
- Stripe需要可核实的 `payment_intent.succeeded` 成功事件时间；Checkout创建时间不是付款时间。真实权限与事件可读取性须在渠道环境验证。
- 本地模拟支付/退款成功不等于真实资金验收。生产发布仍须按批准版本、发布计划和授权执行。

---

## 3. 凭据清单

向合作伙伴 / 渠道后台索取：

| 变量 | 说明 | 来源 |
| --- | --- | --- |
| `PAYMENT_PUBLIC_URL` | 本服务的公网 HTTPS 地址，不含尾斜杠 | 我方域名 |
| `EPAY_URL` | 易支付网关基础地址，**不含** `/submit.php` | 易支付 |
| `EPAY_PID` | 商户 ID | 易支付 |
| `EPAY_KEY` | 商户密钥（MD5 签名用） | 易支付 |
| `EPAY_METHODS` | 开通的支付方式，取值 `alipay,wxpay` | 易支付 |
| `STRIPE_SECRET_KEY` | Stripe API 密钥，`sk_` / `rk_` 前缀 | Stripe |
| `STRIPE_WEBHOOK_SECRET` | Webhook 签名密钥，`whsec_` 前缀，与 API 密钥不同 | Stripe 端点创建后 |

约束：`PAYMENT_CURRENCY` 当前只支持 `CNY`，两个渠道都不做隐式换汇。

---

## 4. 上线步骤

### 第 0 步 记录回滚锚点

```bash
git rev-parse HEAD                 # 当前部署的提交
```

在管理后台 `/admin/payments/data` 保存一份当前配置（含 `revision`）留档，并记下
`orders` 表中 `status='pending'` 的数量。回滚时用得上。

### 第 1 步 填入凭据

推荐走后台，保存即生效，不需要重启：

1. 登录管理后台，打开 **支付设置**（`/admin/payments`；配置了 `API_PREFIX` 的实例为
   `/<API_PREFIX>/admin/payments`）。
2. 填写 `PAYMENT_PUBLIC_URL`；勾选要开通的渠道并填对应字段。
3. 易支付至少勾选支付宝 / 微信支付中的一种。
4. 易支付填写渠道完成时间的时区（`epay_timezone`，例如经渠道确认的 `Asia/Shanghai`），然后保存。

两点必须知道：

- **后台保存的配置优先于环境变量。** 数据库里一旦有保存过的配置，再改 `.env` 是不生效的。
  如果坚持用环境变量，必须先确认数据库里没有已保存的支付配置。
- 密钥输入框不回显旧值，只显示「是否已配置」。留空表示保留原值，只有明确勾选清除才会删除。

若用 Stripe，还需要在 Stripe Dashboard 创建 Webhook 端点：

- 地址：`https://<PAYMENT_PUBLIC_URL>/api/payment/stripe/webhook`
- 订阅事件：`checkout.session.completed`、`checkout.session.async_payment_succeeded`
- 把端点生成的 `whsec_...` 填回 `STRIPE_WEBHOOK_SECRET`

### 第 2 步 连通性核对（不产生任何订单）

按顺序确认：

1. `ENABLE_GATEWAY` 为开启状态。支付回调路由挂在网关模块下，未开启时这些路由不存在。
2. `APP_ENV=production`。mock 渠道在生产不可达；这是刻意设计，不要为了联调放开。
3. 两个回调地址从公网可达且**原样透传**：
   - `https://<PAYMENT_PUBLIC_URL>/api/payment/epay/notify`（GET 与表单 POST）
   - `https://<PAYMENT_PUBLIC_URL>/api/payment/stripe/webhook`（POST）
4. 反向代理 / WAF / 中间件不得改写请求体。Stripe 用**原始请求体**验签，任何一层重写或
   重新序列化 body 都会让验签恒失败（表现为回调 400，且重投一万次也不会好）。
5. 管理后台「支付设置」页能读到渠道配置且显示为已配置。

### 第 3 步 小额真实验收

用渠道沙箱，或真实渠道的最小金额跑完下面五条。每一条都要看到预期结果再继续：

1. **正常支付**：下一笔真实订单并完成支付。预期：订单变为 `paid`、有效期正确、
   审计出现 `payment.settled` 且 `source=provider_callback`。
2. **重复通知**：让渠道重投同一条通知（或在渠道后台点「重发」）。预期：仍返回成功，
   有效期**不变**，`payment.settled` 不新增。
3. **取消返回**：在收银台取消。预期：订单保持 `pending`，浏览器跳转不触发结算。
4. **伪造通知**：手工构造一条签名错误的通知。预期：400，订单不变，审计出现
   `payment.callback_rejected`。
5. **金额不符**：构造一条签名正确但金额不同的通知。预期：400，订单不变，
   审计 reason 为 `amount_mismatch`。

第 4、5 条可以用 `scripts/payment_switchover_drill.py` 里 S6 的报文形状做模板，把
渠道地址与密钥换成真实值即可。

### 第 4 步 打开开关

渠道配置与验收都通过后，把 `PAYMENT_PROVIDER` 设为 `epay` / `stripe` / `epay,stripe`
（后台勾选保存，或改环境变量后重启）。这一步之后用户侧才能看到支付入口。

### 第 5 步 观察窗口

上线后 24 小时内看这几处：

- `orders` 中 `pending` 单的年龄分布。出现大量长时间 pending 说明回调没到达。
- 审计 `payment.callback_rejected` 的 `reason` 分布：
  - `unknown_order` 频繁出现 = 回调比落库快，属正常抖动；
  - `invalid_callback` 频繁出现 = 密钥或商户号配错；
  - `amount_mismatch` 出现 = 渠道口径与订单快照不一致，需要人工核对。
- 定时对账的运行摘要（应用日志 `[payment] reconcile run`）与审计 `payment.reconcile_run`。
- 管理后台订单页的异常单。「对账」按钮（`POST /admin/orders/reconcile`）可以手工触发一轮。

---

## 5. 回滚

按影响面从小到大：

1. **只停新下单**：在后台取消勾选渠道并保存。注意这**不会**阻止已创建订单继续接收
   付款通知，这是刻意行为，避免在途订单的钱变成无主资金。
2. **连回调一起停**：摘掉 `EPAY_KEY` / `STRIPE_WEBHOOK_SECRET`。验签无法进行，回调返回
   503，渠道会重投；把密钥填回去之后重投的钱仍然能结算。
3. **代码回滚**：切回上一版镜像。订单表不需要回滚，订单是事实记录，权益由
   `orders.status='paid'` 推导。

回滚前先处理未完成订单：更换商户、密钥或清除配置之后，旧订单在渠道侧就再也查不到了。

---

## 6. 幂等与重复投递的边界（值班时容易误判）

- 渠道重投同一条通知是**正常现象**，不是故障。结算本身幂等：重复回调不会重复延长有效期。
- 同一个渠道流水号被用来激活另一张单会被判为 `transaction_replay` 并拒绝。这既可能是
  攻击，也可能是渠道侧对账错乱，两种都不自动放行，需要人工核对。
- 订单一旦进入 `expired` / `failed`，有效回调也不再激活它。若用户在作废之后才完成支付，
  系统只记审计告警（`payment.reconcile_anomaly`），不自动结算。处理方式是在渠道后台核实
  这笔钱确实到账，再用管理后台的**补单**入口（`POST /admin/orders/fulfil`）救回。补单要求
  渠道能证明付款；运营者单方面确认走的是另一条审计路径（`operator_override`）。

---

## 7. 上线后的密钥管理

- 商户密钥只允许存在于两处：后台支付设置（存于 `data/chat2api.db` 的 `meta` 表）或
  环境变量。不得提交到仓库。
- 接口与审计都不输出密钥；但**数据库备份包含商户凭据**，备份按密级管理。
- 更换商户或密钥之前，先处理完所有未完成订单。

---

## 8. 本仓库怎么自检

```bash
# 全链路演练（本地隔离环境，不需要任何真实凭据，退出码非 0 即未就绪）
PYTHONPATH=$PWD <venv>/bin/python scripts/payment_switchover_drill.py

# 支付相关测试
PYTHONPATH=$PWD <venv>/bin/python -m pytest tests/ -o addopts="" -q -k payment

# 全量测试
PYTHONPATH=$PWD <venv>/bin/python -m pytest tests/ -o addopts="" -q
```
