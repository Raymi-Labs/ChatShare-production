# 号池身份统一（V3-IDENTITY）— 2026-10-17 interview 结论

> 起因：槽位 Pro 号在**同一会话发第二条消息**时被上游回
> `403 {"detail":"Unusual activity has been detected from your device. ..."}`；
> 绕过我们的 Cloudflare 直连镜像重放同样 403。已确认账号 jar 的 `oai-did`
> 与乘客浏览器的 `oai-device-id` 不是同一个值——同一条请求里有两个客户端。

## 一、已定死的口径

1. **一个号 = 一台固定机器。** 同一号的所有乘客呈现完全相同的 UA、TLS 指纹、
   设备号、屏幕、时区、语言；**乘客只贡献 prompt**。
2. **时区锚点 = 出口 IP 的地理位置。**
3. **界面语言 = zh-CN**（`Accept-Language` / `oai-language` / `navigator.language`
   都是 zh-CN）。时区跟 IP；语言不跟 IP。
4. **非 VM 号（Free、未迁移 Plus）= 每号一套固定虚拟档案**，从预先审过、
   内部自洽的档案池里按账号 id **确定性分配**（UA 版本 ↔ TLS 指纹 ↔ 平台 ↔ 屏幕
   必须彼此匹配）。
5. **深度 = 头 + 请求体 + 页面环境垫片**；垫片这一批只做**声明式信号**
   （navigator / screen / Intl 时区 / 设备号），canvas/WebGL/字体/音频不做。
   垫片注入到**我们域名下返回的所有 HTML**，第三方内容的沙箱页排除。
6. **档案不允许漂移。** 不变式是「一个槽位、一个固定 IP、一个固定账号」。
   出口 IP 变了 → **只在健康页标红（`egress_drift`），不停服、不拦导出**。
   处理故障是人的动作，不是自动改档案。
7. **「固定 IP」以出口配置为准**：建档/建出口时探测一次出口，把 exit_ip、
   时区固化进出口配置；之后不必每次比对，但健康探活发现实测 IP 与配置不一致时
   标红。
8. **Free / 未迁移号允许几个号共用一条出口 IP**；每个号的档案仍各不相同。
9. **WebSocket（`p2/ws`）这一批一起做**（现在每几秒 403）。
10. 验收：**同一会话连续发 3 条**（Chrome 手动发）。

## 二、数据与档案

### carpool 迁移 `0013_identity.sql`

- `egress` 增加：`exit_ip TEXT NOT NULL DEFAULT ''`、`timezone TEXT NOT NULL DEFAULT ''`、
  `probed_at INTEGER NOT NULL DEFAULT 0`。建出口时用一次性探测（ipinfo.io）填充；
  探测失败就拒绝建出口（人工重试）。运营可手改。
- `accounts` 增加：`client_profile TEXT NOT NULL DEFAULT ''`（JSON）、
  `client_profile_at INTEGER NOT NULL DEFAULT 0`、`client_egress_id TEXT NOT NULL DEFAULT ''`
  （建档案时用的出口；用于展示和人工判断漂移，不用于自动改档案）。
- 老号回填：迁移脚本不探测网络；用一个 CLI/后台动作「为缺档案的号生成档案」，
  按下面规则生成。

### 档案生成（`carpool/identity.py`，新）

```json
{
  "user_agent": "...",
  "fingerprint": "chrome145",          // curl_cffi impersonate，必须与 UA 同族同版本
  "locale": "zh-CN",
  "timezone": "Asia/Tokyo",            // 来自 egress.timezone
  "screen": [1920, 1080],
  "viewport": [1470, 956],
  "pixel_ratio": 1,
  "hardware_concurrency": 8,
  "device_id": "uuid",                  // 一个号一个，永不改
  "app_name": "chatgpt.com"
}
```

- **非 VM 号**：内置一个档案池（至少 3–4 套，全为桌面 Chrome/Edge，UA 版本
  与 curl_cffi 支持的 `chrome145/146/150` 等一一对应；屏幕常见 1920×1080 /
  2560×1440 / 1470×956）。用 `account_id` 的稳定哈希取模选择，**同一个号永远
  同一条**。`timezone` 从该号的 egress 配置取；没有就拒绝建档案。
- **槽位号**：UA 用 webchat 导出的 Camoufox UA，`fingerprint` 映射到
  `firefox147`；`device_id` 用导出 jar 里的 `oai-did`；屏幕/视口用导出的
  `screen.width/height, innerWidth/Height`；`timezone` 仍取 egress 配置
  （与 VM 的 proxy_geo 时区一致），`locale` 固定 zh-CN。
- 档案一旦生成不再变。人工要换，只能在后台显式「重新生成档案」并记录审计。

### 凭据包（`accounts.credentials_for_on`）

新增 `client` 字段（上面的 JSON），以及现有的 `proxy`/`version` 不动；另加
`binding_version`（`accounts.serving_revision`）。**镜像按 `(version, binding_version)`
决定是否重建连接**：只看凭据版本的话，「给老号补档案」这件事在镜像那里不可见
（2026-10-18 实测：档案已在库里，页面没有垫片，镜像一直用着建档前的连接）。
建档/重建档会把 `serving_revision` +1；绑槽位、换代理本来就 +1。
镜像没有拿到 `client` 时保持今天的行为（兼容滚动发布）。

## 三、镜像（`mirror-mvp`）

### 3.1 头归一化（`upstream.py::outbound_headers` 或新的 `identity.py`）

| 头 | 处理 |
|---|---|
| `User-Agent` | 换成 `client.user_agent`（所有号，不只 firefox） |
| `sec-ch-ua*`（全部） | Firefox 档案：删除；Chrome 档案：用 UA 重新生成同族值 |
| `oai-device-id` | 删除乘客值；若 `client.device_id` 非空则设为它，否则不发送（让 cookie 说话） |
| `oai-session-id` | 删除 |
| `oai-language` | `client.locale`（zh-CN） |
| `Accept-Language` | `client.locale`（现有逻辑保留） |
| `oai-telemetry` / `oai-echo-logs` | 删除（乘客环境遥测） |
| `openai-sentinel-*`、`x-conduit-token`、`Accept-Encoding` | **原样保留**（握手必需；覆盖 Accept-Encoding 量过会 403） |

### 3.2 请求体归一化

只对 `POST /backend-api/f/conversation`（以及确认为发送路径的同类）：
- `timezone` = `client.timezone`；`timezone_offset_min` 用 `zoneinfo` **按当前时间算**；
- `client_contextual_info`：`screen_width/height`、`page_width/height`、
  `pixel_ratio`、`is_dark_mode`、`app_name` 换成档案值；`time_since_loaded` 等
  非身份字段原样保留；
- `messages`、`conversation_id`、`parent_message_id`、prompt **一个字节都不动**。
- 非发送路径不改体；体不是 JSON 时原样返回。

### 3.3 页面环境垫片

- 新增 `mirror/identity.py`（垫片脚本与注入），由镜像在**所有自有 HTML 文档**的
  `<head>` 最前面注入（聊天页、sentinel frame 等；sandbox/runner 不注入）。
  按账号不同内容不同：脚本本身是**账号无关的静态文件**（`__chatshare/identity.js`，
  URL 带脚本内容 hash，可永久缓存），每个号的值放在标签的 `data-cs-identity`
  属性里，因此不会出现「缓存了一份别人的垫片」。
  镜像的响应缓存只有两处：deep research widget 描述符（非 HTML，未做身份改写）
  与 `backend-api/conversations` 列表（键里带 `account/seat`）。**HTML 文档不进
  缓存**；`tests/test_identity.py::test_两个号各自拿到自己的垫片_不串号`
  把这个事实钉住——将来给文档加缓存会先红。
- 覆盖（尽量用 `Object.defineProperty`，失败静默）：
  `navigator.userAgent`、`appVersion`、`platform`、`language`、`languages`、
  `hardwareConcurrency`；`screen.width/height/availWidth/availHeight`；
  `window.devicePixelRatio`；`Intl.DateTimeFormat.prototype.resolvedOptions`
  返回的 `timeZone`；`Date.prototype.getTimezoneOffset`（按档案时区算）；
  设备号：`document.cookie` 的 `oai-did`（若不存在则写入档案值）。
- **不覆盖** `innerWidth/innerHeight`（会破坏布局；body 字段已由服务端改写）。
- 不碰 canvas/WebGL/音频/字体。

### 3.4 WebSocket

- 实时通道的路径是 `p<数字>/ws/...`，**编号会变**（实测见过 `p2/`、`p5/`、`p13/`）；
  白名单按 `^p[0-9]{1,4}/ws/` 匹配，不写死某一个前缀。
- 上游连接**必须走账号自己的 `Gate` 会话**（`curl_cffi.AsyncSession.ws_connect`）：
  同一份伪装、同一个出口、同一罐 cookie。用 Python `websockets` 客户端直连时，
  握手 TLS 与浏览器不同，上游回 403，页面显示 `Failed to fetch`（2026-10-18 实测）。
- 鉴权仍是 seat pass；WS 路径也要过白名单（只放行 `ws/` 这一族）。
- 帧转发：文本用 `send_str`、二进制用 `send_bytes`；`recv()` 的 flags 里 `TEXT`
  决定往浏览器发哪一类。`max_message_size` 给明确上限（64 MB），传 `None`
  会触发 curl_cffi 内部比较错误。
- 即便通道被上游拒绝（观察到 `Refused WebSocket upgrade: 504`），HTTP 发送路径
  仍以 200 流式返回；页面有轮询通道兜底。WS 是状态/实时增强，不是发送的必要条件。

## 四、健康与故障

- 探活继续取 `/cdn-cgi/trace` 的 `exit_ip`；与 `egress.exit_ip` 不一致 →
  状态 `egress_drift`（已有），**只标红，不停服、不拦导出**。
- 健康页建议一句话：「出口 IP 与建档时不一致，人工确认后重新绑定」。

## 五、测试

1. 档案生成：确定性（同号两次相同）、池内自洽（UA 版本=指纹版本）、缺 egress
   时拒绝、槽位号用导出值。
2. 镜像头/体：乘客的 Chrome UA/设备号/时区/屏幕全部被替换；sentinel/conduit/
   Accept-Encoding 原样；非发送路径体不动；没有 client 时行为同今天。
3. 垫片：所有自有 HTML 注入且只注入一次；sandbox 页不注入；覆盖值等于档案；
   注入脚本不报错（node/jsdom 或浏览器测试）。
4. WebSocket：假上游 WS 回显；seat pass 鉴权；关闭清理。
5. egress_drift：实测 IP ≠ 配置 → 状态标红且服务不中断（单测 + 健康页）。
6. mirror 全量 + carpool 全量全绿。

## 六、验收（部署后，真机）

- 同一会话 Chrome 连发 3 条，全部有回复，无 403 unusual activity。
- 检查上游收到的身份：临时在假上游/测试端点之外，用探活 trace + 镜像日志确认
  出口与 UA 族一致；生产上以「3 条都能回」为准。
- 顺带确认 `p2/ws` 不再 403。

## 七、明确不做

- canvas/WebGL/字体/音频指纹；
- 自动根据漂移改档案（只标红）；
- 停服/拦截导出；
- 服务端全量重放（不跑乘客浏览器的 JS）。

## 八、2026-10-18 连续发送排查的证据边界

`Date.getTimezoneOffset()` 的垫片曾把输入日期的毫秒部分算进偏移：同一时区
在 `.001` 与 `.999` 时刻返回不同的小数。无效日期还会抛 `RangeError`，与原生
返回 `NaN` 的行为不符。现已按分钟取整并保留无效日期语义；实际执行注入脚本的
Node 测试覆盖 UTC、东京、洛杉矶冬夏时间和 DST 切换边界。

这是可以确定复现的身份实现缺陷，**尚不能认定它导致了现场的上游 403**。
getter 垫片没有统一浏览器引擎、canvas、worker 等执行环境；不能据此声称
Sentinel proof 与账号固定浏览器完全一致。

连续三条的真机检查使用 `carpool/tools/verify_chat_turns.py`，操作说明见
`docs/CONSECUTIVE_CHAT_VERIFICATION.md`。它明确选择 Pro/Plus 权益卡；多权益账号
不能直接提交第一个 `/chat/enter` 表单，否则可能进入 Free 账号。测试必须同时
证明回复内容、停止按钮消失、完整流、第二三次 POST 引用首次创建的会话。
本地 socket 回归不模拟 Sentinel，不能替代部署后的公网验收。

## 槽位控制台 v2 的绑定轮换

凭据包新增 `binding_revision`（默认兼容值 0），mirror Pool 同时检查凭据版本、
`binding_version`（原 serving_revision）和 `binding_revision`。显式映射、撤销或槽位代理
更新会递增绑定与服务 revision；不重启 mirror 即可在账号缓存刷新后重建 Gate。
同凭据版本继续恢复当前 cookie checkpoint，不能因出口/绑定变化重放初始捕获。
迁移 0019 的映射批次保留旧值、意图新值、应用结果和逐行撤销 CAS。Free direct 老号
继续由 serviceable_on 供凭据，eligible/get_on/新售仍要求有效槽位。


最终复审补充：slot snapshot 是观测，egress/client_profile 是已批准身份。同步发现 IP、时区
或路由变化只标 drift，不能自动改后者或推进凭据 binding。运营显式批准候选出口时先做
runtime 和出口探测，再以 snapshot revision 提交路由/profile/binding；提交后账号为 unverified，
需重新验证才能新售。遥测或恢复任务失败不撤销现有有效 direct 凭据。
