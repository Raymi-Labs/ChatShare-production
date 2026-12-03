# 真实 Chrome profile 导入规格（REAL-CHROME-PROFILE）

> **2026-10-18 追加：暂停实现。** 本文的“管理员在本机 Chrome 导出 + 服务器 Linux mirror 发送”组合被判定为跨层不一致：会话在 Mac/Windows Chrome 创建，请求却由 Linux 的 curl_cffi/TCP 发出。必须先决定 VM/OS/出口的一致性方案，再重写本文。

> 状态：2026-10-18 interview 定稿。
> 结论：**不在服务器跑 Chrome，不搞 Windows VM。真实 Chrome profile 由管理员在自己的电脑上逐号登录生成；管理员页导入 ST/jar 与设备信息；系统按导入值使用，不再合成 Linux profile。**
> 本文只定义问题、最终现象和验收标准；实现路径由 Codex 决定。

---

## 0. 一句话目标

管理员在自己的电脑上用**真实 Chrome** 登录一个上游号，导出这个 profile 的会话与设备信息，粘贴进管理员页；系统验证它确实是该账号的真实登录态后，把它配置到对应槽位，并让 mirror 以后都用这份 profile 的 cookie、UA、设备号和时区发请求。

**系统不生成虚拟 Chrome/Firefox profile，不在服务器上跑浏览器，不把设备改成 Linux。**

## 0.1 官方实际看到什么（能力边界，必须写进验收）

这不是“导出时的 Windows 机器亲自发请求”，也不是“官方收到一个 VM 类型标签”。官方看到的是分层重建：

| 层 | 官方看到 | 来源 |
|---|---|---|
| Cookie / ST / `oai-did` | 真实 Chrome 的登录态与设备号 | 管理员从本机 Chrome 导出 |
| UA / client hints / platform / 语言 | 导入的真实 Chrome 值 | profile 元数据 + mirror 头归一化 |
| 请求体 timezone / screen / CPU | 导入的真实 Chrome 值 | profile 元数据 |
| TLS 指纹（JA3/JA4/ALPN/HTTP2） | **curl_cffi 对 Chrome 大版本的模仿**，不是那台真实 Chrome 的 TLS | mirror `impersonate` |
| 源 IP / 地理 / ASN | 槽位/代理出口 | egress / relay |
| TCP/IP 栈指纹 | **Linux 服务器/代理的栈** | mirror 容器 / 出口代理 |
| 账号与套餐 | ST 对应账号的真实 plan | 上游 |

因此：

- 应用层身份可以做到与导入的真实 Chrome 一致；**传输层不是端到端真实 Chrome**。
- 官方不会收到“VM 类型”字段；但被动 TCP 指纹仍可能看出是 Linux。
- 如果要求“连 TCP 也不能是 Linux”，必须让真实 Chrome（本机或真实 Windows VM）实际发请求；那是另一个项目，不在本规格内。
- 本规格的验收只能写“应用层身份一致”，不能写成“端到端真 Windows”。

---

## 1. 已定口径

1. 真实 Chrome 运行在**管理员自己的电脑**（Mac 或 Windows 都可以）；服务器只接收导出的凭据和设备信息。
2. **每个账号一个独立的 Chrome profile**；同一台电脑可以承载多个 profile，共享 OS/字体/GPU，但 cookie、device_id、登录态必须各自独立。
3. 设备类型**不在系统侧强制**：管理员传什么设备信息，系统就按什么使用；系统只做一致性校验与展示，不把 Mac/Windows 改成 Linux，也不把 Linux 改成 Mac。
4. 系统必须拒绝 **guest/Free 会话**：导入的 ST 必须能通过 `/api/auth/session` 或等价检查得到非空 accessToken，且 `/backend-api/me` 有非空 email、`/accounts/check` 的 `plan_type` 与账号档位一致（Plus/Pro）。
5. 导入后 mirror 使用该 profile 的真实 UA、设备号、时区、语言和 cookie；`client_profile` 记录导入值，不再用 `carpool/identity.py` 的虚拟模板覆盖它。
6. 导入的 profile 必须配置到对应的 vm2api 槽位；一个 profile 只属于一个账号，一个账号只用一个 profile。
7. 现有 14 个在用号由管理员逐个重新登录并导入；在导入成功前，它们仍是 guest 会话，不得作为 Plus/Pro 正常服务。
8. Codex OAuth 凭据只能用于**读取**（`/me`、`/accounts/check`、`/conversation` 已验证可用）；`/api/auth/session` 用 Bearer 返回 403，**不能生成 NextAuth ST**，所以不作为导入来源。
9. 未来新号走同一条导入流程；不做自动登录、不做批量密码登录、不做服务器端浏览器农场。
10. 本工作与管理员后台、review2fix、槽位迁移工具是前后衔接关系：**复用** admin 的 `/console` 与槽位映射/代理桥工具，**不重复造第二套**。

---

## 2. 用户操作流程（最终现象）

1. 管理员在自己的 Mac/Windows 上打开真实 Chrome，用目标账号登录 ChatGPT。
2. 确认页面显示的是该账号（不是 guest），并确认套餐是 Plus/Pro。
3. 用约定的导出方式拿到该 profile 的：
   - `st`（NextAuth session token，`sess-...` 或原始分块）
   - `jar`（cookie 名→值，至少包含 `oai-did`）
   - `user_agent`、`platform`、`locale`、`timezone`
   - 屏幕/视口/`hardware_concurrency`（可选，有就用）
   - `profile_name`（管理员自己能识别的名字）
4. 在管理员页对应账号的「真实 Chrome 凭据」里粘贴/导入，选择槽位。
5. 页面立即显示验证结果：
   - 账号 email、账号 id、plan（Plus/Pro）
   - 设备摘要：OS、Chrome 大版本、时区、device 前缀
   - 槽位映射与当前服务状态
6. 验证通过后点「启用」：系统写入新凭据、绑定槽位、`serving_revision+1`，mirror 在 TTL 内重建 Gate。
7. 管理员在聊天页连发 2–3 条，确认回复正常、无 403、无 guest 降级。
8. 重启 mirror 后再次验证仍是登录态（不能回到 guest）。

---

## 2.1 导出工具（必须提供）

NextAuth 的 `__Secure-next-auth.session-token` 是 **HttpOnly**，网页里的 JS/bookmarklet 读不到；因此不能只给一段 `document.cookie` 脚本。管理员页必须能接收以下任一来源，并归一化成第 3 节的 JSON：

- 一个极小的 Chrome 扩展（`chrome.cookies.getAll({domain:"chatgpt.com"})`）导出当前 profile 的 cookies；
- 标准的 cookie 导出扩展产出的 JSON / Netscape `cookies.txt`；
- 本地 CDP/脚本从 Chrome profile 读取 cookie 与 `navigator.userAgent`、`navigator.platform`、`Intl.DateTimeFormat().resolvedOptions().timeZone`、`screen`、`devicePixelRatio`、`hardwareConcurrency`。

导出物只包含 cookie、UA、设备信息；**不包含密码、refresh token、浏览器历史**。管理员页对导入物做格式校验与脱敏展示。

## 3. 凭据包格式

最小 JSON（管理员页可以逐字段粘贴，也可以整包粘贴）：

```json
{
  "profile_name": "mac-chrome-plus-01",
  "st": "sess-<chunk0>|||<chunk1>",
  "jar": {
    "oai-did": "<device uuid>",
    "__Secure-next-auth.session-token.0": "<...>",
    "__Secure-next-auth.session-token.1": "<...>"
  },
  "user_agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) ... Chrome/146.0.0.0 Safari/537.36",
  "platform": "macOS",
  "locale": "zh-CN",
  "timezone": "America/New_York",
  "screen": {"width": 1920, "height": 1080},
  "viewport": {"width": 1470, "height": 956},
  "pixel_ratio": 1.0,
  "hardware_concurrency": 8
}
```

- `st` 与 `jar` 至少有一个能组成完整会话；推荐两者都给。
- `oai-did` 必须与 `jar` 中设备号一致；没有就拒绝。
- `timezone` 必须与槽位出口地理一致；不一致时默认拒绝，管理员可显式勾选「我知道不一致」并填写理由，仍写入审计。
- `user_agent` 必须是桌面 Chrome（Mac/Windows/Linux 均可，系统不强制），且大版本能与 mirror 的 TLS impersonate 对应；无法对应时拒绝并提示可用版本。
- 不接收、不存储密码；不接收 refresh token；不打印任何值。

---

## 4. 管理员页要求

在现有 admin console 的账号详情/配置页增加「真实 Chrome 凭据」区块：

- 单号导入：字段/整包粘贴 → 「验证」→ 显示结果 → 「启用」。
- 批量导入：粘贴 JSON 数组（每项带 `account_id`），先出预览表：
  - 账号、档位、ST 是否存在、device 前缀、UA 的 OS/Chrome 版本、时区、出口、验证状态；
  - 「将新增 N 条、失败 M 条」；确认后才写。
- 验证失败不写库；错误只显示字段名和原因，不显示值。
- 成功写审计：账号、版本、设备摘要、槽位、操作者、时间；不记 ST/jar。
- 页面必须能显示当前凭据的「设备摘要」和「最后一次验证时间/结果」。
- 凭据永不回显；要改就整包替换。
- 槽位选择：从 vm2api 现有槽位列表选择；保存时写入 `slot_id`/`slot_webchat_id`，并调用槽位配置（若需要写 webchat cookies/slot 元数据，由实现决定，但必须在一个事务/可回滚流程里）。

---

## 5. 系统侧行为

### 5.1 验证

用导入的凭据和该账号的出口构造一次 Gate（不加入 Pool）：

1. 刷新 access token；为空或失败 → 拒绝。
2. `GET /backend-api/me`：`email` 非空、`id` 非空、账号身份与导入账号一致（如接口返回账号 id）。
3. `GET /backend-api/accounts/check`：`plan_type` 必须等于账号档位（plus/pro）；`guest`/`free` → 拒绝。
4. `GET /backend-api/conversations?limit=1`：200 且有列表/空列表均可；401/403 → 拒绝。
5. 设备一致性：`oai-did` 与 `jar` 一致；UA 的 OS/Chrome 版本与 `platform`/`fingerprint` 自洽；`timezone` 与 egress.exit_ip 的地理时区一致（或显式 override）。
6. 验证通过后，把凭据写成新的 `account_credentials` 版本，`client_profile` 用导入值，`serving_revision+1`。

### 5.2 mirror

- 不再为这些账号生成虚拟 profile；`accounts.credentials_for_on` 返回导入的真实 `client`/UA/jar。
- Gate 使用导入的 UA/设备/时区；cookie 的 `oai-did` 以导入值为准（不要用虚拟 device 覆盖）。
- 会话刷新后的 cookie 必须持久化（review2fix 的 checkpoint）；重启后不能回退到过期 ST。
- 如果导入的 profile 是 Mac/Windows，官方看到的就是 Mac/Windows；系统不得注入 Linux 平台值。

### 5.3 槽位

- 一个 profile 对应一个槽位；同一槽位多账号时，每个账号仍有自己的 profile/凭据。
- 槽位只作为出口/Codex 归属，不要求服务器端有浏览器。
- 若 vm2api 需要写 slot 的 cookies/slot.json，实现必须从管理员页动作触发，并记录结果；失败回滚凭据版本。

---

## 6. 验收标准（可观察）

1. **单号样板**：
   - 管理员在自己电脑的真实 Chrome 登录账号，导入 ST/jar；
   - 管理员页显示 `email`、`plan=Plus/Pro`、设备摘要（OS/Chrome 版本/时区/device 前缀）；
   - mirror 聊天页连发 3 条，全部有回复、无 403、停止按钮消失；
   - 官方视角：UA/客户端提示/device/时区与导入值一致，**不出现服务器注入的 Linux**；出口 IP 与 egress 配置一致。
2. **重启持久**：mirror 重启后，用同一账号再发一条，仍是登录态；不能回 guest。
3. **隔离**：同电脑两个账号分别导入，device_id/cookie 不同；A 的会话不出现在 B；同槽位多账号互不串。
4. **拒绝非法包**：
   - guest/Free ST → 拒绝，提示“不是 Plus/Pro 会话”；
   - email 为空 → 拒绝；
   - 缺 `oai-did`/ST → 拒绝；
   - UA 是 Linux 但导入值声明 Mac（不一致）→ 拒绝或要求显式 override；
   - 时区与出口不一致 → 默认拒绝，override 需填理由并审计。
5. **批量**：14 个号逐个导入；每个都能通过验证并发送；失败项有明确原因，不阻断其他项。
6. **管理员页**：单号/批量导入、预览、验证、启用、设备摘要、审计；凭据不回显。
7. **不倒退**：现有用户侧路径不变；旧后台仍可用；迁移只增不改。

---

## 7. 明确不做

- 服务器 Windows VM、Chrome 农场、自动登录、密码托管。
- 系统强制 Mac/Windows 或把 Linux 改成 Mac；设备类型由管理员提供的 profile 决定，系统只做一致性与展示。
- 把 Codex OAuth 当作 ST 来源（已实测 `/api/auth/session` Bearer 403）。
- 在服务器上生成虚拟 Chrome/Firefox profile 覆盖真实导入值。
- 保存密码、refresh token、明文 ST 到日志/审计。

---

## 8. 协调关系

- **admin-v2**：`/console` 已部分实现（车队/健康/日志/设置）；本规格的「真实 Chrome 凭据」区块接在账号详情/配置页上，复用其 CSRF/审计/乐观锁。
- **review2fix**：cookie checkpoint、导出身份校验（R09）、健康检查 identity/plan 是本规格的前置；不要重复实现。
- **slot-webchat**：Camoufox 方向已停止；保留其槽位映射、代理桥、recheck/migration 工具中仍适用的部分；删除/替换 Camoufox profile 生成逻辑。
- 迁移号以合并后主树的下一个可用号为准；不要占用别人的迁移号。
- 所有写操作默认 dry-run/预览；凭据不回显；不打印 ST/jar。
