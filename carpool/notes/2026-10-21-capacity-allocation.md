# 公益新访客误分配繁忙账号

根因：`acquire_on` 原来只按未释放租约数（含邮件保留）选账号。一个访客持有四个 running 任务时，账号只有一个租约，反而先于已有两个访客但没有任务的账号被分配。新访客第一次聊天因真实任务容量已满而被拒绝。这不证明发生了历史或身份泄露。

最小修复：在符合资格且未满十个席位的候选中，先选未达到当前 `account_limit` 的账号，然后保持原来的占用席位数和账号 ID 顺序。普通进入、续聊时触发的排队分配、后台邮件队列均使用 `public_web.build(account_limit=...)` 的同一配置；默认值集中在 `public_benefit.DEFAULT_ACCOUNT_LIMIT`，不新增环境变量。

既有租约、历史恢复和已发出的邮件保留仍绑定原账号；不迁移历史、不复用别人的内容身份、不释放未知任务。所有账号繁忙时仍允许领取空余访客席位，任务请求继续受原容量限制。席位不是生成并发预留，进入后到发消息之间仍可能被其他任务占用，不能承诺永不繁忙。

验证（cwd `carpool/`）：

- RED commit `fe841721`，`python -m pytest tests/test_public_capacity_allocation.py -q`：3 failed / 3 passed。新访客与 HTTP 自定义容量仍选中繁忙账号；队列未支持同一容量参数。
- GREEN：`python -m pytest tests/test_public_capacity_allocation.py tests/test_public_benefit.py tests/test_public_benefit_web.py tests/test_public_benefit_tasks.py tests/test_public_queue.py tests/test_public_free.py tests/test_public_upload_recovery.py tests/test_public_recovery_protocol.py -q`：49 passed。
- 包含真实 SQLite 并发不超售、同浏览器幂等、历史恢复不换号、自定义容量2/7、后台队列相同配置、邮件保留后账号变忙仍保持原绑定。测试账户/任务均为合成；不代表真实公网验收。主 Agent 负责集成及部署后的浏览器验证。
- 公益相关全套：`python -m pytest tests/test_public*.py -q`：112 passed，13.27s；仅现有 Starlette/httpx 弃用告警。
