# 文档入口与事实归属

当前 `feature/commercial` 包含业务站、控制服务和镜像转发。先用下表定位，再核对代码和有日期的验证记录；不要把早期“未开发/待批准”的段落或旧公益版本当成当前状态。

| 要回答的问题 | 维护入口 |
|---|---|
| 接手与日常约束 | [根 AGENTS](../AGENTS.md)、[开发说明](DEVELOPMENT.md) |
| 当前架构、数据库与依赖 | [ARCHITECTURE](ARCHITECTURE.md) |
| 某能力是否已有、在哪里复用/测试 | [FEATURE_MAP](FEATURE_MAP.md) |
| 产品承诺、价格与接口约定 | [商业 PRD](commercial/PRD.md)、[定价](commercial/PRICING.md)、[接口契约](commercial/IMPLEMENTATION_CONTRACT.md)；规范不是完成证明 |
| 当前进度、风险和下一步 | [商业路线图](commercial/LEADER_ROADMAP.md)顶部 |
| 决策为什么这样做 | [AGENT_NOTES](AGENT_NOTES.md)与 `.agents/notes`；旧决定继续查 `mirror/notes` 和 `design-v2/notes` |
| 测试标准与实际公网结果 | [TEST_CONTRACT](commercial/TEST_CONTRACT.md)、[PUBLIC_ACCEPTANCE](commercial/PUBLIC_ACCEPTANCE.md)中对应日期/版本的结果 |
| 发布、配置与回滚事实 | [RELEASE_PLAN](archive/root/RELEASE_PLAN.md)对应组件的最新记录；该文件虽位于 archive，仍由根 AGENTS 指定为发布事实入口 |
| 实际运行方式 | [site](../site/README.md)、[control](../mirror/control/README.md)、[runtime](../mirror/control/runtime/README.md)、[生产](../deploy/commercial-production/README.md)、[测试部署](../deploy/commercial-staging/README.md) |

[商业方案](commercial/SOLUTION_DESIGN.md)保留拆分、实现和迁移决策的时间线；其早期审批/准备段落须结合后面的明确覆盖决定阅读。[独立镜像报告](commercial/ACCEPTANCE_REPORT.md)只证明当时范围，不替代后来业务站全链路。

其余根层旧文档、`public-benefit`、`prd-v2`、`design-v2`、`reviews` 和大部分 `archive` 保留历史研究/故障证据，不是当前运行入口。尤其旧 `AGENT-COORDINATION.md`、`TEST_PLAN.md`、`DEPLOY.md` 中的 carpool/mirror-mvp 路径及脚本不能直接照跑。

`pb_*` 表和 `public_*` 模块仍用于当前镜像协议，不因历史名称而废弃。维护现有决定时原位补充真实事实；不要为了统一格式批量删除、移动历史或新建平行文档体系。
