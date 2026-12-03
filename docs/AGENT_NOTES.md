# 决策笔记使用说明

先从 FEATURE_MAP.md 定位并核对代码，再检索 `.agents/notes/` 中除 archived 外的相关笔记。
非平凡改动遵循仓库内 `.agents/skills/write-notes-like-deepseek/SKILL.md`，已有归属优先更新；用户及项目授权高于 Skill 默认确认步骤。

笔记路径为 `.agents/notes/{proposed,implemented,rejected,archived}/{类别}/yyyy-mm-dd-topic.md`。
类别为 feature、bug-fix、simplification、architecture、process、testing。仅创建用到的目录。
新决策先 proposed，实施并验证后改为 implemented，正文改为当前事实，与代码一起提交；机械改动免写。

在项目根目录执行 `python3 .agents/workflow.py verify`。Windows 可使用 `python` 替代 `python3`。
需要 Python 3.9+ 和 Bun；无需安装 npm 依赖。`doctor` 检查运行环境与托管文件完整性。
CI 如需禁止合并，还需仓库分支保护规则；结构检查不判断业务方案正确，也不能证明所有重要决策都已记录。

新电脑克隆仓库即可获得规则、模板及校验器。项目业务笔记、AGENTS.md 和本说明应随仓库提交，不需要全局 Skill。
升级从新版项目能力核对与决策记录工具包运行 `workflow.py install <项目目录>` 预览，再加 `--apply`。安装器拒绝覆盖本地修改；能力地图和本说明始终保留。
敏感信息不应写入笔记；部署、提交、发布遵循本项目授权。

## ChatShare 接入与历史整合

安装来源：[project-decision-kit-v1.0.1 正式发布](https://github.com/nanashiwang/new-api/releases/tag/project-decision-kit-v1.0.1)。ZIP SHA256：`0c7d0a40c18040667d486eb01e21ea9e16907ac2177540a4c72bb067de2a17c8`。2026-10-27 实际下载并比对 Release digest 和 SHA256SUMS；安装器与已通过 7 项测试的来源副本一致。没有使用本机旧版 1.0.0 全局 Skill 替代正式包。

`.agents/workflow-install.json` 保存版本、每个托管文件及规则块摘要；工具源码、模板、上游归属随仓库提交。Python 不下载包，Bun 直接执行仓库 TS，无新增应用依赖。工具的安装命令用于完整分发包；仓库 `.agents/workflow.py` 提供 doctor/verify，升级时仍需下载完整新包，不要只复制一个脚本。

保留已有 `.agents/notes`，不建立第二套 ADR。`mirror/notes`、`docs/design-v2/notes` 为旧式设计/故障记录，保留路径和格式并继续检索；它们不在结构门禁范围。触及旧决定时原位修正仍成立的事实；若决定改变，新篇链接旧文并说明取代范围，不批量删除或伪装已归档。

```sh
rg --hidden --glob '!archived/**' '任务关键词' .agents/notes/
rg '任务关键词' mirror/notes/ docs/design-v2/notes/
```

新笔记审计命中项为无关/部分重叠/完全取代，保留真实方案对比、收益代价、适用上限及验证缺口。`.agents/notes/archived` 的封印由工具管理，不能直接移动或改写。无需为纯样式、机械修正或打 tag 单独立笔记。

维护分工：架构事实进 ARCHITECTURE；能力和测试入口进 FEATURE_MAP；当前风险/待办进商业 LEADER_ROADMAP；为什么选方案进 Note；实际发布与公网验收继续在原有两个证据文档维护。不要复制一套同义状态表。

语义审查仍需核对代码和需求：结构通过不代表全局最优、业务正确或所有重要决定均已记录。校验命令/平台约束见[开发说明](DEVELOPMENT.md)，本次具体证据见[接入决策](../.agents/notes/implemented/process/2026-10-27-project-engineering-workflow.md)。
