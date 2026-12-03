# Agent Note: 公益服务器统一管理命令

Status: implemented

## Problem

现有公益部署由多条宿主命令组成，服务器没有可发现的安装、更新、启停和回滚入口。实际 mirror 镜像与 Compose 中旧版本不一致，直接整套 up 会降级。离线 CI 签名私钥保存在另一台电脑，私有 GitHub 仓库在服务器也未登录。

## Decision

新增标准库 Python CLI `chatshare-update`，无参数交互菜单，支持 status/check/update/install/start/stop/restart/backup/rollback/login；安装器把固定版本工具和既有发布模块放入版本化目录。首版明确管理公益 site/mirror，现有 worker 只显示状态，不迁移账号或安装 Linux Chrome。既有生产默认自动发现；新安装要求独立空目录和明确 HTTPS origins，生成本机私有服务间密钥、初始化空公益库，只绑定 loopback，TLS/账号/worker 单独接入。

复用 promote_guarded、persistent_rollback、drain 和 SQLite backup。新增在线证据入口：直接使用 GitHub HTTPS API 验证固定仓库/tag/SHA、指定 workflow、两个完整 suite、依赖审计；保存来源收据但不冒充密码学签名。离线签名入口继续有效。在线不可用时拒绝更新，不回退为无检查。服务器只需一次配置只读仓库令牌，交互隐藏输入、0600落盘，不复制本机现有凭据、不扩大仓库可见性。

latest 只选择 v3.x.y 正式应用 tag；排除商业版、预发布和 ops tag。按各组件实际运行 SHA 比较源码变化，拒绝倒退或分叉；固定 SHA 下载、验证归档路径、构建镜像，已有同 SHA 镜像验证身份后复用。更新前输出具体计划，交互确认或显式 --yes；普通 status/check/--dry-run 不重启业务。

所有变更串行锁定。site-only 只重建 site；mirror 先关闭新准入、等待 running_tasks 归零，超时恢复准入后退出，不伪造任务终态。start 直接启动现有容器以保留实际镜像；stop/restart 通过相同排空保护，仅操作 site/mirror。运行版本与配置不一致必须在更新前显式保护：保存原配置并用固定镜像覆盖仅选定组件，不能触及 worker。回滚核验版本/schema和旧镜像，保留当前数据库。失败保留清楚的恢复状态，不静默报成功。

## Alternatives considered

- 继续手工复制签名收据：离线验证强、现有实现可用，但跨电脑私钥依赖阻碍日常一键更新；保留为兼容路径，不作为唯一入口。
- 把签名私钥复制到生产或绕过 CI：前者改变密钥隔离，后者失去精确版本验证，均不采用；在线 GitHub 核验直接证明原始 CI 事实。
- Web 后台直接控制 Docker：操作直观，但扩大应用进程的宿主权限；选 SSH 管理命令，沿用已有 sudo 边界。
- 全套 compose up/down：实现短，但实测配置漂移会降级 mirror，down 影响所有服务；使用固定组件和实际容器身份。

## Testing

本地相关 42 项回归通过，覆盖 tag/CI拒绝、token脱敏、归档穿越、配置漂移、排空超时、备份完整、失败恢复、安装幂等拒绝覆盖、原状态保留。最终本地全套 carpool 1353、mirror 1461 项通过；精确提交 CI 随发布核验。隔离 Docker 实例已通过安装/启动/停止/重启/备份/site 更新/回滚，并验证更新之后写入的数据在回滚后保留。生产交付仅安装工具、运行只读状态和检查，不为工具发布重启业务。

## Consequences

私有仓库需要一次只读 Contents/Actions 授权，缺失时只能做本地管理，不能声称自动更新已联通。公网功能验收仍独立于自动健康探针。空安装不包含账号迁移、TLS签发和Chrome管理环境。

## Existing notes audit

- `carpool/deploy/public-slots/README.md` B3/B4/B9：部分重叠，复用回滚/排空，补充在线证据与原离线签名并存的决定。
- `carpool/deploy/RELEASE-SET.md`：旧 schema19 registry 拓扑，不能直接用于现有 schema35 公益站；不替换旧历史资产。
- `carpool/notes/2026-10-21-runtime-rollout.md`：Linux Chrome/runtime独立维护，首版不纳入自动升级。
- 公益首页预览改版：独立业务交付，本轮工具不夹带部署首页。

生产保留旧容器仍携带原 Compose 标签，因此 ps --all 不能用数量判断当前服务；按标准 project-service-1 名称筛选再核对标签，绝不自动启动带 before 后缀的回退容器。相关回归覆盖这一实测拓扑。
