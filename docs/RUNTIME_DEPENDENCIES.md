# 运行时外部依赖清单

> 目的：回答「不部署任何东西，上游还能怎么弄坏一个用户」。
> 起因：2026-09-14 两次实测 —— ① 上游在 09:44:03–09:44:08 UTC 重部署
> `web-sandbox.oaiusercontent.com`，引导页与 CSS 上线、同目录的 JS bundle 没上线，
> 冷客户端 20/20 次 `404 BlobNotFound`，widget 完全不启动；② 同一资产族被 Cloudflare
> 按 Browser Cache TTL 改写 `max-age`，陈旧副本存活数小时且我们够不着。
> 两次的共同点不是「上游挂了」，而是**我们这一侧没有任何东西注意到**。

范围：只在**服务路径上运行时**抓取的外部主机与资产族。构建期依赖（pip、Docker 镜像
拉取、`COPY . /app`）与 vendored 文件不计入，除非它在下发路径上被读取。
方法：先读代码，`file:line` 为证；只在便宜且能增加信息时才用 `curl`（本次共 5 个请求，
见文末「探针记录」）。本文所有签名/token/密钥值一律隐去。

阅读约定：`保护` 一列只写**当前代码里真实存在**的东西；注释里承诺但没实现的，
写进「无法确定」或明确标注为「注释声称」。

---

## 一、上游 OpenAI 服务面（用户请求驱动）

| 主机 / 资产族 | 代码路径 | 请求形态 | 频率 | 404 / 换 build / 不可达 的后果 | 当前保护 | 可见性 | 建议 |
|---|---|---|---|---|---|---|---|
| `chatgpt.com`（`CHATGPT_BASE_URL`）账号面 API：`backend-api/*`、`backend-alt/*` | `utils/configs.py:50`（默认值）、`utils/configs.py:116-129`（`pick_chatgpt_base_url`）；消费点 `gateway/reverseProxy.py:1554`、`chatgpt/ChatService.py:100-102`、`gateway/share.py:204`、`utils/fleet_health.py:469,655,775` | 数十条路径；`Authorization: Bearer` + `chatgpt-account-id` + 注入的 session cookie；无签名、无内容哈希 | 每用户请求 / 每轮对话 | 全站不可用 | 显式留空即本地 503（`UpstreamNotConfigured`），**绝不回落** `chatgpt.com`；GET/HEAD/OPTIONS 重试 3 次（`reverseProxy.py:1688`）；传输失败落 `logger.error`（`:1837`） | 日志 + 号池面板 + 每 24h fleet probe | nothing needed |
| **`cdn.oaistatic.com`** 前端 JS/CSS bundle（`/assets/<name>-<8位hash>.<ext>`） | `gateway/reverseProxy.py:1511`（判定）、`:1535`（定上游）、`:1537`（剥 `cdn/` 前缀）；响应头继承见 `:1820-1828` | **根相对 `/assets/...` 或 `/cdn/assets/...`** 打到我们的域名 → 我们转 `https://cdn.oaistatic.com/assets/...`；**内容哈希**；**不带凭据**（`:1534` 显式 `headers.pop('authorization')`） | 每次页面加载 / 每次 chunk 拉取（冷加载 242 个资源 / 19.49 MB，`docs/SERVER_SIZING.md:9-11`） | 404 → 前端 JS 模块加载失败，聊天页白屏；换 build → 旧 chunk 名被剪枝，已打开的页面 chunk 加载报错；不可达 → 同上 | 只有**进程内存** `resp_cache`（`utils/resp_cache.py:40` `"assets/": 86400`），重启即空；无磁盘留档；**无日志**；且把上游 `cache-control: public, max-age=2592000` 原样继承下发（`:1821-1826`） | **几乎为零**：404 走 `:1778-1829` 的普通分支，不记任何日志、不计数、不设响应头。要等用户报障 | **needs last-known-good**（照 `gateway/sandbox_cache.py` 抄）+ **needs a log line** |
| `web-sandbox.oaiusercontent.com` 生态沙箱：引导页 `/` + `/assets/<hash>.js|.css` | `gateway/reverseProxy.py:70`（常量）、`:1542-1546`（`/sandbox/` 路由）、`:1547-1551`（connector 主机）、`:225-234`（回放）、`:260-274`（留档/报错）；`gateway/sandbox_cache.py`、`gateway/sandbox_warm.py:78-107` | `/` 返回 287 字节引导页，页内 `src/href="/assets/..."`；**内容哈希**；无需凭据 | 每次 widget 挂载 + 启动后 20s 首轮 + 每 6h 一轮（`sandbox_warm.py:29-31`） | 引导页或 bundle 任一 404 → 模块不执行 → 不握手 → iframe 停在 24px，**全程无异常** | **本仓最完整的一处**：磁盘 last-known-good（只存 2xx，`sandbox_cache.py:31-32,94-139`）、主动预热（`sandbox_warm.py:37-49` 每次重新解析引导页引用，不硬编码文件名）、`no-store` + 强 ETag + 304 自愈（`reverseProxy.py:145,154-215`）、错误响应不带 ETag（`:237-248`）、`x-sandbox-cache: stored/replayed/miss` 响应头（`:212,246`） | 日志 `[sandbox_cache] phase=replayed|miss`（`:231,266`）、`[sandbox_warm] phase=done ... failed=... held=`（`sandbox_warm.py:109-113`）；最坏 6h 一轮才发现 | nothing needed（**其余各行应该照它抄**） |
| `files.oaiusercontent.com` 文件/图片下载 | `gateway/reverseProxy.py:1538`（`"file-" in path and "backend-api" not in path`） | 路径里带 `file-` 的下载请求；URL 由上游签发、**带签名且会过期** | 每次渲染带附件/图片的消息 | 图片、附件全部裂图/下载失败 | 无留档、无日志、无响应头 | 无 | needs a log line（签名会过期，LKG 对签名 URL 不成立） |
| `ab.chatgpt.com` 遥测（`v1/*`） | `gateway/reverseProxy.py:1540-1541` | `v1/initialize`、`v1/rgstr` 等 statsig 上报；无凭据要求 | 每次页面加载 | 低：只影响统计，不影响对话 | 无 | `gateway/v1.py` 直接 202/200 空实现兜住了一部分 | nothing needed |
| `sdmntpr<region>.oaiusercontent.com`（Azure Blob，**写入型 SAS 签名**） | `gateway/resource_proxy.py:9,48-50,72-83,95-107,125-167`；`gateway/backend.py:649-690` | `PUT /files/<uuid>/raw?<SAS>`（**值已隐去**）；签名一次性、**写权限** | 每次文件上传 | 上传失败；handle 1h 过期（`resource_proxy.py:53`）后 410 | 后缀白名单 `.oaiusercontent.com`（`:50`）、不透明 handle（签名不出进程）、绑 seed、TTL、403/410/502 分类、日志 `[resource_proxy] upload status=`（`:162`） | 有日志 | nothing needed（已是最好的形态） |
| `auth.openai.com` / `auth0.openai.com` OAuth 换 token | `chatgpt/refreshToken.py:486`（`utils/configs.py:176-179` 默认值）、`utils/oauth_session.py:31-32`、`gateway/share.py:276`（**硬编码 auth0 旧域名**）、`gateway/admin.py:1184-1192` | `POST /oauth/token`，`grant_type=refresh_token`，带 pinned client_id；**带凭据** | 运营者刷新 / 定时（cron 03:00 每 2 天，`api/chat2api.py:451-454`）/ fleet 恢复诊断 | 号池凭据停止刷新 → 账号逐个失效 | 失败分类 + 日志（`refreshToken.py:495,531`） | 刷新状态在号池面板（`utils/routing.py:344-352`） | nothing needed |
| `challenges.cloudflare.com` Turnstile `siteverify` | `utils/turnstile.py:17,36-43` | `POST` 表单 `secret/response/remoteip` | 每次登录 / 注册 / 管理后台登录 | 无功能影响 | **刻意 fail-open**（`:8,56-58`）+ WARNING | 有日志 | nothing needed（但要意识到：CF 抖动时后台人机校验静默失效） |
| `ws.<base host>`（派生自配置，非硬编码）实时 socket | `gateway/ws_relay.py:66-77` | `wss://` 字节管道，路径与 query 原样透传 | 每次被 handoff 的回合 | 回合以 "Something went wrong" 收场 | 从配置派生主机（`_upstream_ws_base`）；纯字节管道，不依赖协议形状；日志用匿名 id（`:56-63`） | 有日志 | nothing needed |
| `chatgpt.com/api/auth/session`（**硬编码，绕过 `CHATGPT_BASE_URL`**）| `gateway/frontend_sync.py:256`、`chatgpt/refreshToken.py:338`；cookie domain 也写死 `chatgpt.com`（`frontend_sync.py:237`） | `GET`，带 `Cookie: __Secure-next-auth.session-token[.0/.1/.2]`；**带凭据** | 每 60s TTL 一次 / 后台 20s 预热（`api/chat2api.py:441-446`） | 官网会话取不到 → 聊天页 503 | 机器人挑战统一判据 + 重试（`utils/upstream_challenge.py:22-23`）；失败 fail-closed 并落日志 | `[reverse_proxy] website session unavailable`、`[frontend_sync] prewarm failed kind=` | nothing needed（但两处硬编码应在意：见「无法确定」） |
| `chatgpt.com` 首页 HTML（整个 SPA 外壳） | `gateway/frontend_sync.py:276`；装配点 `gateway/chatgpt.py:274-281` | `GET /`，带账号 cookie + `ChatGPT-Account-Id`；返回 ~550KB HTML，含 `id="client-bootstrap"` 启动 JSON | 每 60s TTL / 后台 20s 预热 | 所有人打不开聊天页（503 兜底页） | **强**：失败 fail-closed 且有用户可读的 503 页（`chatgpt.py:211-231`），不是白屏；`_build_key` = 静态壳字节哈希（`frontend_sync.py:163-164`），换 build 自动换缓存键，**不硬编码 build id** | 日志 + 用户可见页 | nothing needed |
| `persistent.oaistatic.com`、`s.gravatar.com`、`apim.expedia.com` 等（**经我们的 JSON 下发，由用户浏览器直接取**） | `templates/gpts_context.json:61,3443,3445,5394,5437,5562,6984`；服务点 `gateway/gpts.py:11-12,44-46` | vendored JSON 原样下发（`text/x-script`），浏览器直接请求上述外部主机 | 每次打开 `/g/g-<id>?_routes=routes/g.$gizmoId._index` | GPT store 头像/NUX 媒体裂图；**且这些 URL 指向真实 `chatgpt.com`，镜用户网络到不了** | 无重写、无代理（该路由不经 `_rewrite_and_scrub`） | 无 | needs something else：**该 JSON 应过一遍 host 改写**，且内嵌的 `sig=` 签名 URL（`:5437`，值已隐去）应改为运行时取，而不是仓库里烤一份 |

---

## 二、我们自己页面的第三方前端依赖（用户浏览器直接取）

这些不在反代链路上，但**在我们下发的 HTML 里**，断掉同样是用户可见故障。

| 主机 / 资产族 | 代码路径 | 请求形态 | 频率 | 后果 | 当前保护 | 可见性 | 建议 |
|---|---|---|---|---|---|---|---|
| `cdn.tailwindcss.com`（Tailwind **Play CDN**，运行时 JIT） | `templates/login.html:7`、`tokens.html:7`、`admin_login.html:7`、`admin_orders.html:7`、`account_proxy_bindings.html:7`、`deploy/multi/orchestrator/templates/{login,dashboard}.html:7` | `<script src>`，无 SRI、无版本 | 每次打开上述页面 | 页面完全没有样式（这些页的全部样式都来自它）；登录/充值/后台不可用 | 无（无 CSP、无 SRI、无本地副本） | 只有用户能看见；我们这一侧无任何信号 | needs something else：**自托管一份构建产物**。Tailwind 官方明确说明 Play CDN 不适合生产 |
| `cdn.jsdelivr.net/npm/chart.js@4.4.1` | `templates/account_proxy_bindings.html:8` | `<script src>`，**版本已 pin** | 打开该页 | 图表不渲染（页面其余部分可用） | 版本 pin（但无 SRI） | 无 | needs a log line / 可接受 |
| `fonts.googleapis.com` + `fonts.gstatic.com`（Geist / Geist Mono） | `templates/base.html:7-9`、`templates/base_auth.html:7-9` | `<link>` 样式表 + 字体文件 | 所有继承 base 的页面 | 字体回退（降级为系统字体，不阻断） | 无 | 无 | nothing needed（视觉降级，可接受） |
| `challenges.cloudflare.com/turnstile/v0/api.js` | `templates/register.html:41`、`templates/admin_login.html:42` | `<script src>`，仅在配置了 site key 时渲染 | 注册 / 后台登录 | 人机组件不出现 → 表单提交被服务端拒 | 服务端 fail-open 兜底（`utils/turnstile.py:56-58`） | 服务端有 WARNING | nothing needed |

---

## 三、基础设施与第三方 SaaS

| 主机 / 资产族 | 代码路径 | 请求形态 | 频率 | 后果 | 当前保护 | 可见性 | 建议 |
|---|---|---|---|---|---|---|---|
| **出网代理池**（`PROXY_URL` / `SENTINEL_PROXY_URL` / `EXPORT_PROXY_URL`；住宅 SOCKS5） | `utils/configs.py:57-59,94-95`；注入点 `chatgpt/fp.py:220,288`、`utils/fleet_health.py:383-407`、`chatgpt/refreshToken.py:318,478`、`gateway/reverseProxy.py:1679` | 所有上游请求的承载通道；`{}` 占位符替换为 md5(账号 token) | 每个上游请求 | 代理挂了 = 所有上游依赖同时不可用，且从错误上看与「上游挂了」无法区分 | **被动**健康：`utils/proxy_health.py` EWMA + 300s 失败窗口，但 `_FLOOR = 0.05`（`:30`）意味着死节点**永不剔除**；无主动探针；全内存、重启清零 | **无指标、无日志点名节点、无后台视图**（`proxy_health._health` 除测试外无消费者） | needs something else：**主动探针 + 每节点健康日志**；现状是「共同故障源」却没有独立可观测性 |
| Cloudflare WARP 出口（`caomingjun/warp` 容器，`socks5://warp:1080`） | `docker-compose-warp.yml:3,18,21-22,37` | 容器向 Cloudflare 注册 WARP 设备，健康检查打 `https://www.google.com` | 常驻 | 出口不可用 → 上游全部不可达 | 容器 healthcheck + `depends_on: condition: service_healthy`（`:39-40`） | 容器状态 | nothing needed |
| `ghcr.io/hotsu32/chat-mirror:latest` + **watchtower 自动更新** | `docker-compose.yml:5,16-22`、`docker-compose-warp.yml:29,46-52` | 每 300s 拉取并重启 `chat2api` 容器 | 每 5 分钟 | **我们自己的代码版本会在无人操作时改变**；一次坏镜像会自主上线 | 无 pin（`latest` 标签）、无回滚门 | 只有 watchtower 日志 | needs something else：这是「无需部署即可发生变化」的一类，建议改用固定 tag/digest |
| 转发层 `64.83.9.190`（七云跳板，**不归我们改**） | `docs/DEPLOY.md:17`；nginx 我们只拥有 connector 那一个 vhost（`docs/DEPLOY.md:313-316`） | 全部入站流量的前置跳板 | 常驻 | 该机器故障 = 全站不可达，且我们无法修复 | 无（只读第三方） | 无 | needs something else（明确为**已知单点**，写入运维手册） |
| Let's Encrypt / certbot（含 DNS-01 的 Cloudflare API） | `deploy/nginx/connector_openai_deep_research.chatshare.tv.tls.conf:57-60`、`deploy/setup-connector-host.sh:327,354-371` | ACME 签发/续期，DNS-01 走 Cloudflare API token | 每 ~60 天 | 证书过期 → connector 主机 TLS 失败 → widget 全灭 | certbot 自动续期；nginx include `/etc/letsencrypt/options-ssl-nginx.conf`（**外部文件，我们不版本化**） | 证书到期日 | needs a log line（到期监控） |
| SMTP 主机（`SMTP_HOST`） | `utils/mailer.py:43-59,148-157`；配置 `utils/configs.py:288-289` | `SMTP_SSL`/`STARTTLS` 发信 | 每次注册验证 / 找回密码 | 注册「成功」但收不到信；**找回密码彻底不可用** | 未配置时明确日志（`:43-45`）；失败落日志（`:66`） | 有日志，**但 UI 仍告诉用户「已发送」** | needs a log line（已有）—— 建议 UI 侧也反映失败 |
| 支付网关 `{EPAY_URL}` 与 Stripe `api.stripe.com` | `utils/payment_providers.py:137-144,186-188,238-246,278-294,321-339,375-398` | 易支付 MD5 签名跳转 / 查询 / 退款（**密钥在 query 里，代码禁止记录 url/params**，`:61-65`）；Stripe SDK 默认主机 | 每次下单 / 每 300s 对账（`utils/payment_reconcile.py:427-431`） | 下单失败给用户可见错误；查询失败订单永远 `pending`；退款失败显式 `REFUND_FAILED` 且不撤权益 | 响应逐项对快照校验、300s 宽限、审计事件 | `[payment]` 日志 + `/admin/orders/reconcile` 手动触发 | nothing needed |
| `ip-api.com`（**明文 HTTP**） | `utils/antiban/geo.py:93` | `GET http://ip-api.com/json/{ip}?fields=...`，**不经代理**，timeout 3 | 缓存未命中（缓存 30 天） | 无（回落默认 geo 表） | 静默降级到默认值 | 一条 INFO 日志 | nothing needed（但明文 HTTP 值得换成 HTTPS 源） |
| `www.ipqualityscore.com` | `utils/antiban/iprep.py:54-60` | `GET .../api/json/ip?key=<隐去>&ip=...`，**key 在 query**，timeout 3 | 缓存未命中（缓存 7 天） | **反向风险**：误报 `fraud_score` 高会跳过 bucket，配合 `STRICT_IP_BINDING` 直接 503 | 设计上 fail-open | 有日志 | nothing needed |
| `raw.githubusercontent.com` / `get.docker.com` / `api.ipify.org` 等 | `deploy/install.sh:6,46,104,350-351,505-506`、`deploy/chat2api.sh:5`、`deploy/multi/manage.sh:65-66` | 安装/升级脚本拉取 | 仅运维手动执行 | 安装/升级失败 | 无 | 脚本输出 | nothing needed（非服务路径） |

---

## 四、非主机依赖：我们对外部行为的假设

这些不是「主机」，但和主机一样能在我们没有部署的情况下弄坏用户。

| # | 假设 | 代码/配置依据 | 被推翻时会怎样 | 当前保护 | 可见性 | 建议 |
|---|---|---|---|---|---|---|
| A1 | **Cloudflare 只挡在 connector 子域前面，不在 apex 前面** | 实测 DNS：`chatshare.tv` → `64.83.9.190`（直连，非 CF 段）；`connector-openai-deep-research.chatshare.tv` → `172.67.220.92` / `104.21.86.139`（**CF 段**）。代码侧叙述见 `gateway/reverseProxy.py:106-134` | apex 直连 nginx ⇒ 上游的 `cache-control` **不经 CF 改写**直达浏览器；connector 子域经 CF ⇒ 会被 Browser Cache TTL 改写 | connector 侧：`no-store`（`:145`）+ 剥离上游缓存头（`:149-151`）；apex 侧：**无任何 `no-store`**，`/assets/*` 继承上游 30 天 `max-age`（`:1821-1826`） | connector 侧有 `x-sandbox-cache` 与 replayed/miss 日志 | needs something else：**今天这次事故的机理在 apex 的 `/assets/*` 上依然成立**（见 Top 3 #1） |
| A2 | Cloudflare 的 **Browser Cache TTL** 会把我们下发的 `no-cache` 改写成 `public, max-age=14400, must-revalidate` | `gateway/reverseProxy.py:117-120`（注释记录的 09-14 晚实测）；对策见 `:131-134` 与 `:136-137`（保留 ETag/304 作为存量受害者唯一的自愈通道） | 「复用前必须校验」落空，浏览器 4 小时内不来校验；同 URL 下两份字节并存 | 现行一律 `no-store` + 错误响应不带 ETag（`:237-248`） | 靠 `x-sandbox-cache` 响应头 + 日志 | needs something else：**CF 侧的 Browser Cache TTL 设置本身不在本仓库**（无 Cache Rules / Page Rules 可 grep），属「配置在我们之外」 |
| A3 | 上游前端构建布局：**资源引用是根相对 `/assets/`，且走 `/cdn/assets/` 前缀** | `gateway/reverseProxy.py:1511`（`"cdn/" in path or "assets/" in path` —— **子串**判定）、`:1536-1537`（注释：新版路径带 `/cdn/` 前缀） | 上游若改回 `/_next/static/...` 或任何不含 `cdn/`、`assets/` 的形态，静态资源判定失效 → 请求落到账号上游 → 404 → 白屏 | **无**；`_next/` 相关只在 `chatgpt/proofofWork.py:657,666`（前者注释掉、后者在 `__main__` 里）出现 | 无 | needs "parse the reference, never hardcode the name"：判定应改为「按上游 HTML 里真实出现的引用前缀」，而不是子串猜 |
| A4 | 上游 CSS/JS **文件名带内容哈希**，因此 `resp_cache` 的 24h TTL 安全 | `utils/resp_cache.py:39-40`（注释：cache-busted 不可变） | 上游若复用同名文件发不同内容 → 24h 内持续下发旧字节 | 无（无 ETag 校验、无内容比对） | 无 | needs a log line |
| A5 | 上游启动 JSON 藏在 `<script id="client-bootstrap">` 里 | `gateway/frontend_sync.py:37`（正则）、`:105-107`（定位不到就 `FrontendSessionError`） | 上游改名 → **所有账号 fail-closed 503** | 有：fail-closed 不泄漏，且有用户可读 503 页 | `[chatgpt_html] bootstrap parse failed` 等日志 | nothing needed（判据 fail-closed 且可查） |
| A6 | `data-build` / `buildNumber` 字段用于版本漂移比对 | `utils/antiban/version_check.py:44-54`；`chatgpt/proofofWork.py:411-417` 用它作 dpl 兜底 | 字段消失 → 漂移检测静默跳过 | 只在启动时跑一次（`utils/antiban/guard.py:818-824`），且需 `ENABLE_ANTIBAN=true`（默认 false） | 仅启动 WARNING；不读启动日志等于没有 | needs a log line（周期化） |
| A7 | Pinned 版本号 `OAI_CLIENT_VERSION` / `OAI_CLIENT_BUILD_NUMBER`（默认值已过期，注释自称需 1-2 周刷新一次） | `utils/configs.py:147-157`，随请求头上行 | 风控识别为旧客户端 → 降智/风控 | 无自动刷新 | 只有 A6 的启动比对 | needs a log line |
| A8 | PoW 难度地板 `POW_DIFFICULTY` 默认 `'000032'`（**十六进制字符串比较**）与解题预算 `POW_BUDGET` | `utils/configs.py:72,74`；比较点 `chatgpt/ChatService.py:293`；超预算 403 在 `:299-300` | 上游发更小（更易）的 difficulty → 每轮 403；上游发更大的 → 解不出 → 403 | 无 | 403 + 日志 | needs something else（把地板做成可配置告警，而不是静默 403） |
| A9 | PoW 配置里内嵌 React 内部键名 `_reactListeningo743lnnpvdg` 等运行时全局名 | `chatgpt/proofofWork.py:134,362-388` | 上游换 React 版本/构建 → 键名对不上 → PoW 配置失真 | 无 | 无 | needs a log line |
| A10 | Sentinel 的 `sdk.js` 兜底是**硬编码绝对 URL** | `chatgpt/proofofWork.py:409-410`（`https://chatgpt.com/backend-api/sentinel/sdk.js`） | 部署指向非 chatgpt.com 上游时，兜底把 PoW 配置指向错误的 host | 无（只在解析不到任何 `<script src>` 时触发） | 无 | needs "parse the reference, never hardcode the name" |
| A11 | Fleet 探针的服务面路径 `/backend-api/conversation/init` 与 `/backend-api/me` | `utils/fleet_health.py:165,168,469-474,775-780` | 端点改名 → `/me` 该路 404/410 会被判 `REASON_HTTP_ERROR` → **整个号池标记 unhealthy** → 路由拒绝接量 | 账号状态三态 + 900s 恢复驻留（`:182,961-971`）+ 严格身份比对（`:434-450`） | 每轮一条汇总日志（`:1030-1034`），**最坏 24h 一轮**；`get_health_stats()` 无端点导出 | needs something else（端点名做成配置 + 探针失败不得直接判死整池） |
| A12 | 会话 cookie 名 `__Secure-next-auth.session-token`（含 `.0/.1/.2` 分片） | `gateway/frontend_sync.py:38,190-195`、`chatgpt/refreshToken.py:437-459` | 上游改名 → 所有账号会话失效 | fail-closed + 日志 | 有日志 | nothing needed |
| A13 | 浏览器指纹 `curl_cffi` impersonate 档位（`chrome124` / `safari15_3`，Chrome 主版本 119–124） | `chatgpt/fp.py:16-17,160-175`、`utils/Client.py:102,108`；镜像固定 `curl_cffi==0.7.3` | 上游开始校验更新的 TLS 指纹 → 请求被拒 | 无自动跟随 | 无 | needs a log line |
| A14 | connector 主机名形状：`connector-<id>.<站点>`（连字符；下划线是历史误判） | `gateway/reverseProxy.py:64-98`；`docs/DEEP_RESEARCH.md:185-206` | 上游改回下划线 → 已兼容（两种前缀都收）；改成别的形状 → middleware 不命中 → widget 全灭 | 两种前缀都收（`CONNECTOR_HOST_PREFIXES`，`:69`） | middleware 无独立日志 | needs a log line |
| A15 | 前端启动流的 SSR 协议形状（`$RC`、`<template id="B:n">`、`__reactRouterContext` 的 chunk 图） | 只在 `templates/chatgpt.html:443-549` 出现，而该文件**没有任何服务路径读取它**（全仓仅自身第 475 行引用，是死文件） | 不构成运行时依赖 | — | — | nothing needed（见「无法确定」第 3 条：建议直接删除以免误导） |

---

## Top 3 by risk（明天坏掉最疼的三个）

排序判据：**会不会坏（有先例吗） × 坏了影响多大 × 我们这一侧能不能看见 × 能不能自愈**。

### #1 `cdn.oaistatic.com` 的 `/assets/*` 前端 bundle —— 唯一的「高概率 × 全量影响 × 零可见 × 零自愈」

- **有先例，而且是同一族的先例**：2026-09-14 09:44 UTC 上游重部署时，`web-sandbox.oaiusercontent.com` 的引导页与 CSS 上线、**同目录 JS bundle 没上线**，冷客户端 20/20 次 `404 BlobNotFound`（`gateway/sandbox_cache.py:4-7`）。`cdn.oaistatic.com` 与那个沙箱是同一套「重部署换哈希、旧 blob 被剪」的发布方式，我们没有理由认为它不会同样漏传一次。本次探针还测到该族的响应头是 `cache-control: public, max-age=2592000` + `cf-cache-status: HIT`（30 天），也就是说**上游一漏传，错误形态会在边缘留存很久**。
- **影响是全量的**：`/assets/*` 是聊天页全部 JS/CSS。冷加载 242 个资源 / 19.49 MB（`docs/SERVER_SIZING.md:9-11`）。一旦缺一个 chunk，页面**白屏**。
- **我们现在什么都没有**：`utils/resp_cache.py:40` 只是**进程内存** 24h TTL，容器重启即空（`docker-compose.yml:11` 挂载的 `./data` 里没有任何 assets 留档）；**没有任何日志**——404 走 `gateway/reverseProxy.py:1778-1829` 的普通分支，不记录、不计数、不设响应头。沙箱那条路有的东西（磁盘 LKG、预热、`x-sandbox-cache` 头、replayed/miss 日志）这里**一样都没有**。
- **而且它还有一个静默陷阱**：判定是 `"cdn/" in path or "assets/" in path`（`:1511`）的子串检查，同时我们把上游的 `cache-control: public, max-age=2592000` 原样继承下发（`:1820-1826`）。因为 apex **不经 Cloudflare**（实测 `chatshare.tv` → `64.83.9.190`，非 CF 段），这份 30 天新鲜期会直达浏览器 —— 我们下发的字节是「上游字节 × 网关改写版本」，URL 里却没有网关版本，于是**我们自己的改写修复同样会被缓存钉住**。这正是 `gateway/reverseProxy.py:106-111` 为 connector 主机记录过、并用 `no-store` 解决掉的那个问题，但在 apex 的 `/assets/*` 上**从未被解决**。
- 排名理由：沙箱那条路修好了，同族的另一条路没修，而它覆盖的是整个 UI。

### #2 Cloudflare 挡在 connector 子域前面（Browser Cache TTL 改写 + 我们够不着的客户端缓存）

- **它今天就发生了**，而且是本清单里唯一一条**已被证明「从我们这一侧无法修复」**的：`gateway/reverseProxy.py:117-129` 记录，CF 把我们下发的 `no-cache` 改写成 `public, max-age=14400, must-revalidate`，于是同一 URL 下并存两份字节（浏览器缓存 87,226 字节，用旧的 `connector-<id>.<站点>` 作 targetOrigin；我们当时下发 87,195 字节，用 `chatshare.tv`），差 31 字节正好是两个字符串的长度差。浏览器按 HTML 规范**静默丢弃**跨源 `postMessage`，沙箱 `await` 永不 settle，iframe 停在 24px，**全程无日志**。
- **判据已独立验证**：`connector-openai-deep-research.chatshare.tv` 解析到 `172.67.220.92` / `104.21.86.139`（Cloudflare 段）——**CF 确实挡在 connector 子域前面**；而 apex `chatshare.tv` → `64.83.9.190` 是直连。所以「CF 改写」与「apex 无保护」这两件事同时成立，且互为因果地解释了为什么同一类问题在两条路由上表现不同。
- **不可修的部分**：`gateway/reverseProxy.py:131-134` 的结论是「被钉住的副本我们从这一侧无法修复 —— 够不着别人的浏览器缓存」，因此改为一律 `no-store`，只留 ETag/304 作为存量受害者唯一的自愈通道（`:136-137`）。
- 排名理由：这不是「可能会坏」，是「已经坏过、且机理仍在」。剩下的不确定性只有一个：**CF 侧那项 Browser Cache TTL 设置不在本仓库**（全仓 grep 不到任何 Cache Rules / Page Rules），它在我们控制之外。

### #3 出网代理池（住宅代理）—— 所有其他行的共同故障源，却是最不可观测的一环

- **它是上面几乎每一行的承载**：`chatgpt.com`、`cdn.oaistatic.com`、`web-sandbox.oaiusercontent.com` 的请求全部经它出网（注入点 `gateway/reverseProxy.py:1679`、`chatgpt/fp.py:220,288`、`utils/fleet_health.py:383-407`）。它坏了，所有上游依赖**同时**坏，而错误形态与「上游挂了」无法区分。
- **但它的可观测性比任何一行都差**：`utils/proxy_health.py` 全内存、重启清零（`:9-10,34`）；`_FLOOR = 0.05`（`:30`）意味着死节点**永远不会被剔除**，只是权重降低；**没有主动探针**；**没有指标端点、没有后台视图、没有一条点名节点的日志**（`proxy_health._health` 除测试外无消费者）。唯一外露的信号是 antiban 拒绝分类 `exit_unavailable` / `exit_degraded`（`utils/antiban/guard.py:70-81`），而那需要 `ENABLE_ANTIBAN=true`。
- **而且成本面在放大它**：后台预热每 ~55 秒为每个活跃账号重取一次官方 HTML（约 558 KB），全部经该账号的住宅代理，折算 **≈ 856 MB/天/活跃账号**（`docs/SERVER_SIZING.md:96-112`）；同一份文档明确**建议生产环境关掉预热**，而代码里 `_PREWARM_AFTER_SECONDS = 45` 是默认开启、**没有 env 开关**（`gateway/frontend_sync.py:333-336,346-384`，注册于 `api/chat2api.py:441-446`）。
- 排名理由：单点故障影响面最大、可见性最低，且我们正在主动加大它的用量。（文档与代码在此直接冲突，见「无法确定」第 2 条。）

---

## 无法确定的部分

1. **CF 侧的 Browser Cache TTL / Cache Rules 配置本身**：本仓库里 grep 不到任何 Cache Rules、Page Rules 或 Browser Cache TTL 的配置（`deploy/` 下只有两处 `proxy_cache off`，见 `gateway` 之外的 nginx 片段）。`gateway/reverseProxy.py:117-129` 的改写行为是**代码注释记录的实测**，我这次没有复现（复现需要对生产 connector 主机发带凭据的请求，超出「便宜且增加信息」的范围）。同理，`deploy/nginx/…tls.conf:59` include 的 `/etc/letsencrypt/options-ssl-nginx.conf` 是 certbot 写的外部文件，我们不版本化，它可能携带我们不知道的 `add_header`。
2. **文档与代码的两处直接冲突**（以代码为准，但需人工裁决）：
   - `docs/SERVER_SIZING.md:110` 建议生产关掉前端预热；代码默认开启且无开关（`gateway/frontend_sync.py:333-336`）。
   - `tests/test_connector_host_sandbox.py:480-486` 的注释仍说「一刀切 `no-store` 是拿带宽换零收益」，而现行策略就是 `CONNECTOR_CACHE_CONTROL = "no-store"`（`gateway/reverseProxy.py:145`，同一测试在 `:508` 又断言了它）。测试注释相对其描述的代码已经过时。
3. **`templates/` 里的死文件**：`chatgpt.html`（69 KB，内含冻结的上游 asset 图与 `data-build` 字面量）、`chatgpt_context_1.json`、`chatgpt_context_2.json` **没有任何服务路径读取**——全仓 grep 只有 `chatgpt.html:475` 自己引用 `react_chatgpt_context_1` 这个 Jinja 变量，而没有任何 Python 代码提供它；真正的聊天页 HTML 走 `gateway/frontend_sync.py` 实时取（`gateway/chatgpt.py:274-281`）。`templates/initialize.json` 同理：`gateway/v1.py:10-11` 在导入时读它，但 `:22` 立刻用上游响应覆盖（且该赋值是局部变量，模块级那份**从未被读**）。因此这些文件里的 `data-build`、`/assets/<hash>` 字面量**不构成运行时依赖**，但极易被误当作契约，建议删除或标注。
4. **`gateway/reverseProxy.py:1538` 的 `"file-" in path` 子串判定**：我没有构造出会误命中的真实路径，因此无法判断它的误判面。它决定「哪些请求打到 `files.oaiusercontent.com`」。
5. **`chatgpt/services/file_mixin.py:103` 的上传 PUT**：它把上游返回的预签名 URL 直接 `PUT` 出去，**不带代理**（与 `gateway/resource_proxy.py:147-152` 走账号 egress 的做法相反），也**没有后缀白名单**。这条是 API 客户端路径（不经过镜像网关），我把它记在这里而没有列进主表，是因为它是否在生产上被走到，取决于是否有直连 API 的调用方 —— 我没有验证。
6. **未探测的上游**：`chatgpt.com`、`cdn.oaistatic.com`、`ab.chatgpt.com`、`files.oaiusercontent.com`、`sdmntpr*.oaiusercontent.com` 本次**未发任何请求**（`chatgpt.com/` 直接 curl 超时，经 `http://127.0.0.1:7897` 得到 CF 403 机器人挑战，无凭据不可读）。关于它们的请求形态全部来自代码，不是实测。
7. **`internal` 层面未测**：号池代理节点的实际可用性、fleet 探针的真实周期、watchtower 的实际拉取行为 —— 均只从配置与代码推断。

---

## 附：本次探针记录（共 5 个请求，均无凭据、无签名输出）

| # | 请求 | 结果 |
|---|---|---|
| 1 | `GET https://web-sandbox.oaiusercontent.com/` | `200`，287 字节，`content-type: text/html`，`last-modified: Mon, 14 Sep 2026 11:46:34 GMT`，`cf-cache-status: DYNAMIC`；**响应里没有 `cache-control`**。页内引用：`/assets/main-BrxRrRo1.js`、`/assets/main-foMHhJws.css` |
| 2 | `GET .../assets/main-BrxRrRo1.js` | `200`，87,194 字节，`application/javascript`，`cache-control: public, max-age=2592000`，`cf-cache-status: HIT` —— **bundle 已恢复**（09-14 上午是 404） |
| 3 | `GET .../assets/main-foMHhJws.css` | `200`，510 字节，`text/css`，同样 30 天 `max-age` + `HIT` |
| 4 | `GET https://chatgpt.com/`（直连 → 超时；经 `http://127.0.0.1:7897`）| `403`（Cloudflare 机器人挑战，无凭据不可读）。**故 A3/A4 关于上游 HTML 的布局判断未获实测确认** |
| 5 | DNS：`chatshare.tv` / `connector-openai-deep-research.chatshare.tv` | apex → `64.83.9.190`（**非 CF**）；connector → `172.67.220.92`、`104.21.86.139`（**CF 段**）。另有 `HEAD https://chatshare.tv/sandbox/` 得 `401` + `Server: nginx/1.24.0 (Ubuntu)`、无 `cf-ray`，与 apex 直连一致 |

未做的验证：任何带 cookie/token 的请求；对上游各主机的高频探测；对生产反代链路的端到端复现。
