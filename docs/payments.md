# 易支付与 Stripe 支付配置

本项目参考 newapi 的易支付签名支付、Stripe Checkout 和异步回调流程，以 Python 实现并复用现有订单及套餐履约逻辑。两种渠道可同时启用。当前商城以人民币定价，仅支持 CNY；不提供自动换汇、自动续订或退款入口。

## 后台配置（推荐）

升级到 `v1.8.8-beta5` 后，登录管理后台，在左侧点击 **支付设置**，也可直接访问 `/admin/payments`。配置了 `API_PREFIX` 的实例使用 `/<API_PREFIX>/admin/payments`。

1. 填写网站公网 HTTPS 地址。
2. 按需勾选易支付或 Stripe，并填写对应商户信息；两者可以同时启用。
3. 易支付选择支付宝、微信支付中的至少一种。Stripe 则把页面生成的 Webhook 地址和两种事件填入 Stripe 后台。
4. 点击 **保存设置**，看到成功提示后立即生效，无需重启。

密钥输入框不回显旧值，只显示是否已配置；留空保留原值，明确勾选清除才能删除。已启用渠道缺少必要配置时不能保存。多人同时编辑时，过期页面会提示重新加载，避免覆盖其他管理员的新设置。

首次打开读取环境变量；后台保存后，完整配置保存在现有 `data/chat2api.db`（或 `FLEET_DB_PATH` 指定数据库）的 `meta` 表中，优先于环境变量。重启容器仍然保留，多个进程共享同一数据库时均读取最新配置。密钥随数据库存储，接口与审计不输出密钥；请按包含商户凭据的数据管理数据库及其备份。

仅关闭渠道开关会停止新下单；保留原有有效商户配置时，已创建订单仍可接收签名付款通知。更换商户、密钥或清除配置前，请先处理未完成订单。

后台页面的存在不会自动开启商城入口；实例仍需按原部署配置启用 `ENABLE_GATEWAY` 才能使用结算与支付回调路由。

### 域名与反向代理

支付后台以管理员登录身份和保存请求的 CSRF 令牌进行授权，不再要求浏览器 Origin 与内部 HTTP 地址一致。HTTPS 终止、多层代理、内部域名及端口改写不会因为这项校验阻止保存，无需为支付设置逐层追加代理 IP。

支付后台与公共 API 使用独立的浏览器访问边界：后台响应不输出允许跨域读取的 CORS 头，跨域预检被拒绝，普通跨站表单无法提交必需的 CSRF 请求头，并禁止页面被外站嵌入。公共 API 原有 CORS 行为保持不变。

## 通用配置

也可在尚未保存后台配置时，通过部署环境设置以下变量并重启服务（Docker Compose 可通过 `env_file: .env` 或 `environment` 传入）：

```dotenv
APP_ENV=production
PAYMENT_PROVIDER=epay,stripe
PAYMENT_CURRENCY=CNY
PAYMENT_PUBLIC_URL=https://shop.example.com
```

`PAYMENT_PROVIDER` 可单独设为 `epay` 或 `stripe`，留空关闭支付。结算页只展示已启用且配置完整的方式。域名必须为公网 HTTPS 地址，不含查询参数。密钥仅放在服务端环境变量中，不能提交到仓库。生产环境禁止 mock。

## 易支付

兼容易支付传统 MD5 商户接口，配置：

```dotenv
EPAY_URL=https://pay.example.com
EPAY_PID=你的商户ID
EPAY_KEY=你的商户密钥
EPAY_METHODS=alipay,wxpay
```

`EPAY_URL` 是网关基础地址，不包含 `/submit.php`。支付宝和微信可按需只启用一种。系统签名后跳转到网关 `/submit.php` 收银台，并自动传入通知及返回地址。

异步通知地址：`https://shop.example.com/api/payment/epay/notify`，支持 GET 和表单 POST。只有 MD5 签名、商户 ID、`TRADE_SUCCESS`、订单支付方式和金额全部符合才会结算。成功返回纯文本 `success`，拒绝返回 `fail` 或非 2xx，数据库故障返回 500 以便重投。

## Stripe

```dotenv
STRIPE_SECRET_KEY=sk_test_替换为实际密钥
STRIPE_WEBHOOK_SECRET=whsec_替换为实际Webhook签名密钥
```

在 Stripe Dashboard 创建 Webhook 端点：

`https://shop.example.com/api/payment/stripe/webhook`

订阅事件：

- `checkout.session.completed`
- `checkout.session.async_payment_succeeded`

将该端点的签名密钥填写到 `STRIPE_WEBHOOK_SECRET`。它与 API 密钥不同。测试和正式环境必须使用各自匹配的 API/Webhook 密钥。上线前先用 Stripe 测试环境验收，正式收款再替换为正式密钥。

系统通过 Checkout Session 的动态价格传入订单人民币金额，无需预建 Price ID，并关闭自动币种转换；价格按元转为分，使用订单号作为幂等键。服务器使用 Stripe SDK 对原始请求体验签，并验证时间戳。尚未付款的 completed 事件不会开通套餐，后续异步成功事件才会结算。

官方文档：[Webhook 签名与原始请求体](https://docs.stripe.com/webhooks)。

## 订单与验收

订单保存下单时的渠道、支付方式、金额和币种。相同用户、套餐、价格、渠道、支付方式和币种下，未超时订单可复用。切换方式生成独立订单。旧库启动时自动补充可空快照列，已付订单权益保留；没有渠道快照的历史订单不能通过真实支付回调结算，应重新下单。

支付完成或取消后返回订单页。浏览器跳转不会触发结算；如通知尚未到达，请刷新查看。支付成功但账号分配失败时保留付款事实，通过 Dashboard 的重试分配入口恢复。重复回调不会重复延长套餐，同一流水不能结算另一张订单。

`ORDER_PENDING_TTL` 控制本地下单复用、页面过期展示与待支付席位预约的有效期，不代表支付平台已关闭交易。平台后来发出的有效付款通知仍可处理数据库中尚处于 pending 的订单：结算会在同一个 SQLite 写事务中先重新取得容量，再转为 paid 并开通权益。若席位已被其他人占用，订单保持 pending，回调返回 HTTP 500 让渠道重投；已验证的渠道流水仍保留，不能把渠道可能已收款误报成付款失败或本地权益已开通。容量恢复后重投可完成结算，重复通知不会重复延长权益。若持续没有容量，运营者应按现有订单核对与退款流程处理；系统不会静默吞掉回调或自动退款。

部署验收请分别检查：收银台跳转、取消返回、真实测试回调、重复通知、金额不符拒绝、支付后套餐状态。自动测试使用签名模拟数据，未连接真实商户进行扣款。
