# ChatShare 服务器管理命令

在服务器终端输入 `chatshare-update` 打开中文菜单，也可直接调用子命令。
首版管理**公益站 site/mirror**，默认实例目录 `/home/ubuntu/chatshare-public-benefit/production`；worker 显示状态，账号运行器、商业站、TLS 与账号接入沿用独立流程。

| 命令 | 用途 |
|---|---|
| `chatshare-update` | 交互菜单 |
| `chatshare-update status` | 运行状态、源码 SHA、镜像配置漂移、排空状态 |
| `chatshare-update check` | 检查最新公益正式版本与完整 CI，不修改服务 |
| `chatshare-update update` | 展示计划并确认，备份后更新有变化的组件 |
| `chatshare-update start` | 启动原有容器，保留原镜像与数据 |
| `chatshare-update stop` | 等待运行任务结束，再停止 site/mirror |
| `chatshare-update restart` | 排空后重启原容器 |
| `chatshare-update backup` | 备份站点 SQLite、Compose、env 和运行身份到实例 backups 目录 |
| `chatshare-update rollback --release v3.4.42` | 撤回指定的那次发布，恢复其之前的镜像，保留当前数据库 |
| `chatshare-update login` | 隐藏输入 GitHub 只读令牌，验证后保存在宿主私有文件 |

可用 `--services site` 或 `--services mirror` 选定组件；默认包含两者。更新、安装、启停、备份、回滚支持 `--dry-run`；非交互执行加 `--yes`，例如 `chatshare-update update --yes`。无参数菜单不会直接更新。`--root /绝对路径` 和 `--token-file /绝对路径` 放在子命令之前。

## 安装管理命令

需要 Linux、Python 3.9+、Docker 和 Compose v2。使用 GitHub Release 中对应固定版本的 `chatshare-manager-*.tar.gz` 和 `SHA256SUMS`，上传到服务器并核对校验和后执行：

```sh
sha256sum -c SHA256SUMS
tar -xzf chatshare-manager-v3.4.41-ops.2.tar.gz
sudo ./carpool/deploy/manager/install.sh --version v3.4.41-ops.2
chatshare-update status
```

管理器安装到 `/opt/chatshare-manager/<版本>`，命令位于 `/usr/local/bin/chatshare-update`。每个版本不可覆盖；`current` 原子切换。普通用户调用时使用已有 sudo 权限，不添加新的 sudo 授权。安装/升级工具自身不重启应用。同样可从精确 tag 的源码运行安装器。

私有仓库在线更新需一次执行 `chatshare-update login`。使用仅授权 `hotsu32/chat-mirror` 的 fine-grained token：Contents Read、Actions Read（Metadata Read 随仓库读取）。令牌不回显、不放命令行、不传入容器，保存为 root 拥有的 `/etc/chatshare-manager/github-token`（0600）。没有令牌仍能管理本机启停/备份/回滚；检查更新和下载会明确失败。不要发送令牌到聊天或提交到 Git。

## 新装空公益实例

新安装拒绝已有目录、已有 project、占用端口；创建空公益库、生成独立服务间密钥，服务仅监听 127.0.0.1。不会复制生产账号或迁移已有数据。

```sh
chatshare-update --root /opt/chatshare-public-new install \
  --project chatshare-public-new \
  --site-origin https://public.example.com \
  --mirror-origin https://chat.example.com \
  --runner-host runner.example.com \
  --site-port 60442 --mirror-port 60441
```

随后按现有运维流程设置反向代理/TLS、管理员和账号运行器。空实例没有可用账号，HTTP 健康检查通过不代表已经可对外提供聊天服务。安装失败保留目录和 `install-state.json`，不自动删除数据；查明失败后再处理，不覆盖重装。

## 更新和恢复边界

更新源是 `v3.x.y` 正式 tag，排除 ops、商业版、RC；精确 SHA 必须通过固定仓库的 Public benefit tests 完整两套测试及依赖审计。在线方式通过 GitHub HTTPS API 验证原始运行和 job/step，旧 `promote_guarded.py` 离线签名入口保留。在线失败不会绕过验证。

命令按每个实际运行 SHA 比较变更，只构建/重建有应用变更的组件。拒绝向旧提交/分叉回退；源码下载、解包和本机缓存完整性均验证。保留旧镜像、配置和 SQLite 备份；mirror 更新/停止先排空任务，超时退出并恢复准入，不标记任务假完成。更新、回滚必须满足镜像声明的数据库兼容范围，拒绝不兼容的 schema 降级。

启动直接使用现有容器，避免 Compose 中过时配置覆盖正在用的镜像。**不执行全栈 up/down、不删除卷、不自动清理历史镜像/备份。** 配置漂移会在 status 显示；更新只变更选定组件。备份范围是站点数据库及配置，mirror-state/账号运行器需另行制定完整备份策略；更新和回滚保持其原挂载，不恢复旧业务数据库。

发布记录在实例 `releases/<tag>/`，包含旧镜像身份、配置、备份和 CI 证据。失败时保留结果与排空门；先 `status`，再 `rollback --release <失败的版本>`。停止命令的门由 start/restart 在健康检查成功后恢复，其他发布的门不被误清理。回滚不兼容时停止处理，不能用旧数据库覆盖当前数据。自动健康检查仅验证本机服务/数据库；业务更新后仍须在常用 Chrome 完成公网功能验收，工具如实标记 `browser-acceptance-required`。

## 验证

`carpool/tests/test_server_manager.py` 覆盖固定仓库/CI、权限、归档穿越、缓存篡改、镜像漂移、排空超时、数据保留、项目冲突和工具不可变安装。按项目要求运行完整 carpool/mirror 测试和依赖审计。

`rehearse.py` 是显式执行的隔离 Docker 演练工具：必须指定全新 `/tmp/chatshare-manager-drill-*` 目录和两个已有精确 SHA 镜像；使用空库和声明为合成的 CI fixture，测试安装/启停/备份/site 更新/保留当前数据回滚，成功后只清理自身测试实例。它不替代生产 CI 核验或公网 E2E。
