# 公益任务恢复与审计入口

## 行为

`/internal/tasks/pending` 仍为内部鉴权接口，新增 `(started_at,task_id)` keyset 分页。
镜像每轮读取全部页，再使用原有按账号/资源轮转、每账号90秒读取及429退避。
分页只读站点数据库，不增加上游轮询预算。未取得真实终态不自动释放，也不重放请求。

`/admin/tasks` 需要现有管理员会话。展示本地running记录；有编号称“待核验”，
无编号称“状态未知”，不把数据库running误称为已证实上游正在运行。
导航位于公益后台账号池页面。每页100条，按稳定keyset翻页。

旧无编号占位只允许人工审计释放：恢复器最近120秒有内部鉴权观测；
任务早于镜像进程启动；conversation/message/tool/file所有引用为空；
管理员展开操作、填写核验原因、勾选上游未知确认。提交在同一写事务重新核查条件，
防止页面陈旧或新引用到达后误释放。操作保留任务行、历史、账号关系，
状态沿用已有工具的cancelled，审计记public.task.abandon、操作者、原因、启动时刻及
upstream UNKNOWN / Not a successful completion。此操作不向上游发送停止请求。

## 部署与边界

新增0032_public_recovery_observer.sql，只有单行boot_at/seen_at。
站点migrate重复执行安全，旧镜像可以忽略新表；回退只换应用镜像，不能恢复旧数据库覆盖用户写入。
站点先发布、镜像后发布。旧镜像不报boot时后台安全禁用人工释放。
镜像常量在app模块加载（开始接收请求前）设置，不能每轮重设。
只适用于当前单镜像进程/统一站点数据库部署；扩展多进程/多镜像之前必须改为
进程身份和逐任务归属，不能沿用这个单启动时刻释放判断。
时钟前跳/多主不在此假设内，需运维保证同机时钟；未来boot、未来seen和过期观测拒绝。
长恢复轮次若超过120秒，后台保守禁用直到下轮心跳，不自动放宽。

无编号新任务仍保留；有编号但上游无可识别终态仍保留。该功能不保证所有未知任务自动消失。

## 验证

解释器 `/Users/Zhuanz/chat-mirror/.venv/bin/python`。
RED：新增SQLite分页及审计测试在基线失败（不支持after/不存在abandon函数）；
后台HTTP用例在未安装路由时404；镜像101任务用例对47112eda真实执行失败，
第二次恢复仍读取conversation而非第二页other。恢复实现后GREEN。

业务站cwd=carpool：
`python -m pytest -q tests/test_public_benefit.py tests/test_public_benefit_tasks.py tests/test_public_benefit_web.py tests/test_public_recovery_fairness.py tests/test_public_task_abandon_tool.py tests/test_public_benefit_admin.py tests/test_public_recovery_protocol.py tests/test_public_upload_recovery.py`

结果：34 passed。

镜像cwd=mirror-mvp：
`python -m pytest -q tests/test_public_recovery_throttle.py tests/test_public_upload_recovery.py tests/test_public_chat_recovery_branch.py tests/test_research_recovery_contract.py`

结果：40 passed。`git diff --check`通过。

覆盖205条同时间任务遍历、101条镜像跨页轮转、原90秒预算、429退避、
真实站点HTTP/outbox重启协议、管理员鉴权/Origin/CSRF/确认、重复提交、
引用到达竞态、未来时钟/过期恢复器、新任务与有编号任务不可释放、审计保留和迁移重复。
真实上游/用户常用Chrome及部署验收由主Agent执行，本地测试不替代这些证据。
