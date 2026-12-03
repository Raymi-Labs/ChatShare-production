# V3-2 功能分级：计划（2026-10-11）

状态：**架构、判据、白名单都已落地**（UI 清单已由独立调研补齐，见
`notes/v3-2-interactions.md`）。等一声开工令即可实现。

## 0. 一句话

白名单是对的，但它**必须是两层**：传输层是墙（默认拒绝，我们看得见每个请求），
UI 层是礼貌（尽量让用户点不到不存在的功能）。把白名单只做在 UI 上一定漏——
上游加一个新按钮，我们就漏一个洞。

## 1. 三个层次，三种做法

| 层 | 位置 | 强度 | 做法 |
| --- | --- | --- | --- |
| **墙** | `mirror/` 出站判定 | 真拦得住 | 路径白名单，名单外 **403 且不建立到上游的连接** |
| **数据** | 响应改写一条 | 前端原生地不显示 | `GET /backend-api/models` 里删掉不允许的模型与 `enabled_tools` 条目 |
| **外观** | 极少量 CSS 注入 | 只是提示 | 常驻按钮（sidebar、设置项、分享）灰置 + tooltip |

**为什么墙是硬的**：V3-1 回退时保住了"真 token 不下发"（`screen.py`），浏览器手里只有
替身，绕不开我们去直接调上游。**哪天把 token 也放开，V3-2 就退化成纯装饰。**

**为什么数据层优先于 CSS**：菜单是**列表**，列表里少一项是前端自己的原生表达方式，
不像"被人改过"。CSS 遮 DOM 要匹配 class，上游一改版就静默失效——V3-1 正是死在这个模式上。

## 2. 判据：会话级开放，账号级关闭

我们让所有人共用一个号，所以：

- **会话级**（对话、消息、附件、生成物）→ 开放，V3-3 会按乘客隔离。
- **账号级**（记忆、自定义指令、项目、图库、分享链接、连接器、账号设置）→ 默认关闭。
  理由不是"危险"，是**它们绕过 V3-3**：共享账号时，账号级功能天然互相污染。

## 3. 白名单（按调研到的界面项逐条落到 endpoint）

### 开放

| 界面项 | endpoint |
| --- | --- |
| 页面加载 / 开聊天 | `user_granular_consent`、`accounts/optimized/check`、`me`、`accounts/check/v4-2023-04-27`、`conversation/init`、`user_segments*`、`f/conversation/prepare` |
| 发消息（流式） | `POST f/conversation`、`conversation/<id>/stream_status`、`conversations/<id>`、`sentinel/chat-requirements/{prepare,finalize}`、`sentinel/ping` |
| 会长话/重新生成/编辑/复制 | 同上传（`f/conversation` + `conversations/<id>`） |
| 重命名 / 置顶 / 归档 / 删除**自己的**会话 | `PATCH conversation/<id>`、`conversations` |
| 生图 | `images/{styles,init,bootstrap}`、`my/recent/image_gen`、`my/recent/uploaded_images` |
| 文件上传（附件） | 上传与 `files/download/<id>` |
| 网页搜索 | `f/conversation`（工具意图在请求体里） |
| 深度研究 | `ecosystem/widget`、`ps/plugins/canonical-app/connector_openai_deep_research`、`/sandbox/*` |
| 临时会话（建议做成推荐入口） | `conversation/init` + 不落库的会话 |

### 关闭

| 界面项 | 依据 |
| --- | --- |
| 分享 / `Share` / `Share prompt`（`POST share/v2/create`） | **一点就建公开链接，有副作用且指向我们的账号内容**——实测确认，agent 误触就建出来了两条 |
| 删除 / 清空 / `Archive all chats` / `Delete all chats` / `Export data` | 有副作用且不可逆 |
| `Library` / `Images`（sidebar 的图库，不是"生图"） | 账号级：`files/library/*`，一个乘客看得到所有人的生成物 |
| `Personalization`（`Custom instructions`、`Memory`、`About you`、`Reference photos`、`Pet`） | 账号级 → 跨乘客污染 |
| `Projects`（含 `Move to project`） | 创建物账号级可见 |
| `Plugins` / 连接器（`ps/plugins/*`、`apps/*`） | 第三方授权绑到我们的号上 |
| 设置里的 `Billing` / `Usage` / `Security and login`（MFA、Lockdown、Developer mode）/ `Account` | 那是号主的账号与口令 |
| `Data controls`（`Shared links`、`Archived chats`） | 同上，且涉及全账号操作 |
| `Voice` / `Start Voice` | 实时音频走 WS，**我们没有中继** → 技术上不可用，显式关掉比让它神秘失败好 |
| `Scheduled`、`Codex`、`Maps`、`Finances`、`Switch model` | 前两个未观察到专用请求 / 打开的是营销页；后三个官方本来就灰，跟着灰最省事 |

## 4. 调研修正（推翻了我先前的假设，都要按实测来）

1. **Free 的首页/composer 上根本没有可见的模型选择器**——AX 树里没有 model combobox，
   只有助手消息操作条里一个 `Switch model`（官方本来就灰）。所以"模型分级"不是主要闸门；
   `/backend-api/models` 的价值在于**它驱动 `enabled_tools`**，也就是"+"菜单里有哪些工具。
2. **"+"菜单是 9 个平铺项，没有二级菜单**（`Add photos & files` / `Add from library` /
   `Create image` / `Sketch` / `Web search` / `Deep research` / `GitHub` / `Canva` /
   `OpenAI Platform`），底部一个搜索框。比预想的简单得多。
3. **记忆在基线流量里**：打开一条会话会拉 `GET /memories`。也就是说它属于"必须放行否则
   页面不工作"的那一组 —— 但它是**账号级**的，会把号主的记忆注入每个乘客的对话，
   而且乘客的写入会污染所有人。**这条要从基线里摘出去，但必须实测摘掉后页面还能不能工作。**
   这是白名单里唯一一处"和基线冲突"的地方，不允许拍脑袋。
4. **生图允许 + 图库关闭 = 能生成、不能浏览**。生成物仍然落在账号级图库里，最终可见性
   由 V3-3 的文件隔离兜住。这个组合是刻意的，不是矛盾。

## 5. 代码增量（文件级，预计很小）

1. **`mirror/policy.py`（新）**：一份数据 = 白名单。路径前缀 → 功能名；允许的模型 slug；
   允许的 tool id。每项带中文名，给日志和错误体用。
2. **`mirror/app.py`**：出站前判一次路径。不在白名单 → 直接 403，**不建立到上游的连接**。
3. **一条新的响应改写**：`/backend-api/models` 的 JSON，删模型、删 `enabled_tools`。
   （继"URL 改写 / Set-Cookie / 深度研究映射"之后的第四类改写，按项目纪律要单独一条规则
   + 专门的测试。）
4. **拒绝日志**：一行结构化记录（路径 + 归属功能 + 时间）。**上游上新功能时，我们自己
   没分类过的路径会出现在这里** —— 它就是把新功能归类进白名单、或明确关掉的输入。

## 6. 测试与验收

- 白名单外的路径 → 403，**且假上游的 `seen` 里没有这条请求**（证明是墙不是提示）
- 白名单内的路径 → 照常通
- `/models` 过滤后：模型数、`enabled_tools` 内容正确，且 JSON 仍可解析
- 账号级路径（设置、记忆、分享、图库）逐条被拒
- 真浏览器：允许的功能正常；不允许的功能点不到（或灰置）
- **部署时**（真域名 + 443）：确认没有任何请求逃到裸主机名（见下面的已知疑点）

## 7. 明确不属于 V3-2

- **用量/速率分级**（每人每天多少条、多少张图）→ V3-4，按拼车席位切分。与 V3-2 正交。
- **会话隔离** → V3-3。

## 8. 已知疑点（记录下来，不在 V3-2 修）

调研时观察到两条请求打到了 `https://localhost/...` 和 `wss://localhost/p3/ws/user/<id>`，
**脱离了镜像的 8899**。机制基本清楚：前端有把**裸主机名**当 URL 主机拼接的代码路径，
而我们的裸主机名改写**故意不带端口**（那条规则本来是为 `location.hostname` 比较服务的）。
**生产上 443 是隐含的，所以大概率自愈，本地非标准端口才暴露**——且坏的只有遥测和
WebSocket 两条我们本来就不中继的路径。结论：不在这里改，但**部署时用真域名验一次
"没有请求逃出去"**，作为一项验收。
