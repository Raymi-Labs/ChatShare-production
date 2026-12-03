# 管理后台上线加固清单

适用对象：业务服务器 `/opt/chat-mirror`（容器 `chat-mirror` 读 `/opt/chat-mirror/.env`）。
本文只讲**配置**；代码侧已经到位的部分见文末第 8 节。

## 为什么必须做

后台入口此前只有一道口令，且那条口令在 `/root/.chatshare-ops/CREDENTIALS.md` §4 等多处
明文出现过 —— 见过它的任何一台机器、任何一份备份都等于持有后台。加固要解决的不是
「口令够不够复杂」，而是**把后台从「知道口令就能进」改成「知道口令 + 从正确的网络位置
才能进」**，并且让扫到入口的自动化流量在口令比对之前就被挡掉。

按顺序执行，每一步都带验证。任何一步验证不过就停下，不要继续往下配。

---

## 0. 改前必读

- **先给自己留门。** 第 2 步之后，只有白名单里的 IP 能看到 `/admin/*`。动手前先确认
  自己的当前出口 IP 已经写进白名单，并保持一个已登录的 SSH 会话不要断。
- **不要 `env | grep`、不要把 `.env` 贴进聊天窗口或工单。** 本文所有命令都只读状态、
  不打印值。
- 验证用的 `curl` 如果从工作站发出，源地址就是工作站的出口 IP —— 要验证「白名单外被
  拒」，得换一条出口（手机热点、另一台 VPS，或在线 HTTP 状态检查服务）。

第 0 步，记录现状（回滚时要靠它）：

```bash
ssh root@198.12.92.210
cd /opt/chat-mirror
cp .env .env.bak-$(date -u +%Y%m%dT%H%M%SZ)
grep -c . .env                       # 只数行数，不看内容
docker logs chat-mirror 2>&1 | grep -E "ADMIN_IP_WHITELIST|USER_TRUSTED_PROXIES|ADMIN_TRUST_PROXY"
```

最后一条应能看到当前的三项状态（这是应用启动时打的，只含规则条数与开关，不含密钥）。

---

## 1. 轮换 `ADMIN_PASSWORD`

历史口令已经不可信，无论它多复杂。轮换是本次加固里唯一「不轮换就等于没做」的一步。

```bash
cd /opt/chat-mirror
NEW_ADMIN_PASSWORD=$(openssl rand -base64 24)
grep -q '^ADMIN_PASSWORD=' .env \
  && sed -i "s|^ADMIN_PASSWORD=.*|ADMIN_PASSWORD=${NEW_ADMIN_PASSWORD}|" .env \
  || printf 'ADMIN_PASSWORD=%s\n' "${NEW_ADMIN_PASSWORD}" >> .env
unset NEW_ADMIN_PASSWORD
```

把新口令存进密码管理器，然后：

```bash
grep -c '^ADMIN_PASSWORD=' .env      # 期望 1（多份定义会让取值取决于顺序）
AUTHORIZATION=$(grep '^AUTHORIZATION=' .env | cut -d= -f2-)
test "$AUTHORIZATION" != "$(grep '^ADMIN_PASSWORD=' .env | cut -d= -f2-)" \
  && echo "OK: 与 AUTHORIZATION 不同" || echo "STOP: 与 AUTHORIZATION 相同"
```

**验证**：重启后日志里不应再出现 `ADMIN_PASSWORD is identical to one of AUTHORIZATION
entries`。用新口令登录一次后台，再用旧口令登一次 —— 旧的必须失败。

---

## 2. 配置 `ADMIN_IP_WHITELIST`

格式：逗号分隔，支持单 IP / CIDR / IPv6。空 = 不启用白名单（保持加固前的行为）。

**顺序不要颠倒**：先填一个明显不对的名单 + 开 dryrun 证明链路，再填真名单，最后关 dryrun。

### 2a. 先证明「白名单比的是谁」

填一个**故意不会命中**的名单，并打开只观察模式：

```bash
cd /opt/chat-mirror
grep -q '^ADMIN_IP_WHITELIST=' .env \
  && sed -i 's|^ADMIN_IP_WHITELIST=.*|ADMIN_IP_WHITELIST=192.0.2.1|' .env \
  || printf 'ADMIN_IP_WHITELIST=192.0.2.1\n' >> .env      # 192.0.2.0/24 是 TEST-NET-1，不可能命中
grep -q '^ADMIN_IP_WHITELIST_DRYRUN=' .env \
  && sed -i 's|^ADMIN_IP_WHITELIST_DRYRUN=.*|ADMIN_IP_WHITELIST_DRYRUN=true|' .env \
  || printf 'ADMIN_IP_WHITELIST_DRYRUN=true\n' >> .env
```

重启（第 5 节）之后，**从你自己的电脑**访问一次后台登录页：

```bash
curl -s -o /dev/null -w '%{http_code}\n' https://chatshare.tv/admin/login   # 期望 200（dryrun 不拦）
```

然后在服务器上看它认为你是谁：

```bash
docker logs chat-mirror 2>&1 | grep admin-ipwl | tail -5
# 期望：DRYRUN: would deny <你的真实出口 IP> (peer=64.83.9.190) — not blocking, DRYRUN is on
```

**括号里的 `<你的真实出口 IP>` 就是要写进白名单的值。** 如果它等于
`64.83.9.190`（转发层），说明 `USER_TRUSTED_PROXIES` 没生效 —— 回到第 3 节，
**不要**继续往下配。

### 2b. 写正式名单

```bash
cd /opt/chat-mirror
NEW_RULES='1.2.3.4'                 # 把 2a 里读到的那一个（或几个）填进来，逗号分隔
sed -i "s|^ADMIN_IP_WHITELIST=.*|ADMIN_IP_WHITELIST=${NEW_RULES}|" .env
grep '^ADMIN_IP_WHITELIST=' .env     # 确认规则条数正确
```

**不要**为了省事写 `0.0.0.0/0` —— 那等于没配，只是把风险藏起来。

**更不要**把下面这几个写进去，它们看起来像「本机」，实际是**公网可打到的**：

| 别写 | 为什么 |
|---|---|
| `127.0.0.1` / `::1` | 本机 nginx 反代到同一个容器时容器看到的对端 |
| `172.20.0.1` | 同上，docker 网桥网关。`connector_openai_deep_research.chatshare.tv`（Cloudflare 后的公网域名）的 `location /` 直接反代到本容器，任何路径都进得来 —— 写进去等于给全部公网来源开一条「看起来像本机」的后门 |
| 转发层 `64.83.9.190` | 那不是客户端。写进去 = 所有人共享一个判定，白名单形同虚设 |

### 2c. 确认 dryrun 下自己命中，再关掉

把 `ADMIN_IP_WHITELIST_DRYRUN` 改回 `false`，重启，然后**先用 curl 自证**再开浏览器：

```bash
curl -s -o /dev/null -w '%{http_code}\n' https://chatshare.tv/admin/login   # 期望 200
```

**验证**（重启之后，见第 6 节）：白名单内的 IP 能打开登录页；白名单外的 IP 对
`/admin/*` 的任何路径都得到 403。

---

## 3. 确认 `USER_TRUSTED_PROXIES`

白名单比对的是**真实客户端 IP**，而它是与用户侧限流共用同一套解析算出来的：只有当
TCP 对端本身出现在 `USER_TRUSTED_PROXIES` 里时，才逐跳剥离 `X-Forwarded-For`。

本部署的链路是「客户端 → 转发层 nginx `64.83.9.190`（`X-Forwarded-For $remote_addr`，
覆盖语义）→ 业务服务器」，所以：

```bash
cd /opt/chat-mirror
grep '^USER_TRUSTED_PROXIES=' .env
```

**期望**：`USER_TRUSTED_PROXIES=64.83.9.190`。缺了它，白名单比对的会是转发层的出口
IP —— 表现是「白名单只对转发层生效」，即所有人要么全进要么全被拒。

**验证**：重启后从工作站访问一次后台，`docker logs chat-mirror 2>&1 | grep admin-ipwl`
里应能看到后台打出的真实客户端 IP（不是 `64.83.9.190`）。若打出来是转发层的 IP，说明
这一项没生效，**先把白名单里的 IP 放宽再修**，否则你会把自己关在外面。

（这一条以前只写了「应该能看到」，而当时的代码只在**拒绝**时才打 IP —— 放行的请求不
留痕迹，等于没法验证。现在 dryrun 模式会把放行与拒绝两种判定都打出来。）

---

## 4. 启用 Turnstile（可选，推荐）

复用注册页那两个 key，不需要新变量。启用后 `/admin/login` 的口令比对之前多一道人机
校验 —— 对扫到入口的自动化流量来说，这道校验比口令本身更难绕过。

```bash
cd /opt/chat-mirror
grep -E '^TURNSTILE_(SITE|SECRET)_KEY=' .env
```

两个都非空即为启用；任一为空则后台与注册页都跳过校验（等于回到加固前的行为）。

**为什么不配置也安全**：降级方向是「未配置就跳过」而不是「未配置就拒绝」。把自己锁
在门外是事故，少一道校验只是回到加固前。

**验证**：打开后台登录页，应看到 Turnstile 组件；不点它直接提交，应得到「请完成人机
验证」。用注册页那两个官方测试 key（`1x...` 开头）可以在不接真实 widget 的情况下走通
全流程。

**注意**：siteverify 网络不可达时是 fail-open（放行）。这是有意的 —— Turnstile 挂在
Cloudflare 上，它抖一下不该让所有人都进不了后台。

---

## 5. 让配置生效

```bash
cd /opt/chat-mirror
docker compose -f compose.deploy.yml up -d
sleep 20
docker logs --tail 60 chat-mirror 2>&1 | grep -E "ADMIN_IP_WHITELIST|USER_TRUSTED_PROXIES|ADMIN_TRUSTED_PROXY|Admin backend"
```

日志里要确认三件事：

1. `ADMIN_IP_WHITELIST: N rule(s)` —— N 与第 2 步写入的条数一致；
2. `USER_TRUSTED_PROXIES: 1 rule(s)` —— 不是 `(none, XFF ignored)`；
3. **不应**出现 `ADMIN_TRUST_PROXY is obsolete`。若出现，说明 `.env` 里还留着这个废弃
   开关，把它删掉（它已经不起作用，留着只会误导下一个人）。

---

## 6. 验证清单（逐条打勾）

在**白名单内**的机器上：

```bash
curl -s -o /dev/null -w '%{http_code}\n' https://chatshare.tv/admin/login   # 期望 200
```

在**白名单外**的机器上（手机热点 / 另一台 VPS）：

```bash
curl -s -o /dev/null -w '%{http_code}\n' https://chatshare.tv/admin/login   # 期望 403
curl -s -o /dev/null -w '%{http_code}\n' https://chatshare.tv/admin/orders  # 期望 403
curl -s -o /dev/null -w '%{http_code}\n' https://chatshare.tv/admin/routing/data  # 期望 403
```

伪造 `X-Forwarded-For` **不能**改变结果（这是本次改动修掉的那个洞）：

```bash
curl -s -o /dev/null -w '%{http_code}\n' \
  -H 'X-Forwarded-For: <白名单内的某个 IP>' \
  https://chatshare.tv/admin/login                                          # 期望 403
```

再确认那条「看起来像本机」的旁路也被关上了（`172.20.0.1` 不在白名单里）：

```bash
curl -s -o /dev/null -w '%{http_code}\n' \
  https://connector_openai_deep_research.chatshare.tv/admin/login            # 期望 403
```

最后用新口令在白名单内登录一次后台，确认登得进、进得去 `/admin/orders`。

---

## 7. 回滚

配置错了都能两分钟内退回来，因为后台的降级方向全都指向「不锁人」：

| 症状 | 动作 |
|---|---|
| 自己被 403 关在门外 | **最快**：`docker exec chat-mirror touch /tmp/admin-ipwl-bypass` → 立刻解封，不需要重启、不需要后台；进去后把正确的 IP 加进 `.env`，再 `docker exec chat-mirror rm -f /tmp/admin-ipwl-bypass` 重新武装。想彻底关掉白名单就清空 `.env` 里的 `ADMIN_IP_WHITELIST=` → 重启 |
| 想先看看会不会被拒 | `.env` 里 `ADMIN_IP_WHITELIST_DRYRUN=true` → 重启（判定照做、一律放行、留日志） |
| 白名单看起来永不命中 | 检查 `USER_TRUSTED_PROXIES` 是否含转发层出口 IP |
| 登录页不出现人机校验 | 确认两个 `TURNSTILE_*_KEY` 都非空 |
| 登录页出现人机校验但过不去 | 两个 key 清空 → 重启（跳过校验） |
| 完全乱套 | `cp .env.bak-<时间戳> .env` → 重启（旁路文件是 /tmp 里的，重启后自动消失） |

重新启动：`docker compose -f compose.deploy.yml up -d`

**解封路径为什么不依赖后台**：后台打不开的时候，「登录后台去点一个开关」这条路径本身
就是断的。所以解封只有两条，都在服务器侧：`docker exec` 建一个文件（即时），或者清空
环境变量后重启（两分钟）。旁路文件故意放在容器的 `/tmp` 下 —— 重启即失效，不会变成
一个谁留下的、谁都不记得的后门；生效期间每次请求都打一条 WARNING。

---

## 8. 代码侧已经做完的部分（本清单之外，无需操作）

| 能力 | 位置 | 未配置时的行为 |
|---|---|---|
| 后台 IP 白名单 | `gateway/admin.py` → `_is_ip_whitelisted` | 白名单为空 = 全放行（与加固前完全一致） |
| 白名单只观察模式 | `gateway/admin.py` → `require_ip_whitelist` + `ADMIN_IP_WHITELIST_DRYRUN` | 默认 false = 正常拦截；开了就只记日志不拦 |
| 白名单紧急旁路 | `gateway/admin.py` → `_whitelist_bypassed` + `ADMIN_IP_WHITELIST_BYPASS_FILE` | 文件不存在 = 正常拦截；存在 = 整个白名单失效并打 WARNING |
| 真实客户端 IP | `utils/client_ip.py` | `USER_TRUSTED_PROXIES` 为空 = 只认 TCP 对端，谁的 XFF 都不信 |
| 后台 Turnstile | `utils/turnstile.py` + `templates/admin_login.html` | 两个 key 任一为空 = 跳过校验 |
| 回归测试 | `tests/test_admin_hardening.py` | 29 条，覆盖向后兼容、伪造 XFF、多级反代、fail-open、dryrun、旁路文件、网桥网关 |

两处行为变化需要知道：

- **`ADMIN_TRUST_PROXY` 已废弃**。以前它开着时后台取 `X-Forwarded-For` 的**最左段**，
  而那一段是客户端可写的 —— 任何人自带一个白名单内的 IP 就能穿过白名单。现在后台与
  用户侧限流共用 `USER_TRUSTED_PROXIES` 那一套（从右往左剥可信跳）。留着旧开关只会
  在启动日志里留一条警告，不再影响判定。
- **口令与人机校验的顺序**：人机校验在口令比对之前。校验不通过时**不**记入口令失败桶
  —— 口令根本没被比对过，记上去只会让一个被 Turnstile 挡住的真人把自己锁死。
- **白名单有三条 fail-open 路径**（白名单为空、旁路文件存在、dryrun 开着）。这是刻意的：
  白名单要挡的是「知道口令的陌生人」，而把自己的运维关在门外是更确定的事故。三条路径
  里的后两条都会在日志里留痕，不存在「静默失效」。
