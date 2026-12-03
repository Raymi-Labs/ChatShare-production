# 部署、更新与回滚手册

> 2026-10-19 V3发布规则更新：当前服务为OVH `15.204.47.100` 上的carpool/mirror，下面RackNerd/V2段落属于历史，不得据此部署。所有更新先部署独立公网测试服务，完成功能与性能公网验收，才将同一已验证版本部署生产。LOG-01不得直接部署正式服务。权威规则及环境建设状态见根目录`DEVELOPER.md`的“发布顺序更新”。

适用对象：业务服务器 `198.12.92.210`（RackNerd，Ubuntu 24.04，3 vCPU / 4 GB），
应用目录 `/opt/chat-mirror`，容器 `chat-mirror`，宿主端口 `60403`。

本文覆盖三件事：怎么把服务器更新到最新代码（一条命令）、怎么回滚、以及
connector 子域的服务器侧配置。

---

## 当前运行方式（2026-09-24）

当前采用不可变tag导出到 `/opt/chat-mirror/releases/<tag>`；实际版本以 [RELEASE_PLAN.md](archive/root/RELEASE_PLAN.md) 和容器label／build stamp为准。共享数据 `/opt/chat-mirror/data`、环境配置 `/opt/chat-mirror/.env`，release内以软链接引用。2026-09-24已核实Compose project为 `v188-beta42`；不要根据新tag创建新project。

```sh
# 先只读核对当前路径和project，再进入对应目录操作。
docker inspect chat-mirror --format '{{ index .Config.Labels "com.docker.compose.project.working_dir" }}'
docker inspect chat-mirror --format '{{ index .Config.Labels "com.docker.compose.project" }}'
# 在已核实的release目录内：
docker compose -p v188-beta42 -f compose.deploy.yml ps
APP_DIR="$PWD" HEALTH_URL=https://chatshare.tv/signin bash deploy/remote-deploy.sh verify
```

后续发布应从新的 Git tag 导出到新的 release 目录，再使用同一 project 切换；不要把下文旧的一键同步默认目录误当作当前运行源码目录。健康探针访问 `/signin`，Host 使用 `CHAT_WEBSITE_ORIGIN` 的域名，不能裸 IP 探测镜像 `/login`。

当前 Plus/Pro 和二级研究 connector 域名均通过 Cloudflare DNS-only 解析直连业务机 Nginx；使用 `/etc/letsencrypt/live/chatshare-mirrors/` 的有效证书和自动续期，不依赖 Cloudflare 一级通配证书覆盖二级主机名。官网仍走原转发层。Turnstile 小组件应包含 `chatshare.tv`；它与 DNS zone 可属于不同 Cloudflare 账户。Turnstile 仅保护普通用户登录／注册；管理员使用密钥登录，按经营者要求 `ADMIN_IP_WHITELIST` 留空，保留失败锁定与限流。

### 镜像静态资源缓存和压缩

公共 `/cdn/assets/*`、`/assets/*` 使用 CDN 原有浏览器缓存策略，服务端同时缓存脚本、样式、图标和字体。私人 HTML、会话、账号接口仍为 `no-store`，不要对整个镜像主机设置公共缓存。

镜像 HTTPS listener 必须启用 HTTP/2（Nginx 1.24 使用 `listen 443 ssl http2;`）。官网前端会并发加载大量资源，HTTP/1.1 的每域连接上限会让 models/init 排队；2026-09-19 公网实测曾排队 12–14 秒。使用浏览器 Navigation Timing 的 `nextHopProtocol=h2` 验证，不能只看配置文件。

将 `deploy/nginx/chatshare-static-compression.conf` 安装到 `/etc/nginx/snippets/`，在 `chatshare-mirrors` 的 HTTPS `server` 块中 include。该片段压缩 JS/CSS/SVG，不压缩 SSE；修改后执行 `nginx -t && systemctl reload nginx`。回退只需撤销该 include 并重新检查、reload，不影响数据。

应用层对主站带内容hash的CSS/JS，以及三档镜像**公开磁盘缓存命中**的JS/CSS/SVG/WASM，按`Accept-Encoding`协商Brotli或gzip，解压后内容不变。压缩结果在进程内按内容hash复用，上限32MiB/1024条，重启后按需重建；原磁盘缓存保留，不需要清空。未命中的镜像资源仍沿用现有Nginx gzip路径，后续命中使用应用编码。需要安装requirements中的Brotli依赖；不需要新增Nginx模块或修改DNS。已带`Content-Encoding`的响应不会再次压缩，私有HTML、API、SSE及文件下载不进入该编码层。

验收时用真实浏览器分别记录冷、热加载的输入框时间、发送图标、models/init 就绪时间和静态资源 `transferSize`。热加载应复用磁盘/内存缓存；公开JS响应应包含 `Content-Encoding: br` 或 `gzip`（以协商结果及缓存命中为准），以及 `Vary: Accept-Encoding`。浏览器点击发送并连续完成三条消息，刷新后再续聊；不能以资源 HTTP 200 或单条消息成功代替。手机限速复现和失败样本口径见 [性能检查](../perf/bench/README.md)。

## 1. 拓扑

```
用户浏览器
   │  https://chatshare.tv
   ▼
转发层（七云跳板 64.83.9.190，只读，不归我们改）
   │  nginx 反代，X-Forwarded-For 用 $remote_addr（覆盖语义）
   ▼
业务服务器 198.12.92.210:60403  ──►  容器 chat-mirror:5005
                                        （镜像 chat-mirror:local，源码烤在镜像里）

connector 子域（深度研究 widget，独立于主域，不经过转发层）
   https://connector_openai_deep_research.chatshare.tv
   │  Cloudflare（橙云，SSL 模式 full，Universal SSL *.chatshare.tv 出边缘证书）
   │  回源 HTTPS -> 198.12.92.210:443（源站自签名证书）
   ▼
   nginx（本机）→ 127.0.0.1:60403
   ▼
同一个容器
```

两点值得记住：

- **应用实际监听 `0.0.0.0:60403`，不是 `127.0.0.1:60403`。** 端口直接对外可达，
  且服务器没有防火墙。这不是本次引入的，但属于既有暴露面。
- 业务服务器上 nginx 与 `meta-api.vip` 的两个无关证书共存
  （`cpa-gpt01`、`crs-cxfr01`）。任何 nginx 改动都不要碰它们。

---

## 2. 一条命令更新

在仓库根目录：

```bash
./deploy/deploy.sh deploy
```

它按顺序做六件事，任一步失败都会停下来并（在可能的情况下）自动回滚：

1. 预检：SSH、Docker、compose 文件。
2. `rsync` 源码到 `/opt/chat-mirror`，**先跑一遍 dry-run** 打印变更计划，
   删除文件数超过 50 个时直接中止（防止源路径写错把服务器清空）。
3. 比对服务器 `compose.deploy.yml` 与仓库模板（忽略注释），**只报告差异，不覆盖**。
4. 把当前正在跑的镜像打成 `chat-mirror:rollback-<UTC 时间戳>`。
5. 写入构建戳 → `docker build` → `docker compose up -d`。
6. 验证三件事：容器 healthy、宿主能拿到 HTTP 响应、**镜像里的构建戳与刚刚写入的一致**。

其他子命令：

| 命令 | 作用 |
|---|---|
| `./deploy/deploy.sh rollback` | 回到上一个镜像（最新 `rollback-*`） |
| `./deploy/deploy.sh rollback chat-mirror:rollback-20260913T142610Z` | 回到指定镜像 |
| `./deploy/deploy.sh status` | 服务器当前在跑什么、有哪些可回滚版本、历史记录 |
| `./deploy/deploy.sh verify` | 重跑部署后的全部校验 |
| `./deploy/deploy.sh logs` | 跟踪容器日志 |
| `./deploy/deploy.sh sync --dry-run` | 只看同步计划，不动服务器 |
| `./deploy/deploy.sh sync --paths "deploy docs"` | 只同步指定目录，且不做删除 |
| `./deploy/deploy.sh bootstrap-key` | 一次性安装部署用 SSH key |

`deploy` 的开关：`--no-sync`（不传源码，只重建服务器上已有的代码）、
`--no-restart`（只构建镜像，不动容器）、`--plan-only`（只打印同步计划就停，
等于整条部署的 dry-run）、`--force-sync`（放行大量删除）、`--yes`（跳过确认）。

> **注意**：`deploy` 会把**工作站仓库的当前内容**同步到服务器再构建。
> 如果本地工作区里混着别人未完成的功能，那也会被一起部署上去。
> 拿不准时先跑 `./deploy/deploy.sh deploy --plan-only` 看清单。

### 2.1 首次使用：装部署 key

`deploy.sh` 默认走 SSH key（`~/.ssh/chatshare_deploy`），而不是密码 ——
密码认证既不能用于 `rsync`，也会把口令留在进程参数里。

```bash
DEPLOY_SSH_PASSWORD='<服务器密码>' ./deploy/deploy.sh bootstrap-key
```

它会生成密钥、把公钥追加到服务器 `~/.ssh/authorized_keys`
（追加前自动备份为 `authorized_keys.bak-<时间戳>`），之后不再需要密码。

### 2.2 目标配置放在仓库外

服务器地址等配置在 `~/.chatshare-ops/deploy.env`（权限 600，不在仓库里）：

```
DEPLOY_HOST=198.12.92.210
DEPLOY_USER=root
DEPLOY_PORT=22
REMOTE_DIR=/opt/chat-mirror
DEPLOY_HEALTH_PORT=60403
```

变量也可以用环境变量传，环境变量优先。

---

## 3. 为什么「改完代码必须重建镜像」

**这是本项目踩过的坑，也是这套脚本存在的主要理由。**

`Dockerfile` 只有 6 行，关键的一行是：

```dockerfile
COPY . /app
```

源码是被**烤进镜像**的，不是在运行时挂载的。后果：

- 改完 `.py` 只跑 `docker compose up -d`，compose 看到容器配置没变，**什么都不会做**，
  旧容器继续跑旧代码；
- 即使强制重启容器，镜像层里的 `/app` 还是旧的，**代码依旧不会更新**；
- 而这一切的表象是：容器 `healthy`、网站正常响应、日志干净、没有报错。
  唯一"不对"的地方是你要修的 bug 还在。

所以更新代码的正确动作永远是 **重新 `docker build`**，而不是重启容器。

### 3.1 脚本怎么防这一步被跳过

两个独立信号，缺一不可：

| 信号 | 回答的问题 | 失败时的含义 |
|---|---|---|
| **构建戳** `deploy/.build-stamp` | 这个镜像是不是刚刚这一次构建出来的？ | 镜像没重建，跑的是旧代码 |
| **源码指纹**（sha256 前 12 位） | 镜像里的应用代码和磁盘上的一致吗？ | 构建用的源码树不对 |

构建戳由 `remote-deploy.sh` 在 `docker build` **之前**写入
`/opt/chat-mirror/deploy/.build-stamp`，`COPY . /app` 把它带进镜像，
部署后再从运行中的容器里读出来比对。指纹则分别在宿主和容器内对
`app.py requirements.txt version.txt api chatgpt gateway harvester utils templates scripts`
算一遍做对比。

`./deploy/deploy.sh status` 会直接显示这两项：

```
  running matches image : yes
  build stamp in image  : 20260913T142610Z-ace91d670562
  host fingerprint      : ace91d670562
  image fingerprint     : ace91d670562
```

（注意：本手册首次部署前，老镜像里没有构建戳，这一行是空的；
下面"回滚"一节输出的 `stamp:` 为空是同一个原因，不是故障。）

### 3.2 手工急救

没有脚本、必须手动处理时：

```bash
cd /opt/chat-mirror
docker tag chat-mirror:local chat-mirror:rollback-manual-$(date -u +%Y%m%dT%H%M%SZ)   # 先留后路
docker build -t chat-mirror:local .                                                   # 必须重建
docker compose -f compose.deploy.yml up -d
docker exec chat-mirror cat /app/deploy/.build-stamp                                  # 确认是新镜像
```

只要漏掉 `docker build`，上面第 4 条命令就会读出旧戳或读不到。

---

## 4. 私有镜像仓库：两种取法

**现状与约束。** GHCR 包 `ghcr.io/hotsu32/chat-mirror` 的 visibility 是 `private`。
**不能改成 public** —— 镜像是 `COPY . /app` 出来的，公开镜像等于公开私有仓库源码。

`deploy/install.sh`（面向新机器的一键装机）原先假设镜像可以匿名拉取：
`docker compose pull -q ... || true` 把失败吞掉，紧接着 `up -d` 抛出一句
`pull access denied`，非常难定位。已在两处修正：

- 拉取前先探测（`docker manifest inspect`），探测失败才决定来源，失败信息可执行；
- `deploy/docker-compose.template.yml` 的 `pull_policy` 从写死的 `always`
  改成 `${CHAT2API_PULL_POLICY:-always}`。

### 方案 (a)：服务器 `docker login ghcr.io`

需要一个具备 `read:packages` 的 GitHub PAT。

```bash
export CHAT2API_REGISTRY_USER=<github 用户名>
export CHAT2API_REGISTRY_TOKEN=<read:packages PAT>
export CHAT2API_IMAGE_MODE=pull
bash deploy/install.sh
```

- 优点：服务器不存源码；镜像由 CI 构建，本机构建环境与生产一致；镜像层可缓存复用。
- 缺点：多一个长期凭据要保管和轮换（`docker login` 会把 token 落在
  `~/.docker/config.json`）；CI 必须能构建并推送；出事时仍要能本地构建兜底。
- 适合：有多台机器要部署、或本机构建环境不可信时。

### 方案 (b)：源码同步 + 服务器本地构建（**当前采用**）

```bash
./deploy/deploy.sh deploy
```

- 优点：零新增凭据；不依赖 CI；服务器上永远有源码，排障时可以直接看。
- 缺点：改一行也要在服务器上重新 `pip install` 构建，本机 3 vCPU 上约 1.5 分钟；
  源码落在服务器磁盘上（`/opt/chat-mirror`，本来就已如此）。
- 适合：单台业务服务器、部署频率不高、不想再管一个 token。

### 选择与理由

**当前走 (b)**，因为：(1) 生产服务器本来就已经是本地构建
（`compose.deploy.yml` 里写的是 `image: chat-mirror:local`），(b) 是对现状的固化而非改造；
(2) 拿不到 GHCR token 时不需要停下来等人；(3) 单机部署下 (a) 的主要收益（多机一致、
镜像缓存）用不上。

**要切到 (a)**：先拿到 token，再改 `compose.deploy.yml` 的 `image:` 并跑一遍上面的命令。
切换前建议先确认 `docker compose pull` 能成功，再改文件 —— 否则下一次部署会拉不到镜像。

---

## 5. 回滚

```bash
./deploy/deploy.sh rollback          # 回到上一个镜像
./deploy/deploy.sh status            # 先看看有哪些镜像可回
```

机制：每次部署**之前**，当前镜像会被打成
`chat-mirror:rollback-<UTC 时间戳>`。因为 `compose.deploy.yml` 里钉的是
`image: chat-mirror:local`，回滚只需要把旧 tag 重新指回 `chat-mirror:local`
再 `up -d`，**不需要重新构建**，所以回滚是秒级的。

- 默认保留最近 5 个回滚镜像，更旧的自动清理。
- 回滚时当前（被判定有问题的）镜像会被打成 `chat-mirror:superseded-<时间戳>` 留证，
  不会丢。
- 部署过程中的三个失败点都会**自动回滚**：`compose up` 失败、健康检查/HTTP 失败、
  构建戳不匹配。都写进 `deploy/.deploy-history`。

历史记录长这样（`时间|动作|回滚目标|镜像ID|构建戳`）：

```
20260913T142403Z|up-failed-rolled-back|chat-mirror:rollback-20260913T142253Z|sha256:7e08559f83fe|20260913T142253Z-ace91d670562
20260913T142704Z|deployed|chat-mirror:rollback-20260913T142610Z|sha256:4db20e2ffd3c|20260913T142610Z-ace91d670562
20260913T142750Z|rolled-back|chat-mirror:rollback-20260913T142610Z|sha256:7e08559f83fe|
```

两个状态文件的位置是刻意分开的：

| 文件 | 位置 | 为什么 |
|---|---|---|
| 构建戳 | `/opt/chat-mirror/deploy/.build-stamp` | 必须在构建上下文里，`COPY . /app` 才能把它烤进镜像 |
| 部署历史 | `/var/lib/chat-mirror-deploy/deploy-history` | **必须在应用目录之外** |

历史文件之所以放在 `/var/lib/` 而不是应用目录：任何人对 `/opt/chat-mirror` 跑一次
`rsync --delete`（本脚本会排除它，但别人手工同步不会）就会把它删掉 ——
本次工作中就实际发生过一次，另一位操作者同步代码时把历史清空了。
历史是部署的唯一台账，不能住在会被覆盖的目录里。

部署历史记录了每次动作（`时间|动作|回滚目标|镜像ID|构建戳`），
包括自动回滚，事后追溯用。

### 已知问题：容器名冲突

`docker compose up -d` 重建容器时会把旧容器改名为 `<hash>_chat-mirror`。
如果上一次重建被中断，这个中间名会留下，之后每次部署都会失败：

```
Error response from daemon: Conflict. The container name "/7194093f2b91_chat-mirror" is already in use
```

（本机 Docker Compose v5.3.1 实测遇到过一次。）

`remote-deploy.sh` 现在会自动处理：检测到该错误 → 清掉非运行中的残留 →
再失败则强制移除同名容器 → 重试，最多三次。所以在部署输出里看到
`container-name conflict -- clearing stale leftovers and retrying` 属正常自愈，
不用手工介入；若三次都失败，脚本会停下来并回滚。

---

## 6. 在新机器上从零部署

```bash
# 1. 装 Docker、拉 deploy/ 辅助脚本、起服务（单实例）
bash deploy/install.sh

# 2. 装 compose 文件（仅当服务器上还没有时）
cp deploy/compose.deploy.template.yml /opt/chat-mirror/compose.deploy.yml

# 3. 从工作站接管后续部署
./deploy/deploy.sh deploy
```

`install.sh` 会自动选择镜像来源：能匿名拉就拉，拉不动且给了
`CHAT2API_REGISTRY_TOKEN` 就登录后拉，否则回退到源码本地构建。
强制指定用 `CHAT2API_IMAGE_MODE=pull|build`。

`deploy/compose.deploy.template.yml` 是生产 `compose.deploy.yml` 的版本化副本，
带一段解释性注释头。部署脚本会比对两者（**忽略注释**）并在有差异时报警，
但**从不覆盖**服务器上的文件 —— 那里面可能有就地调整过的环境变量。

---

## 7. connector 子域（深度研究 widget 宿主）

背景见 `docs/DEEP_RESEARCH.md`：官方前端会从当前域名推导出
`connector_<connector_id>.<当前域名>`，去那里加载深度研究 widget 的 iframe 和
`/assets/*` 资源。没有这个宿主，前端会回落到页面自身地址，资源加载失败，
研究进展面板永远不渲染。

### 7.1 服务器侧由谁负责

DNS 记录由主工程师在 Cloudflare 上创建（本脚本不做 DNS）。
本机负责：nginx 安装配置、vhost、TLS 证书。

### 7.2 一条命令

```bash
ssh root@198.12.92.210
cd /opt/chat-mirror
bash deploy/setup-connector-host.sh all
```

`all` = `install`（装配置、enable、reload）→ `wait-dns`（轮询 DNS 到本机 IP）
→ `cert`（签证书）→ `verify`。

子命令也可以单独跑：

| 子命令 | 作用 |
|---|---|
| `install` | 安装三个文件、enable、`nginx -t`、reload |
| `wait-dns` | 轮询 `dig +short <域名> @1.1.1.1` 直到等于本机 IP（默认超时 1800s） |
| `cert` | 用 certbot 的 nginx 插件签**单域名**证书，并加 80→443 跳转 |
| `verify` | 校验配置、监听、HTTP/HTTPS 响应、证书内容、上游可达 |
| `status` | 打印当前状态 |

### 7.3 装了哪三个文件

| 文件 | 作用 |
|---|---|
| `/etc/nginx/conf.d/connector-openai-deep-research-upgrade.conf` | `map $http_upgrade $connector_connection_upgrade`，WebSocket 升级用 |
| `/etc/nginx/snippets/connector-openai-deep-research-proxy.conf` | `location /` 代理体，指向 `127.0.0.1:60403` |
| `/etc/nginx/sites-available/connector_openai_deep_research.chatshare.tv` | server 块，include 上面的 snippet。`install` 装的是 `:80` 版本；`tls-selfsigned` / `tls-wildcard` 会把它换成带 `:443 ssl` 的版本（`:80` 保留做跳转和 ACME） |

设计取舍：

- **不复用** `conf.d/cpa-upgrade-map.conf` 里已有的 `$connection_upgrade`：
  那个文件属于本机另一个服务，随时可能被删；自带一份 map 让这个 vhost 自洽。
- snippet 用 `location` 块而不是散装指令，是为了让 certbot 生成 `:443` server 块时
  复制到的 include 与 `:80` 完全一致，两个 server 块不会各说各话。
- 上游交给本机应用，nginx 不做路径特判 —— `gateway/reverseProxy.py`
  已经知道怎么把 widget 描述符和 `/assets/*` 送去上游。
- **关闭 `proxy_buffering`**：widget 描述符是单个约 14 MB 的 JSON，研究回合是流式的，
  缓冲会把首字节拖到整个响应体读完。
- `X-Forwarded-For` 用 `$remote_addr`（**覆盖**，不是追加），
  与转发层保持同一套语义：客户端自带的 XFF 不能在这里冒充地址。
- **不加** CSP / `X-Frame-Options`：这个宿主的存在意义就是被主域页面 iframe 嵌入。

### 7.4 证书：下划线域名签不了公共证书（重要）

**结论先行：`connector_openai_deep_research.chatshare.tv` 签不到公共 CA 的证书，
因为这个域名里有下划线。绕开它有两条路：源站自签名（配合 Cloudflare `full` 模式，
当前采用），或通配符 `*.chatshare.tv`（需要 DNS-01）。**

实测报错（业务服务器上真实输出）：

```
$ certbot --nginx -d connector_openai_deep_research.chatshare.tv --non-interactive --agree-tos
Requesting a certificate for connector_openai_deep_research.chatshare.tv
An unexpected error occurred:
Invalid identifiers requested :: Cannot issue for
"connector_openai_deep_research.chatshare.tv": Domain name contains an invalid character
```

`/var/log/letsencrypt/letsencrypt.log` 里的 ACME 层错误：

```
urn:ietf:params:acme:error:rejectedIdentifier ::
The server will not issue certificates for the identifier ::
Invalid identifiers requested :: ... Domain name contains an invalid character
```

原因与 DNS、80 端口、vhost 都无关：`connector_openai_deep_research` 这个标签里有
**3 个下划线**。按 CA/Browser Forum 规则，公共 CA 不会把下划线放进 dNSName，
所以 HTTP-01 和 DNS-01 一样被拒，换 CA 也一样。

**名字改不了。** 它是官方前端推导出来的：
`connector_<connector_id>.<当前域名>`，connector_id 固定为
`connector_openai_deep_research`（上游常量，见 `docs/DEEP_RESEARCH.md` §5.3）。

#### 为什么通配符可以

通配符证书的 SAN 是 `*.chatshare.tv`，**本身不含下划线**，所以能签发；
匹配时客户端把「左起第一段标签」与 `*` 做比较，并不要求该标签本身是合法 DNS 名。

参考产品正是这么绕过去的：它的 connector 子域在 Cloudflare 橙云后面
（证据：该子域返回 `/cdn-cgi/rum => 204`，那是 Cloudflare 的端点），
用的是 Universal SSL 的 `*.xyhelper.cn` —— 它从来不需要面对下划线问题。

本机实测（Ubuntu 24.04 / OpenSSL 3.0.13 / curl 8.5.0，用自签通配符起
`openssl s_server`，带正负对照）：

| 请求的主机名 | 结果 |
|---|---|
| `connector_openai_deep_research.chatshare.tv` | **接受（http=200）** |
| `foo.chatshare.tv` | 接受（通配符正常匹配单标签） |
| `a.b.chatshare.tv` | 拒绝（http=000，正确：通配符不跨多段） |
| `chatshare.tv` | 拒绝（http=000，正确：通配符不含 apex） |
| `wrong.example.com` | 拒绝（http=000，正确） |

负例都正确失败，说明校验确实生效，不是「没验」。

一个需要知道的差异：`openssl verify -verify_hostname` 这个**命令行工具**会拒绝该匹配
（`error 62 hostname mismatch`），但 curl 与浏览器接受。原因是 `openssl verify` 用了更严格
的 hostflags，会额外要求「被匹配的主机名本身是合法 DNS 名」，而下划线不合法。
这不是真实客户端的行为，但意味着**不能用 `openssl verify -verify_hostname` 验证本站点**，
要用 `curl --resolve`。

#### 签发方式

```bash
# 推荐：有 Cloudflare API token（Zone:DNS:Edit，范围限 chatshare.tv zone）
CLOUDFLARE_API_TOKEN=<token> bash deploy/setup-connector-host.sh tls-wildcard

# 没有 token：手动 DNS-01，certbot 打印 TXT 值，去 Cloudflare 建 _acme-challenge 记录
bash deploy/setup-connector-host.sh tls-wildcard --manual
```

- 脚本走 `certonly` + `--dns-cloudflare`，并带 `--deploy-hook "systemctl reload nginx"`，
  90 天续期全自动。
- 证书名固定 `chatshare-tv-wildcard`；TLS vhost 由脚本从
  `deploy/nginx/connector_openai_deep_research.chatshare.tv.tls.conf` 安装
  （`__CERT_NAME__` 占位符会替换）。
- `--manual` 那条路**不能自动续期**，每 90 天要重来，只适合应急。
- 若这个域名本来就没有下划线，`cert` 子命令仍会走原来的单域名 HTTP-01 路径；
  带下划线时它会在发起 ACME 之前就停下来并指向通配符路线，不再吐那句难懂的报错。

#### 已选定：路 B（Cloudflare 橙云）+ 源站自签名证书

参考产品也确认走的是同一条路（它的 connector 子域在 Cloudflare 边缘后面，
源站是 Azure Blob Storage，所以它从来不需要面对证书问题）。
zone 的 SSL 模式是 **`full`**，不是 `full (strict)`。

`full` 模式的含义是：Cloudflare 与源站之间**加密但不校验证书**。
于是源站可以用一张**自签名证书**，而自签名证书不受 CA/Browser Forum 约束，
**下划线在 SAN 里完全合法** —— 这正是绕开 ACME 拒绝的办法。

```bash
# 当前使用的方式：自签名证书，Cloudflare "full" 模式
bash deploy/setup-connector-host.sh tls-selfsigned

# 备选：zone 若改成 "full (strict)"，必须换成 Cloudflare Origin 证书
# （Origin 证书同样允许任意 SAN），或用通配符：
CLOUDFLARE_API_TOKEN=<token> bash deploy/setup-connector-host.sh tls-wildcard
```

生成物：

| 文件 | 说明 |
|---|---|
| `/etc/ssl/certs/connector_openai_deep_research.chatshare.tv.crt` | 自签名证书，SAN 就是这个带下划线的主机名 |
| `/etc/ssl/private/connector_openai_deep_research.chatshare.tv.key` | 私钥，权限 600 |
| `/etc/nginx/sites-available/connector_openai_deep_research.chatshare.tv` | 换成带 `:443 ssl` 的版本（从 `deploy/nginx/*.tls.conf` 安装） |

有效期 3650 天。**依赖前提**：zone 的 SSL 模式必须保持 `full`。
哪天被改成 `full (strict)`，站点会立刻 526，届时要换 Cloudflare Origin 证书。

### 7.5 当前状态：已打通，附验证输出

DNS 已由主工程师改到 Cloudflare 橙云，现在解析到边缘 IP：

```
$ dig +short connector_openai_deep_research.chatshare.tv @1.1.1.1
104.21.86.139
172.67.220.92
```

三条验证命令的真实输出：

```
$ nginx -t
nginx: the configuration file /etc/nginx/nginx.conf syntax is ok
nginx: configuration file /etc/nginx/nginx.conf test is successful

$ curl -k -o /dev/null -w "%{http_code}\n" https://127.0.0.1:443/ \
      -H "Host: connector_openai_deep_research.chatshare.tv"
302

$ curl -s -o /dev/null -w "%{http_code}\n" https://connector_openai_deep_research.chatshare.tv/
302
```

第三条是关键：从公网经 Cloudflare 访问返回 302，**不再是 521**。
响应头确认流量确实过了 Cloudflare，并且落到了我们的应用上
（重定向目标是应用自己给的 `/dashboard`）：

```
$ curl -sI https://connector_openai_deep_research.chatshare.tv/
HTTP/2 401
server: cloudflare
cf-cache-status: DYNAMIC
cf-ray: a3a7ea563a1d9cfb-LHR

$ curl -s -o /dev/null -w "%{redirect_url}\n" https://connector_openai_deep_research.chatshare.tv/
https://connector_openai_deep_research.chatshare.tv/dashboard
```

监听与主站未受影响：

```
LISTEN 0 511 0.0.0.0:80   nginx
LISTEN 0 511 0.0.0.0:443  nginx

$ curl -s -o /dev/null -w "%{http_code}\n" https://chatshare.tv/
302
```

> **当前 vhost 反代到 `127.0.0.1:60403` 只是占位。** 参考产品的该子域服务的是
> OpenAI 的 Azure 存储内容（一个 sandbox 页面 + `/assets/*.js`），不是它自己的应用。
> 这个子域最终该提供什么内容属于下一阶段（深度研究）的侦察范围，不在本次部署工作内。

### 7.6 一个需要注意的副作用

应用用 `USER_TRUSTED_PROXIES` 判断是否信任 `X-Forwarded-For`，当前值是
`64.83.9.190`（只有转发层）。connector 子域现在是
`Cloudflare -> 本机 nginx -> 应用` 两跳，而应用不信任这两跳，于是**所有 connector
子域请求都会落进同一个桶**（影响 `BUCKET_MAX_ACCOUNTS_PER_IP` 的分桶和注册限流）。

而且本机 nginx 的 snippet 用的是 `X-Forwarded-For $remote_addr`（**覆盖**语义，
见 7.3 的取舍说明），所以它会把 Cloudflare 传来的真实客户端 IP 覆盖成 Cloudflare
边缘 IP。对静态资源和 widget iframe 来说无所谓，但如果之后这个子域要按真实 IP 分桶，
需要连着做三件事：

1. 把 `127.0.0.1` **和 Cloudflare 的回源网段**加进 `USER_TRUSTED_PROXIES`；
2. 视情况把 snippet 的 XFF 从 `$remote_addr` 改成 `$proxy_add_x_forwarded_for`，
   以保留 Cloudflare 写入的客户端 IP；
3. 更稳妥的做法是改用 Cloudflare 的 `CF-Connecting-IP` 头。

这三件都属应用配置，不在本次改动范围内，先记录在此。

---

## 8. 排障

| 现象 | 先看什么 |
|---|---|
| 改了代码但行为没变 | `./deploy/deploy.sh status` 看 `build stamp in image` 和两个 fingerprint 是否一致 |
| 部署后站点 502 | `./deploy/deploy.sh logs`；容器 healthy 但上游报错看应用日志 |
| `compose up` 报容器名冲突 | 脚本会自愈；连续失败看 `/var/lib/chat-mirror-deploy/deploy-history` |
| 拉镜像 `denied` | 包是私有的，见第 4 节；要么给 token，要么走本地构建 |
| 同步删了不该删的 | 部署前一定先看 dry-run 输出的 `*deleting` 行；上限 50，超了直接中止 |
| connector 子域 404/502 | `setup-connector-host.sh verify`；再看 `/var/log/nginx/connector_openai_deep_research.error.log` |
| 证书没签上 | 这个子域**必然**签不上公共证书（域名含下划线，见 7.4）；用 `tls-selfsigned` |
| connector 子域突然 526 | Cloudflare SSL 模式被从 `full` 改成了 `full (strict)`，自签名证书不再被接受，见 7.4 |
| `openssl verify` 说 hostname mismatch，但站点能打开 | 正常现象，见 7.4；用 `curl --resolve` 验证 |

---

## 9. 本次改动清单

新增：

- `deploy/deploy.sh` — 工作站侧入口（部署 / 回滚 / 状态 / 校验 / key 引导）
- `deploy/remote-deploy.sh` — 服务器侧部署引擎（备份、构建、验证、回滚）
- `deploy/compose.deploy.template.yml` — 生产 compose 的版本化副本
- `deploy/setup-connector-host.sh` — connector 子域服务器侧安装
  （`install` / `tls-selfsigned` / `tls-wildcard` / `verify` / `status`）
- `deploy/nginx/` — 四个 nginx 配置源：HTTP-only vhost、TLS vhost、代理 snippet、upgrade map
- `docs/DEPLOY.md` — 本文

修改：

- `deploy/install.sh` — 修正"镜像可匿名拉取"的假设，增加来源探测与本地构建回退
- `deploy/docker-compose.template.yml` — `pull_policy` 参数化

服务器上的改动（均先备份）：

- 追加部署公钥到 `/root/.ssh/authorized_keys`（原文件备份为 `.bak-<时间戳>`）
- 新增第 7.3 节列出的 nginx 文件，enable 了该 site，并签发自签名源站证书
- `/opt/chat-mirror/deploy/` 下新增上述脚本

---

## 10. 尚未处理 / 建议

1. **connector 子域 TLS 已打通**（自签名 + Cloudflare `full`，见 7.4 / 7.5），
   但依赖一个外部前提：**zone 的 SSL 模式必须保持 `full`**。改成 `full (strict)`
   会立刻 526，届时要换 Cloudflare Origin 证书。
2. **connector 子域的内容还是占位**（反代到本机应用）。参考产品该子域服务的是
   OpenAI 的 Azure 存储内容；最终该提供什么属于深度研究阶段的侦察范围。
3. **`60403` 直接对外可达**（`0.0.0.0` 绑定 + 无防火墙）。更稳妥的做法是
   绑定到 `127.0.0.1` 或加防火墙只放行 80/443 —— 但这会改变转发层依赖的连通性，
   **需要先确认转发层怎么访问**，属于不可逆风险，未擅自改动。
4. **`APP_ENV=development`**。上线前应确认这是否是有意为之（影响错误页与调试信息）。
5. `nginx` 目前只有 connector 一个 server 块，因此它实际上成了 80 端口的默认
   server：未知 Host 的请求也会被转发到应用。当前不比 `:60403` 的直接暴露更差，
   但如需收紧，可加一个 `return 444` 的 catch-all vhost。
