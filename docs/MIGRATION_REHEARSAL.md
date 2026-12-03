# 本地离线迁移演练

本工具落实 [SOLUTION_DESIGN.md](SOLUTION_DESIGN.md) §11.1–11.2 的副本演练，**不实施生产迁移**。输入 SQLite 源库只读；SQLite backup API 同时读取主文件和已提交的 WAL。候选副本在独立进程运行现有 `store.init_db()` 和 `sync_user_entitlements()`，不启动应用、不刷新凭据、不发送邮件、不请求上游。

从仓库根目录运行（也支持脚本绝对路径）：

```sh
PYTHON_DOTENV_DISABLED=1 .venv/bin/python scripts/rehearse_migration.py rehearse \
  /absolute/private/source.sqlite /absolute/private/rehearsal
```

输出目录必须新建或属于本工具的既有演练，权限为 `0700`。`snapshot.sqlite`、`candidate.sqlite`、`report.json`、登记清单和锁文件为 `0600`。快照与候选包含完整私有资料，不可提交 Git、公开下载或附在报告中。报告只包含本站订单 ID、计数、到期时间、摘要、冲突代码和本地路径；不含邮箱、seed、上游凭据、聊天标题或正文。

`status=ready` 表示本次副本对账一致且两次迁移摘要相同，不代表用户已验收或可以部署。对账包括用户数、金额分币种、原始订单到期、档位账号数量、绑定的生效/保留/预占数量、试用总额/已用/在途、已知/无法确定归属的历史及用量条数。额外核对每个旧表原有字段，允许新增列和必要迁移 meta，禁止旧业务字段被悄悄改写。

`ambiguous_seed_owner`、`orphan_order`、`mixed_vehicle_terms`、未知套餐/币种、金额错误、绑定异常、非幂等或对账不一致都会返回 `conflict` 并退出 `2`。无法归属的历史只列 `unresolved_conversations`，不伪造归属，也不单独阻断整个演练。处理冲突需要在业务事实核实后修正源或指定新的离线副本，再选新演练目录；本工具不猜归属。

同一源内容、同一输出目录可复跑；会复用快照与稳定 ID。源或候选出现外部新写入时，拒绝复用旧登记基线，要求向前核实或另建演练目录。不会自动删除旧演练资料。

```sh
.venv/bin/python scripts/rehearse_migration.py migrate /absolute/private/rehearsal/candidate.sqlite
.venv/bin/python scripts/rehearse_migration.py fingerprint /absolute/private/rehearsal/candidate.sqlite
```

`fingerprint` 计算完整数据库结构与所有列值的 SHA-256，包含秘密字段，但只输出摘要；逻辑内容一致时不受 WAL、checkpoint 或物理页面布局影响。未登记的库不能传给 `migrate`。

## 离线候选恢复

只在本工具登记的候选副本上演练回退。使用报告中的 `candidate_fingerprint`：

```sh
.venv/bin/python scripts/rehearse_migration.py restore \
  /absolute/private/rehearsal/snapshot.sqlite \
  /absolute/private/rehearsal/candidate.sqlite \
  --expected-fingerprint '<report.json 中的 candidate_fingerprint>'
```

工具拒绝源库、任意其他库、软链接、硬链接、换过 inode 的目标和被篡改的快照。目标上持有 SQLite 排他写事务后才重新计算全库摘要，随后在同一事务恢复结构与数据，完整摘要及 integrity check 匹配才提交；不使用路径替换绕过其他 SQLite 连接的锁。遇到写锁返回 `busy`，可在离线写入结束后重试；有新付款、补时、凭据轮换、试用结算或任何其他内容改变则返回 `new_writes`，旧快照不覆盖新事实。即使调用者换成新摘要也不允许越过登记基线。

这不是通用在线逆迁移器。仅支持本应用的普通 SQLite 表结构；出现无法完整还原的额外结构时事务回滚，保留候选。实际维护窗口、暂停新写、可靠接收支付回调、清空在途和不可变版本发布仍按 Release Plan 单独执行。本脚本不会切流量、暂停服务或恢复生产库。

## 验证

```sh
PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -o addopts= -q \
  tests/acceptance/chatshare/test_tc_016_rehearsal.py tests/test_migration_rehearsal.py
```

保护测试使用临时旧 schema、真实未 checkpoint WAL、两次真实迁移、各类新写入和两个 SQLite 连接的真实写锁竞争。所有测试仅操作临时目录。
