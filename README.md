# ChatShare生产

接手开发、部署和运维请从[交接手册](docs/HANDOFF.md)开始。当前线上每个组件的源提交、镜像 ID 和可在本仓库检出的源码标签记录在[生产版本清单](docs/production-versions.tsv)。

下面是源仓库的历史项目说明。生产入口、目录和部署步骤以交接手册与现场核验为准。

## 原仓库主线说明

`main` 同时包含公益站和商业站的全部组件，由 `feature/public-benefit` 与 `feature/commercial` 原样合并而来（只合并目录，不改逻辑）。两条旧主线自合并起冻结，不再接收改动；生产记录分支 `production/public`、`production/commercial` 不变。

```text
carpool/                     公益业务站（public_web、席位、时间额度）与公益部署工具
mirror-mvp/                  公益镜像（转发、内容隔离、任务恢复）
site/                        商业业务站（客户、订单、支付、权益）
mirror/mirror/               商业镜像
mirror/control/              号池控制面（账号/ST/代理/槽位、库存、分配）
tests/commercial_acceptance/ 商业跨服务验收
deploy/                      两站部署与运维
```

下面两节分别是两条旧主线合并前的 README 原文。

## 产品与公益站（原 feature/public-benefit）

为有 ChatGPT 使用需求、但不方便使用 VPN 或美元订阅、预算有限的中国用户，提供按时长购买的 ChatGPT 网页聊天服务。代码仓库沿用 `chat-mirror` 名称。

## 用户买到什么

- **Plus 或 Pro 使用权限**：可选独享或明确人数的拼车，按 7 天、30 天或 90 天购买，默认推荐 30 天，提供 3 人、5 人拼车和独享，详见 [试运营定价](docs/PRICING.md)。
- **付款后直接进入聊天**：Dashboard 展示套餐、到期时间与入口；同时购买 Plus 和 Pro 时，两份权益分别展示、分别进入。
- **常见 Chat 功能**：聊天、联网搜索、深度研究、图片生成与上传，实际能力受对应上游订阅和额度影响。Work 不在销售范围内，账号记忆关闭。
- **新用户一小时 Plus 试用**：首次点击开始试用起算；已使用旧计次试用的账号保留剩余次数；试用使用独立福利号池，不占正式席位。

套餐从成功付款起按连续时长计算。未到期续费顺延，到期后续费重新起算；到期即停止聊天访问，保留期只保留席位。用户可查订单、使用记录和公告，加入 QQ 交流群 **1126584370** 联系群内管理员（帮助页提供二维码）。普通购买不退款，重复扣款、误扣或无法交付由管理员核实处理。

注册用户还可从 Dashboard 顶部主入口区进入 **Free 公益车队**：共享 Free 号池，不限挂载人数、不扣新用户试用，提供基础聊天；可用功能与额度以官方 Free 档位为准。

群友可用共享活动码领取 **7天 Plus 体验**，从未付费的新老用户均可参加；注册时填写或在账户页补填。福利中心支持累计签到、Pro 奖励和首购赠时；首页直接提示领取、开启或签到。不同推广活动独立展示，旧奖励与记录保留，具体资格和期限见页面规则。

已验证用户可在福利中心「邀请好友」分享专属链接：好友验证邮箱得 **Plus 24小时**，首次成功聊天后邀请人得 **Plus 6小时**。好友码与活动码分别填写，新人礼包按总时长补差，不重复叠加。

## 管理员能做什么

上传或粘贴单个／批量账号 JSON，查看自动检测和入池结果；管理号池、代理、席位容量和商品价格；查询用户、订单及使用记录；预览并执行补时、故障换号和例外退款；发布公告，并查看操作审计；创建、发布或暂停活动码，查看领取记录，分开管理福利与正式号池。正常凭据续期由系统维护，故障账号停止新增分配，已有用户换号由管理员确认。

号池支持车队图／表格切换、六维筛选、账号详情和批量任务回查；顶部直接查看 Plus／Pro 供给，健康筛选按实际错误动态生成。操作说明见 [号池可视化工作台](docs/USER_ADMIN_GUIDE.md#号池可视化工作台)。

## 协作文档

开发与运维接手入口（无秘密凭据、版本规则和文档索引）：[DEVELOPER.md](DEVELOPER.md)。

公益服务器可使用 `chatshare-update` 中文菜单执行安装、检查更新、更新、启停、备份和回滚；安装与命令说明见 [服务器管理工具](carpool/deploy/manager/README.md)。

| 文档 | 回答什么问题 |
|---|---|
| [产品需求（PRD）](docs/PRD.md) | 服务谁、卖什么、产品规则和边界是什么？ |
| [实施路线图](docs/IMPLEMENTATION_ROADMAP.md) | 已做完什么、有哪些证据、还缺什么、接下来怎么做？ |
| [用户与管理员使用说明](docs/USER_ADMIN_GUIDE.md) | 两端有哪些页面，各项操作从哪里开始，结果怎么看？ |

开发者可从 [DEVELOPER.md](DEVELOPER.md) 进入系统方案、测试契约、发布记录、部署说明和本地验收文档。

公开页面、搜索收录与站长平台操作见 [搜索运营说明](docs/SEARCH_OPERATIONS.md)。
用户反馈排查见 [按用户 ID 查询诊断日志](docs/SUPPORT_DIAGNOSTICS.md)。

## 当前状态

当前版本、验证结果和已知问题见 [开发者文档](DEVELOPER.md) 中的发布索引。

基于 [LanQian528/chat2api](https://github.com/LanQian528/chat2api) 开发，采用 [MIT License](LICENSE)。

## 商业站与独立镜像（原 feature/commercial）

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
