# Chat Mirror 交互覆盖审计

## 当前复核：2026-09-19

**没有完成官网全量逐项验收。** 旧记录中的“页面能打开／报告能生成”不能代替按钮、下载文件、取消与异常状态验收。当前用户要求先掌握真实官方请求，再补齐镜像转发。本轮由主代理独自执行；沿用既定 Chat 可用、Work 禁用、Memory 关闭及会话归属规则。

### 审计顺序与证据标准

1. 以同一 Plus 账号、同一测试会话对照官网和镜像，记录 UI 动作、请求、响应、最终用户结果。
2. 将网络行为分为：已有通用转发、必须改写的资源／WS、按用户隔离的接口、产品明确禁止的账号级操作、尚未验证。不能简单放开所有路径。
3. 先修深度研究完整链路，再覆盖普通 Chat、Web Search、上传、生图／文件下载、历史管理和各辅助入口。官方 bundle 只能证明调用形状，不能证明操作成功。
4. 下载验收必须检查真实文件格式和正文；复制检查实际剪贴板；异步任务检查真实状态变化、断线恢复以及不重复生成／扣次。

### 拼车账号菜单修复（2026-09-19）

用户实测确认 Work 提示符合预期，但官方账号菜单及 Logout 暴露了不该开放的入口。本地现替换整个 profile 菜单为本站返回弹窗：官方 Upgrade plan／Personalization／Profile／Settings／Help 不可选；退出聊天返回配置的官网 Dashboard，不撤销官网登录、不注销上游共享账号。旧 `/login` 表单停用，管理员改用既有号池导入入口。服务端同步拒绝对应账号管理路径、billing 和认证出口；会话启动所需的只读 session／settings／accounts-check 保留，主题写入仅允许 dark／light／system。

真实 Chrome 桌面1440与手机390验证：官方menuitem数量0、弹窗不溢出、草稿保留、返回Dashboard后能再入Plus；直接 settings／pricing／help／api/auth/signin 均403，auth/logout与login均回Dashboard，pageerror为0。证据在 ignored `work/predeploy-live/account-menu-evidence.json` 及 `account-menu-{desktop,mobile}.png`。这不代表本文件其它交互缺口已经关闭。

### 当前覆盖矩阵

| 范围 | 已有证据 | 当前缺口／下一步 |
|---|---|---|
| 普通聊天与续聊 | 前轮真实 Plus 发送／刷新／续聊，SSE 与 WS 回归 | 本轮未对官网重跑编辑、分支、重新生成、停止及消息反馈的完整组合 |
| 深度研究 | Start 提前开始；Stop 后显示 Research stopped；Update 带回回复目标；报告完成；四项导出菜单实际操作 | 详见 [研究交互清单](DEEP_RESEARCH.md)；编辑／取消／更新／停止继续逐项验证 |
| 报告引用与活动 | 三份上游报告 citations 数量 64／7／6；镜像 API 保留相同数量，content_references 均为空 | 卡片显示 0 citations／0 searches；待官网同会话对照，不能声称引用面板正常 |
| Web Search | 既有主链路证据，不等于完整引用体验 | 对照搜索模式、引用打开、来源面板与继续追问 |
| 文件上传与下载 | 既有上传和资源转发测试；本轮报告 PDF／DOCX／Markdown下载 | 上传预览／移除／重新使用、生成文件及报告图片需对应实物验证 |
| 生图 | 既有 Plus 生图证据 | 图片预览、原图下载、编辑、重试和库入口逐项补证 |
| 历史管理 | 既有本人列表、归属拒绝和生命周期测试 | 重命名／置顶／归档／删除状态一致性、搜索与跨设备刷新补证；不删除用户已有记录 |
| Library／Projects／Scheduled／Plugins | 存在官方页面及既有路由 | 页面可见不等于 CRUD 已支持；需识别账号级资源与共享影响后逐项决定 |
| 分享与账号设置 | 分享、账号支付／订阅／注销等有明确限制；Memory 和 Work 有产品规则 | 保留限制并核查用户提示；不为“与官网一致”开放共享账号管理或公开他人资源 |
| 多档／多域／异常态 | 既有契约与自动化，Plus 本轮实测 | 新凭据真实 RT 刷新／轮换／持久读回已通过，但官方刷新后的订阅为 Free；有效 Pro 网页会话及完整 Pro 使用仍缺证据；错误、断网、到期与撤销体验继续由 TC-017／018 验收 |

### 本轮已发现和修复

- `skip_sleep` 被控制白名单遗漏：Start 返回 404。已修并真实验证倒计时结束前开始。
- `pause`、`stop`、`export` 同样被遗漏。已增加原任务绑定规则；导出额外核对原 parent 权威报告 ID。
- 原 parent 后台读取使用 `atext()`，却未启用 curl_cffi streaming。真实 HTTP 客户端复现 `stream mode is not enabled`；启用 streaming 后恢复，避免仅靠 mock 掩盖该错误。
- 四项导出菜单：PDF 3 页／397585 字节；DOCX 结构可解压并解析正文／15635 字节；Markdown 7987 字节；剪贴板与 Markdown 正文逐字一致（3304 字符）。这些是同一份测试报告的证据，不宣称任意报告／格式都已覆盖。

本轮官网首页曾正常显示 Plus 会话，打开目标研究会话时遇到 Cloudflare 验证；验证通过前，官网深层交互标为未完成。镜像运行的官方组件与下载的官方 bundle 可用于定位请求，但不冒充官网对照成功。

原始证据（含账号标识的文件）仅留本机忽略目录 `work/predeploy-live/plus-research-demo/`，禁止提交。下载验收见 `download-check.json`、`clipboard-check.json`；真实请求见 `interactions-private.json`。以下保留早期审计，结论须以本节和当前代码为准。

## 历史记录

# FIDELITY_GAPS：与官网行为的一致性差距清单

> 探测时间：2026-09-14 20:38–21:03（本地）
> 目标：`https://chatshare.tv`（线上服务，未部署、未改代码、未提交）
> 账号：测试号（号池 Plus），浏览器为用户的 Doubao 浏览器（Chromium 147，CDP 9222）
> 证据目录：`/tmp/fidelity/`（截图、JSON、DOM 文本快照）
> 状态定义：**works** = 端到端观察到；**silently broken** = 无报错、界面无反应或渲染为空；**explicit error** = 有可见报错（并注明是我方还是上游）；**not implemented / not reachable** = 入口缺失或不可达

---

## 0. 探测方法（读这张表前必须知道的一件事）

**后台标签页收不到点击事件。** 本轮开始时我的标签页处于 `document.visibilityState=hidden`，
`click_at_xy()` 打出去后页面上连 `mousedown` 都不触发（用 document 级监听验证：0 个事件）。
在这种状态下，"新建对话"、"+" 菜单、"发送" 全部表现为死控件。把标签页激活（`activate_tab`）后
同一批控件全部正常。也就是说：**任何在后台标签页里做的点击类结论都是假的**，第一轮我因此误判了
三个控件，后全部用前台重测推翻。表中的点击类结论均在前台、且经 `elementFromPoint` 命中校验后得出。

其他方法事实：

- 元素一律从可访问性树取（`Accessibility.getFullAXTree`），坐标取 `DOM.getBoxModel` 中心，
  点击前用 `elementFromPoint` 校验命中的是同一个控件。
- 网络状态取自 CDP `Network.*` 事件（含 `loadingFailed` 的 `blockedReason`）与控制台 `Log.entryAdded`。
- 未打印任何 cookie / token / seed / JWT 值；分享链接等能力型 URL 只记录形状，原件在证据目录里。
- 只动自己新建的会话；用户已有会话全程只读（打开过一次 6aa7e3f7 用于取入口，未发送、未修改）。

---

## 1. 主表

| 功能 | 状态 | 证据 | 备注 |
|---|---|---|---|
| 文件上传（txt / png） | **explicit error（我方）** | UI 文案：`Failed upload to files.oaiusercontent.com. Please ensure your network settings allow you to access this site or contact your network administrator.`；网络：`POST /backend-api/files -> 200`，随后 `PUT http://chatshare.tv/backend-api/resource/upload/<handle>` 无响应，CDP `Network.loadingFailed blockedReason=mixed-content, type=XHR`；控制台安全日志：`Mixed Content: The page at 'https://chatshare.tv/...' was loaded over HTTPS, but requested an insecure XMLHttpRequest endpoint 'http://chatshare.tv/backend-api/resource/upload/<handle>'`。证据：`02_upload.json` | 根因可证：`gateway/backend.py:686` 用 `str(request.url.replace(path=..., query=""))` 生成回给浏览器的 upload_url，scheme 取内部请求的明文 `http`（TLS 在 nginx 终结），浏览器按混合内容直接拦掉 PUT。附件**不会出现**（无 chip、无缩略图），因此也谈不上"带着文件发出这一轮"；报错文案把责任推给用户网络，属误导。任何注入方式（拖拽/粘贴）都复用同一个 upload_url，PUT 阶段同样被拦。证据文件 `tiny.txt` 137 B / `tiny.png` 75 B |
| "+"（Add files and more）菜单 | **works**（但菜单里没有文件入口） | 菜单文本（`04_plus_menu.txt`、`04_plus_menu.png`）：`Create image / Web search / Maps / Deep research / Sketch / OpenAI Platform / Finances`，每项带副标题。按钮 `aria-haspopup=menu`，点击后 `aria-expanded` 保持 `false` 但菜单确实渲染（自定义 popover，非 `[role=menu]`） | 菜单没有官方的 "Add photos & files"（也没有 Canvas / Data analysis）。该条未能区分"是我们改写时丢了"还是"上游这个版本就是如此"，只能证明现状 |
| 图片生成 | **works** | 提示词 `Create an image: a single small red dot centered on a pure white background. No text.`；过程显示 `Thinking 39%`，约 12 s 后出现 `<img naturalWidth=1536 naturalHeight=1024 complete=true alt="Generated image: Minimalist Centered Red Dot">`，src 为 `https://chatshare.tv/backend-api/estuary/content?id=<file id>`（镜像同源转发，不是 oaiusercontent）。证据：`03_imagegen.png`、`03_imagegen.json` | 图确实渲染在会话里，不是"generating…"；生成物也出现在 `/library`（"Minimalist Centered Red Dot.png"，Modified 15m ago） |
| 联网搜索 | **works** | 经 "+" 菜单 "Web search" 装载工具（输入框出现 `Web search` pill），提问 `What is today's date and what is one news headline from today?`；回答含当天日期 `Monday, September 14, 2026` 与真实外链 `reuters.com`、`sortiraparis.com`（`<a href>` 指向真实站点，未被改写）。证据：`05_websearch.png` | 用户轮次在会话里显示为 `@Web search ...`；工具在后续轮次会保持挂载，我下一轮的 "ok" 也被自动带上 `@Web search` |
| Canvas / 代码执行 / 数据分析 | **not implemented / not reachable** | "+" 菜单全量条目见上，无 Canvas / Data analysis / Python 入口；未再用提示词诱导 | 仅能证明"入口不存在"，不能证明上游能力被屏蔽 |
| 记忆 Memory | **silently broken** | 同源 `GET /backend-api/memories` 返回 `200 {"memories": [], "memory_max_tokens": 10000, "memory_num_tokens": 0}`；仓库 `gateway/backend.py:518-525`：浏览器路径（无 access token）**固定返回这个空壳**，不转发上游。证据：`12_api_probe.json` | 记忆永远是空的，界面不会报任何错。用户会以为"它记得我"，实际每次都是空记忆。前端请求返回 200，所以不会有任何可察觉的异常 |
| 自定义指令 | **silently broken**（读路径） | 同源 `GET /backend-api/user_system_messages` 返回 `200 {"object":"user_system_message_detail","enabled":true,"about_user_message":"", ...}`，仓库 `gateway/backend.py:~500-515` 同样是硬编码空壳。证据：`12_api_probe.json` | 写入路径（`POST`）在镜像 `banned_paths`（`gateway/backend.py:39`）里，预期 403；**我没有实发**，避免改动共享账号状态 |
| ChatGPT 设置页 | **not reachable** | 侧栏/资料菜单的 Settings 落到 `https://chatshare.tv/settings`，标题 `设置 · Chat-Share`，内容是镜像自己的账号页（邮箱、改密、邀请码、退出），不是 ChatGPT 的 Personalization / Memory / Data controls。证据：`11_nav_pages.json` | 官方设置界面在镜像里**没有入口**；结合上两行，等于"记忆与自定义指令既进不去也存不下" |
| 模型 / 推理强度切换 | **silently broken** | 输入框 "Medium" 按钮弹出面板：模型名 `GPT-5.5` + "Thinking effort" 滑杆（`role=slider, aria-valuemin=0, aria-valuemax=3, aria-valuenow=1`，右端有锁图标）。滑杆可动（点轨道后 `aria-valuenow` 1→3），但**关闭弹层后按钮文本回到 "Medium"**，硬刷新后仍是 "Medium"。证据：`09_model_menu.png` | 选择不落地。未验证请求体里是否仍带了 effort 字段（抓 payload 的那次运行失败），因此只能说"界面上的选择不保持"，不能说"参数一定没发出去"。模型名显示的是号池账号的模型 |
| 会话重命名 | **works** | 侧栏行 hover → `Open conversation options for <title>` → `Rename` → 行内输入框 → 回车；网络 `POST /backend-api/conversation/id/<uuid> -> 200`，侧栏标题变为 `RENAMED-BY-FIDELITY-SCAN` | 在**我自己新建**的会话上做；完成后已删除该会话 |
| 会话 Pin | **works** | 会话页头部 `More` → `Pin chat`；网络 `PATCH /backend-api/conversation/<uuid> -> 200` + 列表刷新 `GET /backend-api/conversations?...`；侧栏出现 `Pinned` 分组，菜单项变为 `Unpin chat`。证据：`07_header_more.png` | 同上，仅自己的会话 |
| 会话归档 | **works** | 同菜单 → `Archive`；`PATCH /backend-api/conversation/<uuid> -> 200`，会话从 Recents 消失，视图回到 `/` | 同上 |
| 会话删除 | **works** | 同菜单 → `Delete` → 确认框 `Delete chat? / This will delete Create Image. / Visit settings to delete any memories saved during this chat. / Delete / Cancel` → `DELETE /backend-api/conversation/id/<uuid>`；随后打开该 URL 得到 `404` 与 UI 文案 `Conversation has been deleted. Start a new chat.`，会话也从侧栏消失 | 删除确实生效（有确认框、有请求、有终态）。注意：这个 404 既可能是上游已删，也可能是镜像本地的归属闸（`gateway/backend.py` 中未归属即 404），**我无法区分**，因此不能宣称"上游侧已删"。确认框里那句 "Visit settings to delete any memories" 指向的设置在镜像里不存在 |
| 分享链接创建 | **works** | 头部 `Share` → `POST /backend-api/share/v2/create -> 200`，toast `Public link copied to your clipboard / Anyone with this link can see this conversation`；响应字段 `share_id / share_url / is_public / is_visible / moderation_state / pii_detected`，链接形如 `https://chatshare.tv/share/<uuid>`。证据：`08_share_create.json` | 创建链路完整，链接已复制到剪贴板 |
| 分享链接被访客打开 | **explicit error（我方）** | 无 cookie 的匿名 `curl` 该链接：`HTTP 401`，`content-type: application/json`，body `{"detail":"No account available"}`。证据：`share_anon.html` | "发给朋友"的实际结果是一条 JSON 报错。登录态（本浏览器）打开同一链接是正常的：渲染副本视图，文案 `This is a copy of a shared ChatGPT chat. It won't be added to memory.` + `Report conversation`。上游对公开分享页本来不需要登录，所以这是我们架构上的限制（401 文案来自 `gateway/f_conversation_gateway.py:102`）。可证的是状态码与文案；不可证的是上游此刻对该链接会返回什么 |
| 侧栏页面：Images / Library / Scheduled / Plugins / Projects | **works**（渲染） | `/images`、`/library`、`/scheduled`、`/plugins`、`/projects` 均渲染出上游真实内容：Library 列出文件（含我生成的 `Minimalist Centered Red Dot.png`）、Projects 显示 `No projects yet`、Scheduled 显示空态引导。证据：`11_nav_pages_main.json` | 只验证了"页面能开、能渲染"，创建类流程未探测（见第 2 节） |
| 会话列表 / 文件库的账号隔离 | **silently broken** | `GET /backend-api/conversations?limit=28` 返回 19 条，其中只有 2 条（且都是已删除的残留）是本次探测产生的，其余 17 条与本轮无关；`/library` 列出 `执行摘要(3)`、`执行摘要(2)`、`摘要(1)` 三个文件，**都不是本次会话产生的**（我只生成过红点图）。证据：`14_conv_list_after_delete.json`、`11_nav_pages_main.json` | 可证：这些内容不是本次会话产生的。不可证：它们是否属于同一号池的其他镜像用户（也可能是号池账号自己的历史）。**复核结论见「最该看的三条」第 3 条：会话列表已排除泄漏，文件库那条成立且未修。** |
| 删除后的状态一致性 | **silently broken** | 两个被我删除的会话（`6aa7ec88`、`6aa7efd6`）仍出现在 `GET /backend-api/conversations` 的返回里（`6aa7ec88` 的 title 已变成 `null`，前端渲染成默认的 `New chat`），但打开它们的 URL 是 `404` + `Conversation has been deleted. Start a new chat.`。证据：`14_conv_list_after_delete.json` | 即"删了但列表里还在"，点开才发现已删。我在收尾时试图清掉这条残留但未成功（该行选项菜单定位不稳定，继续重试有误伤其他行的风险，故停手）。这是本次探测留下的唯一可见残渣 |
| 入口路由 `/` | **silently broken** | 侧栏 `New chat`（`href="/"`）SPA 内点击后停在 `/`，渲染一个可用空会话（无网络请求）；但**直接加载 `/`**（刷新/新标签/收藏）会被送去镜像自己的 `/dashboard`（`Chat-Share｜选购套餐｜Dashboard｜...`）。证据：探测日志、`11_nav_pages.json` | 即：从聊天页点"新建对话"后一刷新就掉出 ChatGPT。到达聊天面的唯一入口是带 seed 的 `/?token=...` |
| Work 模式 | **works**（UI 层） | 入口页 Chat/Work 两个 radio 可切换（`aria-checked` 正确翻转），切到 Work 后建议词换成 Work 专用（`Make my work repeatable`、`Make a presentation for me`） | 未在 Work 模式下发过消息，故只算 UI 层可用 |
| 账单区域泄漏 | **explicit error（上游 UI）** | 探测中出现一次 ChatGPT 自己的 `Upgrade your plan` 弹窗，价格是 **菲律宾比索**（Plus ₱1,100 / Business / Pro ₱6,490，URL 变 `...#pricing`）；同期观察到一条 `403 /backend-api/subscriptions/has_app_store_subscription_in_billing_retry`（`subscriptions` 在镜像 `banned_paths` 里）。证据：`10_limit_notice.png`、`10_limit_notice.txt` | 弹窗是上游组件，但它展示的是**号池账号的账单区域**，不是镜像用户的。403 与弹窗的因果关系无法证明（时间上相邻而已），不要当成结论 |

---

## 2. Not probed（未探测，附原因）

| 项 | 原因 |
|---|---|
| Deep research 端到端 | **成本**。任务简报已说明它今天验证过可用；`+` 菜单里条目可见。本轮不再花一次长生成 |
| Canvas / 代码执行 / 数据分析 | `+` 菜单无入口；未再用提示词诱导上游走出该能力（成本） |
| 模型弹层的请求体 | 抓 `POST /backend-api/f/conversation` payload 的那次运行失败（页面状态漂移），未重试 |
| Temporary chat | 成本与副作用（会引入临时会话状态），未点击 |
| Work 模式下发消息 | 成本（一次生成） |
| Projects / GPTs 的创建 | 会在**共享号池账号**上留下可见状态，故意不创建 |
| 连接器条目（`OpenAI Platform`、`Finances`）点击 | 同上，且很可能触发第三方授权流程 |
| 自定义指令写入（`POST /backend-api/user_system_messages`） | 代码上属于 `banned_paths`（预期 403），但实发可能改动共享账号状态，故只在代码层记录 |
| 拖拽 / 粘贴上传 | 与菜单路径复用同一个 `upload_url`，PUT 阶段同样会被混合内容拦掉，结论不受注入方式影响 |
| 多模态/大文件上传、语音（Start Voice / Start dictation）、Scheduled 创建 | 成本，按简报要求跳过 |
| 匿名访客的上游对照 | 无法在不带号池凭据的情况下向上游取同一个分享链接作为对照，故只报告镜像侧行为 |

---

## 3. Most suspicious / highest value

按"一个期待官网体验的用户会先撞上什么、后果多严重"排序：

1. **文件上传整体不可用，而且报错把责任推给用户的网络。** 这不是上游限制，是我们自己发出的
   upload_url 用了 `http`（`gateway/backend.py:686`），被浏览器当混合内容拦掉。表现是"传不上去"，
   没有任何一处提示是"我们的 URL 写错了"。修复面很小（回给浏览器的 URL 必须沿用页面 scheme），
   但它是"能不能传文件"这一个整功能的开关。
2. **记忆与自定义指令是硬编码空壳，且设置页被镜像自有页面顶替。** 用户既进不去 ChatGPT 设置，
   也存不下任何个性化数据，而接口一律 `200` 返回空。这是本产品招牌失败模式（无报错、渲染为空）
   的最典型标本：从界面到网络层全是"正常"，只有内容是假的。任何宣传"记忆/个性化"的文案都
   与实现相反。
3. **文件库这一层没有归属隔离；会话列表有（复核结论，见下）。**
   - *会话列表*：本轮看到的 19 条**不是**泄漏。`GET /backend-api/conversations` 由
     `gateway/backend.py` 的 `local_conversation_list` 本地作答，只遍历
     `seed_map[token]["conversations"]`（这个 Seed 自己的），且再按当前账号过滤一次；
     那段 docstring 明确写着「这条集合绝不能转发上游，那会把整个共享账号的会话列表交出去」。
     17 条「与我无关」的会话属于**同一个测试账号**（它的侧栏里本来就有一打），探测时不知道
     自己在用谁的账号，把「不是我刚建的」当成了「不是我的」。
   - *文件库*：**这条是真的、且未修**。`GET /backend-api/files` 没有本地处理器、也不在
     `banned_paths` 里 → 走兜底转发上游，返回的是**共享账号**的文件列表 —— 与会话集合
     当初的缺陷同类，而按该仓库自己写下的原则，账号级集合不该转发。今天看不出来，是因为
     号池里放的是账号持有人自己的账号；一旦有陌生用户共用，任何人打开 Library 就能看到
     别人的文件。**只从代码路径确认，尚未端到端实测**（要用一个干净 seed 验证它能否拿到
     不属于它的文件，再决定是实现本地文件库还是明确拒绝）。
   - 另外「删除会话后列表仍有残留」是独立的小 bug，与隔离无关。
4. **分享链接发给非镜像用户等于一条 JSON 报错**（`401 {"detail":"No account available"}`）。
   分享是典型的"发给外部的人"的功能，而当前实现只在镜像内部闭环。要么补匿名访客面，
   要么在产品上明确它只是内部链接。
5. **`/` 的语义不一致：SPA 内是"新对话"，直接加载是镜像 dashboard。** 点完"新建对话"再刷新，
   或者把地址收藏/分享，用户就掉出 ChatGPT 界面。到达聊天面的唯一途径是带 seed 的
   `/?token=...`，这件事本身也说明路由层还处在"能用就行"的状态。
6. **推理强度选择不落地。** 用户以为切到了高投入档位，关掉弹层就回到 Medium，刷新也一样。
   结合弹层里显示的是号池账号的模型名（GPT-5.5）与账单区域（PHP），这类"设置面板展示的是别人账号的
   属性"的问题会持续制造不可解释的体验差异。

补充一条给后续验证者的警告：**在后台标签页里做点击探测会得到完全错误的结论**（见第 0 节）。
本次探测的前 30 分钟就栽在这里，`New chat`、`+` 菜单、`Send prompt` 三个控件都被误判过。

## 2026-09-19：拼车与独享边界（覆盖旧版统一关闭结论）

本轮按用户确认区分实际席位密度。拼车／试用关闭 Projects、Health、Scheduled、Plugins／Skills／连接器、Sites、Library、Images 集合及 GPTs；入口隐藏，页面与 API 独立拒绝。上传、生图、搜索、深度研究与会话下载不按这些集合页面一并禁用。独享开放个人空间、原生设置及自定义指令；上游账号所有权、Work、Memory、公开分享仍维持既有边界。

真实 Chrome 的 Plus／Pro 独享已验证八个页面的实际内容、原生设置、真实普通消息，以及设置开关修改成功后恢复原值。修复了直接访问个人空间时使用原始官方 HTML 导致账号刷新重定向的问题；GPTs 与 Images 补齐 SSR 路由数据和对应模块，不能仅凭页面 HTTP 200 判为通过。Images 的配置来自真实官方 loader，不伪造版本或开关。

证据位于主仓库 ignored `work/predeploy-live/density-acceptance/`。独享来自隔离 SQLite 副本的席位密度切换，不是新一轮真实资金购买。外部 OAuth 连接、医疗数据导入、创建定时任务、公开 Sites 发布及 GPT 商店第三方功能未实际执行；本轮不把“入口开放”扩大成这些流程已逐项验收。
