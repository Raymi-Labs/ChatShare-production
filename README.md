# ChatShare 商业业务站与独立镜像

`feature/commercial` 提供按时长购买 Plus/Pro Webchat 的商业业务站，以及可独立使用的镜像控制与转发系统。业务站已实现邮箱登录、商品/订单、易支付回调、权益同步、后台和历史迁移工具。公益业务应用在独立分支和部署中维护，本分支的品牌首页保留公益入口。

```text
site/chatshare_site/         FastAPI/Jinja2 业务站：客户、收款事实、订单、权益
mirror/mirror/              HTTP/WebSocket 转发、内容隔离、上传下载、任务恢复
mirror/control/
  mirror_control/           账号/ST/代理/槽位、库存、授权 API、任务和健康记录
  worker/                   槽位操作执行器与主机中继
  runtime/                  独立 Linux Chrome 控制器
tests/commercial_acceptance/ 商业契约与跨服务 HTTP 验收
deploy/commercial-*/        商业测试/生产反向代理和运维说明
.agents/                   固定版本决策 Skill、校验器与工程决策
```

业务站与镜像系统各自拥有数据库，业务站通过 HTTP 申请授权。浏览器兑换一次性 ticket 后直接访问镜像；聊天、文件和上游凭据不经过业务站。账号、库存和任务恢复复用镜像现有实现。

新会话从以下入口接手：

- [Agent 规则](AGENTS.md)与[开发、验证和回滚](docs/DEVELOPMENT.md)
- [当前架构与数据归属](docs/ARCHITECTURE.md)及[功能地图](docs/FEATURE_MAP.md)
- [当前状态、风险和优先任务](docs/commercial/LEADER_ROADMAP.md)
- [决策笔记与工具来源](docs/AGENT_NOTES.md)
- [QQ 运维只读查询能力与边界](.agents/notes/implemented/feature/2026-11-13-qq-readonly-query.md)
- [业务站运行](site/README.md)、[镜像控制与 API](mirror/control/README.md)
- [Android客户端构建、安装及验收边界](android/README.md)

仓库记录商业生产迁移已完成，公网验收有明确范围限制；发布事实见 [RELEASE_PLAN](docs/archive/root/RELEASE_PLAN.md)，实际验收见 [PUBLIC_ACCEPTANCE](docs/commercial/PUBLIC_ACCEPTANCE.md)。这些是有日期的证据，不能代替新任务对运行版本和健康的复核。

工作流最低要求 Python 3.9+ 与 Bun 1.3.14；应用/CI 基线 Python 3.12，部分镜像测试另需 Node 22。

```sh
python3 .agents/workflow.py doctor
python3 .agents/workflow.py verify
```

完整文档分类与历史资料边界见[文档入口](docs/README.md)。
