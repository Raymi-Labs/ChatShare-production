# 稳定标识增量

本批为旧数据模型增加稳定标识，保留 token、email、Seed 的既有调用方式和路由行为，不迁移订单、权益或会话归属的权威键。

| 数据 | 新字段 | 当前承诺 |
| --- | --- | --- |
| `accounts` | `account_id` | 本地随机 128 位标识，主凭据正常轮换时保持不变 |
| `accounts` | `credential_version` | 初始为 1，每次主键 token 实际变化递增 1 |
| `user_auth` | `user_id` | 本地随机 128 位标识，密码、套餐、状态及 email/Seed 更新不重新生成 |

ID 是 SQLite `randomblob(16)` 的 32 字符十六进制表示，不由邮箱、workspace 或凭据派生，不是访问凭证。`accounts.account_id` 是 **本地** ID，与上游 JSON 内的 `account_id` 不同。两个同邮箱、不同 workspace 的账号行不会因此合并；已有重复账号行也不会自动协调成一个 ID。

`get_account`、`list_accounts` 和既有账号查询返回 `account_id` 与 `credential_version`；`get_user_auth`、`get_user_auth_by_seed`、`list_user_auth` 返回同一行的 `user_id`。这些新增字段不在公开部分更新白名单中，普通 upsert/annotation 不能覆盖标识或指定凭据版本。

## 初始化与兼容

`store.init_db()` 调用 `utils/stable_identity.py`。该增量在一个 `BEGIN IMMEDIATE` 事务内补列、回填、建立唯一索引和触发器，失败时回滚本增量，重复初始化不再生成已有 ID。回填不修改订单金额、到期时间、试用消耗或原行的业务时间戳。

SQLite 的插入触发器覆盖 DAO、管理员导入直接 SQL 和旧库存导入路径；token 更新触发器保持源 ID 并递增版本。因此正确性不依赖某一个 Python DAO 调用。元数据更新和同值 token 更新不递增版本。直接删除再插入或 `INSERT OR REPLACE` 重建行属于新建记录，会获得新 ID；旧库一次性库存迁移的幂等保护仍由原流程负责。

旧版本代码能够忽略这些新增列；不要在回滚代码时删除新增列或触发器。未来部署会在应用初始化时执行这个数据库增量，本次代码及测试不代表已经迁移生产库。

## 凭据轮换

`rename_account` 在原事务中搬移绑定、聊天引用、探针和标签，并通过 token 更新触发器保持 `account_id`、递增版本。重复调用或不存在的源记录返回 `False`，不再次递增。

目标 token 已存在时，只允许吸收没有账号业务元数据、没有用户/会话/用量/探针引用、版本仍为 1 的裸 refresh 缓存残留行；明确的 workspace 冲突也拒绝。合并保留源账号的 ID、健康状态和业务元数据，仅允许目标的刷新缓存接替旧缓存。遇到完整账号或已被引用的目标返回 `False`；任意后续写入失败，源、目标、版本和关联更新一同回滚，不强行合并两个账号。

`credential_version` 此阶段只表示主凭据 token 的轮换次数，不包括 `refresh_info` 内 AT 的每次刷新，不是多凭据刷新 CAS，也没有迁移所有外部引用到稳定 ID。旧的邮箱去重、容量归组和 token 路由仍沿用原规则，后续迁移必须单独核对。

## 验证

在仓库根目录执行；测试使用合成凭据及临时 SQLite，不读取真实账号：

```sh
env PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -o addopts= -q \
  tests/acceptance/chatshare/test_tc_016_identity.py tests/test_stable_identity.py \
  tests/test_store.py tests/test_user_sessions.py tests/test_capacity_account_identity.py \
  tests/test_rotation_account_migration.py tests/test_order_capacity_reservations.py
```

独立验收覆盖持久化、重启幂等、注册、轮换和业务数据不变；补充回归覆盖直接 SQL、不可公开覆盖标识、目标冲突与事务中途失败回滚。管理员导入路径另由 `tests/test_admin_pool_ops.py` 与 `tests/test_admin_pool.py` 验证。
