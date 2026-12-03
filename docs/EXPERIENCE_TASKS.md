# 持久试用任务核心

`utils/experience_tasks.py` 保存已准入试用的执行身份和恢复状态。它接收已有 `trial_reservations`，不另建赠额账本，不创建正式 Seat/Hold，不访问上游，也不提供浏览器公开接口。

`attach_attempt` 在同一 SQLite 事务中校验 reservation 的 email/seed、当前绑定 account_id，建立 attempt，并把 reservation.instance_id 从进程 PID 所有权移交为 `task:<attempt_id>`。已有孤儿回收明确跳过非 PID 标识，因此进程死亡不会把持久研究直接退款。一个 reservation 只能归属一个 attempt；重复相同 attach 幂等，身份变化拒绝。账号以稳定 account_id 保存，凭据轮换不改变执行归属。初次 attach 到调用间的崩溃窗口仍按旧进程回收，故必须先 attach 成功再发上游。

`acquire_lease` 返回高熵租约令牌，SQLite 写事务保证跨进程一个赢家；到期接管产生新令牌，旧令牌无法提交、观察、失败或核对。`record_submission` 在实际网络提交**之前**调用，只允许一次，提交结果未知也不盲发第二次。`observe` 由上游适配器提供权威 running/unknown/completed 观察；已有 conversation/task ID 不得改绑。重复完成不重置结果窗口，迟到 running 不覆盖完成。

`finish_delivery(complete=True)` 只给服务端可信传输回调调用，不能接浏览器自报。需先有上游完整完成证据；它在同一事务中 CAS reservation、更新既有 grant.used、写一条 usage_events 并将 task settled。数据库失败全部回滚，不能留已扣次无使用记录的半结果。第三次已预留任务可完整交付，不重新检查新准入余额。无存档副本但确实完成传输仍可扣次；已交付后存档失败不返还。此增量 usage.account 写稳定 account_id，usage.kind 为 chat/research；接线时需统一既有旧凭据用量的查询投影。

可靠、非空 UTF-8 文本可作为内部恢复副本，最大 4 MiB；超限、空白、仅 ID/临时 URL 均不冒充可恢复副本。当前不提供用户重新查看入口，不宣称托管图片或其他产物。完成时间起 24 小时有效；`reconcile` 清正文，未交付返还并标 delivery_expired，已结算不退。`finish_delivery` 自身检查截止，不能依靠定时清理及时运行才停止扣次。`get_task` 是服务端内部状态读取，调用方对结果读取必须执行本人权限和截止检查，不应直接输出其正文或 email。

研究 30 分钟无真实进度进入 unknown，连续 unknown 2 小时返还；普通消息 unknown 10 分钟返还。新权威进度清除 unknown 时钟，正常持续运行无总时长上限。上游已完成却无副本、也未证实传输完成的任务按对应故障界限收敛。返还不代表上游停止：未知执行保留 `execution_unknown` 和 `depends_on_account`，晚到完成可解除依赖但不会复活或追扣该次额度。可靠结果已脱离上游时可提前解除执行依赖，保留原预留等待首次传输。

## 接线边界与复跑

现已接入 legacy trial 的两条 HTTP 生成路径：`reverseProxy` 和 `f_conversation_gateway`。准入先 attach，真正生成网络调用前记录唯一 submission；f/conversation 的网络重试不得重发这个 attempt。普通消息用同一持久任务在完整 SSE 交付时结算；上游可信 research tool start 自动将普通请求升级成 research，固定原 parent conversation、tool message、async session 三个 ID。研究初始工具流的 `[DONE]` 不结算，也不返还。

`utils/experience_runner.py::run_once(now=None)` 是恢复扫描入口。应用启动注册每 30 秒一次的 APScheduler 任务，`max_instances=1`、`coalesce=True`；跨进程仍由 SQLite 租约仲裁。每轮最多 100 项或 45 秒，单次凭据刷新和读取合计最多 15 秒，客户端清理最多 3 秒。持久 `last_scan_at` 让前一批记录不会长期挡住后面的任务；失败只记固定错误类型，不记录账号、正文或 URL。扫描只 GET 原 parent `/backend-api/conversations/{parent}?include_has_versions=true&num_turns=10`，按原 `account_id` 取当前凭据，不生成、不换号，也不把 async session 当 conversation 请求。

完成证据来自原 tool message 的 `metadata.chatgpt_sdk.widget_state` JSON 字符串，校验 parent/tool/session、tool role 与报告的 assistant role、完成状态及非空正文。初始 `tool_response_metadata.venus_widget_state` 即使仍显示 waiting，也不能覆盖最终 widget state；get_state 中的 thoughts 不算报告。同一 widget state 重复轮询不刷新进度时钟。

第三次已预留的原任务仍可访问自己的 parent 与已观察 `get_state`/`subscribe`/`skip_sleep`/`pause`/`stop` 与 PDF、Word `export` 控制。Start 跳过计划倒计时；暂停、停止及导出均须匹配原 session，不新建任务或扣次。导出携带 report_message_id 时，额外读取原 parent 的权威 widget_state 核对报告 ID，不能借本人 session 导出别人的报告；未知控制、错 message/session 和他人身份在上游之前拒绝。用户上传 widget_state 不作为观察证据。报告首次通过真实 HTTP 响应完整发送后才执行 `finish_delivery`；断连、截断 JSON 或仅扫描得到副本不扣次，24 小时截止在网络读取前检查，不能借缓存绕过。trial start/poll/control 不再额外写重复 usage，成功扣次事务只写一条 chat/research 记录。

独享供给使用 task 的原 `account_id` 和 `depends_on_account`：执行未知即使额度已返还，仍保留执行依赖；可靠报告已取回则解除依赖，不因为还有待交付 reservation 继续挡独享。attach 在同一事务重查独享占用，封住选号后刚好售出的竞态。未移交 task 的旧同步 reservation 仍按原规则处理，不占正式 Seat。

本批未完成 trial 独立域、WS 的任务交付桥、完整浏览器与真实上游最终验收。付费 Chat ContextVar 路由不进入本批 legacy trial 控制规则。用户无需获得试用报告的长期重读入口。核心与 HTTP 测试通过不使 TC-008/009/010 全部 VERIFIED；稳定 account_id 的账号级用量聚合还需与旧 credential 行统一投影。

```sh
PYTHON_DOTENV_DISABLED=1 /Users/Zhuanz/chat-mirror/.venv/bin/python -m pytest -o addopts= -q \
  tests/acceptance/chatshare/test_tc_009_tasks.py tests/test_experience_tasks.py \
  tests/acceptance/chatshare/test_tc_009_research_lifecycle.py tests/test_experience_runner.py
```

任务表新增可空 tool_message_id、progress_marker、last_scan_at 列及索引，迁移可重跑，无破坏性旧数据操作。已有 PID 回收继续处理尚未移交的同步预留；持久任务依赖以上调度扫描，不能只部署数据库核心而声称恢复链路已上线。
