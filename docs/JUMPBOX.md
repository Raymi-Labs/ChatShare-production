# 跳板接管入站（灰云 + LA 反代）— 2026-10-17 决策

> 目标：所有走 Cloudflare 橙云的域名改为灰云，直接指向跳板
> `155.103.118.155`（LA，AS979，2 vCPU / 2 GB / 14 GB，`flawless_la_01.pem`），
> 由跳板终止 TLS、缓存静态资源、再反代到 OVH `15.204.47.100`。
> 起因与背景见 `docs/V3-IDENTITY.md` 之外的这一段：CF 的 520 与身份 403 是两件事，
> 这里只解决入站边缘。

## 一、inter­view 已定

1. **迁移范围**：`chatshare.tv`、`www`、`chat`、`dil`、`next`，以及
   `connector-*.chat.chatshare.tv`（深研究 iframe）。`free.chatshare.tv`
   在 V2 机器上，不动。
2. **TLS 在跳板终止**（证书 + 缓存都依赖这一点）。
3. **缓存**：`/cdn/assets/*`、`/static/*`、深研究组件 `/assets/dil/*` 与
   `/deployments/dil/*`；HTML、API、SSE、上传下载一律不缓存。
4. **证书**：DNS-01 自动签发/续期（certbot + dns-cloudflare）。
5. **切换**：一次性全切；切换前把相关记录 TTL 降到 60s；保留一键回滚。
6. **OVH 源站**：切换并验证后，80/443 只接受跳板 IP。**必须在
   `docs/JUMPBOX.md` 与运维手册里写明**：紧急直连调试需要临时放开防火墙。
7. **凭据**：Cloudflare API 凭据放 `/tmp/cf-token`（0600，不打印、不进仓库）；
   权限按用户要求开到最高。

## 二、目标架构

```
浏览器 ──TLS──> 跳板 nginx (LA)
                 ├─ /cdn/assets、/static、dil 资产 → 本地磁盘缓存（命中直接回）
                 ├─ 其它（HTML/API/SSE/WS） → keepalive TLS → OVH nginx → 容器
                 └─ gzip、HTTP/2、WS Upgrade、SSE 不缓冲
```

跳板到 OVH 实测 3.79 MB/s（30 Mbps）；大陆到跳板 5.71 MB/s（46 Mbps）；
端到端大资源 1.88 MB/s（对比橙云 1.37 MB/s）。

## 三、实施步骤（子 Agent）

1. **加固跳板**：sshd 仅密钥、禁密码；ufw 允许 22/80/443；unattended-upgrades；
   关闭不需要的服务；`/tmp` 与缓存目录权限。
2. **证书**：安装 `certbot` + `python3-certbot-dns-cloudflare`；用
   `/tmp/cf-token` 写 `/etc/letsencrypt/cloudflare.ini`（0600）；一次签发包含
   所有名字的证书（或按名字分证书，通配 `*.chatshare.tv` 只能覆盖一层，
   connector 是两层，必须显式列出）；配置自动续期与 deploy hook（reload nginx）。
3. **nginx**：
   - 80：ACME + 301 到 https；
   - 443：`server_name` 覆盖全部名单；`proxy_pass https://15.204.47.100`；
     `proxy_ssl_server_name on; proxy_ssl_name $host`；`Host` 原样；
     `X-Forwarded-For $remote_addr`（**覆盖**，让业务站看到真实客户端 IP）、
     `X-Forwarded-Proto https`；
   - WS：`Upgrade`/`Connection` 透传（`p2/ws`）；
   - SSE：`proxy_buffering off`；
   - gzip（与 OVH 现有 gzip_types 对齐）；
   - 缓存：`proxy_cache_path /var/cache/nginx/chatshare levels=1:2 keys_zone=cs:100m max_size=4g inactive=7d`；
     只对 `/cdn/assets/`、`/static/`、`/assets/dil/`、`/deployments/dil/` 生效，
     长 TTL + `proxy_cache_lock`；`proxy_cache_bypass` 对带 Cookie 的 HTML/API 一律不缓存；
   - upstream keepalive 到 OVH；
   - 访问日志保留真实 IP。
4. **切换前验证**（不改 DNS）：用 `curl --resolve <host>:443:155.103.118.155`
   逐项确认：页面、登录、聊天页、一次发送、一个静态资源的缓存命中、
   `p2/ws` 升级、SSE 流、`connector-*` 与 `dil` 的页面。
5. **降 TTL**：用 `/tmp/cf-token` 把相关记录的 TTL 改为 60s，等待旧 TTL 过期。
6. **一次性切换**：所有相关 A 记录改成 `155.103.118.155`、`proxied=false`；
   记录原值以便回滚。
7. **切换后验证**：从外部（大陆网络）打开页面、登录、发送、静态资源命中跳板
   缓存、深研究 iframe、`next` 站点；记录 TTFB/吞吐。
8. **锁定 OVH**：80/443 只允许跳板 IP（保留 CF 回滚路径时的说明）。
   **回滚时必须先放开防火墙再切回橙云。**
9. **缓存预热**：写一个脚本，把 `/cdn/assets` 当前用到的资源经跳板拉一遍。
10. **文档**：`docs/JUMPBOX.md` 写清架构、证书续期、缓存清理、防火墙紧急操作、
    回滚步骤；不要改 `carpool/DEPLOY.md`（另一个 Agent 在改 carpool）。

## 四、回滚（一键）

**顺序不能颠倒。** 先放开源站，再改 DNS；反过来会让 CF/橙云回源打到一台
只接受跳板的机器上，回滚本身变成一次全站断流。

用 Token：
1. 先在 OVH 上放开 80/443（CF 段与公网），并验证从跳板之外能直连源站；
2. 再把相关记录的 A 改回 `15.204.47.100`、`proxied=true`（橙云）；
3. 验证页面与发送；跳板保持运行但不再接流量。

若第 1 步做不了（SSH 也不通），保留跳板这一层，把 DNS 指向跳板并恢复跳板
配置——不要在没有放开源站的情况下直接切回橙云。

## 五、明确不做

- 不缓存 HTML/API/SSE（多账号池下会串号）；
- 不做 HTTP/3（Ubuntu nginx 不支持；接受退回 HTTP/2）；
- 不动 `free.chatshare.tv`（V2）；
- 不在跳板上终止业务站以外的第三方流量。

## 六、实施记录（2026-10-17，跳板机 `155.103.118.155`）

### 架构落地

- 站点文件：`/etc/nginx/sites-available/chatshare-edge`（已 enable）。
  `upstream cs_ovh` 指 `15.204.47.100:443`，keepalive 32；跳板终止 TLS，
  回源仍走 TLS（`proxy_ssl_verify on`，CA 用系统 bundle，depth 4）。
- 缓存：`/etc/nginx/conf.d/chatshare-cache.conf` 定义 `cs` 区
  （max_size 4g，inactive 7d）；`/etc/nginx/snippets/cs-static.inc` 是
  `/cdn/assets/`、`/static/`、`/assets/dil/`、`/deployments/dil/` 四个
  location 共用的缓存片段（200 缓存 7 天，`proxy_cache_lock`，stale-if-error）。
- WebSocket 与 SSE：`/p2/ws/`、`/backend-api/`、`/` 全部 `proxy_buffering off`，
  `Upgrade`/`Connection` 用 map 透传（非升级请求不发送 `Connection`）。
- 真实客户端 IP：`X-Forwarded-For $remote_addr` **覆盖**（不追加），
  `X-Real-IP` 一并带上；日志 `/var/log/nginx/chatshare-edge.access.log`。
- 原 `chatshare.tv` 站点（指向 V2 的 198.12.92.210:60403）已停用，备份在
  `/root/chatshare-edge-backups-20261017T075613/`。

### 证书（DNS-01）

- 签发：`certbot certonly --dns-cloudflare --cert-name chatshare-edge`，一张证书
  覆盖 10 个名字（apex、www、chat、dil、next、5 个 connector）。
  证书在 `/etc/letsencrypt/live/chatshare-edge/`。
- `/etc/nginx/chatshare-cert/{fullchain,privkey}.pem` 是指向该证书的软链；
  切换前用的自签 staging 证书留在 `/etc/nginx/chatshare-staging/`。
- 凭据：`/etc/letsencrypt/cloudflare.ini`（0600，API Token，仅 zone DNS 编辑）。
  **不进仓库、不打印**。Token 原文件在 `/root/.cf-auth.json`（0600）。
- 续期：certbot 包自带的 systemd timer；deploy hook
  `/etc/letsencrypt/renewal-hooks/deploy/reload-nginx.sh` 负责 reload nginx。
  手动验证：`certbot renew --cert-name chatshare-edge --dry-run`。

### 踩过的坑：不要覆盖 `Accept-Encoding`

`/assets/dil/` 与 `/deployments/dil/` 回源到 `cdn.platform.openai.com`。
在这个源上给静态片段加 `proxy_set_header Accept-Encoding ""` 会让 CDN 把
**空 Accept-Encoding** 当成一个独立缓存变体，而那个变体上曾缓存过一份
`BlobNotFound`（Azure XML，`cache-control: max-age=2592000`）。表现是：
经跳板访问 `dil.*` 的 runner 页与模块 404，直连 OVH 或从 OVH 本机 curl 均 200，
且重启 mirror 不清除——因为毒在对方 CDN 的缓存里。
结论：**静态片段不设置 `Accept-Encoding`，让客户端原样透传**；缓存命中的
压缩变体由 nginx 的 gzip 过滤兜底。以后加缓存规则时不要重引入这一行。

### 另外两条回源头设置（实测踩过）

- `proxy_ssl_session_reuse off;`：一个 upstream 地址（OVH）承载 10 个 SNI，
  开启 TLS 会话复用时会出现间歇性 `upstream SSL certificate does not match`
  的 502（会话是用另一个名字握手建立的）。关掉后 50 次混合主机压测 0 异常。
- 不要发送 `X-Real-IP`。镜像的 `REQUEST_DROP` 不含它，所以它会一路到达
  chatgpt.com；Cloudflare 路径从不发这个头，是切到跳板后唯一新增的上游头。
  客户端 IP 走 `X-Forwarded-For` 即可。
- OVH 的 vhost 原来用 `$remote_addr` 覆盖 X-Forwarded-For（会把所有用户记成
  跳板 IP），已改为 `$proxy_add_x_forwarded_for`；carpool 取第一段，即真实 IP。

### TTL 的一个 Cloudflare 事实

橙云（proxied=true）记录的 TTL 被 Cloudflare 强制为 Auto，**不能**改成 60s。
所以「先把 TTL 降到 60」只对灰云记录（5 个 connector，当前已经是灰云）成立；
apex/www/chat/dil/next 在切换前始终是 300s 传播窗口。切换时在同一个 PATCH 里
写成 `proxied=false, ttl=60`，之后回滚/再切都只需等 60s。
`/opt/jump-cutover/cf-dns.py` 的 `ttl60` 会跳过橙云记录并打印说明。

### 缓存清理与预热

- 清单个 URL：`find /etc/nginx/cache/chatshare -type f` 对应 key 难定位，
  实操用 `rm -rf /etc/nginx/cache/chatshare/*` 后 `systemctl reload nginx`
  （缓存可重建，清空无副作用）。
- 预热：`/usr/local/bin/chatshare-warm.sh`（对 `/static/app.css` 与 dil 的
  runner 页/模块各拉两次，第二次应为 `X-Cache-Status: HIT`）。
- 观察命中：响应头 `X-Cache-Status`；日志里 `$upstream_cache_status` 未单独
  记录，需要时在片段里加 `add_header`。

### OVH 防火墙（切换后才做）

- 切换并验证后，OVH 的 80/443 只允许 `155.103.118.155`。
  **紧急直连调试**：`ufw allow 80,443`（或对应 iptables 规则）临时放开，
  调完立刻收回；回滚到橙云前必须先放开 Cloudflare 段与公网，否则 CF 回源被拒。
- 切换前 OVH 不设任何来源限制。

具体命令（OVH 上 ufw 未启用，直接用 INPUT 规则；nginx 只监听 IPv4:443，
IPv6 只有 80 在听，所以 ip6tables 只处理 80）：

```
# 锁定
sudo iptables  -I INPUT 1 -p tcp -m multiport --dports 80,443 -s 155.103.118.155 -j ACCEPT
sudo iptables  -I INPUT 2 -p tcp -m multiport --dports 80,443 -j DROP
sudo ip6tables -I INPUT 1 -p tcp --dport 80 -j DROP

# 紧急放开（回滚橙云前必须执行）
sudo iptables  -D INPUT -p tcp -m multiport --dports 80,443 -j DROP
sudo ip6tables -D INPUT -p tcp --dport 80 -j DROP
```

这些规则不持久化：OVH 重启后恢复全开（fail-open）。需要持久化时再用
`iptables-persistent`，但切换当天不建议引入新包。

### 一键回滚

1. 用 Token 把本文第一节列出的 A 记录改回原值（记录在
   `/opt/jump-cutover/rollback.json`），`proxied=true`；
2. 若已锁 OVH 防火墙，先放开 CF 段与公网 80/443；
3. 验证页面与一次发送；跳板 nginx 保持运行但不再有流量。

### 请求头缓冲：两跳都要放大

浏览器里可能残留约 10 KB 的 `chat.chatshare.tv` cookie（镜像停止回写账号会话
cookie 之前留下的）。nginx 默认的单行 8k 缓冲会在请求到达 mirror 之前就回
`400 Request Header Or Cookie Too Large`，镜像永远收不到、也就没机会通过
响应头把旧 cookie 删掉。**跳板和 OVH 都要设**（只改跳板仍会被 OVH 400）：

```
large_client_header_buffers 4 32k;
client_header_buffer_size 16k;
```

- 跳板：`/etc/nginx/conf.d/chatshare-cache.conf`（http 上下文）。
- OVH：`/etc/nginx/conf.d/zz-large-headers.conf`（http 上下文）。
- 验证：带 11 KB 与 20 KB Cookie 的 `GET https://chat.chatshare.tv/` 应返回
  镜像的 401（无席位），并在 mirror 日志里看到对应请求，而不是 400。

### 默认 server：不接第三方流量

跳板原本没有任何 443 的 `default_server`。我们加上 ChatShare 站点后，它成了该地址
的隐式默认：任何没配置过的域名（实测有 `businessjournalism.org`、`www.runzero.com`）
都会落进这条 vhost 并被反代到 OVH，既浪费流量又暴露源站。
已在 `chatshare-edge` 里加了显式的 443 兜底：

```
server { listen 443 ssl default_server; listen [::]:443 ssl default_server;
         server_name _; ssl_reject_handshake on; }
```

未知 SNI 现在直接吃 TLS alert 112，不进入业务 vhost。改完后
`www.meta-api.vip`、`cm.meta-api.vip` 这类本来就没配置的名字会被拒绝（之前是
被误代理到 OVH），已配置的站不受影响。

### 加固现状

- `ufw active`：只放行 22/80/443（v4+v6）。本机只监听这三个端口，
  已有站点（meta-api.vip 等）都在 80/443，不受影响。
- fail2ban 只有 `sshd` jail，没有 nginx jail——聊天页 401/403 不会触发封 IP。
- 源站 OVH 重启/重载的几秒内，跳板会短暂 502（上游 TLS 尚未恢复）。
  nginx 不做自动重试，浏览器刷新即可；切换窗口应避开 OVH 发布。

### 切换前检查单（全部通过才动 DNS）

- [x] 10 个名字 TLS 校验通过（Let's Encrypt，`Verify return code: 0`）
- [x] `chatshare.tv`、`next.chatshare.tv` 页面 200
- [x] `chat.chatshare.tv` 无席位 401（路由正确）
- [x] `dil.chatshare.tv` runner 页 200、模块 200
- [x] 5 个 connector 200
- [x] 静态资源缓存 MISS → HIT（19 ms）
- [x] gzip 生效
- [x] `/internal/probe` 在跳板上仍 404（不被暴露）
- [x] WS 升级请求到达 mirror（无席位 403，非路由失败）
- [ ] 一次真实发送（需协调者的身份验收顺带在同一路径验证）
- [ ] TTL 降 60（等协调者放行）
- [ ] DNS 一次性切换 + 外部验证 + OVH 防火墙锁定
