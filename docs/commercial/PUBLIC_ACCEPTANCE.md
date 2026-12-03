# 商业 MVP 公网验收进度

状态：IN_PROGRESS。尚未完整验收，不是生产上线报告。

2026-10-26 当前实现集成 SHA：`d05df787dbc7261bdf2f1b2086046cf269599779`。
测试镜像：mirror `14295ba3`（tag `v4.0.0-acceptance.20261026.21`）、site `1b1fca5f`、control `d05df787`（tag `v4.0.0-acceptance.20261026.22`）。各次升级保留旧容器。没有部署商业生产或修改公益凭据、准入及路由。

公网入口：`https://site.acceptance.chat.chatshare.tv`，镜像 `https://acceptance.chat.chatshare.tv`，控制台 `https://acceptance-control.chat.chatshare.tv`。测试库独立；借用上游资源仍有公益负载，不能据此推算独占性能。

## 2026-10-27 WY 对标补测

本轮仍用 WY 的 Plus／Pro 五人套餐，用户常用 Chrome 的 Playwright Extension 完成真实操作。
商业测试域名保持独立；没有改公益生产、迁移账号或刷新凭据。状态仍为 IN_PROGRESS，不能据本轮结果宣称“每一项均优于公益站”。

当前镜像代码为 `4a7837248b0d4064f3df3ed161b460da565f1e7a`，tag `v4.0.0-acceptance.20261027.1`；
入口配置为 `3261ca0cd27c9e003f6eec48274ef83c0229bbbe`，tag `v4.0.0-acceptance.20261027.2`。
site/control 版本未变。镜像全量回归 **1533 passed in 92.26s**；最后一次改动仅为 nginx 静态资源配置，两台主机 `nginx -t` 均通过。

### 修复和根因

- 商业入口原先未压缩 JS/CSS，大量冷启动资源按原始体积传输。复现时 80 项资源共约 25.7 MB；相同中文 CSS 商业传输约 1.80 MB，公益约 0.255 MB。
- 静态资源响应还带有六个合成凭据删除 Cookie，使 nginx 不缓存资源。仅静态资源免除这些合成删除头；敏感上游 Cookie 仍过滤，HTML/API/入口继续清除遗留凭据。
- 首轮修复漏掉 JSON 语言包。浏览器证据显示商业中文语言包 3,099,019 字节，公益约 711,606 字节。补齐 gzip 和哈希 JSON 静态缓存后，商业为 711,631 字节、HIT、无 Set-Cookie。解压内容只差四处预期的自身域名替换，标准化域名后逐字节一致。
- 真实 Excel 预览菜单 `Excel （XLSX）` 被文件菜单守卫误拦。补入现有精确白名单；76 项针对测试及真实 headful DOM 点击回归通过，分享/移动负例仍拦截。
- 历史限流信息横幅遮挡上传按钮。仅将该信息横幅改为 `pointer-events:none`；17 项测试及桌面/移动 headful 点击回归通过，不改变授权失效对话框。

### 本轮真实功能结果

| 项目 | 商业 WY | 公益对照 |
| --- | --- | --- |
| 普通聊天 | Plus、Pro 均有真实正确回复 | Plus 正确回复 |
| 八文件上传和读取 | Plus、Pro 的 TXT/CSV/JSON/PDF/DOCX/XLSX/PPTX/PNG 全部读取；8 个校验值合计 4050 | Plus 同一组文件读取正确，合计 4050 |
| 生成文件下载 | Plus 的 PPTX/PDF/DOCX/XLSX 实际下载，解析内容正确；重开再下载四种格式 SHA256 一致。Pro XLSX 实际下载内容正确 | 本轮原文件会话因公益席位到期后换号，未完成原会话四格式下载复核；不作通过结论 |
| 生图 | 真正生成，重开显示，实际 PNG 下载，1536×1024；目视蓝色纸船正确 | 初始显示异常，重开后 1254×1254 图像显示；实际 PNG 下载成功 |
| 深度研究 | 确认选择真实研究工具；iframe 研究报告完成，PDF／Word 实际导出且解析有预期标准；重开报告并再次导出 PDF，4 页正文与首份一致 | 实际研究报告完成，PDF／Word 导出并解析通过 |
| 历史搜索 | 输入本轮标题，选中正确对话；随后详情遇限流，本次搜索后读取不记 PASS | 未重新单测搜索 |
| 模型菜单 | 菜单可打开，显示上游可选模型及“已达到使用上限”；未强行绕过上游额度 | 本轮未单独切换模型 |

研究工具选择顺序必须先填写提示词，再选“深度研究”，最后发送。选好后对 contenteditable 调用 fill 会删除工具 chip；早期因此产生的普通引用回答已排除，不能冒充深度研究结果。
导出研究 PDF 会重生成元数据，所以使用页数和提取正文一致校验，不把不同二进制哈希判为内容丢失。

### 性能结果与口径

同一日常 Chrome、同一网络时段，交替测两站，每种状态每站 10 次；从导航开始到真实填入草稿、发送按钮 enabled，随后清除草稿、不发送。
冷缓存用 Playwright route continue 禁用 HTTP 缓存并保留身份；暖缓存移除 route，先加载两站再测。
这些是镜像根页面导航，不含输入业务站密码的耗时。真实独立全新 headful 浏览器另测 WY 登录后点击 Plus 入口，**6,084 ms** 可输入发送，浏览器已关闭。

| 状态 | 商业 P50 | 公益 P50 | 商业 P75 | 公益 P75 | 商业 P95 | 公益 P95 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 冷 HTTP 缓存 | 5.190 s | 5.266 s | 5.548 s | 5.657 s | 6.570 s | 5.902 s |
| 暖 HTTP 缓存 | 4.280 s | 4.534 s | 4.518 s | 5.298 s | 5.181 s | 7.230 s |

冷启动原复现“输入框可见”为 53.673 s，和最终“可输入且发送可用”不是完全同一终点，不能用它们计算严格提升倍率。
90 秒问题未在修复后复现，但冷缓存 P95 仍比公益高 0.668 s；每站 10 次不足以估计稳定的尾部差异，不能忽略该项、挑样本或宣称所有性能都更好。
历史读取已出现真实上游429，本轮不追加密集页面刷新去追求更好统计值。

### 限制、回滚与证据

Pro 详情重开、后续 Plus 历史读取遇429。服务器日志存在 `upstream.response` 429，之后本地冷却返回429；不是仅凭前端提示推断。不得把限流项记为功能通过，也不自动重发生成。
本轮新镜像观察没有 send.failed；旧报告的独享间歇流错误仍未完成根因归属，后续共享套餐成功不能抹掉该待办。
语音、真实扣款继续遵从用户此前排除项；第三方 OAuth、旧用户生产交接不在本轮完成范围。

镜像回退容器 `commercial-acceptance-mirror-before-4a783724` 保留原 env/state；两主机配置回退文件为 `/var/backups/chatshare-locale-20261027/before.conf`，更早压缩改动的原始配置另存于 `/var/backups/chatshare-cold-entry-20261026/before.conf`。回退后先 nginx -t 再 reload。

证据在 integration 的 `work/cold-entry-perf/`：`paired-locale-cold.json`、`paired-warm.json`、`performance-summary.json`、`fresh-browser.json/png`、`locale-assets.json`、`e2e-progress.json`、`e2e-downloads/verification.json`、`research-verification.json`、`public-research-verification.json`、`commercial-image.png`。后四个文件位于 e2e-downloads 子目录。全量日志 `/tmp/chatshare-final-mirror-tests.log`。测试原文与下载文件不提交 Git。

## 已验证

- 用户常用 Chrome，通过 Playwright Extension 后台操作。真实邮箱注册、验证码登录、密码找回、新密码登录通过；验证码未进入报告。用户明确跳过语音，不计 PASS。
- 页面创建 Pro 五人、Plus 五人、Plus 三人、Plus 独享测试订单；合成签名回调后开通真实测试授权并进入对应镜像。没有真实扣款。
- Plus 五人真实续费：页面新订单与原授权相同，原到期时间增加 86400 秒；无重复占位。
- Pro 八个文本文件逐项读取，8 个数值合计 612；实际下载 PPTX/PDF/DOCX/XLSX，解析内容及压缩包结构通过；重新打开后四种格式再次下载，SHA256 均与初次一致。
- Pro、Plus 三人分别一次上传 TXT/CSV/JSON/PDF/DOCX/XLSX/PPTX/PNG 八个混合文件，实际读取全部校验码和数值，合计 4050。Plus 三人的 TXT/CSV/HTML 已下载核对；CSV/HTML 重开再下载通过。
- Plus 五人真实聊天、八文本读取、生图及完整研究结果；生图重新打开显示，进入预览后真实下载 PNG，1536×1024，目视核对内容。
- 多标签切档故障复现并修复：旧标签收到绑定冲突后不再自动重载新身份；只在当前 DOM 保留只读草稿，不持久化。原生 dialog 避开上游 html inert，真实点击返回业务站成功。未验证剪贴板复制；无 Navigation API 的浏览器限制见 mirror/README.md。
- 独享 Memory 开关修改后恢复原值、自定义指令保存/重开/清空恢复通过。14295ba3 两次短回复成功，实际观察到 `message_stream_complete` 和 `[DONE]`；此前三次间歇流错误仍须追查，后续成功不等于根因已修复。
- 独享上传合成 TXT，正确读出 CODE/VALUE，生成 exclusive-check.txt。实际下载及重新打开后下载均为 25 字节、内容正确、SHA256 一致。Webchat 会话接口 ST 为空、AT 为替身；`/codex`、`/work`、`/backend-api/wham/tasks` 均 403。
- 研究报告重新打开后，真实导出 PDF（2 页）和 DOCX，解析均含 WCAG 2.2、2.4.11、3.3.9；另一次研究开始后点击停止，显示“研究已停止”，重开仍为停止状态。
- 同一上游账号的第二个合成用户进入镜像后，读取第一个用户的合成对话返回 403；授权到期后页面返回业务站、显示已到期且移除进入按钮。公网未单独重演长流/下载恰好跨到期，真实 HTTP 字节级边界由自动化覆盖。
- 桌面 1450×900 与窄屏 390×844 已目视检查。群号、二维码、Plus/Pro 卡片正常；一次 fullPage 截图重复拼接不是重复 DOM，已用稳定视口截图复核。
- 独享插件目录曾出现本地 403：补齐页面及只读 API 后，真实目录和 Gmail 详情显示安装入口、介绍与权限。未点击安装或完成第三方 OAuth：借用账号没有独立外部测试资源，目录可见不等于连接成功。
- 独享消息分享创建成功、页面显示“已复制”；返回链接被改写为镜像域名后无法打开。对应官方公开地址已实际显示合成回复。修复已集成并部署；3424a7fa 真实再次点击复制，返回官方 /s/t_… 地址且显示“已复制”。
- 管理员订单、客户、商品、异常与空迁移页逐页浏览；临时测试管理员角色已恢复。普通用户访问管理员 API 返回 403，读取其他测试用户订单返回 404。
- 合成旧用户迁移 dry-run/apply/幂等重跑通过，旧密码哈希、原账号、原人数、期限保留。真实旧用户仅只读盘点，未生产迁移。迁移页字段不匹配与导入器未写核对行已修复；带合成迁移行的公网页面已实际显示原账号、人数、档位及待核对状态；fixture 已清理、临时管理员已恢复。

## 修复及自动化证据

- Python successful execution_output 的 aggregate_result/server image 未记归属，导致分析中间图片 403。修复保持 owned parent/first-writer 限制；foreign/user/failed/incomplete/wrong sender 等负例覆盖。对应镜像全量 **1481 passed**（52fd9ad4 源码）。
- 独享完整 Webchat 实现 d79be8b9 镜像全量 **1519 passed**；最新 3424a7fa 修复账号只读 bootstrap API 误拦，受影响测试 **85 passed**。
- site/control/商业验收自动化最新 **261 passed, 1 skipped, 1 warning**（d05df787；skip 为可选独立浏览器，真实 Chrome 证据单独记录）。新迁移测试曾污染 sys.path，导致 multiprocessing 子进程导入错误，已改为自动恢复的 monkeypatch；完整套件重新通过。
- 分享链接修复 **48 passed**，已进入当前测试部署。
- 14295ba3 修复流内 error＋DONE 被错误记为 send.complete 的观测缺陷；只记录有限分类，不记原错误正文。受影响测试 82 passed，镜像全量 **1530 passed**。此修复不等于间歇上游响应错误已解决。
- 新增离线旧历史归属导入：只读旧库快照核验用户、原账号、绑定、人数、期限/保留期和已有归属；冲突整批拒绝，预演零写入，幂等写入且保留审计。14 项针对测试通过；测试容器实际 CLI dry-run/apply/reapply 与归属隔离通过，未改运行数据库。
- 测试命令：在 mirror 目录，以 `PYTHONPATH=.` 执行 `uv run --isolated --with pytest --with pytest-asyncio --with fastapi --with httpx --with python-multipart --with jinja2 --with uvicorn --with websockets --with curl_cffi==0.16.3 --with playwright python -m pytest -q tests --tb=short`。site/control 在仓库根以 `PYTHONPATH=site:site/tests:mirror/control` 执行同依赖 pytest，目标 `site/tests mirror/control/tests tests/commercial_acceptance`。

## 未完成及下一步

1. 间歇消息流错误尚未定位到具体错误码。旧版本同 trace 的 HTTP200、发送结束失败与 send.complete 相互矛盾，已补齐错误帧分类；当前两次复验正常。不能凭 HTTP200 或偶发成功认定修复，也不能无证据归为429。未持续重复生成来碰限流。
2. Pro 分析中间图的真实复验：最近重新打开详情仍是上游429；未密集重试。8文件内容读取已通过不等于中间图片显示通过。
3. 旧商业生产库只读盘点：345 用户、128 paid 订单；当前 12 份有效付费权益（Plus3×3、Plus5×5、Pro5×4）。315 条对话没有缺失用户/账号或同号对话归属冲突；有效付费用户的152条历史中149条绑定精确一致，3条缺 binding_id。新导入器拒绝这些未决记录；需结合旧镜像本地账本与审计核对，不能补一个布尔标记冒充证明。
4. 真正的旧账号/权益生产交接未执行，也不在本轮授权内；原账号须按独立交接清单回商业池，核对本地账本未同步的文件/研究记录以及旧支付回调收尾。独享第三方 OAuth 未测试，语音按用户要求暂缓，均不计 PASS。

测试期间的只读观察桥已有两小时运行上限；本轮结束停止并清理失败状态，不让临时服务长期运行。测试站保留，缺少后续观察时账号健康应按设计显示未知，不伪造新检查时间。没有发布商业生产。

原始运行证据在 integration worktree 的 `work/commercial-public/`。`downloads/verification.json`、`downloads/reopen-verification.json`、`downloads/generated-boat.png`、`tab-draft-retained.png`、`exclusive-full-suite.txt`、`migration-populated.png`、`site-control-suite.txt` 以及 `stream-full-suite.txt`、`handoff-suite.txt`、`handoff-runtime-smoke.json`、`legacy-ownership-inventory.jsonl`、`dashboard-desktop-stable.png`、`dashboard-mobile.png` 为主要索引。原始历史、密码、验证码、Cookie 和 ST 不进 Git。旧独立镜像报告仅用于未改变边界的历史参考，不替代本轮商业全链路。

## 2026-10-27 live artifact follow-up (in progress)

The reported image and research failures must be checked on newly started turns,
without a history reload. Earlier reopen/download evidence does not cover this.

- The reported image's two initial downloads were locally denied before its
  ownership claim. Correlated using an ephemeral file-ID hash, requests were at
  01:48:19 and 01:48:22 UTC; ownership was registered at 01:48:24 UTC. History
  metadata places image creation at 01:48:18 and the tool update at 01:48:23.
  This is local ownership timing, not an upstream 429.
- Regression: deliver an image pointer from an owned conversation's live tool
  message before tool completion and assert ownership before forwarding it.
  Baseline: 1 failed / 5 passed. Fix admits only structural image pointers from
  live `in_progress` tool messages. Historical incomplete messages, Python
  execution output, foreign conversations, failed messages and arbitrary text
  retain their existing restrictions. No extra upstream requests or retries.
- Research: a real task returned `get_state` successfully while its outer iframe
  stayed 24px in a hidden tab; inner content was already rendered. After the user
  selected the tab, it became 484px and displayed the report without refresh.
  This proves a background rendering factor, not foreground parity. `subscribe`
  with empty arguments is denied by existing isolation policy; it must not be
  blindly enabled as an account-wide subscription.
- Deployed to acceptance only: `v4.0.0-acceptance.20261027.3`, SHA
  `946514affc3c699078e5ecacdf1d809c295351ac`; container revision verified.
  Rollback container: `commercial-acceptance-mirror-before-946514af`.
- Tests: 58 targeted passed, 1539 complete mirror tests passed; after adding a
  structural-only live-image registration log, all 40 image tests passed again.
- Fresh image on the deployed build appeared without reload, opened in preview,
  and the actual download button saved a 1536x1024 PNG (1,282,048 bytes), visually
  verified as the requested red paper boat. SHA256:
  `88f71dfd182ff7bb2c027ae2058052ae3f1c925446798002fb288749840aade1`.
  Evidence: integration `work/live-artifact-visibility/generated.png` and JSON.
  Both observed image descriptor requests returned 200. This passing sample did
  not emit the early-claim diagnostic, so it does not prove that every historical
  wire shape is covered; retain this limitation instead of claiming exhaustive
  live-stream coverage.
- Public and commercial sandbox `main-COpm3dMq.js` are byte-identical after
  substituting the mirror domain. A second fresh research task also stayed 24px
  while hidden, then expanded to 340px when a screenshot triggered rendering;
  the plan and “正在研究” progress were visible, without a page reload.
- Fresh research completed without reload: approximately 263 seconds from send
  at observation, 12,778 characters inside the report iframe. Plan, running state
  and final report were all observed in the same document. Screenshots:
  `work/live-artifact-visibility/research-progress.png` and `research-result.png`.
- Runtime smoke: exact revision running, no Python tracebacks in the observed
  post-deploy interval; 2 image download descriptors returned 200, 4 research
  control calls and 2 widget descriptors returned 200. The 3 denied subscribe
  attempts remain explicitly classified, not hidden or blanket-allowed.
- Foreground follow-up completed after the user replied “开始”: fresh research
  conversation `6ae00dc8-42ac-83e9-8903-ac7817c669de`; real Playwright clicks on
  tool selection and Send. The page remained visible with zero visibilitychange
  events from send through completion. A 100ms observer recorded normal iframe
  expansion at 7,348ms, before any screenshot. At 22.45s its height was 340px
  and the plan was rendered; at 63.70s and 111.87s research progress was visible.
  By 166.65s the final report was rendered (2,584 extracted characters), without
  reload. This is the completion observation time, not an exact finish timestamp.
  Screenshot: `work/live-artifact-visibility/foreground-result.png`.
- This closes the pending foreground visibility check for the reported research
  gray strip. One sample does not establish percentile latency or complete
  commercial/public performance parity. Broader acceptance retains its status.


## 2026-10-27 return-home shortcut

- Acceptance mirror tag `v4.0.0-acceptance.20261027.4`, SHA
  `68cda7c23ed7fc51bc4d7c6d4480dea1cbdeba99`; 1539 mirror tests passed.
- Fixed 44px home icon at top-right; plain anchor, accessible label/focus,
  theme colors and narrow-screen positioning. `MIRROR_ENTRY_URL` now points to
  `https://site.acceptance.chat.chatshare.tv/app`, replacing the admin fallback.
- Real Chrome: homepage button followed to authenticated Dashboard with Plus
  and Pro headings. Desktop and dark mobile screenshots retained under
  integration `work/home-button/`. Existing logged-in user state preserved.
- Rollback container `commercial-acceptance-mirror-before-68cda7c2`; prior entry
  configuration backed up as `mirror.env.before-home-68cda7c2` on origin.

## 2026-10-27 A-brand business frontend acceptance

Scope: approved A visual direction, shared brand home/public link, top navigation, business page restyling, announcement modal/timeline, eight approved positive FAQs, sourced image gallery. This is frontend acceptance on staging, not overall mirror/MVP acceptance or production cutover.

Deployed site: `e032f2c9`, immutable tag `v4.0.0-acceptance.20261027.6`; image digest `sha256:cc9b09db1a3736ec6153728c8e57de89f60b1569078d3c5974a5f6085ec3b3ee`. Only `commercial-acceptance-site` changed. Original environment and business-state mount reused without printing credentials. Retained rollback container: `commercial-acceptance-site-before-v4.0.0-acceptance.20261027.6`. No schema changes, no production/public-benefit cutover.

| Check | Result | Evidence |
|---|---|---|
| Site + HTTP regression | PASS | `PYTHONPATH=site:mirror/control work/site-ui-venv/bin/python -m pytest -q site/tests tests/commercial_acceptance/test_site_http.py`: 35 passed |
| Real site/control + synthetic purchase browser | PASS | `CHATSHARE_LOCAL_BROWSER=1 CHATSHARE_BROWSER_EVIDENCE=work/interaction-research/design-check PYTHONPATH=site:mirror/control work/site-ui-venv/bin/python -m pytest -q tests/commercial_acceptance/test_real_site_mirror_http.py`: 7 passed, includes registration, order, signed synthetic callback, activation, dashboard, mobile routes |
| Local and public desktop/mobile brand flows | PASS | `SITE_URL=https://site.acceptance.chat.chatshare.tv node tests/commercial_acceptance/brand_browser.cjs`; 1440/390px, modal first deep-link/close/refresh navigation/manual open/Escape, images5, FAQ8, Pro weekly3 choices, mobile nav, no overflow/pageerror |
| Daily Chrome, existing WY session | PASS | Home route `/`, initial modal, five decoded images, eight questions, public link; `/app`, `/orders`, `/profile`, `/status`, `/help`, `/announcements` rendered with unified navigation and no customer sidebar; same-tab modal remained dismissed |
| Actual WY service entry and renewal | PASS | Two active entry controls; Plus and Pro both reached real mirror origin with visible editable textbox. Renewal link reached `/renew` and real renewal form. No generation or purchase submitted |
| Container/HTTP/runtime | PASS | Running exact tagged image; `/healthz`, `/`, `/announcements`, brand JS/CSS and image200. No ERROR/Traceback in post-deploy site logs |
| Real payment | NOT_RUN | Explicit user exclusion retained; synthetic payment full path passed locally |
| Mirror chat/image/research full retest | NOT_RUN | Mirror unchanged; this turn verifies frontend navigation into mirror only |

The first entry probe waited on retired `#prompt-textarea` and timed out. Inspection showed visible `[role=textbox]`, no page alert, and ChatGPT homepage; corrected role-based checks confirmed both tier entries. No product change was needed for that probe error. Public and local screenshots: `work/interaction-research/design-check/real-home-{1440,390}.png`. Task-created browser tab and background test browsers closed after acceptance; pre-existing tabs preserved.

## 2026-10-27 production migration preparation (not final cutover)

- PASS: 43 site/HTTP tests,21 control migration/ownership/commerce tests,7 real integration tests (including headful browser synthetic purchase).
- PASS: source snapshots restored to independent in-memory SQLite with integrity_check=ok; server-side rehearsal imports5 identities,13 historical orders,6 positive receipts16700 cents,4 currentPlus grants. Idempotent second apply adds0. No newPro grants.
- PASS: public.chatshare.tv in dailyChrome → Free entry → chat.chatshare.tv visible textbox. Commercial mirror TLS401 for unauthenticated page; public control and internal endpoints404.
- NOTE:39 original writable Plus histories matched concrete binding;1 previously readonly record stays in immutable source audit, not upgraded to write access.
- NOTE: production installed-package audit reports no application dependency vulnerabilities; only bundled pip25.0.1 advisories were reported. The application does not invoke pip or install user-supplied packages at runtime. Audit artifact `work/migration-plan/site-dependency-audit.json`.
- IN_PROGRESS: source account handoff, production import, root routing, authenticated dailyChrome production smoke. User authorized release of remaining public leases only when no tasks run; execution waits on an active chat and does not cancel it.

## 2026-10-27 production migration acceptance

Production migration status: **LIVE** after the scoped cutover smoke below.
This is migration acceptance; prior feature exclusions remain, not a new claim
that Pro/exclusive/voice were tested on the production pool.

| Check | Result | Evidence |
|---|---|---|
| Root/www approved brand home | PASS | Both HTTPS200; prior fresh1440/390 headful root checks: images5,FAQ8,announcement/navigation,no overflow/pageerror |
| Public entry | PASS | DailyChrome public.chatshare.tv → Free → chat.chatshare.tv editable textbox |
| Inventory handoff | PASS | Exactly5 historicalPlus; original public off/off,0leases; rest6Free/19Plus/1Pro retained |
| Credentials and slot capacity | PASS | Exact-version runtime checkpoints handed off privately;5 signed-in identity-matched Plus probes persisted ok;3fresh snapshots, no errors; public capacity25total/21available at observation |
| Imported identities and ledger | PASS |5 source identity/password pairs exact;13orders;6positive receipts16700cents;4activePlus expiries exact;0Pro grants. New native registrations are separate and not part of the5 migration count |
| WY actual Chrome authentication | PASS | Production email code delivered/read in authorized webmail, login to/app; originalPlus card and health normal |
| OriginalPlus conversation | PASS | First reply and second reply rendered; composer remains; refresh restores both. Only synthetic test conversation inspected |
| Mirror return-home | PASS | Actual return button navigates to https://chatshare.tv/app |
| Own order list/details | PASS | WY browser renders4 historical paid rows, matching database count; own detail opens and directs to Dashboard for current rights |
| Old/new ePay aliases | PASS | Signed duplicate of existing receipt returns success at both public paths; orders/payments/entitlements counts unchanged; no charge |
| Database/runtime | PASS | Three quick_check=ok; target foreign_key_check0;4containers running/restart0, fresh logs no traceback |
| Incremental regression | PASS |37 observation/slot tests +6 ledger tests; no production credentials in tests |
| Real charge | NOT_RUN | Explicit user exclusion |
| Pro/exclusive/voice full retest | NOT_RUN | Not in production account pool/scope; Pro gift cancelled by explicit instruction |

Observed/fixed migration faults: DB cookie snapshots alone were stale for4accounts;
copying only exact current-version runtime checkpoint restored them, without new
credential capture. Missing slot sequence now initializes above imported generation;
observer needed existing management network reachability. No lifecycle/export jobs
added. Control/observer tag.4 SHA14b7408a;site/mirror tag.3 SHA78ab7796.

Screenshots: work/migration-plan/browser-check/production-chat.png and existing
root desktop/mobile evidence. Full private snapshots and pre-handoff target cookie
files stay on origin under /opt/chatshare-migration/20261027-061721.39historical
writable ownership records imported;1old readonly record remains source audit,
not promoted to writable. No claim that every upstream historical body/file was
opened. No automatic historical outage compensation: per-user unavailability and
prior compensation are not established by old container stop time alone.

Probe corrections: browser order heading is “每一次购买，都有记录。” and entry is a
button, not a link; selectors were corrected without changing product behavior.
Code6-digit content transferred only inside browser execution, never logged.

## 2026-10-27 支付回调金额恢复验收

site `.7` / `de512d19335e7079939f692c2f451c5927d044ad` 已部署；本轮范围为易支付整数金额通知与已付订单恢复。用户日常 Chrome 在支付平台执行单笔原生服务器通知及重复通知，均成功；业务与镜像确认唯一收款、唯一有效权益、完整 30 天、重复后期限不变。未付单保持未付。登录后的业务订单页正常，普通用户后台权限拒绝正常；没有代客户操作聊天。详细测试、构建中断与重试、运行 digest、性能口径和回滚材料见 [RELEASE_PLAN](../archive/root/RELEASE_PLAN.md) 的 `.7` 记录，既有镜像功能缺口不变。

### 2026-10-27 长任务流生产复验

商业镜像 `v4.0.0-production.20261027.8` / `8bf5af35`。常用 Chrome、WY 生产权益：8 个合成附件实际读取，接收 container.exec / python / reasoning_recap / 最终正文，PPTX 9 页，总额3996。重开原对话保留结果，原生预览菜单下载37852字节，ZIP/XML核对全部8个marker与总额；SHA256 `11008859c54670d1a061adb90edcdb085ef844b67b1254390e12f1bbf7a3e08e`。

独立候选网络错误注入：生成POST1、resume POST1，恢复原Python输出、正文与文件，未重复生成；普通脚本Error负例不冒充网络错误。CSV菜单真实RED为pointer-events:none，修复后auto、标题为空，实际下载35字节且csv解析为预期两行。70秒真实静默适配器测试保活15/30/45/60秒后收结果。

PASS：多文件读取、工具中间事件、最终正文、PPT实际落盘/重开、网络断流原任务续接、失败资源释放回归。上游429仍可能限制历史读取，未宣称消除上游配额。无真实支付测试。浏览器后台部分点击受稳定性等待影响，商业原发送使用DOM点击辅助；重开原对话后的下载由正常Playwright点击完成。此验证不是各类工具无限时长/上游永久可用承诺。

## 2026-10-27 静默恢复UX
Chrome WY Plus真实Python CSV、1send+1resume故障恢复、工具与结果显示、0额外横幅通过。局部失败通过合成30秒元数据夹具验证；原站精确GET读取成功与429失败均保草稿/URL，原生反馈去重/首页清理通过。1560镜像回归、CI通过。只针对本项验收，不覆盖其他历史缺口。

## 2026-10-27 动态三/五人车与停售独享验收

PASS：237项控制、110项业务/跨服务、1560项商业镜像；公益镜像1461项由并行工作验收。1项既有独立本地浏览器测试SKIP，以下实际日常Chrome公网流程单独补证。

- WY测试站选三人日付→结算→真实订单→合成商户签名回调两次：仅1笔收款、1份86400秒权益。续费再重复回调，仍1份权益、期限172800秒。没有真实扣款。
- 原五人权益到期后重购三人触发Dashboard旧卡覆盖问题；修复为active→retained→expired排序，候选.15复验新三人卡/正确入口、真实聊天回复、输入框和0额外提示。
- 桌面及移动窄屏套餐仅3/5人、无独享、无水平溢出。跨服务测试覆盖20并发最后一席、首单锁型、先填满、取消/过期释放、晚付同商品补位、保留期、任务排空、历史隔离。
- 正式站原WY五人权益及账号绑定保持，独享API拒绝409；从正式Dashboard进入镜像真实回复成功、输入框保留。
- 商业9个Plus：5个已有五人账号、4个未分配；公益Free6/Plus15/Pro1，启用池无重叠。已有6份镜像授权保持，FK0。

本轮没有商业Pro真实三人购买（商业池Pro0）；Pro分支由自动化隔离测试覆盖，不冒充公网实号验收。真实支付按用户要求不扣款。上游401/429仍可能出现；静默恢复不伪造完成、不自动重发生成。双版静默UI生产工具/文件与候选注入一次断流1send+1resume均通过，具体见RELEASE_PLAN。
