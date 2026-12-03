# 同账号登录修复

后台账号表和槽位内提供「修复登录」。无需先暂停：管理员提交完整 ST 后，后台在原槽位新建隔离 profile，沿用原代理，验证 account ID、email、实际档位和出口，再以账号配置/凭据版本 CAS 提交。禁止借修复迁槽、换代理、换身份或换档。

- 保留账号 active/paused/off 状态；暂停账号修复后仍需手动启用。
- 保留 pb_owners、pb_content、pb_leases、pb_tickets、pb_tasks，不结束任务、不释放席位。
- 替换已验证浏览器 profile 并增加 credential/binding/serving revision，阻止旧 checkpoint 覆盖。业务 binding_id 仍是 b-{owner_id}，原 ticket 与历史所有权不变。
- 旧 profile 不删除。镜像现有 pool 将旧 Gate retire 并等 request leases 排空，新请求使用新版本；不主动中断旧流。
- 普通更新/迁移仍要求暂停且无运行任务，在导入创建及异步提交时各检查一次。
- 失败只清理此次隔离 profile，保留原凭据；日志只记录固定错误码及审计事件 account.credentials_repaired。

## 发布兼容

site 与 slot-worker 都必须升级。先让旧 worker 停领并排空，再启动新 worker，最后开放新 site；不需要 schema migration。修复任务 bundle 使用 repair_session_token，旧 v3.4.1 worker 的 session_token 读取会在请求上游前失败，不能误用普通导入提交。回滚先停新修复入口/排空任务，再退 worker。

## 验证

测试命令（仓库根）：

```sh
PYTHONPATH=carpool:mirror-mvp /Users/Zhuanz/chat-mirror/.venv/bin/python -m pytest -q carpool/tests/test_public_credential_repair.py carpool/tests/test_public_st_import.py carpool/tests/test_slot_onboarding.py carpool/tests/test_public_slots.py
```

RED：首次新增6项测试全部因缺少 repair 接口失败；测试提交 e9e63f6e。后续加入真实DB并发CAS、状态保持、原ticket/历史与task终态、旧worker兼容、鉴权CSRF和提交时busy检查。上游全部为synthetic，不能代表公网验收。

主Agent公网验收：在用户本机常用Chrome的已登录后台，选择测试账号原槽位「修复登录」，使用已有安全资源提交同身份ST；应显示已导入，原账号状态/历史/席位不变，原访客会话续聊成功。暂停账号应保持暂停。不要把ST写入截图/日志或聊天。另在隔离环境验证错误账号/档位拒绝、持续任务仍running与正常终态写回；最终部署须包含worker精确镜像身份。
