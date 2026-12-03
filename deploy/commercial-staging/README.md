# 独立商业公网测试部署

只用于测试环境，不发布商业生产站，不修改公益数据库、容器或域名。

## 已核实拓扑（2026-10-26）

- 业务入口：`https://site.acceptance.chat.chatshare.tv`，现有DNS及`*.acceptance.chat.chatshare.tv`证书覆盖。
- 入口：`ssh chatshare-entry`（经腾讯跳板）；mTLS转到OVH 19447。
- 应用宿主：`ssh -J chatshare-tencent-jump ubuntu@15.204.47.100`。
- 镜像：127.0.0.1:60541；控制：60542；业务拟用60543（部署前重新确认空闲）。
- 测试origin配置：OVH `/etc/nginx/conf.d/chatshare-commercial-acceptance.conf`。只新增精确业务Host路由，不改默认镜像或控制路由。
- 旧测试容器：commercial-acceptance-mirror/control，旧源码60096fec。旧环境记录不代表新商业验收通过。

## 运行次序

1. 所有产品与契约整合测试通过后冻结integration SHA；从该SHA打包，不传work、env、凭据和本地DB。
2. OVH建立持久独立目录`/opt/chatshare-commercial-staging/<sha>`，受限state/config；备份原测试控制库并验证后迁移副本，不直接迁移唯一旧库。
3. 受限旧测试control/mirror配置在宿主内白名单处理。所有日志、工具输出禁止凭据。
4. SMTP配置可从旧商业`/opt/carpool/secrets.env`白名单导入，目标邮箱由主Agent受限测试配置指定。仅发送本轮测试邮件。
5. 用户明确不做真实支付：测试环境使用独立合成商户ID/签名密钥，受控测试驱动器向真实签名回调发送合成交易。不添加任何未鉴权模拟支付或验证码读取路由。前端不得假冒真实已付款；测试证据明确是模拟渠道、真实业务/镜像链路。
6. 运行新镜像/控制/业务容器，绑定loopback，保留旧测试容器及卷用于回退；完成健康与兼容检查后增加精确Host路由。
7. `nginx -t`成功才reload。公网验证域名TLS、内部路径404、安全头、API身份边界、真实页面和完整业务路径。
8. 最终真实浏览器使用用户常用Chrome（当前工具开关待恢复）。自动化独立浏览器只作辅助，不代替最终验收。

## 最终证据

记录精确SHA/镜像digest/域名、测试数据库归属、邮件实际发送和收件、合成付款→授权→镜像真实功能、恢复与到期、页面截图、日志与资源回收。真实扣款明确NOT_APPLICABLE（用户排除），不能写真实支付已通过。

回退只恢复本轮测试路由及容器指向。数据需使用已验证的测试备份恢复，不倒灌公益或旧商业生产库。

## Cold-browser performance parity

`edge.conf` is installed on `chatshare-entry` as
`/etc/nginx/conf.d/chatshare-commercial-acceptance.conf`; `origin.conf` uses the
same path on OVH. Do not install one host's file on the other. These preserve the
existing verified mTLS route, internal-path rejection, body limits and streaming
behavior. The edge uses the existing `cs` cache zone and `$edge_connection` map.

Public-benefit parity: explicit JS/CSS gzip, buffered content-addressed assets,
HTTP/2 and a keepalive origin pool. Cache only hashed `/cdn/assets/` resources on
the exact chat host; keep business/admin/sandbox hosts, HTML, API, downloads and
SSE out of that cache. Unlike a broad blanket cache, upstream `private`, `no-store`
and `Set-Cookie` remain authoritative. Never cache credentials or user responses.

Public bundles must not receive synthetic credential-expiry cookies: these block
Nginx caching even when the asset declares `public`. The mirror still filters all
sensitive upstream cookies, and entry/HTML/API responses still remove legacy
browser credentials. Do not solve this by globally ignoring `Set-Cookie` at Nginx.

Deploy from an immutable acceptance tag. Save both old configs in a restricted
rollback directory, run each host's `nginx -t`, and reload only after success.
On failure restore that host's previous config and revalidate. Changes affect
only the commercial acceptance vhost; public production vhosts remain untouched.
Verify gzip decoded bytes match the baseline, second asset fetch is HIT, account
pages stay private, `/internal/` stays 404, then use WY's actual Chrome with the
browser HTTP cache disabled to measure entry-to-editable-composer. Include real
chat/upload/download/research behavior; a warm-cache load is not cold acceptance.

The hashed CDN asset policy includes JSON locale bundles. Compress `application/json`
as well as JS/CSS; the Chinese bundle otherwise adds about 3.1 MB to cold startup.
JSON APIs remain outside the asset cache, with their existing no-store policy.
Verify the known `/cdn/assets/zh-CN.<hash>.json` response is gzip encoded and its
decoded content matches the public mirror after expected own-host URL normalization. Check MISS then HIT without Set-Cookie.

## 动态库存验收环境的观察器

`commercial-acceptance-observer` 使用相同版本的 control 镜像和只读运行环境观察配置，
但 `/state` 必须指向独立 acceptance 控制库，不能挂载生产控制库。
它没有 `slot_controller` 权限，仅维护真实槽位状态观察。按实际管理端地址连接
`chatshare` 和 `chatshare-public-production_default` 网络；保留 private 配置的只读挂载。
重建后检查观察完成日志、槽位更新时间小于 15 分钟及 `/api/capacity`。
不能通过伪造更新时间或放宽健康门槛让测试库存显示可售。

验收仅借用授权账号的运行身份，不复制客户历史和生产权益；合成订单及签名支付回调
只能写入 acceptance 环境，禁止模拟生产收款。完成后关闭测试新权益并恢复原测试身份。

## 使用原商业运行环境验证真实上游

没有独立健康库存时，可经授权在现有商业控制主机上用
`python -m mirror_control.qa_seat --db <owner-db> open <run-uuid> <account-id> <owner-instance-id> --ticket-stdout`。
命令核对当前席位隔离、健康、实例归属和商业剩余容量，每次最多一席，10 分钟失效。
仅通过私有管道把一次性票据交给独立浏览器，由原商业镜像兑换。普通业务接口不能创建此类授权。
运行结束使用同一数据库和运行 UUID 执行 `close <run-uuid>`，回查席位和审计。
测试浏览器只打开本次测试产生的会话。此结果属于现有商业镜像运行版本。

验收站可以在同一链路交付一次性票据。仅在精确验收站配置
`CHATSHARE_QA_SEAT_SUBJECT` 为授权测试用户的站内 ID，并设置
`CHATSHARE_QA_SEAT_OFFER_FILE=/run/chatshare-qa/offer.json`。目录用验收容器 UID 10001 的私有
tmpfs，不能是共享卷。用 `stage_qa_offer.py` 从 stdin 接收原控制面签发的票据；
不要在命令、访问日志、浏览器证据或回执里输出票据。以验收账号登录，使用同源 CSRF POST
`/api/acceptance/runtime-seat/enter`；只允许交付一次，303 到固定商业镜像的标准入口。
任何失败先按原 run UUID 回查，结束使用原控制面的 `close`。验收业务站与生产镜像的版本分别记录。
撤除验收入口可用 `release_qa_site.py rollback <SHA>`，此操作不会替代归还生产短时席位。
