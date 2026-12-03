# 管理员权益处理

`gateway/admin_entitlement_ops.py` 提供 `/admin/entitlement-ops` 页面及
`/admin/api/entitlement-ops/{lookup,preview,commit,reconcile,operation}` 接口。

管理员先用邮箱或订单号查找用户，再明确选择 Plus 或 Pro 的一项权益。预览阶段只读；确认后才执行补时、故障换号或例外退款。每项命令必须带权益 ID、订单 ID、查询时的版本、原因和唯一 `operation_id`，提交还必须带 `confirmed: true` 与 CSRF token。

业务变更、操作记录、审计事件和用户通知在同一 SQLite 事务中提交。相同操作 ID 和相同参数会返回原结果；参数变化或版本过期会拒绝。审计或通知写入失败会回滚本地变更。

补时仅改变所选档次对应订单的到期时间。换号会重新检查档次、健康状态、Memory 关闭策略、车型人数和席位余量；原到期时间保持不变。退款金额以已核实收款为上限：线下退款只登记“已核实线下退款”，渠道退款先将订单置为 `refunding` 再调用渠道。渠道超时记录 `unknown`，对账仅使用 `query_refund`（缺少时保持未知），不会重发退款；普通付款查询不能作为退款证据。

操作结果和通知均不包含管理员密码、用户 seed、上游 token 或渠道原始错误文本。通知去重键为审计事件 ID。正式应用需要在 app 的 catch-all 路由之前 include 本模块的 `router`，并在通知种类与文案表中注册以下闭集事件：`entitlement_adjusted`、`refund_offline_recorded`、`refund_failed`、`refund_verification_pending`。

通知 `subject_type=entitlement`、`subject_id=entitlement_id`，`facts` 只有
`action`、`status`、`tier` 三个闭集字段。第一种事件分类为 `entitlement`，其余为
`transaction`。只有渠道明确返回 `succeeded` 才复用既有 `refund_resolved`。
事件直接通过同一连接写入；不使用另开 writer 且吞掉异常的通知便捷函数。

页面沿用已批准的 A 方向：左侧用户与分档权益，右侧操作和前后对照；手机上按顺序纵向展示。主操作依次为查找、选权益、预览、勾选确认。离开页面后可展开“找回已有操作”，按 ID 只读查询记录，再核实原渠道退款；不会重新发起退款。无需新视觉资产。

验证命令（在项目根目录，使用项目虚拟环境）：

```sh
PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest tests/test_admin_entitlement_ops.py -q
# app.include_router bridge 集成后运行保护验收：
PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest tests/acceptance/chatshare/test_tc_013_entitlement_operations.py -q
```

本模块没有实现支付供应商新的退款查询适配器。若供应商不提供
`query_refund(order, original_transaction_id) -> ProviderRefund`，未知状态保持未知。
部分金额退款也收回该订单全部剩余时长，预览会明确显示此影响。
