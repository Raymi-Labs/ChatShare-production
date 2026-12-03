# 深度研究交互与请求覆盖

## 待办：存量账号接入（2026-10-19 用户决定延后）

账号接入受管理 Linux Chrome 留到明早另行决策；本轮历史加载与研究提速修复不执行迁移。
最终交接必须提醒这项尚未完成，不能因两个 bug 修复而勾销。

接入前后需要逐项核验的牵连面：

- 管理控制台：账号卡/VM 成员、槽位映射、出口与身份验证状态，导入失败保留旧凭据。
- 浏览器与镜像：真实身份、套餐、设备档案和同一出口一致；绑定与凭据版本更新后 Gate 正确轮换。
- 自动恢复：普通 access-token 刷新与完全掉登录后的重新捕获分开；后者仅允许身份已核验的 Linux Chrome 账号。不是自动回复聊天。
- 后台任务：新版 worker、同步/探活/捕获/导出、同 VM 互斥、过期租约拒绝、30 分钟恢复限频和失败可见性。不能直接重启旧 worker。
- 安全与回退：管理员/Origin/一次性票据、跨账号拒绝、原始 CDP/VNC 不暴露公网；保留 profile、业务数据与审计，映射回退须核对后续版本。
- 业务回归：接入后真实聊天、图片、历史、研究和配额不退化；连续回复、刷新、重启后登录态与总掉线恢复分别验收。

上述是待验清单，不表示运行环境已安装五个 runtime、已完成映射或已恢复自动捕获。
安装、导入与回滚细节以 [Linux Chrome 操作说明](../deploy/linux-chrome/README.md) 为准；不在文档中保存任何登录凭据。

## CS Debug 接手复核（2026-10-18）

### 上传处理流修复补充

真实上传观测为文件存储 201、处理接口 200，但该接口在 `text/event-stream` MIME 下返回三条换行结束的 JSON 对象，并非 `data:` SSE。仅把 codec 改成 SSE 仍会触发 `incomplete SSE event`。现在只有精确 POST `backend-api/files/process_upload_stream` 允许在第一条内容处识别 JSON-lines；逐条完整解析、脱敏并保留 JSON-lines 格式。标准 SSE 保留原处理，其他接口不能借 MIME 使用此路径。混合格式、损坏 JSON、缺少终止换行的尾部继续拒绝。

新增回归先复现同一异常，再通过。修复后 mirror 全量 983 passed（68.83s）；包含跨席位 Gate=0、每个传输分块位置的凭据脱敏及截断拒绝。临时结构诊断已移除。此处测试结果不代替公网图片发送和读图验收。

随后真实上传、发送和模型读图已通过，但发送后的附件预览仍失败：`files/download/file_*` 返回 JSON 描述符，被二进制分支透传，图片 URL 留在官方域名。该精确下载路径现在对 JSON MIME 使用原有 JSON 解析/脱敏/改写，对真实二进制继续透传。新增回归先证明凭据与官方 URL 会漏过，再验证修复及跨席位 Gate=0。最新 mirror 全量 **984 passed / 68.72s**；修复已部署 `v3.0.2-beta.4`，预览公网复验进行中。

### 研究入口与生成验收

`1cf97aee` 已部署跳板动态 `mcp-app-*` TLS vhost，保留独立 origin、上游证书校验和未知 SNI 拒绝。证书自动续期 dry-run 通过。真实浏览器新建研究、进入研究中、生成完整报告均已观测；恢复限额后重新读取报告正文2183字符。运行容器已移除研究豁免，真实 quota init 返回剩余46；限额/归属本地28项通过。没有消耗46次额度来制造真实429。

证据限制：并发标签页出现路由变动，最后补拍的可见报告截图失败；`work/research-edge/research.png` 被上传页覆盖，不能作为研究截图。原有生成与正文观测有效，但未验证不间断实时完成推送、导出下载。本次不能宣称全部研究控制动作均已验收。

最终图片复验：beta.4 中上传、发送、模型读图，以及刷新后的附件预览和答复恢复均通过。下载描述符200、图片200 image/png、实际附件自然尺寸200×120，前端以blob渲染。同期会话列表上游429独立存在，单会话详情200；未把列表错误宣称为已修复。

- `932788b5` 已合并 Codex 修复；原会话部署后仍复现图片上传失败。
- `backend-api/files/process_upload_stream` 的成功 POST 响应是 SSE，不能作为 JSON 解码。响应计划仅为该观测接口增加 SSE 分支，其他私有 JSON 接口不能凭 MIME 改变 codec。合成 ASGI 回归覆盖上传事件、跨席位拒绝，另覆盖 session 的 MIME 边界。
- 当前浏览器仍生成动态 `mcp-app-<id>.chat.chatshare.tv` iframe，组件未呈现。动态子域 TLS 探针返回 `tlsv1 unrecognized name`，既有 connector 子域对照返回 200；这不是完整研究 E2E 通过。
- OVH 运行容器仍设置 `MIRROR_QUOTA_OFF=deep_research`。修复发布后须重新验证图片上传、缩略图和模型读图；入口支持动态子域后才能验证研究组件、启动与结果。最后恢复限额并复验，不能先把任务标为完成。
- 本轮主 Agent 全量复测：mirror 977 passed（68.14s）；carpool 982 passed、1 条 Starlette 依赖弃用警告（60.99s）。生产修复尚待发布批准。

## v3 最终复审修复（2026-10-18）

mirror 的研究关系由发送 SSE 中的 tool 创建消息登记，绑定账号 ledger 和当前 seat binding。
可信 parent history 只能给已有 invocation 增加完成 report，不能创建关系；浏览器参数和列表均不是授权来源。
`call_mcp` 仅接受精确 app/method/schema；get_state、skip_sleep、pause、stop 校验 parent/tool/session，
export 另需已登记 report 与 pdf/docx 类型。未知工具、参数及 subscribe 保持拒绝。列表只返回已登记关系。
缺少可靠创建/完成消息的旧研究保持拒绝，需要脱敏协议样本才能增加解析适配；不能用客户端 ID 补登记。
本轮仅合成 ASGI 验证，未证明真实 initialize、spaces 或 p3 的依赖与可用性。

`MIRROR_CAPABILITIES` 指向 version=1 的非秘密 JSON，模板见
`mirror-mvp/capabilities.example.json`。能力逐项声明 `origin/app/method/route/resource_scope/response_codec`、
`query_keys` 和完整 `body_schema`。`route` 是精确路径或只带 `{conversation_id}` 的对象路径，不能写前缀。
app 从已路由 origin 推导：sandbox 为 `deep-research`，`backend-api/apps/<app>/...` 为对应 app，其他为 `chat`。
公开能力走无账号凭据 Gate；私有能力仅允许带归属检查的 conversation GET/HEAD。所有未知能力默认拒绝。
样例默认空清单；initialize/spaces/p3 不因本轮自动开放。公开图标需要按已确认的精确 URL 声明 public/bytes，
仅靠 MIME、后缀或 `app` 自报不能拿到私有通道的字节豁免。

响应计划区分 bytes/JSON/HTML/text/SSE/none：授权文件下载保持实体字节，只有文本计划重写。
HEAD/204/304 无实体不解码；curl 解压后的流去掉原编码和压缩长度，206 保留 range 信息。
拒绝/转换日志使用 trace、origin class、Host、method、route template、stage/reason、upstream_status/status；
不记录 query、请求正文或认证材料。乘客 WS 仍在上游连接前拒绝；对象级 get_state 轮询经过同一研究关系检查。
WS 必须配置 public_origin，并与入站 Origin 精确相等；未配置、缺少或不匹配时，包括 owner 在内均拒绝。



## 当前复核（2026-09-19）

此前“能生成报告”的证据不覆盖全部交互。本轮发现 Start 和导出被镜像的研究控制授权列表拦为 404，说明需要按用户动作逐项验收。下文旧调研保留为历史记录，不代表当前完成状态。

| 用户动作 | 官方组件请求／行为 | 本轮状态 |
|---|---|---|
| 生成计划 | conversation SSE、widget、get_state、subscribe | 已实测 |
| Start | skip_sleep，参数 session_id | 已修；真实 200 后提前进入运行 |
| 编辑计划／更新 | 编辑用 pause；Update 通过 requestTargetedReply 回到输入框，后续仍是生成请求 | Update 已显示目标研究标题；pause 真实请求返回 200/isError=false；完整修改再提交与计划 Edit 待验 |
| 取消计划／停止研究 | stop，参数 session_id | Stop 真实 200，随后显示 Research stopped；计划 Cancel 待验 |
| Word／PDF | export，session_id、可选 report_message_id、export_type | 已修并实际下载；PDF 3 页，DOCX 结构与正文解析通过 |
| Markdown | 当前报告正文生成浏览器 Blob | 已下载 7987 字节，正文非空 |
| 复制正文／表格 | 浏览器 clipboard | 复制正文与 Markdown 一致；表格待验 |
| 展开报告／目录／来源活动 | requestDisplayMode、界面状态、get_state | 待逐项验证 |
| 报告图片 | get_inline_images，session_id、asset_pointer_links | 官方 bundle 已确认；真实图片样本与归属校验待完成 |
| Library 预览删除 | delete，空 arguments | 仅 bundle 发现；未执行、不开放删除 |

导出并非放开任意 MCP 工具：仍要求原用户、权益代次、账号、parent、tool message、session 一致。携带报告 ID 时，必须与原 parent 上游权威 widget_state 中的报告相符。已有未知控制拒绝、过期试用拒绝和不额外扣次规则继续有效。分享链接不作为访问他人研究的旁路。

真实证据留在忽略目录 `work/predeploy-live/plus-research-demo/`；其中带 `private` 的文件含真实上游标识，不得提交。覆盖状态只按实际请求和最终操作结果更新，不能以 HTTP 200 或 bundle 中存在按钮替代成功验收。

## 历史调研


日期：2026-09-13。调研对象：`https://free.xyhelper.cn`（用户指定的参考产品）。
方式：真实浏览器浏览其免费车队、进入镜像、点选「深度研究」跑一轮、抓取网络请求与
其返回的官方 bundle。**只读调研，未做任何越界操作。**

## 1. 参考产品的深度研究是什么

**它用的就是官方原生页面，没有自研 UI。** 依据：

| 观察 | 证据 |
|---|---|
| 侧栏多出一个「深度研究」入口 | `link 深度研究 → /deep-research`（`data-testid="deep-research-sidebar-item"`） |
| 该路由是官方页面 | 进入后是官方文案「准备好了，随时开始 / 提出复杂问题，获取带来源的完整报告。」+ 官方推荐提示词 |
| 入口也在输入框「+」菜单里 | 菜单项「深度研究 — 获取详细报告」，与「网页搜索」「创建图片」并列 |
| 全部走官方接口 | 网络日志里没有任何自研研究端点：只有 `/backend-api/f/conversation`、`/backend-api/conversation/{id}/stream_status`、`/backend-api/my/recent/deep_research_reports` |
| 它能出真报告 | 实测跑完一轮，产出带来源引用的完整报告 |

**关键机制：深度研究是一个官方 ecosystem widget（沙箱小应用），不是主页面 DOM。**

官方前端在运行研究回合时请求：

```
GET /backend-api/ecosystem/widget
      ?force_local=false
      &uri=connectors://connector_openai_deep_research
      &template_pointer=internal://deep-research
      &resource_path=/Deep Research App/start
```

返回一个 JSON 描述符（我们这边实测 **13.76 MB**），字段包括
`html`（widget 的完整文档）、`is_verified_first_party`、`name`（"Deep research"/「深度研究」）、
`hide_composer`、`height_hint`、`widget_session_behavior`、`csp`、`permissions` 等。
该描述符由官方前端渲染进一个沙箱 iframe。

widget 的**静态资源**从独立主机加载，参考产品把它做成了自己域名下的子域：

```
POST https://connector_openai_deep_research.xyhelper.cn/cdn-cgi/rum        => 204
GET  https://connector_openai_deep_research.xyhelper.cn/assets/adapter-*.js
GET  https://connector_openai_deep_research.xyhelper.cn/assets/apply-csp-*.js
```

（这两个 JS 是官方深度研究的真实 bundle，内部引用
`oaisdmntpraueastdr.blob.core.windows.net` 等 OpenAI 资源。）

> 这一条同时**推翻**了本项目 `gateway/research_panel.py` 里的一条既有结论：
> 那里写着「`internal://deep-research` 只是 React bundle 内部的模型标识比较，
> 镜像无法让官方组件渲染」。实测它其实是**widget 模板指针**，官方组件是可以渲染的 ——
> 前提是 widget 接口可达且 connector 子域能提供静态资源。

## 2. 参考产品的匿名化做法（我们缺的一环，已修）

| 端点 | 参考产品返回 | 我们修复前 |
|---|---|---|
| `/backend-api/me` | `email: "0830-3\|2026-10-13 14:45:01"`、`name` 同、`phone: "+1911"` | `email: ""`、`phone: ""` |
| `/api/auth/session` | `user: {name: "111111", iat, mfa}` | `user.email: ""` |

官方前端有一条不变量：**user 必须至少有 email 或 phone**。我们把两者都置空，前端在
渲染时抛错（实测控制台：`User should have either email or phone number, but none are
present`），而那个异常会带走依赖用户状态的整块 UI —— 组合框左侧「+」工具菜单在内，
**深度研究入口正是它的一项**。

参考产品的做法是**替换**而不是清空：给一个稳定的合成标识。已按此修复（见 §4）。

## 3. 我们这边的现状（修复前 → 修复后）

| 项 | 状态 |
|---|---|
| `/backend-api/ecosystem/widget` | **已经通了**。我们的 catch-all 反代把它透传，返回 200 / 13.76 MB / `name: "Deep research"`。上游是愿意给我们这个 widget 的 |
| 账号配额 | 上游按 `feature_name` 给额度，参考产品列表页的徽章就是这个：`deep_research: 5`、`file_upload: 2`、`paste_text_to_file: 3`、`image_gen: 3`、`reason: 7`（连免费车都有 deep_research 额度） |
| session 身份形状 | 修复前违反官方不变量（见 §2）→ **已修**，该错误已从控制台消失 |
| 「+」工具菜单 | **仍未渲染**。这是当前唯一挡在深度研究入口前面的东西 |
| connector 子域 | **我们没有**。参考产品把 `connector_openai_deep_research.<域名>` 解析到自己服务器上 |

## 4. 本次已落地的代码改动

`gateway/identity.py` 新增 `mirror_email(user_id)`：以 **user id** 为键派生
`<sha256 前 16 位>@mirror.invalid`（RFC 2606 保留后缀，保证不可达）。

三处调用点统一（必须一致，否则 React 水合不一致）：
- `build_session(anonymize=True)` → `/api/auth/session` 与 client-bootstrap
- `sanitize_session()` → bootstrap 重写
- `reverseProxy._scrub_identity_fields()` → `/backend-api/me` 等透传 JSON

键取 user id 而不是 account id，因为 user id 是三个端点唯一都有的公共标识。

验证：`/api/auth/session` 与 `/backend-api/me` 都返回同一个
`274425ee53b54aa3@mirror.invalid`；控制台里那条不变量错误消失。
单测 1233 通过（含 3 条新增：合成值非空且非真实、跨渲染稳定、跨用户不同）。

## 5. 复刻还差什么

### 5.1 「+」菜单：已经有了

先前的「菜单不渲染」是**我的检测错误**：我在英文界面上找中文串「深度研究」，而
我们镜像跑的是英文包。实际菜单项一直都在，且**已经包含**：

```
Add photos & files / Upload from computer / Add from library / Create image /
Web search / Maps / Deep research — Get a detailed report / Sketch / Finances
```

点选后 composer 上出现 `Deep research` chip，模式正常激活。

### 5.2 研究回合：已经能起

在 composer 里**追加式**输入（不能用 `fill()` 覆盖，那会把 chip 冲掉）并回车后：

```
URL:   /c/6aa64b24-fa2c-83e8-be48-6c6b83b69d8d
Title: Research 2026 Home Robots
用户轮: @Deep research Research the state of the 2026 home robot market briefly.
```

回合确实起来了。但进展面板没有出现。

### 5.3 缺的就是 connector 子域 —— 并排对照

widget 的 iframe **已经被创建**，两边查询串逐字相同，唯一差别是宿主：

| | iframe src | 尺寸 |
|---|---|---|
| 参考产品 | `https://connector_openai_deep_research.xyhelper.cn?app=chatgpt&darkModeType=increased&locale=zh-CN&deviceType=desktop` | 768 × **484** |
| 我们 | `https://127.0.0.1:5005?app=chatgpt&darkModeType=increased&locale=en-US&deviceType=desktop` | 768 × **24** |

- 他们的 484px 是真正的研究进展面板；
- 我们的 24px 正好等于 widget 描述符里的 `height_hint: 24` —— 空态；
- 我们那个 src 用 `https://` 打本地 http 端口，控制台里成片的
  `ERR_SSL_PROTOCOL_ERROR` 就是它；
- 官方前端找不到 connector 主机时回落到页面自身地址，于是既取不到 widget 资源，
  也就没有内容可渲染。

**结论：唯一缺的基础设施是 connector 主机。** 前端从当前域名推导出
`connector_<connector_id>.<当前域名>` 并去那里加载 widget 的静态资源。

### 5.4 这一项需要用户决策，且本地做不了

- 需要 DNS 解析（至少 `connector-openai-deep-research.<域名>` 一条 A/CNAME）
  指向本机；**子域指向哪儿见 §7**（不是「代理到上游 connector 路径」，那句结论后来被推翻了）。
- 属于**部署配置变更**，按项目规则须经用户确认后执行。
- 本地是 `http://127.0.0.1:5005`，**没有域名、也没有 HTTPS**，因此这一项在本地
  环境无法验证 —— 需要一个有域名的环境。参考产品是 HTTPS + Cloudflare，其
  `https://connector_openai_deep_research.xyhelper.cn` 能正常加载正是因为它有真域名。

## 6. 诚实结论

**还没有复刻完成，但缺口的边界已经画清。**

已完成：
- 查清参考产品的真实机制：**官方原生 `/deep-research` 路由 + 官方 ecosystem widget**，
  没有一行自研 UI —— 用户的前提成立；
- 确认我们的 `/backend-api/ecosystem/widget` **本来就是通的**（200 / 13.76MB）；
- 确认我们的「+」菜单**本来就有** Deep research 入口，点选后**研究回合能起来**；
- 修掉一个真实阻断项：session 身份违反官方不变量（见 §2、§4）；
- 定位到最后一个缺口：**connector 主机**，并用并排证据钉死。

未完成：
- connector 主机需要域名 + DNS + 服务端路由，是部署变更，须用户决策，本地无法验证。

> **订正（2026-09-14）**：上一条里的**服务端路由已完成** ——
> `ConnectorHostSandboxMiddleware` 现在接住 `connector-*` / `connector_*` 开头的 Host
> 并代理到 `https://web-sandbox.oaiusercontent.com`，本地实测
> `connector_openai_deep_research.<域名>/` → **200 / 287 字节**沙箱引导页，同路径打页面
> origin → 302。**剩下的只有部署侧的两件事：一条 DNS 记录与一张覆盖该子域的证书。**
>
> 另外，「前端会把 iframe 指向页面 origin」这个说法**不成立于真实域名下**：
> 本节 §7.1 在生产 `chatshare.tv` 上实测到的是 connector 主机，2026-09-14 又在
> 本地真实域名（`b12.test`）下独立复现到同一形态（`subdomain` 解析为
> `connector-openai-deep-research`，非空）。前端自己完成主机推导，镜像只需做两件事：
> 把沙箱基址指向自己、接住那个 Host —— 两件都已就位。

**没有做的事**：既有的自研 `research_panel.py` 当初没有被改动或删除。

> **订正（2026-09-14）**：`gateway/research_panel.py` 已于 2026-09-14 **删除**（提交
> `1ea7bfa`）。上面那句「它现在是一条与官方 widget 并行的兜底展示」在写下时是实情，
> 现在不是了 —— 该模块注入的黑面板已随提交移除，本文件此前把「应当重新评估它是否还
> 需要保留」留作待办，那次评估的结论就是删除。
>
> **为什么现在能删**：它自己的 docstring 已经推翻了自己的前提 —— 它轮询的是镜像的
> `/backend-api/research-progress/*`，从不接触 widget / connector 主机，所以它描述的
> 是上游流，永远到不了官方那块区域。留着它只会让「研究已完成」这类**判据落在内部状态
> 而不是用户屏幕**的错误多一处（见 E2E 的 B9）。

## 7. 补记（2026-09-13 晚）：connector 主机名与上游的实证结论

§5.3、§5.4 有两处推断被后续实测推翻，一并订正。

### 7.1 主机名是**连字符**，不是下划线

官方前端在真实域名下推导出的是 `connector-openai-deep-research.chatshare.tv`（连字符）。
实测（iframe src 逐字读取）：

```
iframe.src = https://connector-openai-deep-research.chatshare.tv/?app=chatgpt&darkModeType=increased&locale=en-US&deviceType=desktop
             ×   768 × 24（= descriptor 的 height_hint，空态）
rs: 0, transferSize: 0, duration: 3634ms        # 请求失败
```

对照：`connector-openai-deep-research.chatshare.tv` 当时**没有 DNS 记录**；而我们此前按
§5.4 建的是 `connector_openai_deep_research.chatshare.tv`（下划线），**没有任何请求打向它**。
下划线只出现在 widget URI `connectors://connector_openai_deep_research` 里。

> 附带结论：**下划线那场证书硬仗打的是一个不需要存在的主机名。** 连字符主机名是合法 DNS
> 标签，公共 CA 可以正常签发 —— 之前「下划线过不了 CA/B Forum」的阻塞点随之消失。
> 为兼容不同前端构建，两个名字都解析最稳。

### 7.2 上游不是 connector 主机，而是通用生态沙箱

`connector-openai-deep-research.chatgpt.com` **不是一台真实主机**：`*.chatgpt.com` 是泛解析，
随便编一个不存在的子域同样能解析（实测 `zzq7x-nonexistent-abc.chatgpt.com` → 52.175.9.80），
connector 那个返回的是轮换的 AWS IP 池（54.234.18.200 / 54.89.135.129 / 168.143.171.93）；
且生产服务器上该名字**根本解析不出来**。所以「反代到上游 connector」这条路不成立。

真正的上游是通用生态沙箱。参考产品的 connector 主机返回：

```html
<!doctype html><html lang="en"><head><meta charset="UTF-8" />
<title>sandbox</title>
<script type="module" crossorigin src="/assets/main-BrxRrRo1.js"></script>
<link rel="stylesheet" crossorigin href="/assets/main-foMHhJws.css"></head>
<body></body></html>
```

287 字节。而 `https://web-sandbox.oaiusercontent.com/?app=chatgpt&...` 返回 **200 / 287 字节 /
`<title>sandbox</title>`** —— 与它逐字节同源。也就是说，**connector 主机不过是
`web-sandbox.oaiusercontent.com` 的反代**，而这个上游 `gateway/reverseProxy.py` 的
`/sandbox/` 路由早就在用了。

### 7.3 descriptor 是自包含的，不依赖外部资源

同一轮实测读出的字段：

| 字段 | 值 | 含义 |
|---|---|---|
| `html` | 13,579,007 字节 | 完整 widget 文档 |
| `csp` / `permissions` / `domain` / `width_hint` | 全为 `null` | 没有额外的资源宿主或 CSP 约束 |
| `height_hint` | 24 | 空态高度，与上表 768×24 吻合 |
| `is_verified_first_party` | true | 走 connector 主机（而非 srcdoc）的由来 |
| `logo_url` | `data:image/png;base64,...` | 内联，非外链 |

即 descriptor 的 `html` 里没有任何外部资源引用（早先 `/assets/` 的命中是 bundle 内部字符串，
不是真实引用）。需要 connector 主机的是**沙箱运行时本身**，不是 widget 内容。

### 7.4 已落地的代码改动

`gateway/reverseProxy.py`：新增 `is_connector_host()`，Host 命中 `connector-` / `connector_`
前缀时把上游定为 `ECOSYSTEM_SANDBOX_BASE_URL`，并且

1. 走**匿名**分支（跨源 iframe 没有 seed，否则空 seed 会在 `enforce_tier` 上被拒 → 面板白屏）；
2. **不改写** `/assets` → `/sandbox/assets`（沙箱挂在主机根上，补前缀反而 404）。

既有 `/sandbox/` 路由的行为逐字未变。新增 `tests/test_connector_host_sandbox.py`（19 例，
含 3 例真跑 `chatgpt_reverse_proxy` 的路由级用例），全量 **1399 通过**；两处关键改动做过变异
验证（改坏后分别有 6 例、1 例转红）。

### 7.5 仍未完成：DNS 与部署

connector 子域要真正可用，还差三步，均属对外变更：

1. DNS 增加 `connector-openai-deep-research.chatshare.tv`（连字符）→ 业务服务器；
2. 回源这一跳要解决 —— 域名走 Cloudflare 代理时 CF 默认以 HTTPS 回源 443，而应用在 60403
   上是明文 HTTP，需要回源端口/SSL 层面的规则（或改用 DNS-only + 本机 nginx 终止 TLS）；
3. 重建镜像并重部署（代码是 `COPY . /app` 烤进镜像的）。


## 2026-10-18 生产域复核（chat.chatshare.tv）

现象：发起深度研究后，组件区显示「无法打开 应用」。

**已定位并修好的四处**（都在生产域上端到端复现过）：

1. **连接器主机**：`connector-openai-deep-research.chat.chatshare.tv` 的 DNS 与证书
   本就齐备（证书 SAN 含五个连接器名），但当日一次错误改动把它路由成"需要席位"，
   导致 500。已回退为匿名沙箱通道：实测 200 / 287 B（`<title>sandbox</title>`）。
2. **实时通道（第一步就卡在这里）**：点「重试」时前端只做一件事——连
   `wss://chat.chatshare.tv/p3/ws/user/…`；我们对乘客一律 403，组件因此起不来。
   现在对乘客开放，但下游按席位过滤：只转发**点名本席位会话**的事件，以及对
   本连接自己命令的应答（`{id, reply}`）；二进制、无法归属、别的席位的事件丢弃。
   实测 `connect` + `subscribe(resource-updates / conversations / app_notifications)`
   与应答双向都通。
3. **`backend-api/ps/apps/batch`**：打开应用的元数据查询，是 **POST**，原先被墙拒
   （只读匹配不到 POST）。已放行；返回该应用 `status: ENABLED`。
4. **二进制响应**：`images/ecosystem/apps/*/icon.png` 与附件缩略图
   `backend-api/estuary/content`（PNG）曾被当文本解码/筛查，客户端拿到 502。
   now 只有文本类响应进筛查/改写；二进制逐字节透传（有回归测试）。

**仍然存在的缺口（精确到组件）**：

- 组件的 iframe **从未被创建**。React 树上能看到 hosted-widget 组件（chunk 930717
  的 `d9`），其 `widget` 为 `undefined`；它读的是本地 store（模块 `SoU`/`kl6`，
  键为 `chatgpt-hosted-widget:<conversationId>:<messageId>`），而打开应用时
  **没有任何网络请求**发生——所以缺的是"把 widget 数据登记进 store"的那一步。
- **不是 Statsig**：文档自带的 `statsigPayload` 里 layer `2138468235` 已经是
  `enable_mcp_apps: true`。`/v1/initialize` 经代理会被上游回 400，但它不构成门。
- **不是元数据**：工具消息的 `chatgpt_sdk`（`html_asset_pointer:
  internal://deep-research`、`widget_session_id`）完整；`ps/apps/batch` 返回
  `ENABLED`。
- 下一手建议：查 chunk `767086` 的 `mcp_app_sandbox`（帧按 thread 保留/驱逐）里
  **写 store 的位置**，以及 `930717` 中 `dW` 控制 `enabled` 的条件（`K`/`B`/`V`）；
  或在官方站抓同一轮深度研究的请求序列作对照。

**调试期开关**：服务器 `.env` 里的 `MIRROR_QUOTA_OFF=deep_research` 用于测试期间
解除该特性的席位份额（`mirror/quota.py`，默认空=按份额）。上线前应移除该行。
