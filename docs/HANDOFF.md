# ChatShare 生产交接

2026-12-02 美东核验。开发基线来自原仓库 `v3` 的 `009a960a0f58bfd84806f4f84215a74701a7a7c0`。生产是分组件发布的，按[版本清单](production-versions.tsv)检出对应 `live-*` 标签。标签内保留可构建的源码快照，原始提交号与正在运行的镜像 ID 另列。生产的秘密和数据通过各系统发放的个人身份访问。

## 第一天的访问检查

| 用途 | 由系统管理员为接手人开通 | 验证 |
| --- | --- | --- |
| 改代码与发 PR | 本私有仓库的写入权限 | clone 后创建个人分支 |
| 查客诉、补时、导入和管理号池 | ChatShare 个人管理员身份，运行能力按服务端授权 | 后台登录后运行 `whoami` 与 `catalog` |
| 验收 | 验收站 WY 测试身份和获准借用的验收席位 | 浏览器进站、进入席位、发起最小业务测试，结束归还 |
| 部署、宿主机日志和备份 | 腾讯跳板、OVH 和发布命令的个人权限 | `ssh chatshare-production 'hostname; sudo -n docker ps --format "{{.Names}} {{.Image}}"'` |
| 邮件、支付、QQ、DNS | 分别使用 SES、支付后台、QQ 管理和 DNS 的授权身份 | 各平台后台检查及授权测试 |

本地 SSH 配置由基础设施管理员提供实际跳板地址和用户名。以下示例使用个人 SSH key 与既有主机指纹核验流程。

```sshconfig
Host chatshare-tencent-jump
  HostName <腾讯跳板地址>
  User <跳板个人用户名>
  IdentityFile ~/.ssh/<个人密钥>
  IdentitiesOnly yes

Host chatshare-production
  HostName 15.204.47.100
  User <OVH授权用户名>
  ProxyJump chatshare-tencent-jump
  IdentityFile ~/.ssh/<个人密钥>
  IdentitiesOnly yes
```

## 当前服务和目录

| 服务 | 生产入口及落点 | 改代码从哪里开始 |
| --- | --- | --- |
| 商业网页 | [chatshare.tv](https://chatshare.tv/) → OVH `127.0.0.1:60563` | `site/chatshare_site` |
| 商业镜像 | [mirror.chatshare.tv](https://mirror.chatshare.tv/) → `60561` | `mirror/mirror` |
| 号池控制面与 Chrome | 控制面 `60562`，Linux Chrome worker 与 observer 分容器 | `mirror/control` 和 `deploy/commercial-production/observe_inventory.py` |
| 公益网页 | [public.chatshare.tv](https://public.chatshare.tv/) → `60432`，容器 `chatshare-public-production-site-recovered` | `carpool/carpool/public_web.py` |
| 公益聊天与 worker | [chat.chatshare.tv](https://chat.chatshare.tv/) 路由中的镜像在 `60431`，worker 独立运行 | `mirror/mirror`、`carpool/carpool/public_worker.py` |
| 运维报表 | 生产维护脚本在 `/opt/chatshare-bot`，实际 systemd 单元以主机查询为准 | `tools/ops_bot` |
| 独立商业验收 | [site.acceptance.chat.chatshare.tv](https://site.acceptance.chat.chatshare.tv/) | `deploy/commercial-staging` |

OVH 商业状态和运行配置位于 `/opt/chatshare-commercial-production`。商业容器的状态挂载目标是 `/state`，上面三个公益容器使用 `/public-state`。核对现行挂载时只选择必要字段，例如 `docker inspect --format '{{range .Mounts}}{{.Type}} {{.Source}} → {{.Destination}}{{println}}{{end}}' <容器>`。商业业务账本记录身份、订单、付款和权益。控制账本记录账号、授权、席位和运行任务。任何跨服务处置走已有业务接口和审计。进程命令和路由以现场为准，旧发布记录只作参考。

## 客诉、订单和号池

推荐从[管理后台](https://chatshare.tv/manage)开始。仓内的 [管理 CLI 和操作契约](../tools/admin/SKILL.md) 可独立运行，也可按其安装说明作为 Skill 使用。

```sh
python3 tools/admin/scripts/admin.py login
python3 tools/admin/scripts/admin.py whoami
python3 tools/admin/scripts/admin.py catalog
python3 tools/admin/scripts/admin.py support-case '<用户邮箱或错误编号>' --hours 72
python3 tools/admin/scripts/admin.py list commercial-pool live-pool
python3 tools/admin/scripts/admin.py health-check commercial-pool '<账号完整 ID>'
```

- 客诉先关联邮箱、权益和故障编号，再查入口、业务、控制、镜像和上游。记录哪个阶段失败以及当前实测。按[客诉诊断](SUPPORT_DIAGNOSTICS.md)和[请求编号追踪工具](../tools/logging_v2/trace_query.py)回查。具体下载问题验原席位、原链接和下载内容，完成后再通知用户。
- 缺号从后台或 CLI 的 `catalog` 确认导入能力和实际号池所有者。核对空闲 Linux Chrome 槽位、代理出口和套餐，按[操作契约](../tools/admin/references/operations.md)提交 ST。凭据从权限为 600 的文件提交。作业最终应为 `committed`，再主动复测账号身份及档位，确认运营站标签、共享策略和供给都正确。
- 号掉线先查槽位、出口、登录身份和档位。原账号补登录使用修复流程。更换为不同账号时先导入并验健康，再核对受影响权益、在途任务、预占和目标空位。保留订单、原到期时间和旧记录。五人共享 Plus 有[定向换号工具](../mirror/control/mirror_control/replace_paid_account.py)，先在验收或合成库演练并核对其限制，生产只由控制账本所有者使用其预览摘要提交。逐席验证后通知。旧上游账号的聊天及文件可能无法迁至新账号。
- 补时和订单核对用相应领域动作。执行前核对对象、原值、金额或秒数。遇到超时先查同一操作编号与账本，支付退款在支付系统核对。后台记录实际到账或退款结果。
- 对外邮件使用已授权的运营渠道。SMTP 已接受仅代表发送侧接收成功，用户实际收信继续按邮件供应商记录核对。邮件只写用户需要的结论和下一步。

## 修代码、验收并发布

1. 按[开发说明](DEVELOPMENT.md)选择组件回归并提交 PR。改动只涉及一个组件时，优先检出该组件的线上标签做最小修复，再把同一改动合入本仓库 `main`。计划把整个开发基线切上生产时逐项验收基线差异。记录构建用的完整 Git SHA。
2. 构建前为候选选好 Dockerfile 和上下文。商业网页为 `-f site/Dockerfile .`。镜像为 `-f mirror/Dockerfile mirror`。控制面及 Chrome worker 为 `-f mirror/control/Dockerfile mirror`。公益网页见[独立构建步骤](#公益站构建和发布)。从干净 checkout 构建，添加 `org.opencontainers.image.revision` 标签，记录候选镜像 ID。
3. 用[验收站](../deploy/commercial-staging/README.md)和[验收身份说明](../tools/admin/references/acceptance.md)跑真实浏览器。根据改动覆盖登录、原权益入席、聊天、会话隔离、刷新、上传及下载。合成库用于授权负例、支付回调和迁移。真实席位按支持的借位流程取得，结束归还。使用相同候选镜像 ID 进入发布。
4. 在 OVH 确认目标容器、端口、CMD、状态挂载和旧镜像。按[发布工具说明](../deploy/logging-v2/release_swap.py)准备计划。商业发布先确认观察数据新鲜和在途任务已排空，涉及迁移先准备一致备份与兼容性检查。生产切换使用保留原配置与挂载的工具。现行库一律继续使用，不能拿旧备份覆盖发布后的交易。备份的恢复在独立环境先演练。
5. 发布后现场确认镜像 ID、路由、状态挂载、日志及实际用户路径。观测到回归时按同一计划回滚，保留当下业务库。更新版本清单和发布记录。

```sh
# 在 OVH 的候选发布目录执行。plan.json 由本次发布人按实际目标和验收结果准备。
sudo -n python3 deploy/logging-v2/release_swap.py preview plan.json --stage production
sudo -n python3 deploy/logging-v2/release_swap.py apply plan.json --stage production
sudo -n python3 deploy/logging-v2/release_swap.py verify plan.json --stage production
# 需要回滚时
sudo -n python3 deploy/logging-v2/release_swap.py rollback plan.json --stage production
```

### 公益站构建和发布

公益应用候选镜像使用 `carpool.public_web:application`。从候选提交的干净 checkout 运行以下命令。在验收和生产复用最终站点镜像。

```sh
release_sha=$(git rev-parse HEAD)
docker build --build-arg RELEASE_REVISION="$release_sha" \
  -f carpool/Dockerfile -t "chatshare-carpool:$release_sha" carpool
docker build --build-arg "BASE_IMAGE=chatshare-carpool:$release_sha" \
  --label "org.opencontainers.image.revision=$release_sha" \
  -f deploy/public-benefit/Dockerfile.site -t "chatshare-public-site:$release_sha" .
```

公益后台 worker 与观察进程按各自配置发布和验证，参见[公益运行说明](../deploy/public-benefit/README.md)及[商业观察器说明](../deploy/commercial-production/README.md)。宿主机挂载的观察脚本须按现场路径和内容单独核对。

## 例行运维

- 三小时巡检、日报及周报的操作入口见[运维报表说明](../tools/ops_bot/README.md)。OVH 上的 `chatshare-daily-report.timer` 和 `chatshare-weekly-report.timer` 交接时均为 disabled。恢复前先确认报表口径和群目标。首次发报后确认消息 ID 和群内内容。
- 宿主机的日报与 QQ 投递源码另有[交接时的版本快照](../tools/ops_bot/production-baseline-20261202/README.md)。QQ 配置使用现有受控存储，由 QQ 管理员提供授权。
- 日报结合账号、出口与 Chrome 状态，查看订单、实收、退款、注册及活跃指标。故障报告记录对应端口、组件、时间和追踪号，业务数据留在后台。
- 用 `systemctl list-timers --all` 核对调度，用 `journalctl -u <单元>` 或请求编号查询故障范围。`docker inspect` 和日志有可能包含凭据，应仅在权限范围内输出所需字段。
- 网络配置查生产 [Nginx 入口与回源模板](../deploy/commercial-production)及当前启用配置。改动应先验证配置和受影响域名，再按现行发布规则处理。服务器级备份与运行时配置保持在受控存储。

## 移交验收

新接手人应独立走一轮后台只读客诉调查、账号主动复测和验收站浏览器测试，再用合成或隔离资源完成一次导入或补时预览。部署负责人执行一次候选镜像构建、`preview` 和测试环境回滚演练。GitHub 写入、ChatShare 管理员、跳板/OVH 和各供应商权限需要分别发放。仓库主线以这次导入为起点，后续开发与发布应在团队约定的主线汇合。
