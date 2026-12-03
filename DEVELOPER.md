# 开发与运维入口

## 商业组件开发（原 feature/commercial）

本分支为独立镜像研发，不能使用旧公益发布脚本或直接套用公益数据库。源码/测试入口在 [README](README.md)，启动和 API 在 [control/README](mirror/control/README.md)。

## 验证

Python 3.12。安装 `mirror/requirements.txt`、`mirror/control/requirements.txt` 和 `mirror/control/requirements-dev.txt`（锁定哈希）。

```sh
cd mirror
PYTHONPATH=. python -m pytest -q
cd control
PYTHONPATH=.:.. python -m pytest -q
```

CI 同样运行这两套测试。镜像端与控制端通过独立 API 通信，不允许导入旧业务代码或读业务库。

## 浏览器与发布

严肃最终 E2E 必须在用户本机已开启的常用 Chrome 中后台模拟真人操作，保留现有身份，不关闭用户标签。单元测试、API 探针、空数据库启动不能替代真实上游 E2E。

本轮仅拆分商业分支：不部署、不改公益 DNS/服务/数据库、不并行调度公益上游账号。历史运营记录仍在 `docs/`，不是新镜像上线证明。生产发布必须记录精确 SHA、不可变版本、回退步骤及新浏览器证据。

## 公益运维交接（原 feature/public-benefit，无秘密）

本文件只记录登录入口、凭据路径和最小验证方式，不包含密码、API token、Cookie、私钥内容或可复用会话材料。真实凭据只保存在 Git 外的受限目录。

## 文档入口

根目录只保留两份长期入口文档：面向用户的 [README.md](README.md) 和本开发者文档。历史发布记录、测试契约和阶段性材料统一放在 [`docs/archive/root/`](docs/archive/root/)；当前项目文档仍按主题放在 [`docs/`](docs/)。

## 版本号规则

项目使用带 `v` 前缀的 Semantic Versioning（SemVer）：

```text
v<MAJOR>.<MINOR>.<PATCH>[-stage.number]
```

- `MAJOR`：出现明确的不向后兼容变化，例如接口、协议、数据格式或权限边界变化。
- `MINOR`：增加向后兼容的新功能。
- `PATCH`：修复向后兼容的 bug、回归或安全问题。
- `alpha`、`beta`、`rc` 表示预发布阶段，编号使用点号，例如 `v3.0.0-beta.1`、`v3.0.0-rc.1`。

发布阶段按证据推进：`alpha` 允许功能缺口；`beta` 要求主要功能已经实现并完成回归；`rc` 要求代码冻结、完整测试通过且只剩最终公网验收；正式版本要求核心用户路径真实 E2E 通过、临时调试开关关闭、运行版本可追溯并有回退证据。

每次发布同时记录产品版本、完整 Git SHA 和容器镜像 digest。已发布 tag 不移动，发现问题时创建新的 patch 或预发布 tag。当前版本是 `v3.0.1`；`v3.0.0` 和 `v3.0.0-rc.1` 保留为历史引用。

2026-10-20公益正式服务三组件使用 `feature/public-benefit` 的不可变 `v3.4.1`，
源码 `aac5dae931c32ea198b58a35bcfc91737c0a89cb`。首页含邮箱预约；后台入口
https://chatshare.tv/admin/slots 。
实际镜像、验收与未决异常以 [发布记录](docs/archive/root/RELEASE_PLAN.md) 和
[公益实施与验收方案](docs/public-benefit/IMPLEMENTATION_PLAN.md) 最新状态为准；
发布及保留数据的回退工具见 [public-slots](carpool/deploy/public-slots/README.md)。
以下v3.0.1记录保留为历史商业版本，不代表当前正式入口。

当前发布身份：分支 `v3`，tag `v3.0.1`，提交 `8b802b0f`（完整 SHA 以 `git rev-parse v3.0.1` 为准）。正式线上状态仍以发布记录、部署身份和公网用户路径证据为准，不能只根据 tag 判断为 LIVE。

## 最终端到端验收标准

用户于 2026-10-21 明确要求：严肃的最终 E2E 必须在其本机活跃的常用 Chrome 中模拟真人操作，并保留现有身份和故障上下文；此路径通过才算最终通过。独立测试浏览器和 API 结果不能替代。操作、证据与失败边界见 [操作与验收手册](docs/MANUAL_ACCEPTANCE.md#最终端到端验收用户常用-chrome2026-10-21-用户确认)。

## 开发与发布索引

- 产品与功能边界：[`docs/PRD.md`](docs/PRD.md)、[`docs/SOLUTION_DESIGN.md`](docs/SOLUTION_DESIGN.md)
- 当前路线与发布证据：[`docs/archive/root/LEADER_ROADMAP.md`](docs/archive/root/LEADER_ROADMAP.md)、[`docs/archive/root/RELEASE_PLAN.md`](docs/archive/root/RELEASE_PLAN.md)
- 测试契约：[`docs/archive/root/TEST_CONTRACT.md`](docs/archive/root/TEST_CONTRACT.md)
- 本地与浏览器验收：[`docs/MANUAL_ACCEPTANCE.md`](docs/MANUAL_ACCEPTANCE.md)、[`docs/BROWSER_ACCEPTANCE.md`](docs/BROWSER_ACCEPTANCE.md)
- 部署说明：[`mirror-mvp/DEPLOY.md`](mirror-mvp/DEPLOY.md)、[`carpool/DEPLOY.md`](carpool/DEPLOY.md)
- 公益服务器管理：[`chatshare-update`](carpool/deploy/manager/README.md)，统一安装、更新、启停、备份和保留数据回滚；管理器版本与应用运行版本分别记录。

## 登录入口

### OVH 应用机

- 地址：`ubuntu@15.204.47.100:22`
- 已验证入口：本机 `~/.ssh/id_ed25519`（当前绝对路径为 `/Users/Zhuanz/.ssh/id_ed25519`）
- 接手命令：

  ```sh
  ssh -o BatchMode=yes -o IdentitiesOnly=yes \
    -i /Users/Zhuanz/.ssh/id_ed25519 \
    -p 22 ubuntu@15.204.47.100
  ```

- 2026-10-18 已验证：公钥登录成功，远端用户为 `ubuntu`，`sudo -n true` 成功。
- OVH 密码未保存；后续优先使用公钥，不要把密码写入命令、文档或环境变量。

### flawless 跳板机

- 地址：`root@155.103.118.155:22`
- 已验证入口：`/Users/Zhuanz/Library/Containers/com.tencent.qq/Data/Downloads/flawless_la_01.pem`
- 接手命令：

  ```sh
  ssh -o BatchMode=yes -o IdentitiesOnly=yes \
    -i /Users/Zhuanz/Library/Containers/com.tencent.qq/Data/Downloads/flawless_la_01.pem \
    -p 22 root@155.103.118.155
  ```

- 本机 PEM 权限已检查为 `0600`；不读取、复制或打印私钥内容。

## Cloudflare DNS-01 凭据

- 本地受限 artifact：`/Users/Zhuanz/.chatshare-ops/cloudflare-research.token`
- 本地权限：`0600`；目录 `/Users/Zhuanz/.chatshare-ops` 应保持 `0700`。
- OVH 原始来源：`/etc/letsencrypt/cf-dns.token`，`root:root`、`0600`；只通过 OVH `sudo -n` 安全管道读取。
- 跳板预期目标：`/etc/letsencrypt/cloudflare-research.ini`，由有权限的运维者安全写入为 `root:root`、`0600`，内容使用 certbot 的 `dns_cloudflare_api_token` 字段。该目标不由本任务写入。
- Cloudflare 元数据（非 secret）：token 名称 `chatshare-certbot-dns-20261018`；权限 `Zone.DNS → Edit`；范围“所有区域”；到期 `2027-01-16`。
- 2026-10-18 最小验证：Cloudflare `/user/tokens/verify` 为 `200 active`；`chatshare.tv` zone 查询和 TXT DNS 记录只读查询均为 `200 success=true`。未修改 DNS 记录。

安全边界：不要 `cat`、`echo`、`printenv` 或把 token 放进命令参数、日志、Issue、聊天或 Git；验证只报告存在性、权限和 API 脱敏状态。不要导出浏览器 Cookie，也不要用浏览器会话替代 API token。

## 证书与变更边界

- OVH 当前 certbot 证书已检查为有效，剩余约 85–89 天；证书有效不代表 token 可用，续期仍需验证凭据。
- Astra 负责跳板上的 certbot/TLS/DNS 必要运行变更；主 Agent 负责上传和发布合并。
- 本入口维护任务不修改应用代码、`RELEASE_PLAN.md`、DNS 记录、证书、nginx 配置或服务器运行服务。

## 接手前最小检查

1. 使用上面的 SSH 命令确认登录，不尝试记录密码。
2. 在本地只检查凭据 artifact 的 `0600` 权限和存在性，不读取原文。
3. 在目标机用 `sudo -n` 验证 certbot credentials 文件权限，再执行仅报告状态的 token verify。
4. 任何续期或 TLS 变更完成后，单独记录 certbot、证书部署和用户路径 smoke 证据；不要把“进程重载成功”当作端到端完成。
