# 部署手册

适用对象：ChatShare v2（`v2/` 这一套代码）。部署目录约定 **`/opt/chatshare`**，
容器两个（`chatshare-site`、`chatshare-chat`），数据库是 SQLite 单文件。

本文只覆盖「把这套东西在一台机器上跑起来」。**切换当天怎么切、切之前要验什么，
以 `docs/design-v2/10-cutover.md` 为准**，本文第 8 节只做对应说明。

---

## 1. 拓扑与卷

```
用户浏览器
   ├── https://chatshare.tv          主站（落地页/登录/Dashboard/商店/账户/后台）
   └── https://plus.chatshare.tv     聊天域（pro. 同理，free. 可选）
                │
                ▼
        nginx（应用机上）
          nginx-chatshare.conf  → 127.0.0.1:8000  容器 chatshare-site
          nginx-chat.conf       → 127.0.0.1:8001  容器 chatshare-chat
                                └→ /opt/chatshare/data/assets
                                   静态资源由 nginx 直接从磁盘发，不经过应用（方案 6.4）
```

**两份 nginx 配置都装在应用机上。** 方案 6.4 要求静态资源的字节由 nginx 从磁盘
直接发给用户，所以聊天域的 nginx 必须和缓存目录在同一台机器上。

若主站由另一台机器对外（现状里的入口机在洛杉矶、应用机在别处，方案 1.7 实测），
那台机器只需要做一层 443 转发到应用机的 nginx，**不需要装什么新配置**；
真想直接把 `nginx-chatshare.conf` 装到入口机上，就只改 `proxy_pass` 的目标地址，
**不要为此把 8000 端口开到公网**（见 `docker-compose.yml` 里的注释）。

三个卷各管一件事，分开是为了能单独处理：

| 宿主路径 | 容器路径 | 内容 | 能不能删 |
|---|---|---|---|
| `/opt/chatshare/data` | `/app/data` | 业务库 `chatshare.db`（唯一账本） | **不能** |
| `/opt/chatshare/data/assets` | `/app/data/assets` | 官方静态资源缓存（按内容哈希命名） | 能，删了会重新拉 |
| `/opt/chatshare/logs` | `/app/logs` | 诊断日志 | 能，按天轮转 |

容器一律 UTC，界面上的北京时间由 `chatshare/site/templates.py` 转 ——
**不要在容器里设 TZ**：设了会让日志时间、库里的时间戳和代码的假设三者对不上。

---

## 2. 首次部署

```bash
# 1) 机器准备：Docker + compose 插件、nginx、certbot（Ubuntu 24.04 为例）
apt-get update && apt-get install -y docker.io docker-compose-v2 nginx certbot

# 2) 代码放到 /opt/chatshare（用发布 tag 导出，不要 rsync 一个正在改的工作区）
mkdir -p /opt/chatshare && cd /opt/chatshare
#   把 v2/ 的内容放进来：Dockerfile、docker-compose.yml、chatshare/、scripts/、deploy/、requirements.txt

# 3) 配置
cp .env.example .env && vi .env      # 至少填第 3 节列的那几项

# 4) 构建并启动
docker compose build
docker compose up -d
docker compose ps                    # 两个服务都要是 healthy

# 5) 本机先验，再谈域名
curl -s http://127.0.0.1:8000/healthz    # {"ok":true}
curl -s -H 'Host: plus.chatshare.tv' http://127.0.0.1:8001/healthz

# 6) 证书（DNS 已指向本机、80 端口可达之后）
certbot certonly --webroot -w /var/www/html -d chatshare.tv \
    --deploy-hook "systemctl reload nginx"
certbot certonly --webroot -w /var/www/html \
    -d plus.chatshare.tv -d pro.chatshare.tv \
    --deploy-hook "systemctl reload nginx"

# 7) nginx（证书签好之后再装，nginx -t 要能读到证书文件）
cp deploy/nginx-chatshare.conf /etc/nginx/sites-available/chatshare.tv
cp deploy/nginx-chat.conf      /etc/nginx/sites-available/chatshare-chat
ln -s /etc/nginx/sites-available/chatshare.tv  /etc/nginx/sites-enabled/
ln -s /etc/nginx/sites-available/chatshare-chat /etc/nginx/sites-enabled/
nginx -t && systemctl reload nginx

# 8) 公网验证
curl -s https://chatshare.tv/healthz
curl -s https://plus.chatshare.tv/healthz
```

`/healthz` 只验「这个进程能不能读库」，**不验上游** —— 上游抖动不该触发容器重启，
那是号池要处理的事（见 `chatshare/site/app.py` 里那段说明）。

---

## 3. 环境变量

`.env` 从 `.env.example` 复制。**变量名以 `chatshare/config.py` 为唯一权威**，
那份清单与它逐项对应，两边不许各说各话（在 `.env` 里加一个 `config.py` 没读的
变量不会报错，只是什么也不做）。

上线前必须填的：

| 变量 | 不填的后果 |
|---|---|
| `SITE_ORIGIN` | 邮件里的链接、邀请链接、跨站请求的 Origin 校验全错 |
| `CHAT_PLUS_ORIGIN` / `CHAT_PRO_ORIGIN` | 聊天域入口关闭 |
| `EPAY_URL` / `EPAY_PID` / `EPAY_KEY` | 下单直接失败（fail-closed，不会白送套餐） |
| `SMTP_HOST` / `SMTP_USER` / `SMTP_PASSWORD` | 验证邮箱、找回密码两条路断掉 |
| `ADMIN_USER` / `ADMIN_PASSWORD_HASH` | 管理后台进不去 |

管理口令**存摘要不存明文**，生成方式（`SITE_ORIGIN` 里的用户名为准）：

```bash
docker compose exec site python -c \
  "from chatshare.ids import digest; print(digest('你的口令', salt='admin-password:你的用户名'))"
```

其余项都有默认值，含义与量纲写在各变量旁边。号池那几个
（`MAX_ACCOUNTS_PER_EGRESS`、`MAX_TRIALS_PER_ACCOUNT`、`COOLDOWN_*`、`BUSY_UPGRADE_*`）
是**本地上限，不是上游的安全阈值**，要按自己出口和账号的实测结果填。

`CHATSHARE_DATA_DIR` 和 `LOG_DIR` 由 `docker-compose.yml` 定死为容器内路径
（`/app/data`、`/app/logs`，都有卷）。不要在 `.env` 里覆盖：改成别的路径就是往
容器可写层里写业务库，容器一重建就没了。

`RUN_SCHEDULER` 同样由 compose 按服务写死（主站 `site` = 1、聊天域 `chat` = 0）：
后台任务必须只在一个进程里跑，理由见第 5 节，当前还多一个前置条件见第 9 节第 3 条。

---

## 4. nginx

两份文件、两个域名，各自的要点在文件头的注释里。共同的三条：

- **HTTP/2 必须开**。老项目 2026-09-19 实测：HTTP/1.1 的每域连接上限会让
  关键接口排在静态资源后面，排队 12–14 秒。nginx 1.24 用
  `listen 443 ssl http2;`，1.25.1 起改成 `listen 443 ssl;` + `http2 on;`。
- **`X-Forwarded-For` 用 `$remote_addr` 覆盖，不是 `$proxy_add_x_forwarded_for`**。
  应用从 `request.client.host` 取真实来源 IP 做登录失败限流和重置密码限流，
  而 uvicorn 必须信任这个头（原因见 `scripts/run.sh` 的注释）。追加语义等于
  让任何人加一行请求头就能把自己的来源洗成别人的。
- **静态资源走 `internal` location**，外部访问不到；应用只对自己算出来的哈希值
  发 `X-Accel-Redirect`，用户输入不参与路径拼接。

聊天域那份额外有两件必须保留的事：`proxy_buffering off`（SSE 不能被缓冲，
否则表现成「点发送后没反应，最后整段一起蹦出来」）和 WebSocket 的 upgrade 头。

---

## 5. 为什么单 worker

**一条规定，不是调优建议。** 两个应用各自一个 uvicorn 进程，每个进程固定 1 个
worker（uvicorn 默认就是 1，所以 `scripts/run.sh` 不传 `--workers`）。理由两条：

1. **SQLite 只有一个写者**，而写锁是进程内的（`chatshare/db.py` 的 `_write_lock`）。
2. **闸口的在途计数在进程内存里**（`chatshare/upstream/gate.py`）。它管的是
   「同一个用户在一个号上最多同时几条生成」。多 worker 等于每个 worker 各自记
   一份：上限被放大成 worker 数那么多倍，同一个号会被并发放行多次。这不是慢一点
   的问题，**是闸门不成立了**。而闸口是这版架构的核心（方案 1.4）。
   （冷却状态不在此列：它在库里的状态卡上，每个请求现读，多进程读到的冷却一致。）

由此还有三条连带约束：

- **不要给这两个服务扩副本**。`docker-compose.yml` 里 `container_name` 是固定的，
  就是不给「再起一个」留方便。
- **后台任务只在一个进程里跑**：`RUN_SCHEDULER` 由 compose 按服务写死 ——
  主站 `site` = 1、聊天域 `chat` = 0。调度循环由 `create_app` 的 lifespan 拉起
  （`chatshare/ops/scheduler.py`），两边都跑会让每一轮任务执行两次（重复换号、
  重复补时就是这么来的）。这条按服务写进编排文件，不放进 `.env` 由人随手改：
  设错的后果是静默的。
- **每个进程各有自己的闸口**，状态卡在数据库里、两边读的是同一份，所以冷却不会
  各算各的；进程内只剩在途计数（`gate.py` 的说明写明这是有意为之）。真正不能有
  两份的是调度器，理由见上一条。

一句实话：两个进程写同一个 SQLite 文件，靠的是 SQLite 自己的文件锁
（写事务一律 `BEGIN IMMEDIATE`，`busy_timeout` 5 秒）。这个量级（方案 1.6 实测：
每秒远不到一次写）够用，但它不是「单进程」那个理想状态 —— 所以不要再加第三个进程。

---

## 6. 日常

```bash
docker compose ps                      # 健康状态
docker compose logs -f chat            # 聊天域日志（site 同理）
docker compose up -d --build           # 更新：必须重新 build
```

**改完代码必须重新 `docker build`，重启容器不算更新** —— 源码是烤进镜像的
（`COPY chatshare /app/chatshare`），只重启的话容器里还是旧代码，而表象是
「容器 healthy、页面正常、日志干净，只有你要修的问题还在」。老项目为此专门写了
构建戳和指纹校验（`docs/DEPLOY.md` 第 3 节），这里把同一件事用更朴素的方式说清楚：
**更新 = 重新 build + up -d**。

顺带一句构建上下文：Dockerfile 逐个 COPY，所以 `data/`、`logs/` 里的东西**不会**
进镜像；但构建上下文是整个 `/opt/chatshare`，每构建一次就要把这些字节传一遍
（静态资源缓存可以有几百 MB）。嫌慢的话在部署目录里放一个 `.dockerignore`，
写两行 `data/` 和 `logs/` 即可 —— 这不影响镜像内容，只是省一次传输。

### 备份

```bash
bash scripts/backup.sh                 # 默认写到 ./backups，保留 7 天
```

它用 SQLite 的在线备份 API 在容器里取一致快照，再从 stdout 落到宿主机，因此
不需要为备份多挂一个卷。容器没在跑时它会直接失败，这是有意的（它要的是运行中
那个库的一致快照，不是一个来路不明的文件）。

每天跑一次：

```cron
30 4 * * * cd /opt/chatshare && bash scripts/backup.sh >> logs/backup.log 2>&1
```

**备份要另存一份到这台机器之外**（方案 1.6 的备份要求里写着）。脚本只负责在
本机生成和轮转，异地那一份是运维动作。

---

## 7. 与老项目的关系

**照搬老项目（生产实测跑通的）**：

| 项目 | 出处 |
|---|---|
| healthcheck 用 `python` 而不是 `curl` | `deploy/docker-compose.template.yml`：slim 镜像没有 curl，用 curl 会让容器永远停在 unhealthy |
| `nofile` 65536/524288 | 同上（一次页面要下几百个静态文件，连接数比用户数高一个量级） |
| nginx 代理体：`proxy_buffering off`、`proxy_request_buffering off`、3600 秒超时、`Host` 透传、XFF 覆盖语义 | `deploy/nginx/proxy-location.conf` |
| gzip 片段（压缩 JS/CSS/SVG，**不压 SSE**） | `deploy/nginx/chatshare-static-compression.conf` |
| WebSocket 的 `map $http_upgrade $connection_upgrade` 自带一份、不复用 conf.d | `deploy/nginx/upgrade-map.conf` 的取舍说明 |
| 易支付签名口径（MD5、空值不参与签名、付款时间取本方验签时刻） | `utils/payment_providers.py` 与 `chatshare/commerce/payments.py` 的注释 |
| 本机构建镜像、不依赖 registry | `docs/DEPLOY.md` 第 4 节（当时选的是源码同步 + 本地构建） |

**变量名有差异的**（以 v2 的 `config.py` 为准）：

| 老项目 | v2 | 说明 |
|---|---|---|
| `SITE_BASE_URL`、`CHAT_WEBSITE_ORIGIN` | `SITE_ORIGIN` | 合成一个：对外站点地址只有一个 |
| `ORDER_PENDING_TTL` | `ORDER_PENDING_SECONDS` | 同名不同名，语义相同 |
| `EPAY_METHODS=alipay,wxpay` | `PAY_CHANNEL=alipay` | 默认支付方式单值；允许的渠道在 `commerce/payments.py` 的 `CHANNELS` 里 |
| `ADMIN_PASSWORD`（明文） | `ADMIN_USER` + `ADMIN_PASSWORD_HASH`（摘要） | 口令不再以明文出现在配置里 |
| `USER_SESSION_SECRET` | 没有这个变量 | 登录态记在库里（`site/session.py`），进程不需要签名密钥 |
| `TZ=Asia/Shanghai` | 不设 TZ | 容器 UTC，界面时间由 `site/templates.py` 转 |
| `CHAT2API_PORT` / `60403` | 8000 / 8001，只发布在回环 | 老项目把端口直接暴露到公网（`docs/DEPLOY.md` 第 10 节把它列为待办风险），这里不再这样 |
| antiban 那一组开关（`ENABLE_ANTIBAN`、`CIRCUIT_*`、`NODE_*` 等） | 没有对应变量 | 同一批语义收敛成 `COOLDOWN_429` / `COOLDOWN_FAULT` / `BUSY_UPGRADE_*` / `MAX_*` 几个，状态存数据库而不是内存 |
| 一个容器什么都干 | 两个容器（site / chat） | 两个应用的入口本来就是两个域名 |

---

## 8. 与切换方案（第 10 章）的对应

`docs/design-v2/10-cutover.md` 的 10.3 是总流程，本文对应其中的部署动作：

1. **新系统先在单独域名上线**（10.3 第 1 条）：按上面第 2 节起服务，先只给测试账号用。
   测试账号、对账口径见 10.4 / 10.6。
2. **迁移演练**（10.3 第 2 条）：用生产数据副本跑迁移并逐用户对账，**对账不过不切**。
   迁移怎么做见 `docs/design-v2/02-data-migration.md`，不在本文范围。
3. **切换当天**（10.3 第 3 条）：旧系统停新订单、处理完「已付款待分配」的订单、
   最后一次导出并再对账一次，然后域名切到新系统。
   - 域名切换指把 `chatshare.tv`、`plus.`、`pro.` 的解析与入口机转发指向这台应用机；
   - 证书里的主机名要和 `server_name` 一一对应，切完立刻用第 2 节第 8 步的两条命令验一遍；
   - **新系统先在单独域名上把证书签好再切**，别在切的那一刻才签。
4. **切换后立刻做核心验收**（10.3 第 4 条 / 10.7）：Free、Plus、Pro 各走一遍。
5. 10.8 的三道硬门（重跑泄漏验证、清洗覆盖所有下发 HTML 的路径、名单制是默认拒绝）
   是**代码层的门**，与部署无关，但上线前必须过。

另外记住 10.6 说的一条：**新旧两套系统不能同时用同一个上游号** ——
两边各自刷新凭据会互相作废。切换前的测试只用单独拨出的号。

---

## 9. 今天还没接上的部分（先说清楚，别当成故障）

以下是**部署侧已经就位、代码侧还没接上**的事。上线前要么接上，要么确认不需要：

1. **静态资源仍由应用进程发字节**。方案 6.4 的 nginx 侧（`internal /_assets/`）
   已经在 `nginx-chat.conf` 里配好，但应用今天还是自己读盘返回
   （`chatshare/mirror/proxy.py` 的 `fetch_asset`）。接上 X-Accel-Redirect 时，
   URI 必须用这个形状：`/_assets/<sha256 前两位>/<sha256>`，与
   `_asset_paths` 的落盘布局一致；`Content-Type` 由应用放在响应头里
   （nginx 在使用 X-Accel-Redirect 时会保留上游的 `Content-Type`，而这些文件
   是无扩展名的内容哈希，nginx 猜不出来）。
2. **诊断日志是写出来的**（`chatshare/diagnostics/`，一天一个 JSONL 文件落在
   `LOG_DIR`，保留 `LOG_RETAIN_DAYS` 天）。`/app/logs` 那个卷是它用的，
   不是预留。
3. **定时任务的适配器还没写**（**上线前必须确认的一条**）。
   调度器本身已经接好了：`create_app` 的 lifespan 调 `ops/scheduler.start`，
   compose 里主站的 `RUN_SCHEDULER=1`。但 `start()` 会 import
   `chatshare/upstream/checks.py` 与 `chatshare/upstream/cleaner.py`，
   而这两个文件今天（2026-09-30）**还不存在** —— 实测结果：
   ```
   File "chatshare/ops/scheduler.py", line 109, in start
       from chatshare.upstream.checks import UpstreamChecks as RealChecks
   ModuleNotFoundError: No module named 'chatshare.upstream.checks'
   ERROR:    Application startup failed. Exiting.
   ```
   也就是说主站容器会起不来（健康检查会把这件事暴露成 unhealthy + 反复重启，
   不是静默失败）。这两个文件落地之前先把 `RUN_SCHEDULER` 改成 0；
   落地之后改回 1，否则健康检查、换号换回、保留期释放这些任务一次都不会跑。
4. **压缩版本（br / gzip）没有生成**。方案 6.4 的第 3 步；应用还没产出压缩副本，
   所以 nginx 侧也没有开 `gzip_static`（开了也找不到文件）。现在生效的是
   nginx 的即时压缩。
5. **WebSocket 中继、沙箱代理还没有挂上路由**。`chatshare/mirror/` 下的
   `sockets.py`、`sandbox.py` 都在，但 `site/routes_chat.py` 今天只挂了
   `/backend-api/*`、`/backend-alt/*`、`/`、`/c/<id>`、`/enter`、`/chat/exit`、
   `/healthz` 和兜底路由 —— 没有 `@app.websocket`，也没有沙箱前缀的服务端。
   nginx 那侧的 upgrade 头已经配好（第 4 节），路由一挂上就通。
   另外 `nginx-chat.conf` 里的 `client_max_body_size 32m` 是按老项目的口径留的：
   附件上传由我们转发，nginx 默认的 1m 会让稍大的图片直接 413。
6. **未知 Host 没有兜底 vhost**。80 端口上若还有发行版默认站点，它就是默认 server。
   要收紧的话加一个 `return 444` 的 catch-all，这属于可选加固，本次没做。
