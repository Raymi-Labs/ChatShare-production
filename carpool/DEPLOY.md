# 部署拼车业务站

> 最终复审修复：`python -m carpool.import_account` 和 `put_record` 已停用直写，返回明确错误且不读取凭据。
> 使用 `/console/imports/new` 的捕获/粘贴 → 验证 → 确认 CAS 提交；旧说明中的直接 CLI 导入不再适用。
> 导入保留运营暂停；成员只能选 slot pool 中的 profile，省略时仅可推导唯一成员，不能自动新建独立 profile。


目标 **`15.204.47.100`（OVH，美西）**，和这台机器上别的东西并存：自己的目录、
自己的容器名、自己的宿主端口。198 上那一份是里程碑 2 之前的旧栈，已经不是主线。

| | mirror-mvp | 这个站 |
| --- | --- | --- |
| 目录 | `/opt/chat-mirror-mvp` | `/opt/carpool` |
| 容器名 | `mirror-mvp` | `carpool` |
| 宿主端口 | 60411 | **60412** |
| 入口 | `chat.chatshare.tv` | **`next.chatshare.tv`**（切域名后是 `chatshare.tv`） |

两个域名都挂在 Cloudflare **橙云**后面（大陆直连必需）。橙云要两层都通：
80 只做 ACME 和跳转，443 才是正式入口。

**域名不写死在代码里**，只在服务器上的 `/opt/carpool/.env`：缺了 `CARPOOL_ORIGIN`
compose 直接起不来。这是故意的——邮件里的链接和支付回调地址都按它拼，
发出去就收不回来了，所以它宁可起不来也不肯用一个猜的域名。

## 服务器上的四个文件（都不进仓库）

| 文件 | 放什么 | 为什么分开 |
| --- | --- | --- |
| `/opt/carpool/.env` | compose 读的域名、端口、公开参数（Turnstile **站点密钥**、易支付网关/商户号/方式/币种） | 它是配置，不是秘密；运维看得见没关系 |
| `/opt/carpool/secrets.env` | SMTP 六个键、`CARPOOL_ENTRY_KEY`、Turnstile **私钥**、易支付 **KEY** | 它全是秘密：`env_file` 直接注进容器，不进仓库、不进日志 |
| `/opt/carpool/state/` | SQLite 库 | 所有用户、订单、权益、席位。**丢了没有别处可以重建** |
| `/opt/chat-mirror-mvp/secrets.env` | 镜像那把 `MIRROR_CARPOOL_KEY` | 两边必须一样（同一把钥匙的另一半） |

`.env` 里新增的这五个键（`docker-compose.yml` 已经声明，`${VAR:-}` 兜底）：
`CARPOOL_TURNSTILE_SITE`、`CARPOOL_EPAY_GATEWAY`、`CARPOOL_EPAY_PID`、
`CARPOOL_EPAY_METHOD`、`CARPOOL_EPAY_CURRENCY`。

**没有 `CARPOOL_ALLOW_MOCK_PAY`**：mock 付款的开关是**推出来**的——
`epay.ready()`（网关 + 商户号 + 密钥三样齐）为真时它自动关掉。
一个能自己点「我已付款」的按钮，在接了真渠道之后就是一把后门，
所以它不该依赖一个容易忘了改的开关。启动那一行会打 `epay=ok mock_pay=off`。

## 密钥：在服务器上生成，不经过本地

两样东西：SMTP 的六个键（复用 V2 站点正在用的那组），和镜像兑换票据的共享密钥。

```bash
ssh -i ~/.ssh/chatshare_deploy ubuntu@15.204.47.100 'bash -s' <<'EOF'
mkdir -p /opt/carpool/state
umask 077
# SMTP 从 V2 站点的容器里原样复制——值不落到任何别的地方。
docker inspect chatshare-v2-site-1 --format '{{range .Config.Env}}{{println .}}{{end}}' \
  | grep -E '^SMTP_' > /opt/carpool/secrets.env
# 票据密钥现生成。两边必须一样，所以下一步把它也写进镜像的环境。
echo "CARPOOL_ENTRY_KEY=$(openssl rand -hex 32)" >> /opt/carpool/secrets.env
chmod 600 /opt/carpool/secrets.env
grep -c . /opt/carpool/secrets.env   # 应该是 7
EOF
```

**这个文件只存在于服务器上**，和 `creds/`、`state/` 一样。rsync 必须排除它们
（见下）。

镜像那边要拿到同一把钥匙：

```bash
ssh -i ~/.ssh/chatshare_deploy ubuntu@15.204.47.100 'bash -s' <<'EOF'
umask 077
grep '^CARPOOL_ENTRY_KEY=' /opt/carpool/secrets.env \
  | sed 's/^CARPOOL_ENTRY_KEY=/MIRROR_CARPOOL_KEY=/' > /opt/chat-mirror-mvp/secrets.env
chmod 600 /opt/chat-mirror-mvp/secrets.env
EOF
```

## 域名与证书（一次性）

```bash
# 1) Cloudflare DNS：A 记录 next → 15.204.47.100，**橙云**（大陆直连必需）
# 2) 服务器：先装 80 那段，签证书，再装完整的
scp carpool/deploy/nginx-carpool.conf ubuntu@15.204.47.100:/tmp/chatshare-next.conf
# 先只装 80 那一段（证书还不存在时 443 那段会让 nginx -t 直接失败）
ssh ubuntu@15.204.47.100 'sudo sed -n "1,/^}/p" /tmp/chatshare-next.conf | sudo tee /etc/nginx/sites-enabled/chatshare-next >/dev/null && sudo nginx -t && sudo systemctl reload nginx'
ssh ubuntu@15.204.47.100 'sudo certbot certonly --webroot -w /var/www/html -d next.chatshare.tv --non-interactive'
ssh ubuntu@15.204.47.100 'sudo cp /tmp/chatshare-next.conf /etc/nginx/sites-enabled/chatshare-next && sudo nginx -t && sudo systemctl reload nginx'
```

分两段的原因和 v3mvp 一样：443 那段引用证书文件，证书不存在时 `nginx -t` 直接失败。

## 更新代码

采用三服务不可变 release set，操作入口见 [RELEASE-SET.md](deploy/RELEASE-SET.md)。
必须显式配置 `CARPOOL_ENVIRONMENT_ID`。不再使用单服务 rebuild/tag/list/to 回滚。
在批准的版本 tag 上构建并发布 carpool、mirror、worker 三张镜像；目标机按保存的
registry digest 装载，通过只读 preflight 后，再在维护窗口执行批准的 apply。

## 切回 V2（切换后 7 天窗口内的那条退路）

**它不是「把 V2 起起来」。** 硬约束是「一个上游号同时只能被一套系统使用」——两边的
调度器同时去刷新同一批会话，两边都会掉线（换令牌会互废，V2 上实测过这个形状）。
所以切回是一次**交接**，顺序不能颠倒：

```bash
# 1) 先停新栈的镜像。它才是持有那批号的东西——不停它就起 V2，等于两套系统同时用。
ssh -i ~/.ssh/chatshare_deploy ubuntu@15.204.47.100 \
  'cd /opt/chat-mirror-mvp && sudo docker compose -p chat-mirror-mvp -f docker-compose.mvp.yml stop'

# 2) 再起 V2 的 site（**它的调度器在这里**；chat 容器一直在跑，且 RUN_SCHEDULER=0）
#
#    **带上 -f 里那个文件**：运行中的这套是用 `compose.deploy.yml` 起的，而同目录
#    还有个同名的 docker-compose.yml（两者内容不同）。服务名和项目名是一样的
#    （site / chat，项目名取自目录名），所以不带 -f 通常也能 start 到同一个容器，
#    但「通常」不该写进一份紧急时才看的手册里。文件与项目名都核过：
#    `docker compose -f compose.deploy.yml config --services` → site, chat。
ssh -i ~/.ssh/chatshare_deploy root@198.12.92.210 \
  'cd /opt/chatshare-v2 && docker compose -f compose.deploy.yml start site'

# 3) 然后在 Cloudflare 把 chatshare.tv 的 A 记录改回 198.12.92.210（灰云）——
#    这一步之后新栈就没人来了，所以它必须排在最后。
```

**改完之后要走一遍**：登录 → 进聊天 → 发一条 → 看到回复。只看容器起来了不算
（V2 的容器起来了而号是死的，这在切换前就是它的日常状态）。

新栈的容器**留着不删**：两个方向都要能再切一次。反向切回来同理——
**先停 V2 的 site**，再起新栈的镜像。

**这一节核过什么、没核过什么**（写清楚，免得下一次误以为整条都演练过）：

* 核过：两个容器现在什么状态（`chat` 在跑、`site` 停着）、compose 的项目名与服务名、
  以及两个 compose 文件各自认得出 `site` 与 `chat`。
* **没核过**：`start site` 与那次 DNS 改回去本身。它们一旦执行就会让两套系统同时
  持有同一批号——而那正是这一节要防的事，所以只在真的要用的时候做。

## 回退

使用已保存的完整 manifest，先检查环境、schema、三服务镜像与 Compose 目标：

```bash
sudo /opt/carpool/deploy/rollback.sh /srv/releases/vX.Y.Z/release.json --environment staging
```

批准维护窗口后，同一命令加 `--apply`。不回退数据库，不自动二次回滚。
任何服务或协议探针失败都不报告完成；查看输出的逐服务 image ID、运行状态和
保留的 `failure-state.json`，按 [RELEASE-SET.md](deploy/RELEASE-SET.md) 人工恢复。
旧单服务演练的页面 200/303 不能作为这套三服务协议的验收证据。

## 一个更彻底的回退：把域名指回 V2

上面那条回退的是**代码**。如果新系统整体出问题，最后一道是域名：
Cloudflare 把 `chatshare.tv` 的 A 记录指回 154.44.1.123 / 198.12.92.210。
V2 的容器**先不删**（保留 7 天），它的库和凭据都还在。

## 确认部署真的生效了

`docker compose up -d --build` **即使什么都没重建也会打印 `Started`**。
（v3mvp 那边因为这条浪费过一轮排查，当时查的是容器和文件，而问题在浏览器缓存。）

```bash
ssh -i ~/.ssh/chatshare_deploy ubuntu@15.204.47.100 \
  'sudo docker inspect -f "{{.State.StartedAt}}" carpool'     # 必须是刚才
curl -s https://next.chatshare.tv/ | grep -o 'app\.css?v=[a-f0-9]*'
# 启动那一行说明了四个「配了没配」，**不打印任何值**：
ssh -i ~/.ssh/chatshare_deploy ubuntu@15.204.47.100 \
  'sudo docker logs --tail 3 carpool | grep "carpool 启动"'
# 期望：mail=ok entry=ok turnstile=ok epay=ok mock_pay=off secure_cookies=1
```

样式表的查询串是 CSS 的内容哈希。线上这个值和本地
`python -c "from carpool.render import ASSET_VERSION; print(ASSET_VERSION)"` 对不上，
就是部署没生效或浏览器在用旧的。

## 池子里要先有一个号（2026-10-15 起）

多账号之后，**池子是空的就什么都买不了**：分座的第一步是挑一个号，挑不到就是
「暂时售罄」。老库里那个席位（迁移来的旧行）没有账号，所以「进入聊天」会答
「席位尚未分配」——这是对的，它只是需要一次搬迁。

```bash
# 1. 把号放进池子。凭据从镜像那份采集结果来，走 stdin，不留第二份。
ssh -i ~/.ssh/chatshare_deploy ubuntu@15.204.47.100 \
  'docker exec -i carpool python -m carpool.import_account --tier plus \
     < /opt/chat-mirror-mvp/creds/latest.json'

# 2. 把老席位指到这个号上（原来只有席位号，没有号）。
#    vehicle 取他那笔订单的席位数：plus-3-30d → 3。
ssh -i ~/.ssh/chatshare_deploy ubuntu@15.204.47.100 \
  'docker exec carpool python -B -c "
from carpool.db import Db
from carpool.config import settings
db = Db(settings.db_path)
def job(c):
    c.execute(\"UPDATE seat_bindings SET account_id=(SELECT account_id FROM accounts LIMIT 1),\"
              \" vehicle=(SELECT seats FROM orders WHERE entitlement_id=seat_bindings.entitlement_id LIMIT 1)\"
              \" WHERE account_id=\'\'\")
    return c.execute(\"SELECT account_id, seat, vehicle FROM seat_bindings\").fetchall()
print([dict(r) for r in db.write_now(job)])
"'

# 3. 老归属表搬成新号的归属表（不搬 = 号主还看得到，乘客要重进一次）。
ssh -i ~/.ssh/chatshare_deploy ubuntu@15.204.47.100 \
  'ls /opt/chat-mirror-mvp/state/seats.json >/dev/null 2>&1 && \
   mkdir -p /opt/chat-mirror-mvp/state/ledger && \
   cp /opt/chat-mirror-mvp/state/seats.json \
      "/opt/chat-mirror-mvp/state/ledger/$(<account id>).json" || true'
```

镜像那边要在 `.env` 里改成池子形态：

```
MIRROR_STATE=/state
MIRROR_CREDS=/creds/none.json      # 池子形态下进程自己没有凭据
```

`MIRROR_CREDS` 指向一个不存在的路径是**有意的**：留着一份真的，只会让进程多一份
用不到的凭据，而它唯一的用途是给公共连接当兜底——那条路现在不带任何凭据。

## 支付：接好之后怎么验（不花钱的那一段）

**能自己验的部分全部验完，只差用户本人点那一下真钱。** 顺序如下，每一步都要
看到预期结果再继续（命令里的密钥从服务器上读，**不回显**）：

```bash
# 1. 下单（真机上「去付款」应该跳到收银台，不该有 mock 按钮）
#    浏览器里走：注册 → 验证邮箱 → 买 Plus 3 人车 30 天 → 付款页出现「去支付宝付款」

# 2. 用自己的手造一条**真签名**的回调，打公网通知地址。这证明的是
#    「网关那边发来的东西我们能收、能验、能结算」——它不证明真的收到了钱。
ssh -i ~/.ssh/chatshare_deploy ubuntu@15.204.47.100 'bash -s' <<'EOF'
set -e
KEY=$(sudo grep "^CARPOOL_EPAY_KEY=" /opt/carpool/secrets.env | cut -d= -f2-)
ORDER="$1"; MONEY="$2"          # 订单号、金额（元，两位小数）
# 签名口径：非空参数按字典序拼 a=1&b=2，追加密钥，MD5 小写十六进制
BODY="money=${MONEY}&name=ChatShare&notify_url=x&out_trade_no=${ORDER}&pid=1005&return_url=x&trade_no=manual-$$&trade_status=TRADE_SUCCESS&type=alipay"
SIGN=$(printf '%s%s' "$BODY" "$KEY" | md5sum | cut -d' ' -f1)
curl -s -o /dev/null -w '%{http_code}\n' --data "${BODY}&sign=${SIGN}&sign_type=MD5" \
  https://next.chatshare.tv/pay/epay/notify      # 期望 200，响应体 success
EOF

# 3. 重复投同一条 → 还是 success，到期时间不变
# 4. 把金额改掉再发 → 400 + fail，订单仍是待支付，ops_queue 里出现 amount_mismatch
#    （这一步要用**签名覆盖不到**的改法：改完金额再签名，就是「签名对、金额不符」）
# 5. 浏览器直接打开 /pay/epay/return?out_trade_no=<订单号> → 订单**不结算**
# 6. 生产上 mock 那条路不存在：POST /pay/<订单号> 应当 404
```

## 每日备份（systemd timer，一天一次）

备份和**恢复演练**是同一条命令：备份完立刻把最新那份打开、和线上对账，
对不上就退出码非 0。**从没恢复过的备份不算备份**，所以这一步不是可选的。

```bash
# 手动跑一次
ssh -i ~/.ssh/chatshare_deploy ubuntu@15.204.47.100 \
  'sudo docker exec carpool python -m carpool.backup --db /state/carpool.db --dir /backups --keep 14'
# 期望两行：已备份到 /backups/carpool-<时间戳>.db（<大小> KB）
#           恢复演练通过：… 用户 N，订单 M，权益 K

# 排程（已经装好了，这里记的是它是怎么装的）
systemctl list-timers carpool-backup.timer        # 下一次什么时候跑
sudo systemctl start carpool-backup.service       # 立刻跑一次
sudo journalctl -u carpool-backup.service -n 20   # 看它昨天说了什么
```

**用 systemd timer 而不是 cron**，三个理由，都是运维事故的形态：

* `Persistent=true`：机器在预定的那一刻是关的（重启、维护），这一次会**补跑**；
  cron 是直接跳过这一天，而跳过是不出声的。
* 日志进 journald：`journalctl -u` 能看到每一句话和退出码；
  cron 把输出寄给 root，而这台机器不发信，等于没有输出。
* `After=docker.service`：排程先于 docker 起来时，`docker exec` 会失败，
  而在 cron 里那只是邮件里的一行。

时间定在 18:20 UTC（= 次日 02:20 北京时间），用户在睡觉，写事务最少。

**在容器里跑**，不是宿主上：宿主上不一定有 sqlite3，而容器里一定有这一份代码
和 `/state`、`/backups` 两个挂载点。

真正的恢复是：停容器 → 把某一份备份复制成 `state/carpool.db`（连同删掉
`-wal` / `-shm`）→ 起容器 → 用演练对一次账。备份文件本身是自洽的
（`Connection.backup()` 在一个读事务里搬页面），所以这一步不怕拿到碎片。

## 后台：管理员账号怎么来（2026-10-17 起是独立账号）

后台**没有**注册页、没有「把自己设成管理员」的按钮。管理员是一张独立的表
（`admins`），一套自己的用户名密码，和乘客账号完全无关。第一个管理员、
重置密码、停用，都走命令行：

```bash
# 建一个（交互输入密码，不回显）：
ssh -i ~/.ssh/chatshare_deploy ubuntu@15.204.47.100 \
  'sudo docker exec -it carpool python -m carpool.grant_admin --username boss'
# 看看现在有谁：
ssh -i ~/.ssh/chatshare_deploy ubuntu@15.204.47.100 \
  'sudo docker exec carpool python -m carpool.grant_admin --list'
# 重置密码（原来的会话会一起失效）：
ssh -i ~/.ssh/chatshare_deploy ubuntu@15.204.47.100 \
  'sudo docker exec -it carpool python -m carpool.grant_admin --username boss'
# 停用 / 启用（最后一个在用的停不掉）：
ssh -i ~/.ssh/chatshare_deploy ubuntu@15.204.47.100 \
  'sudo docker exec carpool python -m carpool.grant_admin --username boss --disable'
```

之后登录 `/admin/login`（用户名 + 密码）。`admin_sid` 是**另一族 cookie**，
和乘客的 `cs_sid` 互不承认——拿乘客会话的人在后台等于未登录，反之亦然。
存量数据里 `users.is_admin=1` 那些标记不再是通行证。

**没有管理员会话的人打开任何 `/admin/*` 都会回到 `/admin/login`**；
登录页本身是公开的（不然没人进得去），除此之外后台不暴露任何东西。

## 号池的配置卡（贴文本就能配）

`/admin/pool` 每辆车展开「配置凭据与代理」，一项一个小框：
ST（会话令牌，必填）、访问令牌、UA（必填）、cookiejar、档位、代理链接。
保存走和命令行导入**同一个** `import_account.put_record`（校验、版本、审计
都只有一份）。凭据永不回显，只显示「第几版、什么时候」。新增一个号用页面
顶部那张卡；一次导十几条仍然走命令行的 `import_sessions`。

## 槽位（一账号一 VM，2026-10-17 起）

**一个槽位 = 一台 VM + 一条出口 + 一个号**，但有两个应用面：同一个号以
**ST** 服务 chatshare，以 **RT** 服务中转站。槽位不改变镜像的任何逻辑——
它只是换了一种产生凭据的方式：

```
后台 /admin/pool 绑定槽位 → slot_jobs 队列
  → 宿主 systemd timer 跑 deploy/chatshare-slot-worker/worker.py
  → POST {webchat}/admin/slots/{槽位}/export（Cookie + UA + 出口）
  → 写一版普通 credit（account_credentials）+ 把号指到中继出口
```

两条只在真机上发现的规矩：

1. **中继必须用 `socks5h://`。** 槽位的出口是宿主回环（`127.0.0.1:11080`），
   镜像容器够不到；宿主上用 socat 把它转到 docker 网桥（`172.20.0.1:11180`）。
   中继只是 TCP 转发，DNS 必须交给代理那一端：`socks5://` 在 `chatgpt.com`
   上会取到 IPv6、握手直接断，而 `api.ipify.org` 恰好是 IPv4 所以看起来是通的。
2. **worker 必须跑在宿主**：webchat API 和 vm2api 面板都只绑回环。

安装与验收见 `deploy/chatshare-slot-worker/README.md`。webchat 那一侧的导出
接口是 `POST /admin/slots/{id}/export`（源码 `/home/ubuntu/webchat-stage/source`，
guest 里的副本在 `/opt/webchat-slot`；改完重启 `webchat-guest`）。

**样板（2026-10-17 实测）**：Pro 号 `e27a3a25…` 绑定 `vm-pro-dual` / webchat
槽位 `pro` 之后——

- 导出成功：凭据 v4，camoufox UA，`fingerprint=firefox147`；
- 镜像探活：页面登录态、API 200、**出口 20.222.9.235**（槽位那条 Azure 出口，
  与创建会话的浏览器同一个 IP）；
- 真机发消息："Reply with exactly one word: pong" → 回 `pong`，会话
  `6ad3826f-…`；健康页 `ok`。

**铺开**：每加一台槽位，在 vm2api 里建 KVM → 装 webchat（`install-guest.sh`）
→ 宿主上给它一个 relay 端口和中继单元 → 把 `--webchat` 加进 worker config
→ 后台绑定。先逐辆迁 Plus，Free 不建 VM。

## 号池体检（`/admin/health`，2026-10-17 起）

业务站自己**不出网**：它每分钟挑出到期的号，问镜像「用这个号自己的 cookie 罐、
出口和 UA 问三个问题」。镜像那边的端点叫 `POST /internal/probe`，用的是同一个
`X-Carpool-Key`（`secrets.env` 里的 `CARPOOL_ENTRY_KEY`），**两边的镜像都要带钥匙**——
没配的话那条路由不存在，业务站这边会连续记 `probe_failed`（而不是把号标成死的）。

判据、节奏、每一类状态对应什么处置，见 `carpool/health.py` 的模块文档。要点：

* 页面里有账号自己的数据 = 正常；**不是**看 API 200（三次判错才定下来的）；
* 页面匿名 + API 200 = 软限流，**不要重新采凭据**；
* 页面匿名 + API 401/403 = 会话失效，才需要重新导出；
* 白天 2 小时、夜里 6 小时，按号抖动；后台健康页可以「现在探一次」（入队，一分钟内）。

上线后第一次打开 `/admin/health`，先看**计数栏**：`还没检查过` 会显示所有号，
这是对的——第一轮探活要一分钟。别把这一页上的绿色当成「都好了」，它只代表
「刚探过，而且探出来的结果是好的」。

状态页（`/status`）上多了「号池体检」那一行心跳：体检停了会在那里看到
「可能卡住」，不需要进后台。

## 验收用的登录态（令牌不回显）

`tools/walk_site.py` 走匿名页，`tools/walk_login.py` 走登录之后的页面。
后者需要一个会话，而**会话 id 是一份凭据**——所以它在服务器上现建、经环境变量
递进去，谁也不打印它：

```bash
SID=$(ssh -i ~/.ssh/chatshare_deploy ubuntu@15.204.47.100 'sudo docker exec carpool python -B -c "
from carpool import clock, sessions, users
from carpool.config import settings
from carpool.db import Db
db = Db(settings.db_path)
def job(c):
    u = users.by_email_on(c, \"walk@chatshare.invalid\")
    uid = u.user_id if u is not None else users.create_on(c, \"walk@chatshare.invalid\", \"walk-only\", clock.now())
    users.mark_verified_on(c, uid, clock.now())
    return sessions.create_on(c, uid, \"walk\", \"\", clock.now())
print(db.write_now(job))
"' | tail -1)
WALK_SID="$SID" browser-use < tools/walk_login.py
```

`walk@chatshare.invalid` 是走查账号：`.invalid` 是保留域，收不到信，它只用来
把页面走一遍（所以它没有任何权益，能看到的是空状态）。

后台走查（`tools/walk_admin.py`）**真的走登录框**：管理员用户名和密码从环境变量
进来，不打印。

```bash
WALK_ADMIN_USER='boss' WALK_ADMIN_PASSWORD='…' \
  BU_CDP_URL=http://127.0.0.1:9222 browser-use < tools/walk_admin.py
```

## 剩下那几条真机走查（在你自己机器上跑）

2026-10-16 剩下的浏览器验收没有在**这台**机器上完成，原因有两个，都不是产品的：
① `chat.chatshare.tv` 会**按请求间歇**地被 Cloudflare 回 520（偏向 `/enter` 这条
导航：同一分钟里 `/` 正常、`/enter?t=…` 520），而且**只在 Chrome 里**——同机器的
curl 和 Safari 都正常；② 这台机器内存被挤爆过两次，把等窗口的后台任务杀了。

三条都可以在你自己机器上跑（**会话文件是凭据，按下面第一条从服务器取，不要手抄**）：

```bash
# 1) 先把这次要用的会话从数据库导出来（值不落屏，见 walk_sessions 的说明）
ssh -i ~/.ssh/chatshare_deploy ubuntu@15.204.47.100 \
  'sudo docker exec -w /app carpool python -m carpool.walk_sessions mix1 mix2 mix3 mix4 mix5'
sudo docker cp carpool:/tmp/walks /tmp/walks-fresh     # 在服务器上
# 然后从 **宿主机** 的 /tmp/walks-fresh 里把 mix*.sid 取回本地 /tmp/walks/
#   别用宿主机的 /tmp/walks：那是上一轮的副本，拿着它走查会一路被弹回登录页。

# 2) 判据 4 的「进入聊天」十轮（先一轮探窗口，通了再跑满）
cd carpool && WALK_SID=$(cat /tmp/walks/mix1.sid) MEASURE_ROUNDS=10 MEASURE_REST=25 \
  BU_CDP_URL=http://127.0.0.1:9222 browser-use < tools/measure_chat.py

# 3) 判据 7 的混车与跨号隔离（五个人，跑完看有没有 FAIL）
BU_CDP_URL=http://127.0.0.1:9222 browser-use < tools/walk_mixed.py

# 4) 上传那条 (c) 只需要一次测量：那个接口的真实形状（切到号主身份取）
BU_CDP_URL=http://127.0.0.1:9222 browser-use < tools/probe_shapes.py
```

第 4 条的输出（键名与列表长度）决定 `policy.SEAT_RULES` 里 `apps/` 那条的 `key`
该写什么——写对之后它回空清单而不是 403，每次页面加载的那个报错面就没了。

## 真机验收（九步）

1. 注册 → **收到真实验证邮件** → 点链接 → 概览页显示已验证
2. 下单 Plus 3 人车 30 天 ¥51 → **用户本人真钱付款** → **权益卡出现**
   （2026-10-15 之前这里点的是 mock 按钮；接上真渠道之后它自动关掉了，
   见本文「服务器上的四个文件」那一段）
3. 点「进入聊天」→ **3 秒内能打字**，侧栏只有自己的会话
4. 回概览 → 续费一次 → 到期时间**从付款时**延长
5. 把 `orders.paid_at` 往前挪 31 天 → 卡片变灰、显示保留期、聊天入口消失
6. 保留期内续费 → **回到原席位**（`seat_bindings` 不新增行）
7. 三个席位分别走 1–3，确认**互相看不见**
8. 忘记密码 → **收到真实重置邮件** → 改密 → **其他设备的会话全部失效**
9. 第 4 个用户买同一个商品 → **显示售罄，不能下单**

第 5 步的时间操作用 `tools/timewarp.py`——它改的是**订单的付款时间**，
不是权益的到期字段。改到期字段是没用的：那个字段是从流水重算出来的缓存，
下一次重算就覆盖回去了，于是看到的是一个马上会消失的假象。

**走查之后要清掉自己铺的数据。** 验收会在真机上注册测试号、下单、领免费席位，
而那些订单里的「已付款」是假的（`provider='mock'`），而后台营业额那一栏是把
所有 `paid` 订单加起来的——留着等于在收入里塞进凭空来的钱。2026-10-15 实测
清掉了两笔（¥51、¥21，都是 `*.invalid` 测试号），清完营业额才等于真的那一笔。
免费席位（金额 0）不用清：它是真的产品状态。

## 性能实测（2026-10-15，OVH 15.204.47.100）

两栏数字是两件事，别混着看：

**应用处理时间**（`tools/bench.py`，在机器上打 `127.0.0.1:60412`，回环，不含跨太平洋
往返）。这是「请求到达之后这个进程花了多久」，也是唯一可以拿来和 50ms 那条线比的
数——跨太平洋的 RTT 是物理，不是我们能改的东西。

| 页面 | 中位 | p95 |
|---|---|---|
| 落地页 | 3.8ms | 5.5ms |
| 登录页 | 3.3ms | 4.6ms |
| 概览 | 1.6ms | 4.0ms |
| 商品页 | 3.8ms | 9.4ms |
| 订单 | 3.5ms | 5.3ms |
| 账户 | 1.8ms | 3.2ms |

最差 p95 = 9.4ms（线是 50ms）。概览 p95 4.0ms 是「零上游请求」的实测证据：
一页要是在渲染时打了上游，这个数不可能是毫秒级——上游一次往返的物理下限
就在 100ms 量级。

**从本机经公网 HTTPS**（`next.chatshare.tv`，每次都是新的 TCP+TLS，所以这一栏
几乎全是握手）：落地页中位 1006ms / p95 1421ms，商品页 655ms/1061ms，
帮助页 612ms/1014ms。这 600–1000ms 基本是 4 个 RTT 的手续费，不是应用慢——
同一批页面在机器上是 4ms。真机上用户感受到的是哪一栏，取决于他在哪里。

`tools/bench.py` 要一个登录态的 cookie jar。做它的办法（**不改任何人的密码**）：
在机器上直接给一个测试号插一行会话，把 sid 写进 jar 文件，测完删掉——

```bash
# 只对 *_@chatshare.invalid 这种测试号做。sid 不打印，直接写进文件。
sudo /usr/bin/python3 - <<'PY'
import secrets, sqlite3, time, pathlib
c = sqlite3.connect("/opt/carpool/state/carpool.db", timeout=10)
uid = c.execute("SELECT user_id FROM users WHERE email=?", ("walk@chatshare.invalid",)).fetchone()[0]
sid = secrets.token_urlsafe(32); now = int(time.time())
c.execute("""INSERT INTO sessions(sid, user_id, user_agent, ip_digest, created_at, last_seen, expires_at)
             VALUES (?,?,'bench','bench',?,?,?)""", (sid, uid, now, now, now + 30*86400))
c.commit(); c.close()
d = pathlib.Path("/tmp/cp-bench"); d.mkdir(exist_ok=True)
(d / "jar.txt").write_text("127.0.0.1\tFALSE\t/\tFALSE\t0\tcs_sid\t" + sid + "\n")
PY
# 测完：DELETE FROM sessions WHERE user_agent='bench';
```

## 切换（`chatshare.tv` 从 V2 到 V3）的次序

### 2026-10-15 已经做完的（不用再做）

| 做了什么 | 现状 |
|---|---|
| 真库迁移 | `/state/carpool.db` 里 322 个 V2 用户、2 张付费票、107 个免费席位，逐秒对账一致（跑过三遍，幂等） |
| 清验收残渣 | 13 个测试号删干净（它们占着真车上的位子，会让迁移静默丢写） |
| 旧子域 301 | `plus.` / `pro.` / `free.` → `chat.chatshare.tv`（**带路径**），连接器主机 → `dil.chatshare.tv`。装在 198，备份在 `/root/nginx-bak-20261015/` |
| 主域的 80 段 | 装在 OVH（只有 acme 挑战和「跳到 https」；DNS 还没指过来，所以现在是空的） |
| 回退机制 | `deploy/rollback.sh`：完整 manifest + 三服务 digest + 协议探针；新流程隔离演练待验证 |

### 还没做的（等 Cloudflare 那一步）

**号池现状（这是切换当天最要紧的一件事）**：11 个号是 `active`（7 个 Plus、1 个 Pro、
3 个 Free），27 个是 `paused`。**迁移过来的 107 个免费用户，座位都落在 paused 的
那 17 个 Free 号上**——那些号的会话令牌早就过期了（`fleet_health` 里 24 个
`account_dead` 待办）。所以切换之后：

* 付费乘客：有 8 个能用的号，**能进聊天**；
* 迁移过来的免费乘客：**会看到「这辆车的号暂时不可用，我们正在处理」**（`entry.issue_on`
  在号停用时拒绝发票据，2026-10-15 真机验过：400 + 一句人话 + 一个请求号），
  直到那 17 个 Free 号的凭据重新收割；
* 新注册的免费乘客：分到那 3 个能用的 Free 号（42 个位子）。

**这个缺口要说清楚，别让切换看起来像「免费车队坏了还没人知道」。** 收割 Free
号的凭据是切换前唯一还缺的一件事——它和 V2 的账号在同一批，所以和付费号一起
收割最省事。

1. **窗口前**：手动备份一份记下时间戳。
   ```bash
   ssh -i ~/.ssh/chatshare_deploy ubuntu@15.204.47.100 \
     'sudo docker exec carpool python -m carpool.backup --dir /backups'
   ```
2. **停 V2 接单**：198 上 `docker compose stop site`（**不删**，留着看 7 天）。
3. **导出 V2 库**：`Connection.backup()`（不要 `cp`，见「每日备份」一节）。
4. **再迁一次**（幂等，所以可以放心重跑；这一步是为了把第 2 步之后 V2 里的新行带过来）：
   ```bash
   ssh -i ~/.ssh/chatshare_deploy ubuntu@15.204.47.100 \
     'sudo docker cp /tmp/v2-live.db carpool:/tmp/v2-live.db && \
      sudo docker exec carpool python -m carpool.migrate_v2 \
        --source /tmp/v2-live.db --target /state/carpool.db --apply'
   ```
   **最后一行是「对账」，有任何一处对不上就停在这里。**（有丢写时退出码是 1。）
5. **改主域**：Cloudflare 上把 `chatshare.tv` 的 A 记录改指 `15.204.47.100`，**橙云**
   （和 `next.` / `chat.` 一样）。**另外**：`www.chatshare.tv` 现在**没有 A 记录**，
   要么一起加上（橙云），要么把它从下面第 6 步的证书和 vhost 里去掉。
6. **签证书 + 装完整 vhost**（DNS 指过来之后才做得成）：
   ```bash
   ssh -i ~/.ssh/chatshare_deploy ubuntu@15.204.47.100
   sudo certbot certonly --webroot -w /var/www/html \
        -d chatshare.tv -d www.chatshare.tv --non-interactive
   # 然后把 443 那一段装上（80 段已经在了）
   sudo cp /opt/carpool/deploy/cutover/chatshare-tv.conf /etc/nginx/sites-enabled/chatshare-tv
   sudo nginx -t && sudo systemctl reload nginx
   ```
   **顺序不能反**：证书不存在时 443 段会让 `nginx -t` 直接失败，一次装上就是把
   一次部署变成一次故障。
6.5 **把免费车激活**——不然 **107 个免费乘客一个都进不去**。

   实测 2026-10-16：20 辆免费车里 3 辆 `active`（**都是空的**）、17 辆 `paused`，
   而**全部 107 个免费乘客都坐在那 17 辆上**。他们是当初从 V2 号池挪过来的，挪出来
   的时候在 V2 下线了。在暂停的车上点「进入聊天」，乘客看到的是一页说清楚的话
   （「这辆车的号暂时不可用，我们正在处理。**你的权益不受影响**，修好之后照常进来
   ——不用重新购买。」+ 一个请求号 + 两条出路），**不是坏页面**——门口这一层是对的，
   但这些人进不去。

   所以 **V2 停掉之后**（上面第 2 步）、走 Free 那一步之前，在后台把这 17 辆改成
   「在用」：`admin.set_account_state_on(conn, account_id, 'active', actor)`。
   **立刻生效、不用重启**——镜像每次取凭据都重新问一次登记表。

   **但先要它们的凭据是活的。** 2026-10-16 深夜实测过一次：`fleet_health` 把
   「在卖但页面渲染不出账号」的号单列出来（15 分钟前刚给 6 辆免费车换上新鲜凭据，
   它们是 `alive`）——**停用的号激活之后如果凭据是死的，乘客从「这辆车的号暂时
   不可用（一句人话 + 请求号）」变成「一个没有历史的空白 ChatGPT」**，后者更糟：
   前者是我们在处理，后者看起来像我们做坏了。所以顺序是
   **先 `fleet_health` 确认这辆是 `alive`，再改成「在用」**；死的那批要等重新收割
   （见下一条）。

   这些车的凭据是 **2026-10-15** 采的（每辆至少一份，库里查得到），能不能用要看那次
   采的会话还活着没有：先拿一辆走一遍；死的那些会把乘客挡在门口并落进 `/admin` 的
   待办，那就是「要重新采」的清单。

7. **走一遍**（这一步是切换的验收）：从 `https://chatshare.tv` 进 Free/Plus/Pro，
   各发一条消息看到回复；再从 `https://plus.chatshare.tv/c/<某条对话>` 确认
   **带路径跳到了 `chat.chatshare.tv` 的同一条对话**上。
8. **观察 48 小时**：`/admin/logs` 看失败请求，`/admin` 概览看订单，
   `journalctl -u carpool-backup` 看备份。
9. **7 天后**才停掉 198 上的 V2 容器（`docker compose down`，卷留着）。

**回退**：Cloudflare 把 `chatshare.tv` 改回 `154.44.1.123` → 198 上
`docker compose start site`。V2 的库在这 7 天里一个字节都没被改过，所以回退是完整的
——这也是为什么第 2 步是「停」而不是「迁」。代码层面的回退见上面「回退」一节。


部署前先只读检查迁移来源（正式生产升级来源为 schema 15）：

```sh
sqlite3 -readonly /path/to/carpool.db "SELECT version,name,checksum FROM schema_migrations WHERE version>=16 ORDER BY version;"
```

若目标库存在旧 `0016_review_quote_fencing.sql` ledger，立即停止并人工处理。
不得修改 checksum、重写 ledger 或关闭迁移校验。0001–0017 保持只读。
0018 的 profile 身份为 `(slot_id, profile_id)`；跨 VM 同名合法，同 VM 同名必须先处理。

```sh
sqlite3 -readonly /path/to/carpool.db "SELECT COUNT(*) FROM (SELECT slot_id,slot_webchat_id FROM accounts WHERE slot_webchat_id<>'' GROUP BY slot_id,slot_webchat_id HAVING COUNT(*)>1);"
```


## 2026-10-18 槽位控制台 v2 部署补充（优先于旧槽位步骤）

本批 schema 为 **19**。0019 是增量迁移，不自动映射，不删除 Free 的 direct 服务能力。
发布 carpool/mirror/worker 必须同一 immutable release set；本地实现阶段不执行生产动作。

1. 主 Agent 核对环境、备份数据库及版本清单，执行现有迁移入口至 0019；确认
   `slot_mapping_batches`、`slot_mapping_rows` 和 slot_jobs.host_job_id 已存在。
2. 停旧 worker timer，按 [RELEASE-SET.md](deploy/RELEASE-SET.md) 构建/部署 digest 固定的
   worker 容器，使用 bridge，不能使用 host network。配置五个 slot_routes 和只读成员元数据。
3. 按 [Linux Chrome README](../deploy/linux-chrome/README.md) 安装固定 Google Chrome、
   Xvfb/x11vnc/websockify/noVNC 1.6.0，安装五实例 systemd 模板及 host relay。各 VM
   API/CDP/VNC/WebSocket/SOCKS/display/profile 都独立，原始端口只监听回环。
4. nginx 转发 `/console/imports/` 到 carpool，保留精确 Origin、管理员会话和一次性 token
   校验。新标签关闭后 Chrome 保留到 15 分钟 TTL；不要公开 raw VNC/WebSocket/CDP。
5. `/console/fleet?view=vm` 刷新全部，检查五条快照与 egress/代理一致，缺 IP/时区则探活。
   确认后应用 9 个付费映射；Free 不映射。每行的旧/新值、错误、探活任务与撤销保留在面板。
6. 真实 noVNC 捕获 → 身份/套餐校验 → 确认提交 → mirror 三次完整回复 → 重启仍登录；
   同时确认新售走 eligible/get_on，direct 老号走 serviceable_on。没有真机证据不能报 LIVE。

每 300 秒同步，距成功同步满 900 秒 stale。八指标来自同一 SQLite 读快照：付费席位是
物理容量，**不是可售库存**；Free 载客统计 active/retained 席位。账号到期无上游证据时为“—”。
`/console/slots` 303 到 `/console/fleet?view=vm`，默认卡片，可切表格。

回滚：先逐行撤销需要恢复的映射（后续绑定或凭据已变则拒绝），停止新 runtime/worker，
保留 profile、批次与审计；只恢复兼容 schema 19 的 release manifest。不得自动 downgrade
或用迁移前备份覆盖新订单。首次邮箱缺历史证据的账号在成功验证后建立邮箱基线。


### 最终复审修复的操作变化（2026-10-18）

映射现在只保存待验证目标，相同绑定返回 unchanged；只有统一导入向导验证与 CAS 提交后成为 ready。
新售必须同时满足 ready、900 秒内快照、VM running、调度开启、实际 Chrome runtime 就绪及出口一致。
这些遥测条件不撤销已有 direct 席位的有效凭据。旧导入 CLI 拒绝直写；暂停账号经向导更新凭据后仍暂停。
旧档案排队导出会被 worker 标记 recovery_migration_required，恢复失败与当前凭据的服务资格分开。

出口同步只写观测和 drift；已有 egress/profile/binding 保持不变。批准换出口前，由运维在受控
chrome-routes.json 对应槽位填写 `approved_proxy_url`（私密，不进入页面），并核对 proxy_id/timezone。
管理员页面批准会测 runtime 和候选出口，再以快照 revision 做 CAS；候选出口 IP/时区必须与观测一致。
提交后路由、profile 和 binding 一起更新，并回到 unverified，需重新验证才能新售。
没有受控候选路由、探测证据或 revision 已变化时拒绝，不会用旧路由配新时区。

宿主制品和 schema 19 回滚的清单校验见 deploy/RELEASE-SET.md。本轮不执行真实环境变更。
