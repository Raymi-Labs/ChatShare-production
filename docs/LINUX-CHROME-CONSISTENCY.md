# Linux 真实 Chrome 一致性与管理员导入工作流（LINUX-CHROME-CONSISTENCY）

> 2026-10-18 槽位控制台 v2 更新：以本轮实现交付及 `deploy/linux-chrome/README.md` 为准。
> 仅映射 9 个付费号，Free 保留 direct 老号服务、不提供导入；车队合并 VM/账号双视图、
> 默认卡片，旧 slots 路由 303；5 分钟同步、15 分钟 stale；noVNC 新标签，15 分钟 TTL；
> OVH 宿主每 VM 独立 runtime，worker 使用 bridge + 私有 host relay。下文旧口径如有冲突，
> 以上述更新为准。实现未在本轮部署。

> 状态：2026-10-18 interview 定稿。取代 `REAL-CHROME-PROFILE.md` 的旧方向。
> 目标：**所有号都在一套自洽的 Linux Chrome 环境里创建会话；继续使用现有 Azure 代理 IP，不允许直连；管理员通过统一向导完成导入/更新。**

---

## 0. 已定口径

1. **设备类型：一致的 Linux。** 使用 Linux 上的真实 Google Chrome，固定大版本；不伪装 Windows/Mac。
2. **Chrome 只做登录/保活/导出 ST；乘客发送仍由 mirror 完成。**
3. **出口保持现有 Azure 代理/IP，不换出口、不改代理。**
4. **所有号（包括 Free）必须绑定槽位；槽位自带 Azure 代理，不允许 direct/直连。**
5. **选槽位 = 选代理 = 选时区 = 选 Chrome VM。** 管理员不单独选代理；系统按槽位解析时区并路由。
6. **统一导入向导：** 已有账号和新账号走同一个向导；只有最后一步“更新/创建”不同。
7. 向导里只选 **tier（free/plus/pro）+ 槽位**；不手动选“用途”。`accounts.purpose` 由 tier 推导（free/paid）；独享/3 人/5 人属于车型/席位，仍由分配算法决定。
8. **13 个当前 direct 的在用号按 Codex 槽位映射自动绑定**，管理员在确认页看到映射后一键确认；没有映射就阻塞，不允许直连导入。
9. 对现有 egress 做一次**只读探测**，补齐 `exit_ip/timezone`；不改代理、不改 IP。时为空的槽位拒绝打开 Chrome。
10. 一个账号一个 Chrome profile；profile 持久化；同 VM 多 profile 共享 OS/字体/GPU，但 cookie/device/登录态独立；串行执行。
11. Chrome 大版本必须与 mirror 的 curl_cffi `impersonate` 一致；不能对应就拒绝导入。
12. 会话必须验证：`/me` email 非空、account id 匹配、`/accounts/check` plan 与 tier 一致；guest/Free 一律拒绝。
13. 刷新后的 cookie 必须走 review2fix 的 checkpoint 持久化；mirror 重启不能回 guest。
14. 手动粘贴 ST/jar 保留为兜底，但必须走同一套校验，且同样要求已绑定槽位。

---

## 0.1 官方实际看到什么（能力边界）

| 层 | 官方看到 | 来源 |
|---|---|---|
| Cookie / ST / `oai-did` | 真实 Linux Chrome 登录态 | Chrome VM 捕获 |
| UA / client hints / platform / 语言 | Linux Chrome（固定大版本） | 导入 profile |
| 请求体 timezone / screen / CPU | 导入 profile | 导入 profile |
| TLS 指纹 | curl_cffi 对同一 Chrome 大版本的模仿 | mirror |
| TCP/IP 栈 | 出口代理/VM 的 Linux 栈 | Azure 代理 |
| 源 IP | 现有 Azure 代理 IP | 槽位 |
| 账号/套餐 | ST 对应账号的真实 plan | 上游 |

- 应用层身份与 Linux Chrome 一致；传输层 TLS 是模仿、TCP 是代理的 Linux 栈。
- 不再出现“Windows UA 从 Linux 发出”的跨层矛盾。
- **残余风险：** curl_cffi 不是 Chrome 进程的真实握手；`cf_clearance` 可能绑定 JA3/JA4 + HTTP2 SETTINGS。若要求 TLS 也完全真实，只能让 Chrome 发所有请求；本规格不做。

---

## 0.2 槽位/VM 可观测性（管理员页新增）

当前后台只看得到 `slot_id` 这个名字，选槽位是盲选。需要把 vm2api 的必要信息同步进后台：

### 展示范围（只选这些）

- **VM + 代理/出口**
  - VM：id、name、status（running/paused/stopped）、schedulable、`schedule_disabled_reason`、region、timezone、`timezone_source`、locale、platform/family、runtime type。
  - 代理：proxy id、host:port、scheme、exit IP、出口时区。**永不显示用户名/密码。**
- **池成员/容量/调度**
  - VM 的 account-pool 成员（如 plus-01…）、每个成员的 concurrency/weight；
  - 当前 carpool 映射到该槽位的账号（短 ID/档位）；
  - `maxConcurrency`、`weight`、当前 inflight、池成员数/可用容量；
  - `schedulable`/暂停原因/最近一次同步错误。

**不展示**：Codex email/plan/5h-7d 用量、machine-id/MAC/SMBIOS/disk serial 等机器指纹、完整任务历史。需要时去 vm2api 面板或任务中心查。

### 展示位置

1. **车队表列**：槽位/VM 状态、出口 IP/时区、当前账号数/容量、调度状态、最近错误。
2. **账号详情卡**：VM 状态、proxy host:port/exit IP/timezone、同槽位的其他 carpool 账号、pool 成员、并发/权重/容量、最近同步时间；「刷新同步」「现在探活」。
3. **独立 `/console/slots` 页面**：全部槽位/VM 列表，支持按状态/时区/tier/可用性筛选；点开看池成员、映射账号、调度参数、最近错误。
4. **统一导入向导的槽位选择器**：卡片式完整信息，至少包含：
   - 槽位名/VM 名/状态；
   - 出口 IP/时区/代理 host:port；
   - 池成员数、已映射 carpool 账号数、容量/并发/权重；
   - schedulable/暂停原因/最近错误；
   - 按 tier/时区/可用性过滤；不可用槽位置灰并说明原因。

### 数据来源与刷新

- carpool 容器**不能直连 vm2api 面板**（只绑宿主回环）；由宿主侧 slot worker 定期拉取 `fleet-status`/VM 元数据，写入 `slot_snapshots` 表。
- 后台只读快照；显示 `last_synced_at`，超过 3 个周期标 stale。
- 「刷新同步」入 `slot.sync` 任务；「现在探活」入 `slot.probe` 任务；两者都写审计。
- 不提供启停/重置 VM；这些仍在 vm2api 面板做。

### 验收

- 车队表/账号详情/槽位页/向导选择器都能看到上述字段；代理密码不出现。
- 导入向导选槽位时，能看到状态/时区/出口/池成员/容量/最近错误，并能按 tier/时区过滤。
- 刷新同步/探活触发任务并更新快照；stale 可见。
- 快照同步失败时页面显示失败原因，不把旧数据当最新。

---

## 1. 目标架构

```
账号 → 槽位（含 Azure 代理/出口 IP/时区）
     → 管理员页统一向导
     → 按槽位时区路由到对应 Linux Chrome VM
     → 该账号的独立 Chrome profile + 本地 proxy bridge
     → 登录/捕获/验证

乘客 → mirror（Linux 容器）
     → 同一槽位的同一 Azure 代理
     → 官方
```

- Plus/Free 的 A 制槽位按代理时区分组（现有映射为美东）；Pro 为东京；具体以探测到的时区为准。
- 一台 Linux Chrome VM 可承载多个 profile；每个 profile 使用它所属槽位的代理。
- 串行：同一时间一个 Chrome 操作；profile 可持久保存。
- 现有 13 个 direct 号先自动绑定到对应 Plus 槽位，再进入向导；Pro 已有东京槽位。

---

## 2. 统一导入向导

入口：

- `/console/fleet` 的「导入账号」；
- 已有账号详情页的「重新导入 / 打开 Chrome」也进入同一个向导，目标预选为该账号。

### 2.1 步骤

1. **选择目标**
   - 已有账号：搜索/选择账号；显示当前 tier、槽位、egress、最近验证结果。
   - 新账号：新建；尚未有账号行。
2. **选择/确认 tier + 槽位**
   - 新账号：必须选 tier（free/plus/pro）和槽位；槽位选择器使用 §0.2 的卡片，显示 VM 状态、出口 IP/时区、池成员/容量、调度状态、最近错误；槽位里包含 Azure 代理，界面只显示槽位名/出口 IP/时区，不显示代理凭据。
   - 已有账号：显示当前 tier/槽位；若 `direct`/无槽位，系统按 Codex 映射给出建议槽位，管理员确认；不允许“继续直连”。
   - 若槽位 `timezone/exit_ip` 为空：提示先做只读探测，探测失败则阻塞。
   - 不显示、不选择“用途”；`purpose` 由 tier 推导。
3. **打开 Chrome**
   - 系统按槽位时区选择对应 Linux Chrome VM 和该账号的 profile；
   - 页内嵌 noVNC 打开 Chrome；
   - 管理员用该账号登录，确认页面显示 Plus/Pro/Free。
4. **捕获**
   - 点「验证并导入」；VM 内 capture agent 读取当前 profile 的 cookie（含 HttpOnly ST）、UA、platform、timezone、device、screen；
   - 不手工复制 ST。
5. **验证**
   - 用该槽位 egress 构造一次性 Gate；
   - `/backend-api/me`：email 非空、account id 非空；
   - `/accounts/check`：plan 与所选 tier 一致；
   - `/conversations?limit=1`：不得 401/403；
   - `oai-did` 与 device 一致；UA 是 Linux Chrome 且大版本与 impersonate 对应；timezone 与槽位出口地理一致；
   - guest/Free、缺字段、版本不对应、时区冲突（未 override）→ 拒绝。
6. **更新或创建**
   - 已有账号：写新 `account_credentials` 版本、`client_profile`、`serving_revision+1`、槽位/egress 确认；审计。
   - 新账号：显示自动识别的 account_id/email/plan/设备摘要/出口；管理员确认后创建账号 + 凭据 + 槽位绑定 + 审计；`purpose` 由 tier 推导。
   - 失败：已有账号保留旧版本；新账号不留半成品。

### 2.2 手动粘贴兜底

- 同一向导里提供「手动粘贴 ST/jar」；
- 必须已绑定槽位；
- 走与捕获完全相同的验证；
- 不产生第二套数据结构。

### 2.3 批量

- JSON 数组：`account_id`（或新号标记）、tier、slot、bundle（可选；没有则需逐个捕获）；
- 先出预览：账号/档位/槽位/出口 IP/时区/ST 是否存在/验证状态；
- 逐项验证，失败不阻断；确认后写；
- 不允许绕过槽位和校验。

---

## 3. noVNC 与捕获安全

- noVNC 只通过管理员会话访问，不暴露公网端口；每个链接绑定 `admin_id + account_id + 一次性 token + 过期时间`。
- 未登录、非管理员、token 过期/重放一律拒绝；访问/捕获写审计。
- 同一 profile 同一时间只允许一个管理员会话；捕获时禁止并发操作。
- capture agent 只读取当前 profile 的 cookie/设备信息；不打印、不写日志；凭据只走内部受保护通道。
- Chrome profile 目录按账号隔离；VNC 不能跨 profile 访问。
- 凭据永不回显；审计只记设备摘要/版本/槽位/操作者/时间。

---

## 4. mirror 与数据

- 导入的真实 Linux Chrome `client_profile` 优先于虚拟 profile；不再生成虚拟值覆盖。
- `impersonate` 必须等于导入 UA 的 Chrome 大版本；不能对应就拒绝。
- 会话创建与 mirror 发送使用同一槽位 egress；导入后不切换代理。
- cookie checkpoint 复用 review2fix；重启恢复同一 `(account_id, version)`。
- 健康检查用 `/me` email + account id + plan，不再只看页面 signed_in。
- 同一槽位多账号：每号独立 profile/device/cookie；共享的是 VM/OS/代理，不共享登录态。
- 新增 `slot_snapshots` 快照表（VM/代理/池成员/容量/调度/最近错误/last_synced_at），由宿主 slot worker 定期同步；后台只读快照，刷新/探活入任务。

---

## 5. 验收标准

1. **已有 direct 号样板**：
   - 自动绑定到映射槽位；管理员确认；
   - 页内嵌 Chrome 登录，捕获；
   - 验证显示 email/plan/UA(Linux Chrome)/timezone/device/出口 IP；
   - 启用后 mirror 连发 3 条，全部有回复、无 403、停止按钮消失；
   - 官方视角：Linux Chrome 应用层身份、同一槽位 Azure IP、时区一致；无 direct。
2. **新账号**：
   - 选 tier + 槽位 → 登录 → 自动识别 account_id/email/plan → 确认创建；
   - `purpose` 自动为 free/paid；独享/3/5 人仍由分配算法决定；
   - 创建后 mirror 正常发送。
3. **Free 号**：同样绑定槽位，不允许 direct；可捕获/验证/发送。
4. **手动粘贴**：有效 bundle 通过；guest/plan/device/timezone 不一致拒绝；无槽位拒绝。
5. **noVNC**：非管理员/过期/重放 token 拒绝；同一 profile 并发拒绝；审计完整。
6. **一致性**：Chrome 导出与 mirror 发送使用同一槽位/IP/时区；UA 大版本与 impersonate 一致；无 Windows/Mac 残留值。
7. **重启持久**：mirror 重启后仍是登录态；不回 guest。
8. **隔离/批量**：两个账号 profile 隔离；14 个号逐个导入；失败不阻断。
9. **回归**：全量 carpool + mirror 测试绿；修复当前 4 个 console 测试失败。
10. **槽位可观测性**：车队表/账号详情卡/独立槽位页/导入向导选择器都能看到 VM 状态、出口 IP/时区、池成员、容量/调度、最近错误；代理密码不出现；刷新同步/探活入任务并更新快照；stale 可见。

---

## 6. 明确不做

- Windows/Mac VM、Chrome 农场、自动登录、密码托管。
- 真实 Chrome 发所有乘客请求（残余 TLS 风险接受；若未来要求完全真实，另立项目）。
- 改 Azure 代理/IP、换出口、允许 direct。
- 手动选择独享/3 人/5 人用途；车型/席位由分配算法决定。
- 用虚拟 Chrome/Firefox profile 覆盖导入值。
- ST/jar 写日志/审计。

---

## 7. 协调关系

- **admin-v2**：`/console` 已合入主树；统一向导接在 console 上，复用 CSRF/审计/乐观锁。
- **review2fix**：已合入主树；cookie checkpoint、导出身份校验、健康 identity/plan 是前置。
- **old slot-webchat / chrome-profile / linux-chrome-admin agents**：方向已停；保留槽位映射、proxy bridge、recheck 工具中仍适用的部分；删除/替换 Camoufox、本机 Windows 导出、旧“用途选择”假设。
- 迁移号用合并后主树的下一个可用号；不得复用已占用编号。
- 默认 dry-run/预览；不部署、不打印凭据、不改代理/IP。


最终复审补充：chrome_ready 必须来自已鉴权 runtime /health 的 ready=true、running=true，
只匹配静态 timezone/proxy_id 不算就绪。mapped 只表示候选绑定，重复相同映射保留原 ready/runtime/profile。
旧档案恢复任务以 recovery_migration_required 隔离；runtime/export 失败不等于现有凭据失效。
永久配置失败为 422，运行失败为 502，超时为 504，只有明确 profile_busy 为 409 并可延迟重试。
宿主源码按 release tag 存放，Chrome/noVNC 版本与 hash、配置协议纳入 release preflight，见 carpool/deploy/RELEASE-SET.md。
