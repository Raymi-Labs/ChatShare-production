# 三项高优先级修复：发布与验收

发布 tag `v3.4.9`，SHA `f5621424a3aaff791950fd70954eba292a7743f6`。主Agent从用户现有常用Chrome操作候选和正式站；没有替代profile、没有忽略TLS错误。

## 范围

- 恢复器读取全部keyset分页，保留按账号节流和资源轮转；后台区分待核验与状态未知。仅新鲜恢复器观测证明为重启前、无任何上游编号的记录可经确认和原因审计放弃本地跟踪，不标成功、不删历史。
- 每文档绑定摘要约束fetch/XHR/WebSocket。切档后的旧标签阻止新请求并保留草稿；同lease重入生成新grant不改变文档身份。升级前的旧页面需要刷新一次。
- 同账号修复登录：固定身份/档位/槽位/代理，允许已有任务存在，独立profile验证后CAS提交，保留启停状态/任务/席位/历史。普通更新/迁移仍禁止busy账号。

## 自动测试

业务站：`PYTHONPATH=carpool:mirror-mvp PYTHON_DOTENV_DISABLED=1 /Users/Zhuanz/chat-mirror/carpool/.venv/bin/python -m pytest -q carpool/tests`，1245 passed/85.26s，1个既有Starlette弃用提示。
镜像：在mirror-mvp执行`PYTHONPATH=. PYTHON_DOTENV_DISABLED=1 /Users/Zhuanz/chat-mirror/mirror-mvp/.venv/bin/python -m pytest -q -o faulthandler_timeout=45`，1329 passed/88.17s。
镜像完整测试身份1d609516；最终SHA仅新增runtime发布工具、测试、说明和promote备份目录兼容，无运行代码差异。新增runtime工具4 tests PASS。

## 真实浏览器证据

候选 `https://pb-acceptance.chatshare.tv:18443/`：
- Plus聊天、同档位再次进入后的原标签续聊、上传文本并准确读出校验词通过。
- GUI填写审计原因+确认，释放隔离环境合成旧占位；记录仍在、state=cancelled。
- 临时借用两个原有Plus，均已恢复正式状态和原绑定。首个账号导入失败保留：旧runtime导航错误，随后上游验证失败/一次capture缺session Cookie；原凭据及任务不变。不能称其修复成功。
- 第二个账号真实ST完整验证commit成功；再制造仅候选合成running记录并重复修复，commit成功，binding_revision+1，原身份/状态/档位/槽位/代理不变，lease保留、content未减少、旧task仍running。修复前后同一会话真实续聊通过。
- runtime候选独立端口/profile root，无第二调度器；测试结束已停止并删除临时profile、capture与凭据，候选无active账号/运行任务。

正式 `https://chatshare.tv/`：
- Plus→Free切档：原Plus标签弹出保护提示，草稿原样保留。切回Plus后新页面可发送真实消息。
- 同Plus二次进入：原标签未误锁。
- Plus实际完整回复、文件上传、准确读取内容通过。
- `/admin/tasks`真实登录可见，恢复器连接正常；不在生产制造假任务或任意释放用户任务。
- Free进入后出现账户加载失败；Pro当次满员，未把两档聊天记PASS。刷新Plus历史出现429，诊断fetch确认HTTP429且无seat-changed标记；保留未完成复验。

## 部署与运行

site/mirror/worker精确SHA一致，schema32，quick_check=ok、foreign_key_check=0，active Free7/Plus16/Pro1。9个宿主runtime逐个确认idle后升级同tag源码，controller未来新槽位来源同步更新；profile/代理/端口保留。

worker启动曾发生一次迁移竞争：旧并行lane同时应用32，出现table pb_recovery_observer already exists，重启一次后正常；迁移台账32、恢复器心跳新鲜、后续slot.sync done。不是零错误发布。后续发布应先用单进程应用迁移，再启动并行worker；不能以重试代替此经验记录。

应用与runtime回退只读预览通过；应用备份在production/releases/v3.4.9，runtime manifest在其runtime-rollout子目录。回退保留数据库、历史、profile，运行中任务/导入需按工具显式保护，未真实回退。

日志仍有真实上游429、ClientDisconnect请求体读取取消以及一次WebSocket上游失败；不声称全站零异常。未对旧Free账户加载失败归因。

## 证据索引

本地ignored `work/review-fixes-20261021/`：carpool-release-final.log、mirror-latest.log、build-release-final.log、runtime-deploy.log、production-deploy.log、rollback-preview.log、production-error-summary.json、mirror-exceptions.json。
截图：candidate-chat-success.png、candidate-upload-reply.png、candidate-audit-release.png、candidate-repair-continuation.png、production-cross-tier-draft-preserved.png、production-task-recovery.png、production-upload-answer.png。截图仅限内部，可能有上游显示名，不公开发布。
