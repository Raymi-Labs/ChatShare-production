# 支付成功时间证据与自动补核实

套餐从渠道成功付款时间起算。回调收到时间、浏览器时间、Stripe Checkout/PaymentIntent 创建时间和易支付 `addtime` 都不能代替付款成功时间。缺证据时保存收款事实，订单为 `paid`、交付为 `pending_time_verification`，不生成有效期、不分配 Seat；已有已核实事实也不会因后续查询失败被清空。

## Stripe

验签通过的已付款 Checkout 通知先取其 PaymentIntent，再查询 `payment_intent.succeeded` 事件。`Event.created` 是这里采用的支付成功事件时间，回调和主动查询使用同一来源，不能以 Checkout 事件到达时间替代。事件、PaymentIntent、本站订单号、金额、实收金额、币种和 test/live 环境必须一致；本实现不支持 Connect，带 connected account 的事件不能作为证据。事件 ID 放在内部 `ProviderCallback.time_evidence_id`，不读取客户提交的同名字段。

事件列表按 `starting_after` 分页，每页 100 条，最多 100 页；查询从 PaymentIntent 创建时间与近 30 天窗口的较晚者开始。每次调用沿现有支付查询超时。API 查询失败、达到扫描上限、无匹配事件或事件已超过可取回窗口时，时间保持未知。受限 API key 需有读取 PaymentIntent、事件及原有 Checkout 下单权限。后台仍订阅两个 Checkout 完成通知即可，成功时间另从 Events API 核验。

来源：[Event 对象](https://docs.stripe.com/api/events/object)、[事件类型](https://docs.stripe.com/api/events/types)、[事件列表与 30 天限制](https://docs.stripe.com/api/events/list)。这些语义不代表本项目已经做过真实商户收款验证。

## 易支付

在管理员「支付设置 → 易支付 → 渠道完成时间的时区」填写渠道确认的 IANA 时区，例如 `Asia/Shanghai`。默认留空；旧后台配置自动按空值读取，不猜操作系统时区，也不默认中国时区。该配置属于现有后台支付快照，保存后即时生效；非法 IANA 名称拒绝保存。

通知须先通过原有 MD5 验签，再以服务端商户凭据查询 `api.php?act=order&out_trade_no=...`。只有成功状态、商户、订单、交易流水、金额匹配，才解析查询结果的 `endtime`。原通知的自定义 `paid_at` 和查询中的 `addtime` 都不能填补缺口。未设置时区时不做仅为补时间的通知查单，保持待核实；定时查单仍可核实收款状态。夏令时重复或不存在的墙上时刻、非法日期、未来时间都不采信。查询失败不抹掉有效签名已经证明的收款。

证据 ID 是商户、订单、流水、规范金额、币种、`endtime` 与时区的摘要，不含商户密钥；补核实时持久保存该 ID 和 UTC 时间。来源：[易支付 V1 部署协议说明](https://pay.ihuacn.com/doc.html)。这是公开协议样本，不代表已验证运营者所选网关的具体版本与时区；启用前须在测试商户核实查询回包。

## 自动恢复与事务边界

`payment_store.verify_receipt_time(provider, transaction_id, paid_at, time_source, evidence_id, now=...)` 是内部可信适配器操作，只允许已有款项从未知时间变为已核实时间，不能修改金额、订单、币种、收款收到时间或已核实的时间。普通 `settle_verified_payment` 仍对不同时间的重放报 `receipt_conflict`。

补核实以 `BEGIN IMMEDIATE` 原子完成款项事实、订单有效期重建、权益关联和 `payment_receipt_time_verifications` 审计。任一步失败全部回滚；重复或多进程竞争只有一个成功。已退款/关闭订单、已有人工作出的有效期改动不会被该操作复活或覆盖。`get_receipt_time_verification` 可通过新连接读取原时间、新时间、来源、证据 ID 和核实时间。

HTTP 回调与定时对账都先校验新适配器事实和旧款项的金额身份，再明确调用补核实，最后调用既有 `_fulfil_order` 分配对应档位 Seat。对账同时扫描原 `pending` 订单及已收款但时间待核实的订单，两类各受本轮 batch 上限约束；不会因订单已变为 `paid` 而永远漏查。时间修复自身不分配 Seat，因此容量不足时仍保留正确付款起点和既有待交付路径。

本轮未进行真实付款或退款。验收使用真实签名、SQLite、HTTP 回调和调度业务函数，仅替换 Stripe/Epay 远端传输。复跑：

```sh
PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -o addopts='' -q \
  tests/acceptance/chatshare/test_tc_006_provider_time.py \
  tests/acceptance/chatshare/test_tc_006_payment_http.py \
  tests/test_payment_provider_time.py tests/test_payment_settings.py
```
