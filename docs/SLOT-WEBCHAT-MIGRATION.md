# 槽位化与 WebChat 迁移规格（SLOT-WEBCHAT-MIGRATION）

> 状态：2026-10-18 interview 定稿，交给实现 Agent。
> 范围：vm2api 的 4 台 Plus Pool + 1 台 Pro Dual、集中 WebChat 主机、carpool 槽位/凭据/档案、mirror 出口。
> 本文件是唯一口径；与 `docs/V3-IDENTITY.md` 的“一账号一 VM”冲突时，以本文件为准（用户已改为“多账号共享 VM/出口，但每号独立浏览器 profile”）。

---

## 0. 已定死的口径

1. **一个 Plus 槽位可以承载多个账号**，共享该 VM 和该 VM 的出口 IP；每个账号必须有**自己的浏览器 profile、cookie、device_id**，不允许 3–4 个号共用一个浏览器 profile。
2. **浏览器集中在一台 WebChat 主机**上运行，14 个独立 Camoufox profile；同一时间串行执行，内存按需占用。浏览器只负责登录、保活、会话导出；**乘客聊天仍走 mirror Gate**，不把乘客流量引入浏览器。
3. 每个 profile **绑定它所属 VM 的那条代理**；浏览器和 mirror 必须从同一个出口出去。4 台 Plus Pool 各一条认证 SOCKS5，出口地理均为美东（`America/New_York`）。
4. **每个号唯一 device_id**；屏幕/CPU/内存/WebGL/字体等可见指纹在同一 VM 的真实范围内做确定性差异，既共享 VM 物理事实，又不让同 VM 的 3–4 个号完全同指纹。
5. **IP 与时区不得冲突**：迁移后 Plus 号的档案时区统一为代理地理时区；mirror 的 `egress.exit_ip` 与实测出口一致；档案 `timezone` 与出口地理一致。
6. 浏览器可见的物理事实：
   - 网页**看不到** hostname、machine-id、MAC、SMBIOS、disk serial；这些值只作为 device_id/profile 种子的确定性输入。
   - 网页**能看到**的时区、语言、屏幕/视口、`hardwareConcurrency`、`deviceMemory`、平台、WebGL/字体、TLS/UA，由 profile 配置生成，并与代理地理一致。
7. **档位按上游实际值纠正**：逐个读取 `planType`；是 Plus 就改 `accounts.tier='plus'`、`purpose='paid'`；是 Free 就从 Plus Codex 池移除并标故障。
8. **f290762d（plus-07）暂只留 Codex**：不加入号池，除非之后拿到可用的 WebChat 登录。
9. **暂停号**：cold probe + 一次重导；`soft_limited`/`rate_limited` 保留暂停；真正不可用才删除。删除仅限我们号池（账号记录、凭据、席位绑定、会话），**不动上游 ChatGPT 账号**。
10. `2c84d245` 上有 2 个有效用户席位：**先把用户迁到有容量的在用 Plus 号**，再对该号做重查/删除。
11. 铺开顺序：先 `plus-01` 样板，验证通过后再批量其余 13 个。
12. 不做：把乘客流量放进浏览器；自动换出口/重启 VM；自动停售；删除上游账号；在仓库/日志/文档中写入任何代理密码、token、cookie、seat pass。

---

## 1. 当前事实（2026-10-18 只读盘点）

### 1.1 Codex 槽位与我们的号

| VM | Codex 槽位账号 | 对应我们的号（短 ID） | 我们的档位 |
|---|---|---|---|
| vm-plus-pool-1 | plus-01 | ce0373ce | plus |
| vm-plus-pool-1 | plus-02 | 798fce3f | **free（疑似错标）** |
| vm-plus-pool-1 | plus-03 | d42dccac | plus |
| vm-plus-pool-1 | plus-04 | d6450452 | plus |
| vm-plus-pool-2 | plus-05 | e5f5ae43 | **free（疑似错标）** |
| vm-plus-pool-2 | plus-06 | 40fd4a3c | **free（疑似错标）** |
| vm-plus-pool-2 | plus-07 | f290762d | 不在号池 |
| vm-plus-pool-2 | plus-08 | dcf69745 | plus |
| vm-plus-pool-3 | plus-09 | ad8c5ae9 | plus |
| vm-plus-pool-3 | plus-10 | dd4588db | plus |
| vm-plus-pool-3 | plus-11 | 34089f9c | plus |
| vm-plus-pool-4 | plus-12 | 536347c6 | plus |
| vm-plus-pool-4 | plus-13 | 3591e564 | **free（疑似错标）** |
| vm-plus-pool-4 | plus-14 | 31fa1869 | **free（疑似错标）** |
| vm-pro-dual | pro-01 | e27a3a25 | pro |

- 4 台 Plus Pool：Docker 运行时，**512MB 内存**，只跑 Codex kernel，无浏览器/WebChat。
- vm-pro-dual：4GB KVM，已有 WebChat/导出器；Pro 的镜像出口是 `socks5h://172.20.0.1:11180` → 本机 SSH SOCKS → Azure 东京 `20.222.9.235`。
- Plus Pool 每台一条**带认证的 SOCKS5**；vm2api 记录的时区均为 `America/New_York`（`timezone_source=proxy_geo`）。
- WebChat 的浏览器后端（`webchat-slot`）只接受**本机无认证 SOCKS**；因此每台 Plus VM 需要一个本地 proxy bridge（认证 SOCKS → 本机无认证 SOCKS）。
- 现有 `webchat-slot` 服务支持多 slot：每个 slot 有独立 `state/data/slots/<id>/profile`、cookies、proxy、expected_exit_ip；全局串行（`max_concurrency=1`）。当前生产只有 `free-test` 一个 slot，Pro 走 KVM 内的导出器。
- `webchat-slot` 当前没有 `POST /admin/slots/<id>/export`，而 `carpool/deploy/chatshare-slot-worker/worker.py` 依赖它；本工作必须补上或复用 Pro 导出器。
- Camoufox 版本支持 `fingerprint`、`fingerprint_preset`、`screen`、`window`、`locale`、`geoip`、`fonts`、`webgl_config` 等参数；可做 per-profile 可见指纹。
- `accounts.slot_id` 目前有**唯一索引**（一个号一个槽位）；多账号共享 VM 必须先改这个约束。

### 1.2 暂停号

- 27 个暂停号：9 Plus + 1 Pro + 17 Free；均无档案、无健康记录。
- 26 个没有 active/retained 席位、没有待支付占位。
- `2c84d245`（Plus，暂停）有 **2 个 active 席位**：entitlement `815bf87d…`（seat-2）与 `a766d838…`（seat-3），各自 `ent_seats=5`，到期时间分别约 2026-10-20 与 2026-10-31（以库为准）。
- 暂停号没有一个在 Codex 槽位里。

---

## 2. 目标架构

```
乘客浏览器
  → Cloudflare 灰云 → 跳板 nginx → OVH nginx → mirror-mvp (Gate)
  → 该号所属 VM 的 relay（socks5h://172.20.0.1:<port>）
  → VM 的认证 SOCKS5（共享出口）

WebChat 主机（集中）
  → webchat-slot 服务，14 个 slot（plus-01..plus-14）
  → 每个 slot 独立 Camoufox profile + cookies + 指纹种子
  → 每个 slot 的 proxy_url = 本机 proxy bridge（无认证）
  → proxy bridge → 对应 VM 的认证 SOCKS5（与 mirror 同一出口）
```

- WebChat 主机只做会话创建/保活/导出；不承载乘客流量。
- 4 条 proxy bridge，每台 Plus VM 一条；端口在主机回环，另用 `socat` 暴露到 `172.20.0.1:<relay>` 供 mirror 使用。
- 每个账号的 `accounts.slot_id` = VM id（可重复），`slot_webchat_id` = `plus-NN`（唯一）。
- `accounts.egress_id` = 该 VM 的 relay egress；同 VM 的 3–4 个号共享这条出口。
- mirror 的 `Gate` 使用该 egress；浏览器和 mirror 从同一条上游代理出去。
- 档案：
  - `device_id` = `sha256("chatshare-slot:" + vm_machine_fingerprint + ":" + account_id)` 的稳定前缀（UUID/hex 形状按上游 cookie 习惯）。
  - `timezone` = 代理地理（America/New_York）。
  - `locale` = `zh-CN`。
  - `screen/viewport/hardware_concurrency/device_memory/WebGL/fonts` 从 VM 物理参数（1366×768、2 vCPU、4GB）出发，按 account_id 确定性微调；同一 VM 内不重复。
  - `user_agent`/`fingerprint` 用 Camoufox 导出的真实值；TLS 用 `identity.fingerprint_of` 映射。
  - 档案生成后不漂移；出口变化只标 `egress_drift`。

---

## 3. 工作流 A：暂停号重查与删除

### A.1 cold probe（不激活、不进池）

新增 `carpool/tools/recheck_paused.py`（或 `carpool/carpool/account_check.py` + CLI）：

- 对每个 `status in ('paused','off')` 且无 active/retained 席位的号：
  1. 读最新凭据与 egress；用该号的 UA/指纹/代理构造一次性 Gate（复用 `mirror` 的 Gate 语义，不把它加进 Pool）。
  2. `GET /` 判页面是否带账号数据；`GET /backend-api/me` 判 200/401/403/5xx；`GET /cdn-cgi/trace` 取出口 IP。
  3. 若 `session_dead`/`anonymous_credential`：尝试一次重导（槽位号走 worker；非槽位号用现有凭据刷新/重新导入），再探一次。
  4. 判定：
     - `ok` / `soft_limited` / `rate_limited` / `upstream_error`：保留暂停，记录结果。
     - `session_dead` / `no_credential` / `unreachable`（代理层失败）/ `plan_mismatch` 且重导后仍失败：标记为可删除。
     - `cf_challenge`：保留暂停，记录“出口被挑战”，不删。
- 输出 JSON/表格：账号短 ID、档位、探活结果、重导结果、出口 IP、建议（keep/delete/move-users）。
- **dry-run 默认**；`--delete` 才执行删除；删除前打印精确清单并写审计。

### A.2 删除语义

- 只删我们号池：
  - 删除 `account_credentials`、`account_health`、`account_health_events`、槽位绑定；
  - 将 `accounts` 标记为 `status='deleted'` 并清空 `slot_id`/`slot_webchat*`/`codex_rt`/`client_profile`，保留最小 tombstone（`account_id`、`tier`、`created_at`、`deleted_at`），避免订单/审计出现悬空引用；
  - 如果确认没有任何订单/权益引用，才允许物理删除 `accounts` 行；有引用时用 tombstone。
  - 吊销该号上所有会话；释放任何残留绑定（应为 0）。
- 不调用上游任何删除接口。
- 每个删除写一行审计；整批写汇总审计。
- **2c84d245 例外**：先迁走 2 个用户，再重查；重查不可用才删。

### A.3 用户迁移

- 为 `2c84d245` 的 2 个 entitlement 选择有容量的在用 Plus 号（按 `allocate.seat_cap_on`/occupancy；没有容量时先扩容/腾位）。
- 用现有 `admin.move_account_on` 语义：放旧座 → 占新座 → 旧对话只读 → 新号对话可写 → 通知 mirror 释放旧座。
- 迁移前确认新号页面/API 正常；迁移后让两个用户各发一条真实消息验证。
- 迁移写审计；保留旧号暂停，等重查结果。

### A.4 验收

- 27 个暂停号逐个有结果；删除清单与保留清单可复核。
- 删除号无 active/retained 席位、无 pending hold、无凭据残留。
- `2c84d245` 的 2 个用户迁移后能正常聊天；旧号不再服务他们。
- 不触碰上游账号。

---

## 4. 工作流 B：槽位/WebChat 迁移

### B.0 档位核对

- 对 13 个已映射账号逐个用槽位代理请求上游 `accounts/check`（或页面 `planType`），读取真实 plan。
- `plus` → `accounts.tier='plus'`、`purpose='paid'`；`free` → 从 Plus Codex 池移除、标 `plan_mismatch`，不进入 WebChat 迁移。
- 结果写审计日志（只记账号与 plan，不记 token）。
- 5 个疑似错标号（798fce3f、e5f5ae43、40fd4a3c、3591e564、31fa1869）必须先过这一步。

### B.1 proxy bridge

- 在 WebChat 主机上为 4 台 Plus VM 各起一个 `proxy_bridge.py`：
  - 读取 vm2api 对应 VM 的认证 SOCKS5 配置（host/port/user/pass）；
  - 监听 `127.0.0.1:11081..11084`（端口可配）；
  - 无认证本地 SOCKS5，只转发到该上游；
  - 不记录上游地址/凭据。
- 用 `socat` 暴露到 `172.20.0.1:11181..11184`，供 mirror 容器使用。
- 每个 bridge 启动后探测 `https://api.ipify.org`，记录 exit_ip；必须与 vm2api 的代理地理一致（America/New_York）。
- systemd unit + 失败重启；端口冲突时显式报错。

### B.2 WebChat 主机与 slot

- 新增独立容器（建议 `chatshare-webchat`，`network_mode: host`，4GB/2CPU），使用现有 `webchat-slot` 镜像；不要复用 `free-test` 容器，避免互相影响。
- 14 个 slot：`plus-01`..`plus-14`，每个：
  - `proxy_url` = 对应 bridge 的 `socks5://127.0.0.1:<port>`；
  - `expected_exit_ip` = bridge 实测出口；
  - `models` 与现有 ChatGPT Web 模型一致；
  - `enabled=true`。
- 扩展 `webchat-slot`（或在其外层包装）：
  - `parse_slot` 接受 `fingerprint`/`screen`/`window`/`locale`/`device_seed` 等字段（如果不想改上游服务，可在创建 slot 前写入 `launch.json` 或使用 per-slot 环境变量）；
  - 每个 slot 的 `launch.json` 缓存一个由 `device_seed` 生成的 Camoufox 指纹；
  - 新增 `POST /admin/slots/<id>/export`，返回 `cookies`、`user_agent`、`screen`、`viewport`、`device_id`、`exit_ip`、`models`；不得返回 token 到日志。
- 每个 slot 的 `cookies.json` 从 carpool 最新凭据导入；导入后 `state=unverified`。
- `POST /admin/slots/<id>/probe`：验证代理出口、页面登录态、模型列表；返回 `ready` 或具体错误。
- 串行：全局 `max_concurrency=1` 保持；导出/探活/保活排队；不要求并发。

### B.3 样板 plus-01

1. 导入 `ce0373ce` 的最新 cookies 到 `plus-01` slot。
2. probe：出口 IP = vm-plus-pool-1 的代理出口；页面登录态正常。
3. export：拿到 cookies/UA/screen/device/exit_ip。
4. 写 carpool：
   - `slot_id='vm-plus-pool-1'`、`slot_webchat='http://127.0.0.1:<webchat_port>'`、`slot_webchat_id='plus-01'`；
   - `egress_id` = vm-plus-pool-1 的 relay egress；
   - 新凭据版本（ST/jar/UA）；
   - `client_profile` 用导出值 + VM seed；`serving_revision+1`。
5. mirror 重建 Gate（按 `(version, binding_version)`）；探活 + 真实发送 2–3 条。
6. 官方画像核对：UA/TLS 同族、device_id cookie/header 一致、timezone=America/New_York、exit_ip=代理出口、语言 zh-CN。
7. 通过后才进入 B.4。

### B.4 批量 13 个

- 按 VM 分组，先每台 VM 的第一个号，再其余。
- 每个号：导入 cookies → probe → export → 写 carpool（CAS：`(slot_id, serving_revision)`）→ mirror 探活 → 发送一条 → 记录结果。
- 失败不阻断其他号；失败号保留原凭据/出口，待人工处理。
- 每个号写审计；整批写汇总。

### B.5 回滚

- 单号回滚：恢复上一版 `account_credentials`、`egress_id`、`client_profile`、`slot_*`；`serving_revision+1`；mirror 按版本重建。
- WebChat slot 不删；保留 profile/cookies，便于再次导出。
- 回滚后必须真机发送一条验证。

### B.6 导出身份校验（Pro 事故教训，硬性）

2026-10-18 生产发现：Pro 号 `e27a3a25` 的 WebChat 浏览器实际已掉登录，槽位导出仍被接受，写入了 v5 凭据；之后所有请求以 **guest/Free** 身份出网：
`/backend-api/me` 返回 `ua-…`、email 为空；`/accounts/check` 返回 `plan_type=guest`、`display_name=Free`；历史会话 404。健康页最后一次检查在导出之前，之后没有复查，所以一直显示正常。Codex 侧仍显示 `plan_type=pro`，说明是 WebChat 会话失效，不是订阅本身消失。

因此，本工作所有导出必须满足：

1. `POST /admin/slots/<id>/export` 返回 `account_identity`（至少 `chatgpt_account_id`、`email`、`plan_type`），且必须与任务账号的登记身份匹配；缺失或不匹配 → 拒绝写入，不设 `ready`。
2. 导出后立即用该凭据走一次 `/backend-api/me` + `/accounts/check`：`email` 非空、`account_id` 匹配、`plan_type` 为 `plus`/`pro`（按账号档位）；否则回滚旧凭据并标 `session_dead`/`plan_mismatch`。
3. 导出成功写一行健康事件，并在 60 秒内触发一次正式健康检查；不能等下一个 2/6 小时周期。
4. Pro 迁移前先确认 WebChat 浏览器已重新登录；登不进去就不导出，保持旧凭据并报警。

这条同时关闭 review R09（导出缺少身份仍接受）在槽位迁移里的复发路径。

---

## 5. 数据模型与代码改动

### 5.1 迁移

> 迁移号以合并后的 v3 HEAD 为准；admin-v2 可能占用 `0016`，本工作用**下一个可用号**（预计 `0017_slot_webchat.sql`），不得复用。

- 删除 `accounts.slot_id` 的唯一索引 `idx_accounts_slot`。
- 新增唯一索引：`CREATE UNIQUE INDEX idx_accounts_slot_webchat ON accounts(slot_webchat_id) WHERE slot_webchat_id <> ''`。
- 保留 `slot_id` 作为 VM id（可重复）。
- 不新增 token/密码字段；代理凭据只在服务器配置，不进库、不进仓库。
- 如需记录 plan 核对结果，用审计事件，不加列（避免与 admin-v2 的 `plan_seen` 冲突）。

### 5.2 carpool

- `carpool/carpool/slots.py`：允许多个账号同 `slot_id`；`set_slot_on` 校验 `slot_webchat_id` 唯一；`ensure_relay_egress_on` 支持每 VM 一条 relay。
- `carpool/deploy/chatshare-slot-worker/worker.py`：`relay_socks` 映射支持 `{slot_webchat_id: relay}`（已有），补 per-VM 映射；导出后 profile 时区取 egress 时区（America/New_York）。
- 新增 `carpool/tools/slot_webchat_migrate.py`：样板/批量导入、probe、export、写库、回滚；默认 dry-run。
- 新增 `carpool/tools/recheck_paused.py`：见工作流 A。
- `carpool/carpool/identity.py`：新增 slot profile 生成函数，接受 VM 物理指纹 + account_id + proxy timezone，输出唯一 device_id 与可见差异；保留现有 `slot_profile` 兼容。
- 测试：槽位唯一约束、同 VM 多账号、代理出口/时区一致、device_id 唯一且稳定、tier 纠正、暂停删除 dry-run/实删、用户迁移。

### 5.3 mirror

- 不需要新代码；只要 egress/凭据正确。验证 `Gate` 使用新 relay 出口、`oai-did` cookie 覆盖、`serving_revision` 重建。
- 健康页新增 `identity_mismatch`/`plan_mismatch` 的展示由 admin-v2 负责；本工作提供数据。

### 5.4 服务器侧（不进仓库）

- `deploy/slot-webchat/` 放 systemd unit、proxy bridge 启动脚本、webchat 容器 compose、slot 初始化脚本（从环境/文件读代理凭据，不写入仓库）。
- 所有密码只从 `/opt/.../secrets` 读取，权限 0600；脚本不打印。
- 不在本工作里改 vm2api 的 Codex 账号/凭据；只读其配置做映射。

---

## 6. 验收

1. **映射**：14 个 Codex 槽位与 13 个在用号 + f290762d 的映射表可复现；13 个号全部有 `slot_webchat_id`；f290762d 不在号池。
2. **档位**：5 个疑似错标号按上游 plan 纠正；若为 Free，已从 Plus 池移除。
3. **样板 plus-01**：
   - WebChat probe：页面登录、出口 IP 与 vm2api 代理地理一致；
   - mirror 探活：页面/API 正常；
   - 同一会话连发 3 条，全部有回复、无 403、停止按钮消失；
   - 官方画像：UA/TLS 同族、device_id 一致、timezone=America/New_York、exit_ip 与档案一致、locale=zh-CN。
4. **批量**：其余 13 个号每个至少一条真实发送成功；失败号有明确原因且未破坏原凭据。
5. **暂停号**：27 个逐个结果；删除清单无席位/无凭据残留；`2c84d245` 的 2 个用户迁移后正常聊天。
6. **约束**：同 VM 多账号共享出口；每号独立 profile/device_id；无 3–4 个号共用同一浏览器 profile。
7. **安全**：仓库/日志/报告无代理密码、token、cookie、seat pass；删除只影响号池，不动上游。
8. **回归**：carpool/mirror 全量测试全绿；现有用户路径不受影响。

---

## 7. 铺开顺序

1. 档位核对 + 暂停号重查（可与 B 并行；删除在用户迁移后）。
2. proxy bridge + WebChat 主机 + 14 个 slot（先建不启用）。
3. plus-01 样板（B.3）→ 验收。
4. 其余 13 个（B.4），按 VM 分组。
5. 健康观察 24h；再决定是否把暂停号中的可用 Plus 加入新槽位。

---

## 8. 给实现 Agent 的约束

- 新 worktree，不改主工作区；主 Agent 合并/部署。
- 允许读写、跑测试、只读 SSH 看 vm2api/生产日志；**不允许删除文件**、不允许部署、不允许改 DNS/防火墙、不允许打印凭据。
- 迁移脚本默认 dry-run；任何写操作必须 `--apply` 且打印精确清单。
- 不修改 vm2api 的 Codex 账号/凭据；WebChat/profile 的改动只写服务器脚本与仓库工具。
- 报告：逐项需求 → 文件 → 测试名 → 证据；未完成项与阻塞点；部署顺序与回滚。
