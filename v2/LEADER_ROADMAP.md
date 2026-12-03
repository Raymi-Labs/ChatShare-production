# Composer repair roadmap

## Current state

- Stage: `EXECUTION_DAG_READY`。TC-v1 已批准，下一步独立测试 RED。
- Baseline: `484e5242c1cf94bd0819457503336eaa879cfb52`，父仓库 main，仅纳入 v2 的 155 个源码/配置文件。
- User authority: 已批准建立安全基线；明确回应 TC-v1 批准问题「可以继续」；未批准线上部署。
- Evidence: `work/HANDOFF-composer.md`。保留原始取证，不重新高频打上游。
- Existing architecture: 有界修复，不改变分层、名单、出口/凭据/状态卡所有权；不是核心 UI 重构，不走三方向原型。

## Confirmed facts

1. 官方组件先 SSR textarea，之后插入编辑器；fallback 不足以证明富文本初始化失败。
2. 真浏览器 `Jut → tx` 断点确认 accounts/check 的 guest 与启动的 free 不一致，触发重复重载。
3. 普通 API 转发缺服务端 Bearer，且继承浏览器 Authorization/工作区头。
4. 一次原 Gate/原出口换票被 `token_expired` 拒绝；本轮只读确认测试账号没有付费/试用挂载，实际选中同一 Free 号。未证明补 Bearer 足以完成真实发送。
5. 注入脚本只有 begin/settle 钩子定义，无调用方；真实 API 路由未登记 chat attempt。日志为空不能单独证明没有成功消息。
6. 基线全量 pytest exit 0；collect-only 确认 987 项。原文件 test_ops_release.py 有 EOF 空行告警，基线保留用户源码不顺手整理。

## Execution after contract approval

只使用隔离 worktree，深度 1；测试作者与实现者不同，不加独立 reviewer。

| Job | Depends | Owner / allowed paths | Read-only / forbidden | Proof |
|---|---|---|---|---|
| auth-red | approved contract | Test Worker: 新认证回归测试及最小 fixture | 所有生产代码、既有测试、名单、管理文档 | TC-001/002 RED，TC-003 regression |
| auth-fix | auth-red integrated | Implementation Worker: upstream 原换票/认证适配与 mirror/proxy.py，必要 README 说明 | 受保护回归测试、名单、数据库/schema、出口/状态卡规则 | RED→GREEN、目标测试 |
| turn-red | auth-fix integrated | Test Worker: 新发送接线回归测试及 browser-use 验收脚本 | 所有生产代码、既有测试、管理文档 | TC-004 RED，TC-005 oracle |
| turn-fix | turn-red integrated | Implementation Worker: mirror/chat.py、inject.py、proxy.py、site/routes_chat.py，必要 README 说明 | 受保护测试、名单、凭据读取/出口/状态卡规则 | RED→GREEN、目标测试 |
| verify | all integrated | Leader: 集中复跑、变异验证、契约状态与证据索引 | 不放宽契约、测试或安全规则 | full suite、mutation、integration SHA |
| live | exact SHA accepted + separate deployment approval | Leader: 已授权部署与有界验收 | 不迁出口、不改权益/状态、不改口令 | TC-005、acceptance_live、session/tab cleanup |

## Stop conditions

- 契约语义未获批准：可继续只读诊断，不写验收测试或业务修复。
- Worker 不能在指定独立 worktree 留下 commit：不改用共享目录。
- 认证因果仍无法验证：如实报告，不改 guest 或跳过 exp。
- 需要名单新增权限、结构性变更或契约变更：先呈现证据再请求决定。
- 线上 mutation 需要单独即时批准；当前原用户分支不自动合入 integration branch。

## Next action

建立隔离 integration/test/implementation worktree，先写 RED。任务当前 app 目录不是目标 Git 仓库；优先尝试 managed worktree，若工具不支持该目标则使用 skill 原生 Git 编排器，不在共享目录派发写入。
