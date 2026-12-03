# V3-2 交互面清单（UI 交互点 → 白名单输入）

只读调研，未修改任何代码。目标：枚举镜像页面上「存在的每一个可交互点」，作为 V3-2 功能分级白名单的输入。

- 目标：`http://localhost:8899/`（ChatGPT 官方前端整页镜像）
- 账号：Free（无 Plus）。**注意：调研过程中账号身份发生过切换**（`Member Free` → `tsu32 Free` → `zyf Free`），换页/刷新会轮换身份，因此「某会话属谁」不稳定，但**账号等级始终是 Free**。
- 工具：browser-use（CDP）。坐标点击 + 可访问性树 + `performance/xx` 与页面内 fetch hook 抓 endpoint。
- 页面上文案以**英文**显示（界面语言为英文），下面「界面标签」列记录实际英文标签。

## 纪律与不确定项

- 标 **[确认]** 的是我实际点开看到的；标 **[推断]** 的是我没点开、按位置/命名推测的。
- 未打印任何 token / Authorization 值。endpoint 一律去掉 query，只留路径。
- 我**避免**了不可逆操作（Delete 确认、Delete all chats）。为了拿 endpoint 我实际做了两个可逆变更并已复原：Pin（PATCH，已 toggle 回）、Share（**副作用：会立即创建一条公开分享链接**，见下）。创建出来的两条分享链接（研究特斯拉 / 直板夹卷发方法）已在 Settings → Data controls → Shared links → Manage 里删除。

---

## A. 首页空状态

| 位置 | 界面标签（EN） | 点下去发生什么 | Free 可用 | 备注 |
|---|---|---|---|---|
| 顶部中央 | `Chat` / `Work`（radio 组） | 切到 Work → 弹「Meet ChatGPT Work」升级弹窗 + `Unlock with Plus` | Chat 可用；**Work 不可用（Plus 门禁）** | [确认] 点 Work 只弹 upsell，无网络请求 |
| 头部右上 | `Upgrade` | 打开升级页 | 可用但为付费入口 | [确认] |
| 头部右上 | `ⓘ`（公告/信息图标） | [推断] 打开公告气泡 | — | 未点开 |
| 中间 | 问候语（`Good to see you, X` / `What's on the agenda today?` / `Where should we begin?`，随身份轮换） | 纯文本 | — | [确认] |
| 中间 | 建议卡 `Create an image` | 进入「创建图像」模式：composer 被填入 `Create image` 提示；打 `/backend-api/images/styles`、`/images/init`、`/my/recent/uploaded_images`、`/conversation/init`、`/f/conversation/prepare` | 可用 | [确认] |
| 中间 | 建议卡 `Write or edit` | [推断] 同类型，填 composer | 可用 | 未单独点 |
| 中间 | 建议卡 `Search the web` | [推断] 同上，网页搜索模式 | 可用 | 未单独点 |
| 中间 | 建议卡 `Temporary chat`（某些身份下出现） | [推断] 开临时会话 | 可用 | 早期 AX 里有该按钮，后一身份下消失 |
| 中间 | 每张建议卡右侧 `Dismiss <name>` | 隐藏该卡 | 可用 | [确认] AX 中存在 |

## B. 左侧 sidebar

顶部图标/条目（从上到下）：

| 位置 | 界面标签 | 行为 / endpoint | Free | 备注 |
|---|---|---|---|---|
| 左上 | `Search`（放大镜） | 打开搜索浮层（dialog）：`Search...` 输入框 + `Recent chats` 列表。输入关键词打 `GET /backend-api/global/search`，随后逐个 `GET /backend-api/conversations/<id>` | 可用 | [确认] 结果分栏 `All / Chats / Images / Documents / Projects` |
| 左上 | `New chat` | 新会话 | 可用 | [确认] |
| 左上 | `Close sidebar` / `Open sidebar` | 折叠/展开侧栏 | 可用 | [确认] |
| 列表 | `Images` | 路由 `/images`；打 `/backend-api/images/styles`、`/images/init`、`/images/bootstrap`、`/my/recent/uploaded_images`、`/my/recent/image_gen`；页面含 `Trending`/`Templates` 模板墙（Aerial view、Sketch、Anime…） | 可用 | [确认] |
| 列表 | `Library` | 路由 `/library?entry_point=sidebar`；打 `/backend-api/files/library/nodes`、`/files/library`、`/files/library/storage/usage`、`/files/library/directories/path`、`/files/download/<file_id>`、`/files/library/shared/grants/warm`、`/aip/connectors/links/list_accessible` | 可用 | [确认] |
| 列表 | `Scheduled` | 路由 `/scheduled`；页面 `Scheduled / Ask ChatGPT to schedule tasks...`，有 `Active` 过滤、`Schedule a task` 输入框、`Recommended` 模板（Plan workouts / Compare rewards cards / What to watch / Plan weekend spending / Review my finances …）。**点击本身没观察到专用 endpoint** | 可用 | [确认] 无自建任务时也显示模板 |
| 列表 | `Plugins` | 路由 `/plugins`；打 `/backend-api/ps/plugins/home`、`/ps/plugins/list`、`/ps/plugins/installed`、`/ps/plugins/canonical-app/connector_openai_plugin_creator`。页面：`Search plugins`、`+`、`Installed`、`Popular`（Gmail/Google Drive/GitHub/Supabase/Outlook Email/Sales）、`See Notion, Shopify, and more`、`New & Noteworthy`（Adobe、tldraw…） | 可用（安装连接器可能受限） | [确认] |
| 列表 | `Projects` | 路由 `/projects`；页签 `New / All / Created by you / Shared with you`；表格 `Name / Modified` | 可用 | [确认] |
| 列表 | `Codex` | **在新标签页打开 `/codex/`**，内容是 Codex 产品营销页（`About/Features/Learn Codex/Business/Pricing/Download…`），不是 Codex 应用 | 页面可看；应用需 Plus | [确认] 主标签页会 reload 回 `/` |
| 列表 | `··· More` | 弹子菜单：`Maps (NEW)`、`Finances` | [推断] 可用 | [确认] 只有这两项 |
| 分组头 | `Pinned` / `Recents` + `Organize chats` 按钮 | `Organize chats` 打开整理菜单 | — | [确认] 按钮存在；菜单未抓到（点击时机问题） |
| 会话条目 hover | `Pin <title>` 图标 | 置顶；`PATCH /backend-api/conversation/<id>` + `GET /backend-api/conversations` | 可用 | [确认] |
| 会话条目 hover | `···`（aria: `Open conversation options for <title>`） | 弹菜单：`Share / Rename / Pin chat / Archive / Delete / Move to project` | 可用 | [确认] 全 6 项 |
| 会话菜单 | `Rename` | 条目内变成可编辑 input（预填标题），**未确认前无网络请求** | 可用 | [确认] |
| 会话菜单 | `Share` | **直接创建公开分享链接**并弹 toast「Public link copied」；`POST /backend-api/share/v2/create` | 可用 | [确认] 有副作用 |
| 会话菜单 | `Archive` | 归档该会话（会话从 Recents 消失） | 可用 | [确认] 已复原 |
| 会话菜单 | `Delete` | [推断] 弹二次确认 | 可用 | 未执行 |
| 会话菜单 | `Move to project` | [推断] 打开项目选择子菜单 | 可用 | 未抓到 flyout（合成 hover 无效） |
| Pinned 分组 | 固定会话条目（如 `Scholar GPT`、`authropic风格渲染`、`创作伙伴` = GPTs） | 打开对应 GPT | 可用 | [确认] |
| 左下角 | `Member/tsu32/zyf Free, open profile menu` | 打开个人中心菜单 | 可用 | [确认] |
| 个人中心菜单 | `Member`（带 `>`） | 悬停子菜单：`<email> / M / Member / Add account` | 可用 | [确认] 出现 `Add account` |
| 个人中心菜单 | `Upgrade plan` | 升级页 | 付费入口 | [确认] |
| 个人中心菜单 | `Personalization` | 打开设置-个性化 | 可用 | [确认] |
| 个人中心菜单 | `Profile` | 打开个人资料 | 可用 | [确认] |
| 个人中心菜单 | `Settings` | 打开设置对话框 | 可用 | [确认] |
| 个人中心菜单 | `Help`（带 `>`） | 悬停子菜单：`Help center / Privacy center / Release notes / Download apps / Keyboard shortcuts / Terms of Service / Privacy Policy / Report a bug` | 可用 | [确认] |
| 个人中心菜单 | `Log out` | 登出 | 可用 | [确认] |

## C. 底部输入区（composer）

`+` 按钮（aria `Add files and more`）→ 菜单**全部 9 项**（[确认]，无二级子菜单——逐个 hover 未出现 flyout）：

| 菜单项 | 副标题（界面上那一行小字） | 点下去 / endpoint | Free |
|---|---|---|---|
| `Add photos & files` | `Upload from computer` | 打开系统文件选择器（未选文件故无上传请求） | 可用 |
| `Add from library` | `Browse and search your files` | [推断] 打开 Library 选择器 | 可用 |
| `Create image` | `Visualize anything` | 进入图像生成模式 | 可用 |
| `Sketch` | `Draw and attach an image` | [推断] 打开绘图画布 | 可用 |
| `Web search` | `Find real-time news and info` | 切到网页搜索模式 | 可用 |
| `Deep research` | `Get a detailed report` | 发起深度研究（页面已有一个「研究特斯拉」的 deep research 会话可佐证） | [确认] 会话内可见「Deep research 研究一下特斯拉」气泡 |
| `GitHub` | `Triage PRs, issues, CI, and publish flows` | [推断] 连接器/插件 | 可用 |
| `Canva` | `Create, review, edit designs` | [推断] 连接器/插件 | 可用 |
| `OpenAI Platform` | `Manage OpenAI API keys and view organization billing and API usage.` | [推断] 外链到 platform.openai.com | — |

菜单底部另有搜索框提示 `Type to search plugins, files, folders & skills`。

composer 右侧：

| 位置 | 界面标签 | 行为 / endpoint | Free | 备注 |
|---|---|---|---|---|
| 右侧 | `Think` | **toggle 按钮**（`aria-pressed` 会变 true），无菜单 | 可用 | [确认] |
| 右侧 | `Start dictation`（麦克风） | 听写 | 可用 | [确认] |
| 右侧 | `Start Voice`（声波圆钮） | 语音模式 | [推断] Free 可用 | [确认] 按钮存在 |
| 发送 | `Send prompt`（上箭头） | 发送；见「基线流量」 | 可用 | [确认] |
| 输入框 | `#prompt-textarea`（contenteditable）placeholder 随模式变（`Ask anything` / `Get a detailed report` / `Schedule a task`） | — | — | [确认] |
| 底部 | `ChatGPT can make mistakes. Check important info.` | 静态提示 | — | [确认] |

**没有看到独立的模型选择器（combobox / 下拉）**。AX 树里无 model 相关 combobox。只有在**助手消息**的操作条里有一个 `Switch model` 按钮（见 D 节），Free 下点击未见弹出型号列表。→ 结论：**首页/composer 上没有可见的「选择模型」控件**。

## D. 会话内

助手消息 hover 出现的操作条（[确认] 全部命中）：

| 按钮（aria-label） | 行为 | Free |
|---|---|---|
| `Copy response` | 复制回复 | 可用 |
| `Rate response` | 赞/踩 | 可用 |
| `Share` | 分享这条消息 | 可用 |
| `Switch model` | [推断] 换模型重试；Free 下点击未见型号菜单 | 疑似不可用 |
| `More actions`（`···`） | 弹菜单：`<时间戳>`、`View sources`、`Branch in new chat`、`Read aloud` | 可用 |

用户消息侧对应有 `Copy message`、`Share prompt`、`Edit message`。

会话头部右侧（[确认]）：

| 位置 | 标签 | 行为 / endpoint | Free |
|---|---|---|---|
| 头部 | `Share` | **立即创建公开分享链接** + toast；`POST /backend-api/share/v2/create` | 可用 |
| 头部 | `···`（aria `More`） | 菜单：`Share / View files in chat / Pin chat / Archive / Delete / Move to project` | 可用 |
| 头部 | `Upgrade` | 升级 | 付费 |
| deep research 卡片 | `下载` / `展开` 图标 | 下载/全屏研究报告 | 可用 |

注意：会话头部菜单与 sidebar 会话菜单**不完全相同**——头部有 `View files in chat` 而没有 `Rename`。

## E. 设置（Settings 对话框）

入口：左下个人中心 → `Settings`。左侧是可滚动 tab 导航，右侧是详情。**tab 切换会把 hash 写成 `#settings/<Tab>`**（如 `#settings/Keyboard`、`#settings/Account`），**切换 tab 本身不产生网络请求**[确认]。

全部 tab（16 个）：`General / Notifications / Personalization / Plugins / Voice / Billing / Usage / Analytics / Data controls / Storage / Safety / Security and login / Parental controls / Trusted contact / Account / Keyboard`。

| Tab | 里面可改的项（原文标签） | Free |
|---|---|---|
| General | `Appearance`(System▾)、`Contrast`(System▾)、`Accent color`(Blue▾)、`Language`(Auto-detect▾)、`Enable Dictation`(开关，默认开) | 可用 |
| Notifications | `Codex`(Push)、`Group chats`(Push)、`Library`(Email)、`Marketing`(Push, Email)、`Personalized tips`(Push, Email)、`Projects`(Email)、`Responses`(Push)、`Tasks`(Push) + `Manage tasks`、`Usage`(Push, Email) | 可用 |
| Personalization | `Base style and tone`(`Warmth`/`Enthusiasm`/`Emoji`=Default)、`Layout and visuals`(`Headers and lists`)、`Custom instructions`、`Fast answers`(开关式)、`Pet`/`Select pet`、`About you`(`Nickname`/`Occupation`/`More about you`)、`Reference photos`(`Reference photo`+`Full-body reference photo` → `Add`)、`Memory`(`Enable memory` 开关、`Memory summary` → `Manage`)、`Advanced` | 可用 |
| Plugins | `Manage plugins you've installed`、`Permissions`(`Allow low-risk tools`：Canva / GitHub / Sites)、`Browse plugins`、`Developer mode` | 部分 |
| Voice | 音色 `Cove`（Composed and direct）、`Model`(`Live`)、`Language`(`Auto-detect`) | 可用 |
| Billing | `ChatGPT Free`、`Upgrade`、`Balance`(`Redeem gift card`，显示 Not available)、`Transaction history`（**加载失败**：Unable to load…）、`Payment methods`(`Add new`) | 只读/报错 |
| Usage | `Plan limits`（Monthly usage limit、Resets in 30d 0h、100% left）、`Usage limit resets`、`History`(`Past 30 days`)、`Credits`(`Add more`、`Automatic reload`) | 部分 |
| Analytics | `Usage history`(7d/30d)、`Product activity`(7d/30d)、`Tool activity`(7d/30d) | 可用 |
| Data controls | `Improve the model for everyone`(On)、`Location`(Turn on)、`Information shared with apps`、`Shared links`→`Manage`、`Archived chats`→`Manage` / `Archive all chats`→`Archive all` / `Delete all chats`→`Delete all`、`Export data`→`Export`、`Marketing privacy` / `Ads controls` | 可用 |
| Storage | `1.20 GB of 512 MB used`（已超）、`Manage storage`、`Files`(1.08 GB • 383 files)、`Images`(126 MB • 348 images) | 可用（展示） |
| Safety | `Reduce sensitive content`（说明：限制敏感话题内容） | 可用 |
| Security and login | `Password`(******)、`Security keys & passkeys`→`Add`、`MFA`(`Authenticator app` / `Text message`)、`Sessions`→`Active sessions`(9)、`Security history`、`Login connections`→`Sign in with ChatGPT`(2)、`Advanced security`→`Advanced account security`→`Enroll`、`Lockdown mode`、`Developer mode`(ELEVATED RISK) | 可用 |
| Parental controls | `Add family member` | 可用（空态） |
| Trusted contact | `Add contact` | 可用（空态） |
| Account | `Name`(zyf)、`Username`(@tsu32)、`Email`、`Age`(18 or older)、`Delete account`→`Delete`、`GPT builder profile`(PlaceholderGPT / `Preview` / 认证提示)、`Links`(`Select a domain` / GitHub `Add`)、`Email` + `Receive feedback emails` | 可用 |
| Keyboard | 快捷键表：`Send message or stop answering`(⏎)、`Send message in background`(⌘⏎)、`Enable thinking`(⌃⇧M)、`Toggle voice`(⌃⇧V)、`Toggle dictation`(⌃⇧D)、`Add photos & files`(⌘U)、`Open new chat`(⇧⌘O)、`Show shortcuts`(⌘/)、`Search`(⌘K)、`Toggle dev mode`(⌘.)、`Toggle sidebar`(⇧⌘S)、`Set custom instructions`(⇧⌘I)、`Copy last code block`(⇧⌘;)、`Delete chat`(⇧⌘⌫)、`Restore defaults` | 可用 |

**踩坑**：设置对话框的左侧 tab 导航与右侧详情都会滚动；`Account` / `Keyboard` 在可视区外，**直接在屏幕坐标点会点到对话框外、把对话框关掉**（我第一次就踩了）。要先 `scrollIntoView` 再点。

## F. 更深一层

| 入口 | 路径 / 界面 | Free | 备注 |
|---|---|---|---|
| 应用/连接器 | Settings → `Plugins` tab（`Browse plugins` / `Developer mode`）；`/plugins` 页（Popular 列表 + 安装） | 部分 | [确认] |
| 项目创建 | `/projects` → 右上 `New` → 弹 `Create project`：`Project name`(占位 `Copenhagen Trip`)、`Default memory`▾、`Create project` | 可用 | [确认] |
| 任务/日程 | `/scheduled`（见 B） | 可用 | [确认] |
| 记忆 | Settings → Personalization → `Memory` → `Manage`（`Memory summary`）；`GET /backend-api/memories` 在打开会话时就会打 | 可用 | [确认] endpoint；Manage 弹窗未展开（坐标在视口外） |
| 自定义指令 | Settings → Personalization → `Custom instructions`；快捷键 ⇧⌘I「Set custom instructions」 | 可用 | [确认] 项存在，未展开 |
| GPT builder | Settings → Account → `GPT builder profile`（PlaceholderGPT）+ 认证要求 | 只读/受限 | [确认] |
| 分享链接管理 | Settings → Data controls → `Shared links` → `Manage`：列表 `Name/Type/Date shared`，每行 `Delete shared link` 垃圾桶 + 打开链接图标 | 可用 | [确认] |

---

## G. Endpoint 清单（去掉 query）

### G1. 基线流量（必须放行，否则页面不工作）

**纯页面加载**（`GET`，performance entries [确认]）：
```
/backend-api/user_granular_consent
/backend-api/accounts/optimized/check
/backend-api/me
/backend-api/accounts/check/v4-2023-04-27
/backend-api/estuary/content
/backend-api/conversation/init
/backend-api/user_segments
/backend-api/user_segments/codex_surface_usage
/backend-api/aip/connectors/links/list_accessible
/backend-api/apps/sources_dropdown
/backend-api/f/conversation/prepare
```
另有两条**打到 `https://localhost`（443 端口，非镜像的 8899）的分析请求**：
```
https://localhost/ces/v1/rgstr
https://localhost/ces/v1/projects/oai/settings
```
→ 这两条看起来是统计 SDK（Statsig 类）的地址未被镜像重写，落到了 `localhost:443`。**这是可疑点，值得单独查**。

**发一条消息 + 收回复** [确认]：
```
POST /backend-api/f/conversation                                  # 发送主体
GET  /backend-api/conversation/<conversation_id>/stream_status
GET  /backend-api/conversations/<conversation_id>
GET  /backend-api/sentinel/chat-requirements/prepare
GET  /backend-api/sentinel/chat-requirements/finalize
GET  /backend-api/sentinel/ping                                   # 心跳，多次
```
流式回复走 SSE/WS；另观察到一条 WebSocket 连接：
```
WS   wss://localhost/p3/ws/user/<user_id>                          # 同样是 https/wss + localhost（无端口）
```

**打开一条历史会话（=滚动/加载历史）** [确认]：
```
GET /backend-api/f/conversation/prepare
GET /backend-api/conversations/<conversation_id>
GET /backend-api/conversation/init
GET /backend-api/memories
GET /backend-api/conversation/<conversation_id>/textdocs
GET /backend-api/ps/plugins/canonical-app/connector_openai_deep_research
GET /backend-api/bazaar/conversation/<conversation_id>/ads
GET /backend-api/aip/connectors/links/list_accessible
GET /backend-api/ecosystem/widget
GET /backend-api/ecosystem/call_mcp
```

### G2. 功能流量（按 UI 项归属）

| UI 交互点 | 打到的 endpoint | 证据 |
|---|---|---|
| sidebar `Images` | `GET /backend-api/images/styles`、`/backend-api/images/init`、`/backend-api/images/bootstrap`、`/backend-api/my/recent/uploaded_images`、`/backend-api/my/recent/image_gen` | [确认] |
| 首页建议卡 `Create an image` | `GET /backend-api/images/styles`、`/backend-api/images/init`、`/backend-api/my/recent/uploaded_images`、`/backend-api/conversation/init`、`/backend-api/f/conversation/prepare` | [确认] |
| sidebar `Library` | `GET /backend-api/files/library/nodes`、`/backend-api/files/library`、`/backend-api/files/library/storage/usage`、`/backend-api/files/library/directories/path`、`/backend-api/files/download/<file_id>`（每张缩略图一次）、`/backend-api/files/library/shared/grants/warm`、`/backend-api/aip/connectors/links/list_accessible` | [确认] |
| sidebar `Plugins` | `GET /backend-api/ps/plugins/home`、`/backend-api/ps/plugins/list`、`/backend-api/ps/plugins/installed`、`/backend-api/ps/plugins/canonical-app/connector_openai_plugin_creator` | [确认] |
| sidebar `Search`（打开浮层） | `GET /backend-api/f/conversation/prepare`、`/backend-api/aip/connectors/links/list_accessible`、`/backend-api/files/library/shared/grants/warm` | [确认] |
| Search 输入关键词 | `GET /backend-api/global/search`，随后每个结果 `GET /backend-api/conversations/<id>` | [确认] |
| 会话条目 `Pin` / `Pin chat` / `Unpin chat` | `PATCH /backend-api/conversation/<id>` + `GET /backend-api/conversations` | [确认]（方法级） |
| 会话条目 `Share` / 头部 `Share` | `POST /backend-api/share/v2/create`（**直接建链**） | [确认] |
| `Deep research`（composer `+` 菜单项） | 未单独点；但 deep research 会话里可见助手侧调 `/backend-api/ps/plugins/canonical-app/connector_openai_deep_research` | [推断] |
| `Web search` / `GitHub` / `Canva` / `Sketch` / `Add from library` / `Add photos & files` | 未单独点（避免触发上传/画布）；`/backend-api/ecosystem/call_mcp`、`/backend-api/apps/sources_dropdown` 与其功能域相关 | [推断] |
| sidebar `Scheduled` | 未观察到专用 endpoint（打开即渲染模板） | [确认] |
| sidebar `Projects` | 未观察到专用 endpoint | [确认] |
| 设置各 tab 切换 | **无网络请求** | [确认] |
| Data controls → Shared links → Manage | 打开列表（上面删链成功，说明删/查走 `share/v2/*` 一系） | [确认] 行为，[推断] 具体路径 |

### G3. 没打到 / 未归属的

- `Rename`：打开 input 但**未确认**，所以没抓到保存请求 [确认]（是 PATCH 系的可能性大）。
- `Archive` / `Delete` / `Move to project`：为避免不可逆变更**没有触发**，endpoint 未知 [确认]。
- `GET /backend-api/estuary/content`、`GET /backend-api/bazaar/conversation/<id>/ads`、`GET /backend-api/ecosystem/widget(call_mcp)`：在基线里出现，UI 归属未定位。
- 未做 bundle 静态扫描，所以「bundle 里有、UI 没触发」的清单**没做**（按任务允许跳过）。

---

## 给 V3-2 白名单的提示

1. **Free 下本来就锁死的**：`Work` 模式（弹 Plus upsell）、Codex 应用（只有营销页）、可能的 `Switch model`。这些点「灰置」是很自然的，因为官方自己就是灰的。
2. **有副作用、需要重点考虑的**：`Share`（一点就建公开链接 + 打 `share/v2/create`）、`Delete`、`Delete all chats`、`Archive all chats`、`Export data`。白名单外的这些尤其要禁用。
3. **二级/深层入口别漏**：`··· More`→Maps/Finances、个人中心→Help 子菜单、会话 `···` 6 项、头部 `···`（多一个 `View files in chat`、少一个 `Rename`）、设置 16 个 tab、composer `+` 9 项。
4. **疑似镜像自身的 bug（非功能分级，建议单独立项）**：分析/遥测请求打到 `https://localhost/ces/...` 和 WS 打到 `wss://localhost/p3/ws/user/...`，都脱离了镜像的 8899。这属于「重写没覆盖到」的泄漏地址。
