# 支付切生产演练记录

## 当前重放结果（2026-09-18）

已在集成基线 `67f4c44` 上更新演练样例并重放：**10/10通过，exit0**，未修改生产支付实现。

本地网关新增其真实模拟付款完成时间 `endtime`，后台明确配置UTC；临时库增加带Memory-off证明的合成供给和测试用户。S3/S7使用真实回调/查询/结算路径，断言 `verified_paid_at`、`service_start_at` 等于渠道时间，月套餐截止恰为该时间加30×86400秒；既有验签、重复、重放、退款及脱敏断言保留。

修改前在 `67f4c44` 重放为9/10：S0适配器自检、S7查询、S8退款已通过，只有S3旧样例未提供付款时间却断言立即有到期时间而失败。没有放宽产品的可信时间要求；下方2026-09-14的两个代码缺陷是历史事实，不再是当前状态。

在集成工作区重跑（虚拟环境可换为自己的路径）：

```sh
env -i PATH="$PATH" HOME="$HOME" TMPDIR="$TMPDIR" \
  PYTHON_DOTENV_DISABLED=1 PYTHONPATH="$PWD" \
  /Users/Zhuanz/chat-mirror/.venv/bin/python scripts/payment_switchover_drill.py
```

脚本在系统临时目录创建独立SQLite和回环TLS网关，不使用真实商户密钥，不读取仓库`.env`。它证明易支付适配器对已建模协议的本地端到端行为；Stripe在本演练中只验证客户端构造，其他Stripe语义由现有自动测试覆盖，真实渠道验收另行执行。演练日志为主仓库ignored `work/predeploy-live/payment-drill-current.log`，旧样例失败日志为 `payment-drill-67f4c44.log`。

## 历史记录（2026-09-14，不代表当前状态）


本文是一次**已经执行过**的演练的事实记录，不是计划。演练不接触任何真实商户，不修改
生产环境变量，不产生真实订单。

- 执行时间：2026-09-14 00:35 CST
- 代码版本：`b2645f0`（`main`）
- Python：3.13.12
- 执行命令：

```bash
PYTHONPATH=$PWD <venv>/bin/python scripts/payment_switchover_drill.py
```

- 结果：**通过 7 / 10**，退出码 1。三个失败阶段构成上线前的待修清单。

---

## 1. 演练环境

| 项 | 取值 | 说明 |
| --- | --- | --- |
| 工作目录 | `mktemp -d` 临时目录 | 仓库的 `templates/` 以软链方式只读引入 |
| 订单库 | 临时目录下的 SQLite | `FLEET_DB_PATH` |
| 审计库 | 临时目录下的 SQLite | `AUDIT_DB_PATH` |
| `APP_ENV` | `production` | 在**演练进程内**设置，用于模拟生产语义（mock 不可达）；未改动任何部署配置，也未写入 `.env` |
| 渠道地址 | `https://localhost:<随机端口>` | 演练脚本自建的本地回环 HTTPS 网关（自签 CA），全程不出机器 |
| 商户凭据 | 脚本内合成的 `drill-only` 假值 | 非任何真实商户的值 |
| 真实网络请求 | 0 | 未连接任何外部支付网关 |

演练结束后 `git status` 与演练前一致：没有文件被写入仓库。

---

## 2. 演练内容与结果

本地网关实现了易支付的三个端点：`/submit.php`、`api.php?act=order`、`api.php?act=refund`。
它只回答「渠道侧事实」，不做任何裁决，位置与真实网关一致。

| # | 阶段 | 结果 | 观察 |
| --- | --- | --- | --- |
| S0 | 渠道适配层自检：出站 HTTP 与 Stripe 客户端可被构造 | **FAIL** | 两个缺陷，见第 3 节 |
| S1 | 后台支付设置写入（真实 save 路径）并即时生效 | PASS | 配置来源 `environment` → `database`，无重启生效；可用支付方式 `['alipay', 'wxpay']` |
| S2 | 下单：服务端定价 + 签名 + 跳转地址可被网关复算 | PASS | 跳转 `https://localhost:<port>/submit.php`，金额 `99.00`，签名可复算 |
| S3 | 回调验签通过 → 结算 + 权益落地 + 渠道流水号落库 | PASS | 订单 `paid`，有效期至 2026-10-14，审计 `payment.settled` 且 `source=provider_callback` |
| S4 | 重复回调幂等 | PASS | 3 次重投全部 `200 success`，有效期不变，`payment.settled` 仅 1 条 |
| S5 | 重放防护：同一流水号不能激活第二张单 | PASS | 第二张单保持 `pending`，流水号未绑定，审计 `reason=transaction_replay` |
| S6 | 篡改 / 伪造签名 / 错商户号 / 未付款状态一律拒绝 | PASS | 五种畸形报文全部 `HTTP 400` |
| S7 | 掉单恢复：回调丢失后由对账兜底补结算 | **FAIL** | 对账摘要 `settled=0, unknown=3` |
| S8 | 退款：渠道确认退款成功 → 权益回收 → 订单置 `refunded` | **FAIL** | `failed: provider_unavailable` |
| S9 | 凭据不泄漏：日志与审计中不出现商户密钥 | PASS | 审计 13 条记录与运行输出中均无密钥原文 |

原始输出：

```
==============================================================================
支付切生产演练结果（本地隔离环境，未接触任何真实商户）
==============================================================================
  [FAIL]  1. S0  渠道适配层自检：出站 HTTP 与 Stripe 客户端可被构造
          AssertionError: _http_get_json -> NameError: name 'configs' is not defined；_stripe_client -> TypeError: _stripe_client() missing 1 required positional argument: 'settings'
  [PASS]  2. S1  后台支付设置写入（真实 save 路径）并即时生效
          配置来源 environment -> database，无重启生效；可用支付方式 ['alipay', 'wxpay']
  [PASS]  3. S2  下单：服务端定价 + 签名 + 跳转地址可被网关复算
          跳转 https://localhost:64118/submit.php，金额 99.00，签名可复算
  [PASS]  4. S3  回调验签通过 -> 结算 + 权益落地 + 渠道流水号落库
          订单 paid，有效期至 2026-10-14，审计记 source=provider_callback
  [PASS]  5. S4  重复回调幂等：成功返回且不重复延长有效期
          3 次重投全部 200 success，有效期不变，payment.settled 仅 1 条
  [PASS]  6. S5  重放防护：同一渠道流水号不能激活第二张单
          第二张单保持 pending，流水号未绑定，审计 reason=transaction_replay
  [PASS]  7. S6  篡改 / 伪造签名 / 错商户号 / 未付款状态一律拒绝
          伪造签名 -> HTTP 400；事后篡改金额 -> HTTP 400；事后篡改流水号 -> HTTP 400；别人的商户号 -> HTTP 400；未付款状态 -> HTTP 400
  [FAIL]  8. S7  掉单恢复：回调丢失后由对账兜底主动查询渠道并补结算
          AssertionError: 对账摘要 {'checked': 3, 'confirmed': 0, 'settled': 0, 'expired': 0, 'unpaid': 0, 'unknown': 3, 'anomaly': 0, 'errors': 0, 'skipped': 0}
  [FAIL]  9. S8  退款：渠道确认退款成功 -> 权益回收 -> 订单置 refunded
          AssertionError: failed: provider_unavailable
  [PASS] 10. S9  凭据不泄漏：日志与审计中不出现商户密钥
          审计 13 条记录与运行输出中均无密钥原文
------------------------------------------------------------------------------
  通过 7 / 10   <- 失败阶段即上线前的待修清单
  隔离工作目录：/var/folders/.../T/payment-switchover-drill-ot7c1y38
```

---

## 3. 失败阶段的分析

三个失败阶段同源：`utils/payment_providers.py` 的两个出站调用辅助函数从来没有被正确执行过。
这两个函数都位于合作伙伴的独占范围，本次准备**没有修改**该文件。

### 3.1 `_http_get_json` 缺少 `configs` 导入

- 定义在第 60 行；第 69 行求值 `timeout=configs.payment_query_timeout_seconds`，而该模块
  从未导入 `configs`。
- 直接调用即 `NameError`，且在发出任何网络请求**之前**抛出。
- 两条调用路径都把它吞掉：
  - `EpayProvider.query`（第 181 行 `except Exception`）→ 返回 `QUERY_UNKNOWN`；
  - `EpayProvider.refund`（第 239 行 `except Exception`）→ 返回 `REFUND_FAILED / provider_unavailable`。
- 后果：**易支付的主动查询与退款全部失效**。对账兜底在易支付上是一个静默空操作：
  回调丢失时用户付了钱、订单永远停在 `pending`，而且不产生任何告警。S7 的
  `unknown=3` 正是这个现象：三张单都查不动，全部按「未知」处理，订单保持原样。
- S8 的 `provider_unavailable` 也来自这里：退款请求根本没有发出去，演练网关侧
  `refunds` 列表为空。这一条同时说明「退款」这个已经暴露给运营的管理功能当前不可用。

### 3.2 `_stripe_client` 调用缺少参数

- 定义在第 75 行，签名要求 `settings`；调用点在第 316 行与第 381 行，均为 `_stripe_client()`。
- `TypeError` 同样被宽泛的 `except Exception` 吞成「未知」/「渠道不可用」。
- 后果：Stripe 的主动查询与退款全部失效，与 3.1 同构。

### 3.3 为什么既有的 1404 例测试没有拦住

`tests/test_real_payment_providers.py` 里的 `_epay_query_stub` 与 `_stripe_stub` 用
monkeypatch 替换了 `_http_get_json` 与 `_stripe_client` **本身**。被测的是「渠道回包怎么
被解释」，而这两个函数体从未被执行过。测试覆盖的是它们的调用者，不是它们自己。

修好之后，本演练的 S0 / S7 / S8 可以作为验收门槛：它们走的是真实函数体。

---

## 4. 本次演练证明了什么、没有证明什么

**已经证明**（在隔离环境下，走的是生产代码路径）：

- 配置写入到生效不需要重启，且后台配置覆盖环境变量。
- 下单金额只来自服务端订单快照，跳转链接的签名可被网关复算。
- 回调入口的验签覆盖整份报文：事后篡改、伪造签名、错商户号、未付款状态全部拒绝。
- 重复投递幂等，且不会重复延长有效期。
- 同一渠道流水号无法激活第二张单。
- 结算、审计与渠道流水号旁路索引按预期落库。
- 商户密钥不出现在审计与运行输出中。

**没有证明**（需要真实凭据才能做，见 runbook 第 3 步）：

- 真实渠道的协议细节：易支付各分支的字段命名差异、Stripe 真实事件的字段形态。
- 网络路径：公网回调可达性、反向代理是否改写请求体（Stripe 验签依赖原始 body）、
  渠道侧超时与重投节奏。
- 真实金额、真实结算、渠道后台的退款实际操作。
- 对账兜底与退款在真实渠道上的行为。S7 / S8 覆盖的正是这两条路径，所以在第 3 节的
  两个缺陷修复之前，它们在真实渠道上同样是未验证的。

---

## 5. 复现方式

```bash
cd <repo>
PYTHONPATH=$PWD <venv>/bin/python scripts/payment_switchover_drill.py
echo $?      # 0 = 就绪；1 = 存在待修阶段
```

脚本自我隔离：临时工作目录、临时 SQLite、本地回环 HTTPS 网关、合成凭据。它不需要
网络，也不会读取或写入仓库里的 `.env`。
