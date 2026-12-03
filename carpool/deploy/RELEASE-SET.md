# Immutable release set

支持拓扑为同一 Linux 主机上的三个固定 Compose 服务：carpool、mirror、worker。
worker 使用 bridge 网络，通过私有网关的 host relay 访问 panel/Chrome 的显式端口。代码全部在镜像中；仅挂载数据库和只读 private 目录。carpool 只读挂载 chrome-routes.json。
启用前停用旧 `chatshare-slot-worker.timer`。旧 systemd service 现在明确拒绝执行可变宿主代码。
新制品 schema 范围为 19–19；schema 15 的生产库须先按迁移检查和备份流程升级，不能假称旧镜像可回滚 schema 19。

## 制品生产与保存

复制 `release-target.example.json` 到受管理的非秘密配置中，填写目标与已批准 `vX.Y.Z` tag。
在该 tag 的干净 checkout 执行（build-publish 会发布 registry，须由操作者批准）：

```sh
python3 carpool/deploy/release_artifacts.py build-publish --target /absolute/target.json --metadata /absolute/build-metadata
```

三个 Dockerfile 都包含 binding=2、slot_jobs=2、schema 范围和 revision labels。
worker Dockerfile 的 context 是仓库根。构建通过 buildx metadata 保存真实 `containerimage.digest`。
将 metadata 和 target 放到目标主机，在最终不变的绝对路径生成清单：

```sh
python3 /opt/carpool/deploy/release_artifacts.py generate --target /absolute/target.json --metadata /absolute/build-metadata --output /srv/releases/vX.Y.Z
python3 /opt/carpool/deploy/release_artifacts.py load /srv/releases/vX.Y.Z/release.json
```

保留整个版本目录、构建 metadata 和 registry 中三个 digest；禁止覆盖已有目录。
`load` 只 pull manifest 中固定 digest。生成的 compose.json 不包含秘密。
private 目录由现有运维配置管理，需提供 carpool.env、mirror.env、worker.json（0600）。
worker.json 的 db 为 manifest 的 db_path；Chrome 配置路径在 `/run/private/`，panel/Chrome 地址为显式私有网关端口（默认 172.30.0.1:8787、8793–8797），bridge_host 精确匹配。
如使用 pool_config_root，把只读 pool metadata 挂载到 private 目录下；不挂载可变代码。
`CARPOOL_ENVIRONMENT_ID`、公开 origins 和 DB 路径写入三个服务环境。

首次切换到此拓扑需要批准的维护窗口，停用旧 timer、停用占用端口的旧容器，先备份数据库；
生成的 compose.json 可用于初次 `docker compose --project-name <project> -f /srv/releases/vX.Y.Z/compose.json up -d --no-build --pull never`。
这是部署操作，不是只读 preflight；原拓扑的容器不会被脚本偷偷迁移。

## 校验、回滚与恢复

```sh
bash /opt/carpool/deploy/rollback.sh /srv/releases/vX.Y.Z/release.json --environment staging
```

默认只读：核验运行环境/schema、镜像 digest/labels、固定 Compose project/container、DB bind mount、环境标识和 origins。
Compose config 使用 `--no-env-resolution`，不输出 secret env_file 内容。正确目标上的三个服务都存在后才可 preflight。
批准后加 `--apply`，每次 up 使用 `--no-deps --no-build --pull never`，不修改其他 Compose 服务。
不会自动 downgrade schema。失败时输出每个服务实际 image ID/运行状态并保存 overrides 和 failure-state.json；
操作者比较 manifest 后选择另一兼容 manifest 重新 preflight/apply。禁止将部分切换称为成功。

生成的 probe.py 调用 worker 镜像内的 release_probe.py，验证两个已授权测试会话的真实 entry consume、validate、
跨 binding 拒绝，以及 mirror 发送流中的 assistant 内容和语义完成事件。超时、错误、空完成事件均失败。
操作者在 private/release-probe.json（0600）提供与 target 完全一致的 environment_id/base/chat、两个 sessions，
以及 send_request.body 和必要的 sentinel headers；会话材料须来自目标环境、上游需要的准备步骤须已完成。
探针不生成真实账号、不修改支付，不在 argv/日志输出会话内容，只输出布尔结果和 image ID。
适配外部上游协议变化时必须重新核验探针，不能用手写成功 JSON 替代。

## 部署时待验证

两个 nginx 节点分别只读检查有效配置：

```sh
sudo nginx -T 2>/dev/null | rg -n '^\s*(real_ip_header|set_real_ip_from|real_ip_recursive|large_client_header_buffers|proxy_set_header\s+X-Forwarded-For|log_format|access_log)\b'
```

判据：只信任已知上游代理；第二跳拿到真实客户端；不同客户端不合并限流/审计；伪造 XFF 不改变受信来源。
约定 20 KiB 合成头应按预期处理，不出现意外 400/431/520；以下探针仅输出状态码：

```sh
python3 - <<'PYCODE'
import http.client
c=http.client.HTTPSConnection('staging.example.test',timeout=10)
c.request('GET','/',headers={'X-Review-Padding':'x'*20480})
r=c.getresponse(); print(r.status); r.read(); c.close()
PYCODE
```

本轮本地实现不代表 Linux 镜像构建、三服务隔离部署、真实发送或上述 nginx 判据已验收。


## 槽位控制台 v2（schema 19）

release target 新增 `bridge_subnet`（默认 172.30.0.0/24）和 `bridge_gateway`（默认
172.30.0.1），生成器拒绝非 RFC1918 网段。部署前与现有网络查重；同步调整 host relay、
worker 和 Chrome routes。迁移 0019 只增加映射批次/行、slot_jobs 关联列和账号上游身份
字段，不自动绑定账号。9 个映射由管理员从 `/console/fleet?view=vm` 显式应用并逐行撤销。

五实例版本、端口、安装、nginx/noVNC、私有配置、验收与回滚见
[Linux Chrome README](../../deploy/linux-chrome/README.md)。部署顺序：备份/迁移 → immutable
三服务 compose → host relay + 五 runtime → nginx 验证 → 槽位同步/探活 → 管理员映射 →
真实导入与连续聊天验收。不能将“镜像构建成功”或“容器启动”报告为业务验收完成。


## 最终复审补充：宿主 inventory 与兼容恢复

release.json 必须包含 `compatible_schema: 19` 和五项 `host_inventory`：runtime、relay、chrome、novnc、config_protocol。
每项声明绝对安装路径、完整版本、版本来源及 SHA-256；Chrome/noVNC 另保留原安装包路径和 SHA-256。
Chrome 版本与 `dpkg-query` 的安装版本精确比较。清单占位符只用于模板，不能通过 preflight。
不提供推测的生产 hash。部署主 Agent 在已批准目标机填写真实值。

`install-instances.sh --apply vX.Y.Z` 改为保存到 `/opt/chatshare-linux-chrome/releases/vX.Y.Z/`，
目录存在则拒绝覆盖。runtime 源码、relay 和版本 sidecar 留在版本目录，systemd unit 指向该固定路径。
脚本生成非秘密 config-schema.json：version=1、schema=19、制品路径、五个 runtime 配置路径、unit 路径/hash。
预检只 stat 私密配置路径，不读其内容；校验协议文档和 unit 字节，并确认 unit 指向清单制品。
配置实际值仍须部署时的协议 smoke 验证。Chrome/noVNC 安装脚本保存版本 sidecar。
Python runtime 用 PYTHONDONTWRITEBYTECODE 防止运行生成 pyc 改变制品目录摘要。

目录摘要按相对路径排序，逐个组合路径长度、路径和文件 SHA-256，再计算 SHA-256；拒绝 symlink。
venv 在 runtime 源码目录之外，不纳入该源码摘要。验证入口（只对非秘密制品运行）：

```sh
python3 carpool/deploy/release_artifacts.py hash-host-path /absolute/approved-artifact
python3 carpool/deploy/release_artifacts.py verify-host --inventory /absolute/host-inventory.json
bash carpool/deploy/rollback.sh /absolute/release.json --environment staging
```

最后一条默认只读。host inventory 校验先于 Docker 操作；缺文件、hash/version/protocol/unit 不符一律拒绝。
回滚的每个镜像还须通过真实数据库 schema 版本范围检查，不能假设 schema 18 镜像兼容 schema 19。

部分 Compose 切换失败会记录 failure-state.json，包括三个实际镜像、运行状态和宿主 inventory。
默认不自动恢复；操作者可对已经 preflight 的兼容 manifest 显式选用
`--apply --recover-compatible-set`，失败时将三个服务一起恢复到该清单的 digest，并记录
`compatible_set_restored` 与 `recovery_services`。这个字段只证明镜像身份一致，命令仍失败退出，需再运行协议 smoke。
该入口不安装或降级宿主软件：宿主与目标 manifest 不一致时必须先由运维恢复该清单的固定制品和 unit，
再 preflight。没有真实 schema-19 回滚集合和业务 smoke，不宣称生产回滚已验收。
