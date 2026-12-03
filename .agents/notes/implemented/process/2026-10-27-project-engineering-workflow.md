# Agent Note: 商业分支工程工作流与知识入口

Status: implemented

## Problem

仓库已有业务站、独立镜像和控制服务，但根 README 与文档入口仍说业务站未开发。历史产品方案、运行证据与当前事实混在一起；已有 `.agents/notes` 尚未接入校验器，CI 仅执行 mirror/control，没有商业站与跨服务验收。新会话容易重复开发、误读旧审批状态或把历史通过当作当前部署证明。

## Decision

使用已校验摘要的上游 `project-decision-kit 1.0.1` Release，追加托管规则、固定版本 Skill、安装清单和独立 notes CI。保留现有发布授权及笔记，建立代码可定位的架构/能力地图和开发检查说明；沿用商业路线图管理状态，沿用 RELEASE_PLAN/PUBLIC_ACCEPTANCE 管理运行发布和公网证据。为现有测试矩阵加入 site 和商业 HTTP 集成测试，不修改业务代码或测试断言。

历史 `mirror/notes` 与 `docs/design-v2/notes` 原地保留并纳入检索；新笔记统一进入 `.agents/notes`，不批量转换旧文或建立另一套 ADR。工程工具与文档交付使用 `v4.0.0-workflow.20261027.1` 预发布标签；只包含仓库源文件，不产生应用镜像/安装包，不据此重启生产服务或宣称业务验收完成。

## Existing note audit

- 已检索 `.agents/notes`、`mirror/notes`、`docs/design-v2/notes` 的 workflow/决策/架构/CI 关键词。
- AWS 邮件和验证码反馈笔记属于不同决定，保留；本次不接管工作区已有的反馈修改。
- 镜像恢复、上传、身份旧笔记仍解释现行模块，作为历史设计依据保留，不迁移或封存。
- `docs/AGENT-COORDINATION.md` 记录旧 carpool/mirror-mvp 协作及本分支已无的脚本，属于历史流程参考；当前路径、规则由根 AGENTS 和开发说明明确。

## Alternatives considered

- 只补 README 最省维护成本，但无法跨电脑检查笔记完整性，也不能弥补 CI 对商业站的遗漏。
- 重建 ADR 并批量迁移历史可以统一外观，却会损失原语境、破坏入站链接，且与已有笔记重复。采用固定工具包、少量导航文档和历史原址检索。

## Testing

- 正式 ZIP 与 Release digest/SHA256SUMS 匹配；来源安装器 7 项测试通过，并实际构建出与官方 SHA256 完全相同的 ZIP。安装预览无冲突，实际 apply、doctor、verify 成功，重复预览零写入。
- 干净源码副本实际通过 doctor/verify；故意写错状态/缺节的测试笔记被 verify 拒绝，修改托管脚本被 doctor 拒绝，恢复后通过。原项目规则保留，本次文档本地链接核对和 YAML/Python 语法检查通过。
- 初始基线 `6c34655f` 的旧 Python 3.11 环境：业务 65 passed/1 skip；控制 210 passed/2 缺 Playwright 失败；镜像流测试长时间不结束，人工中断使该项失败，其余 1538 passed。这些结果不作为最终验收。按锁文件安装时 pyee 明确要求 Python 3.12，因此保留失败日志并改用独立 3.12.14 环境，不修改依赖或断言迁就本机。
- 期间原验证码反馈工作由其任务独立提交 `4238142d`；本次未修改其业务文件，最终回归使用该 SHA 的干净源码。按所有 requirements 哈希安装成功，pip check 通过，锁版本逐项满足 site 的范围约束。
- 最终 Python 3.12 回归：mirror **1539 passed**，control **212 passed**，site + commercial_acceptance **72 passed/1 skipped**，合计 **1823 passed/1 skipped**。唯一 skip 是显式启用的独立有头浏览器；site/control 各有 1 条既有 TestClient/httpx 弃用提示。没有删除测试或降低安全断言。
- GitHub required-checks 查询返回 404，无法据此确认分支保护状态；不声称已强制禁止绕过 CI。本次不进行生产部署、付款或公网业务复测。

复现命令见 [DEVELOPMENT](../../../../docs/DEVELOPMENT.md)。本地日志位于受忽略的 `work/agent-workflow-20261027/`（不是跨电脑依赖）；远端同 SHA 的两份 workflow 为可共享检查证据。Release 状态以 GitHub 实际记录为准，不把触发构建当成功。

## Consequences

新会话可从仓库恢复规则、能力、状态和测试入口，业务跨服务测试进入原 CI；不新增业务运行依赖。维护代价是能力和状态文档须随实现更新，语义仍由审查负责。结构校验不证明内容真实或方案最优；历史文档保留仍有时间语义歧义，必须从当前入口读取并以代码和本次证据核验。后续依赖锁定、迁移版本化和运行性能改造作为路线图独立任务，不借流程接入重写业务。
