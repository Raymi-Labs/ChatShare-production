# 保留期后会话清理

`utils.retention_cleanup` 是尽力执行的旁路。`seat_store.reconcile` 在同一 SQLite 写事务中释放旧席位、递增绑定代次、登记旧代次清理任务。事务回滚时三者一起回滚；席位的重新分配不等待网络清理。

只有真实 `ChatAccess.save_conversation` 成功写入时，在同一事务登记的 `owner/account_id/entitlement_id/generation` 才构成清理依据。当前没有可靠的持久化文件归属索引，因此不会删除任何文件，也不会从临时上传 URL、号池账号、历史未知记录反推归属。试用记录不进入正式席位清理。

每次出网前取得独占的持久化资源 claim，并重新核对本地会话归属、已登记代次、同账号新绑定以及持久化的在飞研究任务。归属变化、同账号已恢复服务或仍有研究依赖时跳过该资源，不占席位、不生成管理员待办。正在删除的记录拒绝重新登记；成功后保留本地不可复活的会话墓碑。

每个资源最多尝试三次；失败五分钟后才可再尝试。claim 有六十秒租期，单次出网最多十五秒，单轮至多五十项或四十五秒。进程崩溃消耗已登记次数，旧 claim 过期后可恢复；第三次之后不会再发请求。失败只记录固定枚举，不存储或打印上游异常正文、Cookie 或凭据。失败不修改账号健康、订单、余额、试用次数或通知。

真实启动函数 `api.chat2api.app_start` 每六十秒调度 `run_pending`，同一进程只运行一轮。每轮先轮转检查至多五十位源订单已到期的正式席位用户，在写锁内重新读取续费，再释放和入队；用户不回 Dashboard 也会执行。不同进程通过 SQLite claim 排除重复提交，等待网络时不持有数据库写锁。

适配器按稳定 account_id 查找当前凭据清单中的 AT，沿用现有 Cookie、代理和指纹路径，对单个 `/backend-api/conversation/{id}` 发送 `PATCH {"is_visible":false}`。缺少 AT 或已知过期时失败重试，由现有维护任务负责刷新；清理本身不会触发可能降低账号健康状态的凭据刷新。这里的 deleted 指上游确认隐藏/删除单会话，**不是物理抹除服务商数据**。200 记 deleted，404 记 absent，其余状态或网络异常走限次失败。不会调用清空账号历史接口。分布式网络无法保证恰好一次，上游成功、本地写回前崩溃时可能重发同一幂等隐藏操作。

本轮验证只使用隔离数据库和本机 HTTP 服务。受保护 TC012 覆盖释放/续费竞态、事务回滚、归属和代次复核、在飞依赖、文件不猜测、200/404 和失败限次；补充测试执行真实启动注册和真实 PATCH HTTP 适配器，并覆盖双 Worker、取消、崩溃和登记回滚。没有执行真实共享账号的删除实验；官方站点对该请求的实际接受情况仍需在获准的一次性合成会话上验证，不能将本机 HTTP 证据当成官方删除成功。

从仓库根目录执行（测试框架会切换到临时数据目录）：

```sh
PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -o addopts= -q \
  tests/acceptance/chatshare/test_tc_012_cleanup.py \
  tests/test_retention_cleanup.py tests/test_chat_access.py tests/test_chat_companions.py
```

诊断只需 `get_job(entitlement_id, generation)` 和 `list_results(job_id)`；无需给管理员增加清理失败任务。不要为了重试手动修改计数或在真实库运行测试夹具。
