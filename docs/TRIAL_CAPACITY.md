# 试用与正式席位容量

试用是临时账号绑定，不出售、不占正式席位。健康且 Memory 已验证关闭的同档账号，即使 shared 席位已满，仍可接收试用。正式 shared 容量未配置也不阻断试用。已有独享 active、holding 或有效待支付订单预留的账号不接收试用；同账号 identity 的 sibling token 使用同一规则。旧试用绑定不豁免独享与 Memory 校验。

销售容量判断包括有效付费席位、保留席位及有效订单预留。全局已占席位快照为 active + holding，订单预留体现在分 SKU 销售容量中。后台 `seats.trial` 和试用明细继续显示试用；`occupied`、账号 `seats_used` 和销售余量不计试用。

`trial_reservations.status = reserved` 表示尚未终结的试用。它通过 `seed → users.current_account` 关联账号及 sibling token，临时阻止该账号出售或激活为 solo，也阻止后台删除；不减少 shared 销售容量。这个临时禁售不计作正式 `used`，因此 solo 的 `capacity - used` 不一定等于 `vacant`。released / settled 历史不会锁住账号，未绑定账号的 reservation 不会锁住整个池。

试用剩余额度由试用账本负责准入；路由不会再次减去 reserved，第三次已经预留的请求仍能完成。在途请求关联已有账号时，路由保留原绑定；原账号不再合格或要求强制换号时明确拒绝，不把旧执行的锁转移到另一账号。没有在途任务时可以重新挂载；会话索引和历史账号归属不改写。

## 当前关联边界

reservation 尚未保存不可变的执行账号，只能关联当前绑定。保护范围是生命周期选号、订单容量预留与后台删除；这不是完整的执行任务恢复。进程死亡、执行状态 unknown、其他管理路径直接改写绑定，以及绑定前准入的 reservation，都需要后续 task / execution-account 设计处理，不能据此宣称已具备完整恢复能力。旧绑定后来售为 solo 时，已在准入阶段产生的 reservation 会使当前请求拒绝；释放该 reservation 后可以重新选择其他账号，不强求旧试用历史继续可读。

## 验证

```sh
PYTHON_DOTENV_DISABLED=1 python -m pytest -o addopts= -q \
  tests/acceptance/chatshare/test_tc_005_trial_capacity.py \
  tests/test_trial_capacity_policy.py
```

全部使用独立 SQLite 与合成账号，不调用真实上游。
