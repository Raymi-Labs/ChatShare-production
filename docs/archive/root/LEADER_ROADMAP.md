# 当前执行：LOG-01独立日志采集保存（2026-10-19）

Run log01-20261019；源代码基线23979daae650dbbe1e664763e3cda3610ead5f3a。主工作区文档与用户更改保留原状；工作基线只用干净代码及本次明确契约。

依赖：主Agent契约/RED commit → 单一实现Worker → 主Agent复现、集成、运行与发布验证。当前无UI大改，不另启测试或审查Agent；主Agent独立作者的保护测试不归Worker修改。Worker拥有carpool和mirror-mvp日志实现、相关新测试与操作文档，不得改账号/权益业务规则，不得访问生产或秘密，不得递归派发。跨库契约/schema归同一Worker，避免并行冲突。

先实现L01-A至D并补充故障用例，再报告L01-E实测及未验证项。LOG02-04需稳定接口后另派，不让多个Worker同时修改公共日志代码。主Agent并行探索账号身份/排空，写集合不重叠。

---

# 历史执行：日志覆盖改造（2026-09-29）

方案：docs/OBSERVABILITY_AUDIT.md；用户明确授权实施并部署。现有架构内增量改造，测试契约 OBS-01..06。当前准备隔离测试基线。

依赖：测试基线 → 日志基础/上游语义 Worker → 浏览器 Worker 与业务事件 Worker → 主线程集成/部署配置/文档 → 验证/发布/真实路径回归。
所有 Worker 独立 worktree，测试与生产所有权分离，不默认审查，不递归派发。主线程负责集成验证、部署脚本/Nginx/Docker、操作文档。原用户历史429未解决，保留为独立事故。

---

## 2026-09-29 发布验收规格统一

用户批准：每次发布全核心入口与历史/隔离，重功能按变更及周期；允许按需真实测试权益，最小容量影响；核心失败阻断。权威规格见 docs/TEST_PLAN.md。已统一 README、旧验收文档入口和 TEST_CONTRACT 的优先关系；只读 A/B 预检通过（三档同上游），未新增席位。此次是规格交付，未运行新矩阵、未创建限时权益、未部署。后续执行顺序见规格第11节：正常权益执行器、完整生命周期、证据汇总、按需准备角色、首轮 CORE+FULL。特殊 test 授权通过不替代正式业务验证。

# 当前增量：2026-09-29 用户体验事故恢复

状态：beta86为PRODUCTION_DEPLOYED；原用户回归复现详情429后退回首页，追加IR05，beta87为PRODUCTION_DEPLOYED，518f83c已Push部署；原账号历史持续上游429、全矩阵Pro首次下行超时，仍不能标LIVE。慢网测试环境证书组件干扰已做隔离对照：72.5s就绪、4.8s回复通过；同ref超过5分钟上游连接及官方双向帧已确认。Plus/Pro双账号回复、历史、隔离通过，Plus换号通过；Free双账号回复、刷新、隔离、换号及退出9项补验通过（beta87-free-trace-run）；Pro换号也通过；三档业务补验均通过但原用户仍失败，事故不结案。最后原用户低频历史复查仍两端点真实429；原用户诊断session全部撤销，具体证据RELEASE_PLAN首节。同会话single200/plural429对照定位跨端点冷却错误；history-recovery-0929独立RED已集成，实现a8bdeb9已集成，Leader284后端+3浏览器回归通过，发布beta87。应用集成49ca308，独立RED/实现已集成，Leader237后端+4后台有头浏览器套件通过。执行beta86部署后业务回归；沿用现有授权、架构与本轮TEST_CONTRACT IR-01～04。基线f2d2d11。原始证据work/slow-user-diagnostics/findings.md。执行：独立测试先锁住429语义/退避，独立实现；WebSocket只读调查后补充回归；Leader负责前端故障复现、集成、三档及原用户浏览器验证和发布。生产不混入无关docs/MARKETING_PLAN.md、output/、perf/bench/startup-summary.json。

所有Worker在各自worktree提交，测试归测试Worker，gateway/work_policy.py及相关恢复生产实现归实现Worker。集成前不改保护测试。主Agent维护文档和本轮观测/浏览器证据。

---

# 当前增量：2026-09-26 试用历史连续性

用户已批准方案B并授权实现、Push、部署与公告。主Agent独自实现，基线ae5edae；未使用子Agent。请求局部执行上下文、保留原owner、正式授权、合并侧栏、源账号提示、文件/研究/WS、福利转正式保护。方案见docs/SOLUTION_DESIGN.md末节；验收见TEST_CONTRACT.md首节。原始证据work/history-continuity/；不提交docs/MARKETING_PLAN.md或output/。LIVE：v1.8.8-beta76/e08146f已Push部署；全仓5184项通过、最终CDN/连续性定向236项通过。Plus/Pro×A/B旧续聊/新建共8条真实回复及源账号台账、隔离、桌面手机通过；Free双账号回归及48用户页面通过。公告fed4c01e87c342d5876e0b9c318c28af已发布，双账号正文/红点通过。首轮CDN故障已修复，Free本机断网补验通过；准确证据与边界见RELEASE_PLAN首节。

# 当前增量：2026-09-25 代理可视化工作台

用户已批准方案并授权直接 Commit、Push、部署。主代理独自实现：可视化概览、6维筛选、卡片/表格分页、账号双向关联、导入并检测、持久任务及7天检测历史、凭据变化识别、限定迁移范围、删除恢复。权威方案 docs/ADMIN_PROXY_EXPERIENCE.md，测试契约 TEST_CONTRACT.md，发布记录 RELEASE_PLAN.md。LIVE：v1.8.8-beta74/c24dca9已Push部署，全仓5174项、生产代理工作台与真实重启持久化通过；固定A/B三档回复/历史/双向隔离及换号分别通过，48用户页面通过。Pro首轮偶发空白仍未定位，原始失败和带抓流复验边界见RELEASE_PLAN，不声称已修复。output/ 为其他工作，禁止混入提交。复现命令见 tests/proxy_workspace_server.py、tests/proxy_workspace_browser.cjs、tests/proxy_workspace_scale.cjs。

# 已完成：2026-09-24 号池健康与检测任务修复

用户批准移除共享配置核实，按已分析方案完成修复、Push并部署。主代理独自执行；沿用现有后台任务存储与管理页面，不新增schema。验收见TEST_CONTRACT.md顶部；证据work/pool-health-analysis/。LIVE：全仓5155通过，追加定向回归169项及历史状态补丁131项通过。最终v1.8.8-beta72/2d5d10a已Push部署，真实Pro Lite检测、出口失败后切换成功、刷新结果持久性与桌面/手机生产浏览器验收通过。发布事实见RELEASE_PLAN.md。

> 功能额度收尾（2026-09-24）：LIVE。`v1.8.8-beta65` / `b31a29d` 已Push部署；并行SEO后续beta66 / 1593964完整继承。真实Plus完成25→24、Pro完成250→249及开始后停止249→248；正式席位准入／并发／恢复由本地两档HTTP及领域回归验证，生产两档同步通过。固定A/B三档六条回复、历史、双向隔离、同浏览器换号、48用户页与32管理页均已通过（各轮及失败重跑见RELEASE_PLAN）；版本／源码／健康一致，正式orders20／entitlements4／seats4不变。偶发空白及网络超时尚未定位，不声称彻底消除。原始证据在ignored work/，规则docs/FEATURE_QUOTAS_PLAN.md第11节；发布事实RELEASE_PLAN.md。主代理独自执行，output/为无关内容不动。

> 2026-09-24 公告可发现性已上线 beta62（1df5181）：导航未读红点、按用户持久已读、时间倒序、取消置顶；48项回归及本地/生产双账号桌面手机浏览器验证通过。最新发布证据见 RELEASE_PLAN.md 首节。

> 当前执行（2026-09-24）：个人邀请已实现并发布 `v1.8.8-beta61`（`6d94920`）。双码注册、24/6小时奖励、首次完整成功回复幂等、累计补差、分享／二维码、后台规则与审计完成。全仓5,046项、补差260项、Classic兼容101+3项、入口43项通过；本地合成双码／发奖与生产副本迁移通过。生产固定A/B的Plus／Pro福利领取、开启、真实聊天、签到、记录与暂停18项通过；最终三档真实回复／历史／双向隔离／换号19项通过，Plus／Pro走实际福利入口且每档同一上游。发布身份、邀请页面最终验证与未覆盖范围见 RELEASE_PLAN.md 首节；规则PRD12、方案SOLUTION_DESIGN末节、契约REF-20260924。


## 2026-09-24 当前恢复点：管理员号池可视化升级

状态：LIVE，`v1.8.8-beta50` → `498c8d0bfe095af2c10d44a781dd7fcef719ba8f` 已Push并部署。主Agent完成实现、自检及生产验收。权威方案 docs/ADMIN_POOL_EXPERIENCE.md，验收 TEST_CONTRACT.md，发布身份及边界 RELEASE_PLAN.md 首节。

本地5000项全仓、最后139项定向、基础／扩展浏览器各12项、20／100／500规模通过。生产新工作台12项、管理员32页、A/B48用户页面通过；正常无抓流的三档镜像19项通过，含6条真实回复、刷新历史、双向隔离和三档同浏览器换号。

运行目录 /opt/chat-mirror/releases/v1.8.8-beta50，Compose project v188-beta42，stamp 20260923T230259Z-e7c81dffbb7e；镜像和源码一致，healthy、signin200、四库完整性通过。A/B三档同上游，正式订单／权益／席位与发布前一致。测试账号与可识别对话保留；任务Chrome、helper和本地夹具无残留。

失败边界：修正脚本检测按钮歧义；后台两次导航超时后32项完整通过。首轮Plus页面空白但历史有完整回复，根因未确定；捕获专项与最终无捕获三档均通过，不能宣称该偶发已修复。代理及experience扫描告警仍有，本轮无镜像业务或基础设施变更。研究、生图、上传、真实付款未重跑。详细原始证据见work/pool-experience/和work/e2e/beta50-*，禁止公开真实凭据。

应用tag以后只有验收脚本与证据文档更新，无需重复部署。后续需求从此上线版本继续，不重做已通过验收。

## 2026-09-24 当前恢复点：福利体验改版与固定双账号验收

已完成并上线 `v1.8.8-beta45`，应用SHA与证据以 RELEASE_PLAN.md 首节为准。已保留其他Session的beta42／44代理和Challenge恢复改动，main已push。福利导航、首页原位签到、奖励前置、移动里程碑、多活动规则快照／资格组／私域展示均实现，生产副本幂等迁移保留47张已有表原字段数据。

验证：全仓4959通过／2项样式归属失败，修复后相关109项通过；后续设备表与并行代理补丁185项通过。最终本地福利17项浏览器流程检查及27张视口状态图通过。部署后固定A/B三档6条真实回复、刷新历史、双向隔离与同浏览器换号通过；48用户页面、32管理员页面通过；私域两档4次领取、4条真实回复、2次签到及暂停通过。测试账号／素材／脚本入口固定为 scripts/e2e/README.md；只用A/B，后台例外使用既有管理员。

本轮服务与测试浏览器已关闭，测试活动暂停、账本保留，正式席位仍3。发布身份、原始失败与重跑、既有后台告警及未重跑研究／生图／上传／真实付款范围详见 RELEASE_PLAN.md；不把这些边界描述成全功能零故障。

## 2026-09-23 当前恢复点：福利与正式分池

权威 run 为 `benefits-pools`，集成分支 `codex/run/benefits-pools`。之前 `benefits` run 保留为历史，不再派新任务。最新用户决策把原共享全池改为两个用途，规则已写 PRD、SOLUTION_DESIGN 与 TEST_CONTRACT。

领域、访问和UI已合入，独立测试作者迁移旧试用供给fixtures及售罄拒付断言。浏览器兑换／开启／第3、7次／Pro奖励／后台创建发布暂停／占用切换拒绝通过；全仓4889通过，交付重试修复另31通过；33／99天完整HTTP合成支付通过。beta41 / a527f1b 已push部署，Plus／Pro各1个福利账号划分完成，真实活动聊天、刷新、签到、后台记录及暂停通过。验收活动已暂停，专用测试奖励已结束；未向QQ群公开发布。剩余已知连接清理告警及证据边界见RELEASE_PLAN首节，后续维护不冒充已解决。

> Free 发布候选验收（2026-09-22）：实现 cdfc267；8/8 真实 Free 账号入池、逐号浏览器回复与刷新恢复通过，额外两轮连续对话通过。首次长测发现周期 Memory 证明过期误撤销已登录会话，已对齐付费访问语义并增加回归。全仓4796 passed/3个15秒进程超时，相关文件9项及最后63项重跑通过；一次撤销页面3秒等待超时单独复跑通过，断言未放宽。合成浏览器覆盖两用户同号隔离、退出、管理员Free人数和390px布局。依赖审计发现既有 diskcache/pip/python-multipart/starlette 共38条公告，本轮未改依赖；需另行兼容性升级与复验，原始报告 work/free-fleet/dependency-audit.json。

> 2026-09-22 Free 公益车队：用户已授权新增、导入 8 份 Free ST+AT、联合测试后 Push/部署。实现已完成：Free 独立域名与无限人数挂载、账号健康/会话隔离、Dashboard 次要入口、后台 Free 库存。100 用户/5 账号回归和本地合成浏览器通过；8/8 真实凭据入池通过，真实连续两轮/刷新已通过。正在全仓回归、逐号浏览器复验与 beta29 发布准备。恢复入口：work/free-fleet/；私密运行资料 ~/.chatshare-ops/free-fleet/，禁止入 Git。

> 当前增量（2026-09-21）：Chat 提前准备已上线 `v1.8.8-beta26`（`8bce37f`），公网验收完成。两档拼车冷热12次通过，中位等待缩短64%–85%；线上三入口连续6条、本地四入口连续8条通过。性能边界和遗留运维告警见 docs/CHAT_ENTRY_PERFORMANCE_PLAN.md 末节；发布身份见 RELEASE_PLAN.md 首节。临时设备、测试Chrome与本地服务已清理。

# Chat-Share 实施日志

## 正在执行：2026-09-21 号池导入可靠性修复

完成更新（2026-09-22）：beta28 / 3bcf1dc 已push和部署，真实后台10/10导入终态、11/11全池检查完成，9通过2明确失败，单号操作无404；账号/席位不变。部署、剩余账号故障与测试边界见 RELEASE_PLAN.md 首节。测试进程已清理。

基线 `1880367`，实现 `9c1925c`，主代理独自执行。线上只读取证：两项 retry_wait 已尝试 28 次；代码证实自动导入和全池检测串行、维护503误报鉴权失败、操作ID随凭据轮换变化；扩展检查发现回收恢复丢失稳定ID。回归先RED，最终全仓4788 passed。10项混合批次浏览器通过：8路并发、7成功3明确失败、刷新恢复、失败复检、轮换操作、全池检测、备注/暂停、删除占用保护和回收身份；正式主题加载断言及390px截图通过、0 JS错误。证据 work/pool-import-repair/，脚本 tests/pool_import_browser{.cjs,_server.py}。生产仍beta26，下一步beta27发布与真实号池复核。不删除生产账号、不改正式权益。

> 协作者先读 [实施路线图](docs/IMPLEMENTATION_ROADMAP.md)。本文件保留分批执行与证据历史；旧 checkpoint 的待办、授权和状态只代表当时，不覆盖最新路线图。

> 当前任务（2026-09-21）：网站切页和聊天可发送就绪优化已发布 `v1.8.8-beta24`（`d48dd25`），兼容 beta22／23 并行支付修复。主 Agent 完成发布和线上对照；全仓 4,719 项通过。

> 当前恢复入口：[发布记录](RELEASE_PLAN.md) beta24 结果、[聊天性能报告](docs/CHAT_ENTRY_PERFORMANCE_PLAN.md)末节。正式席位已有1个，Plus独享测试按占用规则被拒绝；正常三入口连续聊天通过，但启动首个Plus代理／凭据维护失败保留。测试设备已撤销，浏览器全部关闭，证据 `work/performance-release/`。以下“仅本地、不push”代表当时授权，已被本次明确发布授权更新。

## 当前增量：聊天入口性能（2026-09-20）

用户已批准 `docs/CHAT_ENTRY_PERFORMANCE_PLAN.md`，要求本地完成并实测，不 push、不部署。沿用既有产品与权限契约；聊天入口由主 Agent 独自编写回归、实现、验证；用户后来明确授权唯一子 Agent 完成网站导航卡顿任务，已集成其本地提交。基线 `48eabbe`；分支 `codex/run/chat-entry-performance`。

执行顺序：①本地同条件基线与热点回归；②账号路由/指纹重复 I/O、分段观测；③公共静态缓存、模型/网页上下文缓存与核心请求准备；④按证据调整非核心初始化和重复入口；⑤集中回归、四组合真实浏览器与冷/热计时、清理测试浏览器。仅修改本工作树，私有运行数据在 ignored `work/performance/`。既有 main 和线上保持原状。

性能目标及证明语义沿用已批准方案第6节：核心可见、发送保护放行、首条真实回复分别计时；不能把等待挪到发送后或牺牲权限/功能。先验证同条件明显改善，再根据实测推进剩余优化。公网目标不是用 localhost 数字冒充已达成。

### 本地集成结果（2026-09-21）

聊天启动与网站导航优化已集成在 `codex/run/chat-entry-performance`，应用代码 `4820d95`；全仓4,713项通过。四组合真实连续聊天、菜单与退出、双档上传/刷新续聊、Plus生图、Pro研究完成与四项导出通过。160次性能采样发现一次测试授权在Memory复检时拒绝；已用真实RED/GREEN和修复后的四组合浏览器复检验证。Plus本次新研究被上游限流，公网未复测，不宣称全场景或线上性能达标。

最新结果、分位数、失败记录、启动命令与证据入口见 `docs/CHAT_ENTRY_PERFORMANCE_PLAN.md` 末节；网站切页见 `docs/WEBSITE_NAVIGATION_PERFORMANCE.md`。网站导航由用户明确授权的唯一子Agent完成，主Agent集成和集中验证；没有其他子Agent。保留8826/8827本地服务，关闭8837辅助服务与测试Chrome。下一步为用户本地试用；没有push/部署授权，不执行线上发布。

## 历史实施基线

- 当前阶段：implementation-execution / IMPLEMENTING，沿用 PRD v0.19、方案 v1.1、TEST_CONTRACT v1.1 和已批准的 A 视觉方向；不重新访谈。
- 用户已批准上述产品/方案/测试承诺，授权持续推进部署前工作。最新明确要求禁用子代理，后续测试、实现、Git 集成和浏览器验证均由主代理独自完成；保留独立 job worktree 和原子提交，不调用其他 Agent。
- 正式 run：`20260917-i0-policy`；集成分支 `codex/run/20260917-i0-policy`，工作区 `work/project-leader/20260917-i0-policy/worktrees/integration`。`run.json` 只由 git_run.py 维护；源码与运行身份分别核实。
- 2026-09-19 用户已明确授权将已完成工作提交 main 并 push GitHub，覆盖此前不合并／不 push 的约束。本次不 tag、不发布镜像、不部署、不操作真实资金、不外发消息；不输出秘密、不随意删除数据。
- 试用：首次完整成功交付才扣次；不占正式席位，独享不挂试用；内部结果/状态保留24小时，事后阅读可不做，不为阅读锁号。已批准规则不变。
- A 方向批准不等于最终视觉或集成 SHA 验收。满足工程门后进入待用户验收；用户最终接受后才标 ACCEPTED，不倒置这两步。

## 当前实现与证明边界

| 部分 | 已实现/已观察 | 尚未证明或当前限制 |
|---|---|---|
| Chat / Work | Work HTTP/alias/WS执行拒绝及界面提示；普通聊天、搜索、研究、上传、生图有分版本真实镜像证据；Plus 首屏提前发送保留草稿，当前版本真实发送/刷新/续聊通过 | Pro 当前 AT 被官方以 token_expired 拒绝；不可用不冒充通过。未来未知执行入口不承诺全覆盖 |
| 研究 / WS | 三次成功试用；第三次研究断线和重启后首次交付，仅提交/结算一次；控制 WS/connector 改写及设备撤销已实测 | 证据按实际运行 SHA 记录；不宣称全部入站事件/资源隔离 |
| Memory / 号池 | 真实导入→自动合格→承接本地 mock 购买；ST维护、启动/自然调度和Memory四项off有证据；凭据CAS/租约/持久化自动回归通过 | 真实有效 RT 轮换仍缺；失效凭据不会因刷新HTTP200就算恢复。已有用户换号仍须管理员确认 |
| 交易 / 生命周期 | Plus/Pro独立权益、容量与路由；商业七阶段浏览器含补时、换号、mock退款、到期保留、续费、释放再购、重启均通过 | 付款/退款仅本地mock；当前Pro故障使最终双档可用性仍未通过 |
| 用户 / 管理员页面 | 公告消息、订单/使用筛选和CSV、复制编号、帮助排查、设备/密码/注销、导入管理和处置有浏览器证据；1440/390检查 | TC-017/018仍NOT_VERIFIED；证据复用边界见文末，最终人类视觉验收未发生 |
| 数据 / 回归 | 隔离副本迁移幂等、对账、备份恢复和fingerprint一致；完整测试见文末精确SHA/日志 | 未执行生产迁移；TC-011完整Should隔离覆盖仍NOT_VERIFIED，不升级为分配硬门 |

## 路线图位置

| 增量 | 当前状态 | 下一验收重点 |
|---|---|---|
| I-0 协议与入口 | 已有Chat/研究/Work/Memory及控制WS真实证据；首屏发送竞态已修复 | 有效Pro恢复后重验Plus/Pro双域；不重做已证协议实验 |
| I-1 身份与可恢复数据 | 稳定身份、独立权益路由、持久任务/事件、迁移幂等及恢复通过 | 后续若改数据路径才针对性重演 |
| I-2 号池与自动维护 | 多凭据/批量导入、自动检测供给、重导不增号、ST/CAS/退避已实现并验证 | 补真实有效RT刷新及轮换重启证明；Pro会话需重新认证 |
| I-3 交易与多权益 | 正式Seat/Hold、独立权益、可信付款时间、续费补时、退款和七阶段商业浏览器通过 | Pro恢复后的最终真实双档使用，不把mock算真实收付款 |
| I-4 试用/研究/生命周期 | 三次成功、失败不扣、第三次研究跨重启交付、一次结算、独享排除及24小时释放已实现且有证据 | 保留已有真实任务证据；不盲目新发研究或追扣旧错误返还 |
| I-5 双侧页面及旁路 | A方向真实页面；公告、复制编号、记录导出、帮助及账号安全已验 | 凭据恢复后的入口复验和最终用户视觉接受 |
| I-6 集成与发布准备 | 本地全仓/商业流程/副本迁移恢复已收敛，工程证据持续绑定源码 | 补齐TC-017/018后提交本地完整验收；本目标截止部署前 |


## 证据与恢复位置

所有脱敏原始证据位于ignored `work/project-leader/20260917-i0-policy/`：`live-memory.json`、`live-models.json`、`work-handoff-shape.json`、`pubsub-shape.json`。静态资源文件及SHA见该目录public-assets；它们只证明请求形状，不冒充真实执行回放。

实验账号Enable memory关闭后刷新仍off；record history也已关闭。m3m=false写入200、读回200，临时fetch观察器已恢复。没有调用删除端点，没有发送新的Chat/Work消息。此前研究对照仅有0搜索/引用，仍不能称检索质量验证通过。

旧方案阶段的实验路径、账号别名与完整会话引用只保留在其原ignored证据中，恢复时先确认文件实际存在，不依赖旧Agent ID或旧PASS。下一步从本run集成SHA继续，不重建旧run、不回滚用户文件。

## 本次执行 DAG：20260917-i0-policy

契约TC-v1.1已获批准；先实现I-0的Work与Memory技术增量，不把完整多权益/迁移/试用持久化宣称为完成。测试Worker先提交可复现RED，Leader复跑并集成后，独立实现Worker再从该SHA开始。每项必须在独立worktree提交。主工作树不写生产代码。

| Job | 依赖 | 写入所有权 allowed_paths | read_only / forbidden | 检查与完成证据 |
|---|---|---|---|---|
| work-red / test | 管理基线 | tests/acceptance/chatshare/test_tc_001_work.py、tests/acceptance/chatshare/conftest.py | 生产代码、既有测试、契约和方案只读 | TC-001 HTTP别名/当前协议入口的真实RED与Chat对照；WS只用已知帧形状，缺证据单列，不编造协议 |
| work-impl / implementation | work-red集成 | gateway/work_policy.py、gateway/backend.py、gateway/f_conversation_gateway.py、gateway/reverseProxy.py、gateway/ws_relay.py、tests/test_work_policy.py、docs/WORK_POLICY.md | tests/acceptance/、TEST_CONTRACT.md、方案和路线图禁止改 | 原RED转GREEN；会话归属、WS、生成准入、研究结算受影响回归；不转发真实Work |
| memory-red / test | work-impl集成 | tests/acceptance/chatshare/test_tc_002_memory.py | 生产代码、已有验收测试、契约和方案只读 | 账号级设置读写/读回/未知响应及禁止重新开启的RED；临时库验证持久化 |
| memory-impl / implementation | memory-red集成 | gateway/memory_policy.py、gateway/backend.py、utils/fleet_health.py、utils/store.py、chatgpt/authorization.py、utils/seed_lifecycle.py、api/chat2api.py、tests/test_memory_policy.py、docs/MEMORY_POLICY.md | tests/acceptance/、TEST_CONTRACT.md、方案和路线图禁止改 | 原RED转GREEN；健康、凭据、容量/路由兼容回归；只在临时库运行新增schema |
| leader-integration | 各实现集成 | TEST_CONTRACT.md、LEADER_ROADMAP.md；ignored work/证据 | 不替Worker改实现/测试 | 复跑、核验diff/commit/路径，记录剩余TC-017/018及E-01–04真实证明 |

共享边界：Work分类单一owner为work-impl；Memory持久状态与schema单一owner为memory-impl。任务顺序执行避免backend.py冲突；不引入依赖、不修改lockfile。工作项边界内可以加小型单元测试，不能改受保护验收断言。

停止条件：独立worktree无法写/commit；必须改变已批准契约语义；缺失协议证据导致无法安全区别Chat/Work；非预期目录写入或生产数据/配置变更。可通过观测/夹具修复解决的问题先本地解决。未验证真实行为不得标整项VERIFIED或宣称I-0完成。

## 本轮后续工作项与提交约束

在初始DAG后，根据真实协议和代码入口继续拆了以下工作项；全部使用git_run.py独立worktree，路径清单和原始commit见run.json。

| 工作项 | 文件所有权与目的 | 证据 |
|---|---|---|
| work-boundary-red / work-boundary-impl | 独立TC-001边界测试；Work policy、HTTP入口、ws_relay、模块单测及WORK_POLICY.md | 13 RED/19 GREEN后实现；测试作者另纠正WS id整数和资源文件名 |
| memory-cycle-red | 独立TC-002周期测试文件 | 从实际app_start注册回调验证，6个真实行为RED |
| fixture-fix / relay-fixtures | generation_feedback、relay_diagnostics旧夹具 | 保留原生成/日志/入站帧断言，补真实目录和pubsub形状 |
| memory-fixtures及routing/payment/core | 现有分配、容量、支付、归属和后台测试；显式准备helper | 只为应可售的具体账号写临时库Memory-off证明，未把所有账号全局设合格、未mock准入门 |
| acceptance-seed / acceptance-seed-test | 非生产seed脚本、操作文档及其旧测试 | 合成账号写有时限的fixture证明；生产环境直接调用拒绝且不写库 |
| memory-denial-metrics | guard.py原因登记；独立测试由core测试项先提交 | 真实route拒绝计数RED；归入seat_unavailable，可等待维护后重试 |
| leader-evidence | TEST_CONTRACT.md、LEADER_ROADMAP.md | 只回写事实状态，不改变TC-v1.1语义或降低证明强度 |

实现Worker始终禁止修改tests/acceptance。旧测试对新的合格供给前提不适配，由独立测试Worker修夹具；原支付、容量、并发、脱敏、归属断言保留。

校验工具差异已处理：初批work-impl的check误用了裸环境赋值，Leader用env形式实际执行；work-boundary-impl和acceptance-seed的原worker分支尚无独立夹具纠正提交，因此Git核验用--no-checks，随后在已集成的正确夹具上实际复跑。没有把跳过工具内检查当作测试通过。

## 本轮集中验证结果（2026-09-17）

- 受测代码SHA：`6e39ce08fc96c3b1261b2e4eebb5bb73896d32de`。之后的leader-evidence提交仅改本路线图与TEST_CONTRACT，不改运行代码或测试。
- 工作目录：`/Users/Zhuanz/chat-mirror/work/project-leader/20260917-i0-policy/worktrees/integration`。
- 命令：`env PYTHON_DOTENV_DISABLED=1 /Users/Zhuanz/chat-mirror/.venv/bin/python -m pytest -o addopts= -q tests --tb=no`。
- 结果：**3190 passed in 59.74s**，exit 0。范围是当前仓库全部tests，含103项已创建的TC-001/002验收；不代表尚未编写的其他TC条目已验证。
- 原始命令、SHA、耗时及输出：ignored run目录`integration-check.json`与`integration-check.log`；可用`python3 work/project-leader/20260917-i0-policy/verify_integration.py`重放。
- 初次全仓回归为3150 passed / 38 failed / 1 error；按实际失败修正旧夹具，并补非生产验收seed路径和Memory拒绝统计，之后才得到上述全绿。未删除失败用例或改skip。
- `git diff --check`通过。测试均使用临时数据库与虚构凭据；不加载真实.env，不迁移生产数据。
- 单文件收集限制：旧`test_admin_account_delete.py`独立启动存在app/gateway.admin循环导入；本轮完整测试收集与执行通过，没有通过跳过该文件规避。该独立运行限制未在本波扩大修复。

本轮执行产物已集成并可恢复，但状态继续是IMPLEMENTING。下一关键工作是从本集成代码启动隔离镜像，取得真实Chat/研究检索与恢复、Plus/Pro+connector双域、Memory自动维护证据，并补Work切换提示。在保留真实协议缺口的前提下，按最新授权并行推进不依赖未知上游协议的数据/容量增量；未经实证的协议不宣称可交付，无需重复询问已批准的产品、方案或TC-v1.1。

## 跨增量推进（2026-09-17，用户最新授权）

用户要求不局限I-0，持续推进到具体前端需要选择视觉方向才集中交付；必要凭据、Computer Use和实验继续获授权。沿用原PRD/方案/TC语义，不将旧路线图的线性顺序作为独立工作的停工条件。

| 工作项 | 边界与依赖 | 所有权与证明 |
|---|---|---|
| identity-red → identity-impl | I-1新增稳定用户/账号键、凭据版本；保留旧数据和路由，尚非迁移切换 | tests/acceptance/chatshare/test_tc_016_identity.py由独立测试作者；生产store及对应文档由实现Worker；真实旧schema回填/重跑/轮换验证 |
| trial-capacity-red → trial-capacity-impl | I-2/I-4试用从销售占用中剥离；独享与在途依赖分别保护 | 独立TC005测试；seed_lifecycle及后台容量投影实现；以实际选号/售前入口验证 |
| 后续凭据/任务增量 | 在上一批干净集成后按真实缺口派发，禁止测试作者写实现 | 不扩大为未授权生产迁移；不以新增孤立表冒充核心业务接通 |
| 前端方向准备 | 按批准结构制作用户双权益Dashboard及管理员号池三套真实HTML | 临时文件在ignored work/ui-directions/，桌面/手机截图；选择前不改生产页面 |

既有全仓3190项GREEN为起点，后续只对修改区域先做聚焦回归，最终集中复跑。实现保持原子commit，用户main不变；前端方向选择不等于后端所有TC已完成或全产品验收。

## 跨增量实现与视觉选择点

2026-09-17本轮新增四批生产行为提交，均经独立测试基线与实现Worker分权，保留在同一integration分支：

| 批次 | integration提交 | 本轮证明与限制 |
|---|---|---|
| 稳定身份 | `7f5623e` | 旧SQLite回填稳定user/account ID，凭据主token轮换保留ID并增加版本，幂等重跑；未切换旧token/email路由或完成整库迁移 |
| 多凭据导入 | `e340a5b`、`af53471` | 真实admin预览→提交保留AT/ST/RT及元数据；缺字段重导保留，独立workspace不按邮箱强合并，提交在事务内重读避免过时预览覆盖新凭据；自动检测批次未做 |
| 刷新缓存保留 | `623ef69` | 数据库credential_set为权威；普通runtime full/partial快照均不能覆盖，仅显式credential_updates合并指定字段；事务锁防导入竞态；新版独立TC004及相关回归33项通过。这不是RT轮换/CAS全套 |
| 试用容量 | `cf752a6` | 正式occupied与售前排除trial，满员shared可挂，active/holding/pending solo拒trial；绑定reserved跨sibling临时阻solo及删除，settled/released不锁号；163项helper回归通过。reservation尚无不可变执行账号，不是持久研究任务恢复 |

刷新缓存job使用`--no-checks`仅核验路径/commit：其旧base未包含独立测试作者修订后的显式patch契约，manifest还误写了不存在的test_session_rotation.py。Leader在最新integration实际执行：

```sh
env PYTHON_DOTENV_DISABLED=1 /Users/Zhuanz/chat-mirror/.venv/bin/python -m pytest -o addopts= -q \
  tests/acceptance/chatshare/test_tc_004_bundle_persistence.py tests/test_refresh_bundle_cache.py \
  tests/test_refresh_token_security.py tests/test_rotation_account_migration.py
```

结果为33 passed，未把no-checks当作GREEN证据。

前端方向证据位于ignored `work/ui-directions/20260917-chatshare/`，入口`index.html`，本地预览`http://127.0.0.1:8790/`。A清晰有序、B温润服务、C专业工作台均包含用户Dashboard和管理员号池；统一示例覆盖双套餐、新用户3次、第三次研究在途、Plus到期Pro有效，以及账号详情/JSON预览。桌面1440×900、手机390×844截图和交互检查已保存，未调用真实购买、账号导入或上游。

三套是待人选定的临时页面，不能算生产UI或TC017验收。当前没有UI_DIRECTION_APPROVED；用户选择后才记录UI_DIRECTION.md并按现有FastAPI/Jinja栈实现，不把原型直接搬成生产代码。

下一步：用户选择A/B/C视觉方向；继续实现持久执行任务、真实Plus/Pro双权益路由、ST/RT维护和生产页面，再完成镜像上游/HTTPS双域验证。I0–I4均仍有未验收范围，不宣称整项完成。

### 最终集中回归

- 受测SHA：`bb47f66a9d1d1e3f80420a22b7a61488f8022de0`；之后cross-increment-evidence仅改文档。
- cwd：`/Users/Zhuanz/chat-mirror/work/project-leader/20260917-i0-policy/worktrees/integration`。
- 命令：`env PYTHON_DOTENV_DISABLED=1 /Users/Zhuanz/chat-mirror/.venv/bin/python -m pytest -o addopts= -q tests --tb=no`。
- 结果：**3272 passed in 62.78s**，exit 0；原始输出与SHA见run目录`integration-check.log/json`。可从主仓库执行`python3 work/project-leader/20260917-i0-policy/verify_integration.py`复跑。
- 首次本轮全仓3270 passed / 2 failed：两条旧回归仍把trial计入正式容量或要求试用配置shared容量。独立测试作者在`727cd1b`修订，Leader集成为`bb47f66`，保留付费/保留占位、正式shared配置限制，新增真实trial路由与容量不变断言；聚焦44项通过后再全仓通过。未删用例或skip。
- 原型验证：`node work/ui-directions/20260917-chatshare/check-directions.cjs a b c`、`check-interactions.cjs`、`check-comparison.cjs`通过；三版pageerror为空、桌面/手机无页面级横向溢出；账号表在窄屏内横向滚动，详情可点击。截图包括`comparison.png`、`comparison-admin.png`及各方向user/admin desktop/mobile；检查JSON在同目录。
- 已自查diff、实际测试输出、桌面及手机截图；本轮未另起独立代码review。原主仓库main保持`0aadb03`、工作树干净；未push、部署、读取或迁移生产数据。
- 全仓GREEN覆盖现有已创建测试，并不替代缺失的产品契约或真实上游证明。TC003/004/005/016只有已记录子集证据，TC017生产UI和TC018真实镜像仍NOT_VERIFIED。

## A方向生产实现波次

用户2026-09-17批准A并授权继续。沿TC-v1.1，无新产品语义。按依赖执行：先记录UI-v1；独立测试作者覆盖页面真实数据与导航/双权益投影；共享模板外壳单一owner先落地，再用户Dashboard和管理员号池按互不重叠路径实现；真实多权益路由按已批准SD004/006逐层接通，不能仅复制同一seed入口；Leader统一浏览器桌面/手机与全仓回归。

| 工作项 | allowed_paths / 边界 | 证明 |
|---|---|---|
| ui-direction-approved / contract | UI_DIRECTION.md、LEADER_ROADMAP.md | 保存用户批准与视觉契约 |
| ui-surface-red / test | tests/acceptance/chatshare/test_tc_017_pages.py | 真实HTTP渲染导航、数据、无储值/假操作、双侧边界；不修改生产 |
| ui-shell / implementation | templates/base.html、templates/admin_base.html、templates/_theme.css | A外壳与六/四组导航、兼容真实旁路、CSRF/焦点/窄屏 |
| user-pages / implementation | templates/dashboard.html、templates/subscriptions.html、templates/wallet.html及相关用户模板；具体路径按job冻结 | 接真实权益状态/订单/用量，不硬编码示例 |
| admin-pool-pages / implementation | templates/admin_pool.html、templates/_admin_pool_ops.html；必要gateway/admin_pool.py单一owner | 正式/试用分开、脱敏导入/详情和真实操作 |

后台/用户路由需要的新模型先经独立测试提交RED再实现；边界细节和路径以顺序创建的run job清单为准。保留已有原子提交，main不变。

## A方向真实页面与权益投影交付记录

2026-09-17用户选A后的实现保留在同一integration分支。本阶段仍为IMPLEMENTING，不能把本波页面完成视为全部TC通过。

| 批次 | integration提交 | 结果与边界 |
|---|---|---|
| 稳定权益账本 | `8a6d782`、`4827689` | 每用户每档唯一ID、源订单关联、原绑定只给可确证档位；只读投影反映到期/退款；临时Memory过期或unhealthy期间同步不永久撤销原身份，恢复仅限原account_id。新Seat/显式activation与路由切换未完成 |
| A共享外壳 | `bc86773`、`f6574bf` | 用户六入口，管理员四组顶导航；手机菜单压缩，保留真实子入口、CSRF、焦点和api_prefix |
| 用户页面 | `7b5fc8d`、`7c18bed` | 双档卡片/续费聚合/保留期/真实订单；试用不受正式容量配置限制，2次成功+1次在途显示生成中；移除普通退款按钮与邀请码/充值占位，客服未配置如实说明 |
| 管理员号池 | `525d42e`、`91dd542` | 正式席位、试用挂载、试用在途分别显示；AT/ST/RT为已保存/未提供/未确认，列表与详情脱敏；购买转正式后的reserved仍计在途；移动卡片、可折叠筛选/批量工具，桌面长表局部滚动 |
| 独立测试与旧断言对齐 | `427802b`至`8cf8ff8`内各test提交 | 独立RED先于实现；旧最高档隐藏/普通退款/通知占位/锐角/固定CSS类断言按已批准PRD与A更新，保留支付容量、到期保留、读错不能假空、脱敏与44px触控目的 |

`ui-shell`早期job创建后未执行，后用真正RED之后的`ui-shell-impl`替代；没有未提交源码遗留，也没有回滚用户已有修改。所有job使用独立worktree，路径与源commit由run.json记录。Leader仅自行做4行桌面列宽小修与本证据文档，其他生产实现由独立Worker完成。

### 验证证据

- 受测代码：`8cf8ff8f5cf9189b0691a8092039b66e14859c81`；此后的本证据提交只改文档。
- cwd：`/Users/Zhuanz/chat-mirror/work/project-leader/20260917-i0-policy/worktrees/integration`。
- 全仓命令：`env PYTHON_DOTENV_DISABLED=1 /Users/Zhuanz/chat-mirror/.venv/bin/python -m pytest -o addopts= -q tests --tb=no`。结果 **3343 passed in 66.38s**，exit 0；日志/精确SHA在主仓库ignored `work/project-leader/20260917-i0-policy/integration-check.log/json`。主仓库运行`python3 work/project-leader/20260917-i0-policy/verify_integration.py`可复跑。
- 首次全仓3342通过/1失败为旧通知偏好骨架断言，独立测试作者改为真实消息中心入口；更早聚焦回归发现的保留期丢失已修，未删测试或skip换取通过。
- 真实应用：`http://127.0.0.1:8791`，隔离合成SQLite、真实FastAPI/Jinja/登录/CSRF/支付/管理路由；lifespan关闭，不启动真实上游或账号维护。8790仍是旧三方向原型，不是本次实现。
- 桌面1440×900、手机390×844：`node work/ui-implementation/check-pages.cjs`覆盖Dashboard、套餐订单、使用、消息、设置、订阅、帮助、选购及后台总览/号池/用户/订单，共12页，全200，无pageerror/页面级横向溢出。Leader肉眼检查双卡、试用卡、号池桌面/手机及详情，修正导航过高、首屏工具堆叠和桌面中文竖排。
- `node work/ui-implementation/check-flows.cjs`通过双档一待开通/一已绑定、Plus过期Pro有效、新人3次、2成功+1在途、消息偏好保存刷新并恢复、管理导航/JSON预览脱敏/取消焦点返回/库存不变及详情查看。截图与JSON在主仓库`work/ui-implementation/`。
- `node work/ui-implementation/check-purchase.cjs`走本地真实注册→3次赠额→mock购买→同档续费→一份权益两笔订单→订单详情→退出后重登要求；不调用真实支付或Chat上游。
- `git diff --check`通过；main仍`0aadb03`且干净。此次未push、部署、读写生产数据或删除已有文件。未启动额外独立review。

### 尚未完成与下次入口

1. 当前双档仅有独立账本与真实状态展示。旧seed仍只能路由一档，因此仅给与旧网关effective_tier及实际绑定均匹配的卡开放入口，其余已付款待开通，绝不克隆入口。下一主线为独立Seat/激活、Plus/Pro host-only会话/60秒换票、HTTP/WS授权撤销，再验证同浏览器两标签实际账号。
2. 页面对历史已付订单首次补建账本，之后普通GET严格只读；支付后影子同步失败不篡改已确认付款，页面故障显式503。它仍是迁移阶段影子账本，不能当成完整交付权威；到期续费后的显式再激活、跨进程恢复和切换对账待做。
3. 号池试用在途按当前绑定汇总，尚无不可变attempt执行账号。第三次在途截图只证明页面和预留状态，不证明真实研究检索/重启恢复/结果交付。导入预览通过不等于自动检测和ST/RT维护已经通过。
4. 公告发布/撤下、真实站外客服经营配置、完整异常处置与真实上游HTTPS多域证明仍待实现或验证。TC007/009/014/016/017/018完整条目均不能标VERIFIED；A方向批准亦不等于最终视觉验收。

恢复时先看本节、TEST_CONTRACT和run.json的Git事实；继续上述主线，不再询问方向、产品或既有架构批准。

> 持续执行后的最新恢复入口在文末“HTTP 授权与持久任务增量”；本节保留为当时页面交付的证据边界。

## 部署前持续目标与下一执行波

用户已启动跨上下文持续目标：完成PRD已批准范围的全部部署前实现和本地浏览器验证，止于READY_FOR_USER_ACCEPTANCE，不push、合并main、tag、生产迁移或部署。起点为`ae8bc3d0469ecdb1d150a174b3e709da2a315d9d`，工作树干净。原有完整TC-v1.1和A方向继续有效；3343条通过仅为已有代码回归，不代表完整契约通过。

| 工作项 | 依赖与所有权 | 验证与边界 |
|---|---|---|
| seat-activation-red / seat-activation-impl | 已有权益账本；测试仅新增TC005/007/016席位验收，实现在utils/entitlement_store.py、utils/seed_lifecycle.py及必要store schema/私有席位模块；具体路径由run.json锁定 | 独立双档绑定、同权益幂等、保留/续费激活、容量竞争、凭据轮换不换号；正式Seat不再依赖单seed投影。暂不宣称双域路由通过 |
| payment-time-red / payment-time-impl | 付款事实与TC006；测试/实现串行独立worktree，交易schema和store的写入不与席位实现并行 | 核实paid_at、到期保留期续费从新付款起算、同档事件时间/乱序幂等、事实与无货交付分开；兼容旧订单不猜支付时间 |
| multi-host-red / multi-host-impl | 正式席位与权益授权成立后 | TC007的60秒nonce/host/sid绑定、独立host-only cookie、撤销HTTP/WS；生产入口接入后补TC018真实HTTPS证明 |
| 后续I2/I4/I5/I6 | 仍沿方案§11.4及上方路线图依赖 | 自动号池维护、任务恢复、运营旁路、全Flow及迁移演练；每波补明确文件所有权，不另建产品计划 |

Worker不得修改受保护验收或管理文档；测试作者独立提交RED，Leader复现并集成后才派实现。共享schema每波只有一个owner，锁文件不改。只读协议和验证资源调查可同时进行。所有任务仍遵循原停止条件；工具/观测故障优先自行修复，真实证据不足不得标VERIFIED。

## 部署前基础增量与真实 Chat 取证（2026-09-17）

当前仍为 IMPLEMENTING，持续目标 active；全产品并未完成。用户授权本地全流程实现与验证，禁止 push、PR、合并 main、tag 和生产部署。以下记录替代更早的“尚未开始”描述，但不将子集升级为整项 VERIFIED。

| 集成增量 | integration SHA | 已证实范围 / 仍缺范围 |
|---|---|---|
| 独立正式席位 | `8206d0b9` | 每权益一个稳定 Seat、Plus/Pro 独立、跨进程不超售、保留内续费原号、独享不挂试用；合同与相关验证64项通过。HTTP入口、N人商品版本仍需接入 |
| Memory 凭据轮换后持久证明 | `2e0213f3`，fixture纠正`0fa90cef` | 真实联网首次发现AT轮换后仍写旧token导致假成功；改稳定account_id+凭据版本CAS，过时代次拒写，写失败不能报成功。Leader复跑67项通过；同版本跨进程维护租约仍需I2 |
| 持久换票/聊天会话核心 | `98cdd80d` | 60秒、nonce/host/sid/pwv绑定、摘要存储、单次消费、单权益到期及Seat generation撤销，25项独立验收+4项自有回归通过。不是HTTP cookie、CSRF、WS、trial或真实双域证明 |
| 核实款项与事件时间 | `ae9f66ac` | 订单快照、整数分、付款事实与权益来源同事务、乱序幂等、到期含保留期从新paid_at起算、未知时间不造权限、退款终态不复活、保留原补时差额。精确合同53项通过，扩展463项通过；真实回调/mock/reconcile尚未切新seam，完整补时退款审计仍缺 |

### 集中回归与真实浏览器边界

- 受测 SHA：`ae9f66acadc48a2b469ecdb53def79456c27a4c3`。在integration执行 `env PYTHON_DOTENV_DISABLED=1 /Users/Zhuanz/chat-mirror/.venv/bin/python -m pytest -o addopts= -q tests --tb=no`，**3453 passed in 71.88s**，exit 0。日志在主仓库ignored `work/predeploy-live/regression-ae9f66a.log`。这是当前已编写测试全绿，不是完整TC通过。
- 隔离真实联网环境：主仓库 `work/predeploy-live/serve.py`，localhost:8792，lifespan on，独立SQLite，本地合成用户、mock支付，项目Clash代理。真实ST换AT HTTP200；认证官方HTML加载成功；Memory现代四开关false并持久ready。凭据及数据库仅在ignored私有runtime内，勿输出/提交。
- 真实Chrome从Dashboard“开始试用”进入Mirror，两条合成普通Chat均获得完整回答，trial已成功结算两次。后台标签页UI一度只显示首词，切前台后自动显示完整回答；上游历史和保留SSE本来就完整，无需重发。截图/脱敏记录 `work/predeploy-live/chat-visible.png`、`chat-evidence.json`。该环境启动于Memory修复代码，后续集成更改需重启并重新绑定最终SHA，不作为最终交付证据。
- Work UI实测仍能切到Work面板，没有不可用提醒；**没有执行Work生成**，已切回Chat。这一缺口已建独立work-ui-red，后续实现注入拦截并保持草稿；不能把后端拒绝测试当成界面已符合要求。
- 真实研究、第三次在途交付、重启恢复、文件/图片、Plus/Pro HTTPS多域及connector尚无本轮完整证明。

### 下一波与恢复入口

run仍是`20260917-i0-policy`，所有job由`git_run.py`维护，各自在独立worktree；测试作者与实现者分开。旧`payment-time-impl`因为授权路径不足被`payment-lifecycle-impl`替代，原dirty保留用于恢复，不删除、不重复集成；替代job已提交干净。

1. `chat-http-red`：TC007四步官网进入→目标host nonce→官网签发→目标换票与cookie，随后独立实现`gateway/chat_entry.py`并接app；再接网关真实请求及HTTP/WS撤销，不能停在孤立授权模块。
2. `payment-http-red`：TC006已核实paid_at经callback/query/mock传入事实账本与独立Seat；无可靠时间保持待核实，已售快照下架不丢支付。
3. `work-ui-red`：真实观察的Chat/Work radio交互，独立浏览器测试后由另一Worker实现；服务端Work执行边界保留。
4. 继续I2持久自动检测与ST/RT租约、I4持久attempt/第三次及24小时释放、I5公告客服与运营操作、I6副本迁移/备份恢复和全Flow。PRD/TC所有剩余范围仍属于持续目标，不因本轮基础全绿而省略。

## HTTP 授权与持久任务增量（2026-09-17，最新恢复入口）

目标继续 active，阶段 IMPLEMENTING；不能标为完整 CONTRACT_VERIFIED 或 READY_FOR_USER_ACCEPTANCE。下列 SHA 为 integration 提交，原始工作分支、源提交和路径权限见现有 run.json。main 仍保留，未 push 或部署。

| 增量 | integration SHA | 验证与边界 |
|---|---|---|
| 四跳聊天入口 | `29387456` | `/chat/enter/{eid}`→目标 `/chat/start`→官网 `/chat/authorize`→目标 `/chat/consume`，60秒单次换票、nonce/host/sid、host-only Secure HttpOnly cookie、私有响应；42独立及19自有通过 |
| Work 界面提示 | `a4c5e89a` | 真实 renderer 注入拦截、精确 radio 匹配、提示及草稿保留；Chromium7项及63合同通过。真实官方HTML新进程尚待重验 |
| HTTP支付事实接线 | `b91fe5a5`、fixture `f1bfc219` | callback/query/mock接 VerifiedPaymentReceipt 和正式Seat；未知时间不伪造。对应合同68项，fixture组合129项通过。渠道真实时间及补核实为下一独立增量 |
| 正式聊天网关 | `83b6413e` | 每请求重新核验host-cookie→sid/eid/account/generation，稳定account_id取当前凭据；Plus/Pro并发不改旧seed_map；本地身份脱敏；ContextVar覆盖线程及响应周期。Leader复跑核心/HTTP/gateway共62项通过 |
| 持久试用任务核心 | `0e16f13a` | 现有reservation移交为持久attempt；原执行account_id、单次提交、租约接管、unknown不重发、扣次/usage同事务、内部文本24h、返还与未知执行依赖分离；HTTP与调度尚未接线 |
| 冷启动凭据轮换锁顺序 | `898f595a` | 独立新进程8秒超时真实RED后，将会触发globals迁移的导入移到写锁前；不改全局锁语义。Leader完整task/core/cold-rename共46项通过，无排除用例 |

最近完整全仓受测 SHA 为 `f1bfc219`：**3525 passed in 78.65s**，日志在主仓库 ignored `work/predeploy-live/regression-f1bfc21.log`。随后新增独立RED，因此此结果不代表最新HEAD全绿。当前渠道时间RED为11失败/17通过，正在实现；后续继续集成RED时也必须明确其状态。

### 真实研究与本地 HTTPS 证据

- 原真实Plus试用第三条通过官方 Deep research 工具启动；首SSE只有工具启动与隐藏空assistant，旧逻辑错误地release预留。约4分钟后，同一次研究完整报告在镜像iframe呈现并可刷新恢复，没有重发。此旧attempt已经返还，修复后不能追扣；最终需新隔离用户验证第三次全过程。
- 本机8793 TLS代理到8792，独立headed Chromium9224使用仅本次证书SPKI信任和本机resolver；未改系统证书/hosts。它证明本地HTTPS与connector渲染，不代表生产TLS或Plus/Pro双域最终授权。
- 原会话的 `GET /backend-api/conversations/{parent}?include_has_versions=true&num_turns=10` 返回工具消息 `metadata.chatgpt_sdk.widget_state` JSON字符串，包含 `status=completed`、完整 `report_message`（assistant/final/finished_successfully/end_turn）及报告正文。Leader用服务端当前凭据直接读取同一原会话也得到HTTP200和同样10244字符正文，引用来自Python/SQLite官方域。
- 工具初始 `tool_response_metadata.venus_widget_state` 仍为等待计划状态，不能替代上述最新状态。`get_state`只返回thoughts/reasoning_recap；async session当普通conversation查询404，不能凭空设计此恢复路径。恢复必须绑定原parent、tool message与session，不能接受浏览器自报完成或任意会话ID。
- 私有原始响应、浏览器截图和本机脚本仅位于主仓库 ignored `work/predeploy-live/`；含凭据/身份的文件不提交、不输出。`research-https.png`是真报告截图，`research-parent-history-private.json`是服务端取证。当前8792进程仍启动于早期Memory修复代码，必须重启后绑定最终SHA重验。

### 后续依赖与明确缺口

1. `provider-evidence-impl`：Stripe canonical PI成功事件时间、Epay显式时区endtime、unknown→verified审计原子补核实及callback/reconcile自动交付；旧 `provider-time-impl` 路径误配未执行，保留且不重复集成。
2. `chat-companion-red`：GPT Remix、账号状态/管理员确认换号、新owner会话rename/archive/delete侧栏持久投影；测试后由独立Worker实现。正式host的WS目前明确拒绝，须补每消息及最长5秒设备撤销；trial host和Dashboard正式新入口仍须接线。
3. `research-lifecycle-red`：核心task已通过，但真实generation准入、研究启动识别、原会话查询恢复、可信首次交付与APScheduler扫描、独享执行依赖尚需接线。不能以孤立核心GREEN宣称TC008/009/010通过。
4. I2自动导入持久检测/ST与RT刷新租约及CAS、完整车辆人数和商品时长、I5公告客服与经营操作、I6副本迁移备份恢复/全FLOW及移动桌面最终证据仍属于持续目标。TC各完整条目保持NOT_VERIFIED直至各自proof mode满足。

此前 `durable-task-impl` 的helper因原冷启动死锁使用 `--no-checks`做Git所有权核验和集成；修复后Leader已在integration完整复跑46项，不把跳过helper检查等同通过。测试作者和实现者始终分离，未修改保护测试来掩盖失败。

8790仍是旧方向原型，8791是lifespan off的页面fixture；8792才是本轮真实联网实验环境，三者不可混称。最终交付前需在最终SHA上完整重跑适用验证、桌面/手机浏览器及全FLOW，工作区干净后停READY_FOR_USER_ACCEPTANCE。

## 研究接线、正式入口与维护波次（2026-09-18，最新恢复入口）

持续目标 active，仍为 IMPLEMENTING。以下为前节之后的事实，所有完整 TC 继续以 proof mode 为准，不能把核心测试 GREEN 当作浏览器完成。未 push、PR、合并 main、tag、部署或修改生产。

| 增量 | integration SHA | 证据与剩余边界 |
|---|---|---|
| 渠道核实时间及补核实 | `4e3a2527` | Stripe 成功事件、Epay 明确时区时间、unknown 补核实审计、callback/reconcile 正式 Seat 接线。该 SHA 全仓 **3641 passed / 87.26s**，日志 `work/predeploy-live/regression-4e3a252.log` |
| Chat companion | `f0a21b1c` | GPT Remix 本地身份、当前权益状态、已有付费换号先管理员确认、侧栏改名/归档/删除墓碑；35 项通过。新版 GPT 页面实际浏览器仍需验证 |
| Work 提示位置与焦点 | `c3c0474`、`cb906e56` | 真实 Work 切换已证明保持 Chat、草稿不丢、0 生成 POST；居中及同步归还焦点补丁已集成。真实页面截图与记录在私有实验目录，新启动 SHA 仍需最终复验 |
| 付费 WS | `780f58b4` | 上游 URL 留服务端 opaque reference，精确 Host/Origin/cookie，每消息及 1 秒 idle 重新授权。Leader integration 复跑65项通过；trial、研究嵌套 WS URL 和完整入站资源归属仍未完成 |
| 研究 HTTP 与调度 | `646b1156` | 普通及 f/conversation attach/唯一 submission、研究绑定原 parent/tool/session、原 account_id 恢复、APScheduler 扫描、完整 HTTP 首次交付才扣次。Leader复跑81项通过；trial多域与最终真实研究重启流程仍待验 |
| 正式 Dashboard / 订单页入口 | `c3df8dac`、`b4219bf8` | 配置三域时各档使用自己的 `/chat/enter/{eid}`，Dashboard GET只读，正式故障/保留分别投影。37项相关通过；保护 holding 测试存在负周期夹具缺陷，待原测试作者独立修复再全量核验 |
| 新增独立 RED | `f74be6b2`、`2866ce94` | 维护25项真实RED（含双进程、SSR共享lease）；trial-host 12 RED/2 GREEN。后者两GREEN为旧seed拒绝和完整付费四跳→f/conversation，不能把尚未执行到的试用断言当已验证 |

### 当前本地运行环境

- 单域8792已停止，避免相同Plus账号被两个实验数据库的定时任务同时维护；8793旧页不作为当前运行验收。
- 多域真实环境为 `work/predeploy-live/serve.py --multi`（8794），TLS代理8795，headed Chromium CDP9224。官网 `https://chatshare.test:8795`，Plus/Pro分别为其对应子域；本机resolver和本次证书SPKI信任，不改系统hosts/证书。
- 运行启动代码为 `c3df8dac`，有独立runtime数据库、真实lifespan、本地mock付款、实际上游和Clash代理。后续任何最终证据须重启绑定最终SHA。
- 管理员已在真实浏览器导入Pro JSON；Plus/Pro现代Memory四开关均由实际上游读回false并持久ok。导入后持久逐项qualification仍未实现，不能把Memory成功等同完整自动导入验收。
- 本地已完成Plus及Pro两笔mock购买；较早Plus订单因当时Memory待验证保持paid/pending，Pro在供给合格后付款即正式分配。真实Dashboard分别显示待开通及正常；Pro卡片四跳成功打开Pro镜像页面，无pageerror。正式生成、双标签及撤销仍需继续实测。

### 后续依赖及所有权

1. `credential-maintenance-impl`：非测试作者实现25项RED，拥有refreshToken/authorization、frontend_sync、独立维护模块和store/globals/pool_import，以及api启动调度。研究Worker已释放api写权；共享store本波仅此Owner。SSR也须使用同一持久lease/CAS。
2. `trial-host-red`已集成，待独立实现：沿现有Plus/Pro域及四跳cookie，grant选档、无永久seed、不占Seat、第三次在途恢复、trial→paid不丢原task。不存在新第四试用域。需实际网关计费，不能只修改入口href。
3. `import-qualification-red`在写：批准内部 `utils.import_qualification.run_pending_imports(now=None)`，现有import/report新增format=json并持久按batch查阅，默认CSV兼容；可信上游核对身份/网页能力，合格自动供给，版本迟到不覆盖。
4. `catalog-red`在写：已批准日/周/月/季/年、明确N人商品及配置/订单快照、3/5人车辆并发用途。仍缺I5公告客服/管理员操作审计幂等、I6迁移对账/备份恢复/全FLOW及桌面手机最终证据。
5. 实测暴露的交付缺口：供给恢复后已付pending订单尚无自动重试；不能靠Dashboard GET偷偷分配或只让用户联系客服。后续独立验证并补后台交付扫描，同时保持已交付换号需确认。

`dashboard-entry-impl`因检查路径误写仅创建未执行，已由`dashboard-formal-impl`替代，保留原工作区。订单入口机械改动曾在integration直commit，现已保留源分支并通过`wallet-entry-fix`正式重放；run.json与Git重新一致，未丢任何修改。后续Leader文档和机械改动也必须通过helper job集成，不直接移动integration HEAD。

当前全仓最新完整GREEN仍是`4e3a2527`；随后明确新增RED正在实现，禁止称最新HEAD全绿。helper对RED使用no-checks仅核Git权限，真实RED由Leader另行复现；Dashboard holding夹具问题未被跳过或删测试，将修夹具后重验。

## 自动导入、商品账本与真实浏览器回归（2026-09-18，最新恢复入口）

持续目标 active，阶段仍 IMPLEMENTING，禁止将以下增量当成完整验收。未 push/PR/合并 main/tag/部署或真实收退款。

| 增量 | integration SHA | 证据与限制 |
|---|---|---|
| 凭据维护 | `c5a12dcb`、`24d91690` | ST/RT/SSR共享持久lease、完整bundle CAS与退避、启动调度；Worker192项，Leader维护/研究52项。真实RT样例仍未取得 |
| 静态资源授权 | `e80a91e5` | CDN/connector不误入最后一道Chat授权；26项通过，真实JS/CSS曾503现可加载 |
| trial域及桥接 | `ad1f8c2a`、`2fc27194` | 不占Seat的Plus/Pro四跳、原任务保留，runner核原账号，唯一reserve SQL支持两档且拒付款竞争；14保护+自有/runner共36通过。真实第三次研究全链路待重验 |
| 持久商品目录 | `f6bc99b5` | opaque ID、版本/上下架、整数分/时长/N快照、首Hold固定车辆人数；31保护，Worker扩大288通过。售卖/后台页面仍需接线 |
| 自动导入资格 | `42f263db` | 持久批次/逐项检测，可信身份/service/Memory、共享lease、重启重测、合格自动入池；21保护+4自有通过，Leader目录与资格组合56通过。Worker本地合成上游桌面/手机证明，未当成真实外网资格 |
| 首次未交付自动恢复 | `922d6a00` | 已核实付款每30秒重试，按原paid_at，已有故障Seat不自动迁移；8保护+8自有通过。真实Plus paid/pending仍待重启后观察 |
| SSR轮换缓存 | `a5f8573c` | 新ST缓存重算hash、淘汰旧别名、stable account单次预热；独立6项、Leader相关67项通过。没有证明后续HTTP调用点都处理轮换，见下方真实缺口 |
| 夹具与错误包装 | `8845c1c4`、`4e6ed128`、`1d3a5f18`、`a9e396ef` | 旧Pro规则/credential_version/先配N后建单夹具对齐；86项、Gateway组合62项、static6项通过。目录连接错误包装18项通过 |

### 本地全仓与浏览器证据

全仓受测`4e6ed128`执行既定pytest命令，**3889 passed /27 failed，147.14s**，原始`work/predeploy-live/regression-4e6ed12.log`。其中static6项已由后续`1d3a5f18`修复；剩余21项在`d78b110`精确复现（22.25s）记录`regression-diagnosis.log`。6项属生产回归：冷目录嵌套SQLite writer、生命周期错误包装、独享冲突解释顺序、WS缺配置日志；其余15为旧测试mock/持久目录初始化时机与合法additive backfill。分别交独立production fix和fixture job，不删断言换绿。之后又集成未实现的明确RED，因此最新HEAD尚非全绿。旧完整GREEN仍`4e3a2527`，不能用于最新提交。

多域实验仍8794+TLS8795+headed Chromium CDP9224。服务由serve.py父进程启动uvicorn子进程，重启必须停真正8794 listener，不能仅kill父进程。当前服务实际启动代码`2fc27194`（之后变更未reload），session handle49194；私有runtime的version.txt曾被维护探针覆盖，不把该文件单独当运行identity证据。探针已修为不改版本文件。

真实Pro普通页面会重复自动导航`/?refresh_account=true`，尚无本轮正式Chat成功。旧503已定位ST缓存回源风暴并修，但后续真实接口200时仍会reload。私有`pro-refresh-private.json`保存同页HTML及API：bootstrap使用本站user/workspace，`/backend-api/me`用户ID和`accounts/check`账号索引与之不一致。另`backend.auth_session`成功ST轮换后仍旧token取cache变503、页面丢integrity cookie；Leader独立4RED/1控制GREEN已集成`58a92ba0`。不要通过关闭session检查或放回上游凭据规避。需要统一精确身份投影和同一次请求轮换上下文，然后重新真实发送。

Pro Memory旧维护失败留下unknown，Leader通过相同真实维护适配器重新核验现代四开关false并持久ready；没有伪造健康。私有`maintain-local.py --multi`只对隔离库操作真实上游Memory，不做生成/删除。原始文件不得输出或入Git。

### 当前依赖与下一动作

1. `regression-production-fix`已完成两源commit待集成，163生命周期+117WS通过；相邻seat_store/entitlement_store仍需传当前conn，补冷目录真实RED再修，不能靠预热夹具掩盖。
2. `durable-fixture-align`独立测试Worker在修TC004 bundle、TC006支付、TC007Dashboard共15旧测试预期/seam，禁止改生产。
3. `catalog-ui-impl`正在实现`d78b110`的20RED/4控制：售卖N/全时长/opaque ID、签名intent绑定version、历史snapshot、管理员商品编辑。主拥有saas及对应模板；app.py注册由后续机械bridge完成，禁止创建namespace副作用package来绕所有权。
4. 公告客服RED`a8694e2`为17RED/2控制，后台权益处置RED`38afdcc3`为20RED/1控制，待非作者Worker实现；通知read写失败假成功属于明确已复现缺口。新模块各自SQLite owner，复用既有个人notifications，不新建第二套消息系统。共享saas/app/base模板待顺序bridge。
5. browser-auth-rotation RED`58a92ba0`待独立实现并真实复验；研究嵌套WS URL桥接、最终三次试用/断线重启/双权益撤销/图片上传仍必须实测。
6. I5使用明细/request_id追溯与余下个人通知、I6隔离副本迁移幂等/分币种与席位试用对账/备份恢复回退、全FLOW及桌面手机最终SHA证据仍未完成。TC018 RT实证无样本则保持NOT_VERIFIED，不能称全产品通过。

所有代码/测试/Leader机械和文档改动均使用helper独立job与原子commit，协调命令顺序执行；run.json与Git为恢复依据。最终只有全部阻塞契约及浏览器流程满足后，才停READY_FOR_USER_ACCEPTANCE。当前不向用户交付完成声明。

## 运营页面接线与真实 Chat 验证（2026-09-18，当前恢复入口）

持续目标 active，IMPLEMENTING。部署前范围未完成，不标 ACCEPTED/LIVE；未 push、PR、合并 main、tag、部署或真实收退款。

- 前节的生产回归及旧夹具已分别集成 `172fcee6`、`8291e995`；随后 Leader 复跑相关154项通过。冷目录已有Seat的4真实RED由`6d60de92`修复，沿当前writer连接查询，不靠预热掩盖。
- 浏览器轮换修复`1ef15172`：页面/auth_session/反代跟随stable account取本次新凭据，统一bootstrap、me及accounts/check精确身份；Leader回归17项通过，Worker393项及最终定向37项通过。
- 商品页`e6bf2b33`、公告客服`de7bb07b`及主app桥接`661dbd67`已集成；后台目录、公告发布/撤下/已读、Help配置、Dashboard摘要进入真实路由。Leader在`661dbd67`跑目录/公告/冷目录/席位自测共71项通过。Worker另有1440/390浏览器证据，仍需最终SHA重验。
- 权益后台核心`0ec39deb`已集成：预览/明确eid与order/版本/operation_id、补时/换号/退款、同事务事件通知。显式router runner 31项GREEN及桌面/手机操作证据；尚待app/nav与通知kind桥接，不能称主app全部可用。

### 真实本地环境与证据边界

- 多域服务本次重启实际运行`e6bf2b33`，PID85154/session56584；8794+TLS8795，headed Chromium CDP9224。serve.py改用execve，不再遗留uvicorn子进程。后续Git集成没有自动重载。
- 原Plus paid/pending在重启后自动交付，Dashboard显示正常，无人工分配。Pro真实Memory检查四开关off后可进入。
- Pro镜像真实普通发送成功：1次`/backend-api/f/conversation` POST、HTTP200、0 pageerror，助手回复本地验证文本；随后刷新同会话可恢复。证据主仓库ignored `work/predeploy-live/pro-send-evidence.json`、`pro-send.png`、`pro-session-private.json`。私有文件不输出/提交。
- Plus双标签尚未成功发送：进入SSR后维护将Memory置unknown/verification_pending，根页面返回401。两账号仍healthy。SSR每45秒预热更新credential_version，而Memory读回CAS可能迟到；手动Plus检查得到proof_not_persisted。SD§7.3仍要求未确认必要策略时暂不可用，不能改成永久unknown放行；修复只保留仍有效的旧off证明在维护等待期的已有访问，并对轮换竞争有界重测。
- 现有本机探针`maintain-local.py --multi [--plus]`只执行真实Memory适配器及隔离库状态记录，不生成/删除、不改runtime版本。不得把短暂手动恢复视为维护完整通过。

### 已集成且仍待实现的独立 RED

| 范围 | integration SHA | Leader复现/边界 |
|---|---|---|
| TC012到期清理 | `d385ff75` | 9RED/2GREEN，真实DB+本地删除计数器；只结束代次已知归属，失败不阻供给，不在共享真实账号做删除实验 |
| TC014/015使用明细与CSV | `b9bd0cd4` | 16RED/2GREEN；真实paid四跳/SSE及trial账本控制。历史summary不伪造，研究poll不放大，用户/管理员同权限筛选 |
| TC016备份迁移演练 | `60e75fe7` | 13RED/2GREEN；真实WAL备份及现schema控制；缺离线rehearsal模块，指纹保护新付款/凭据/补时/试用写入 |
| TC002维护等待不中断 | `4714edd8` | 3RED/7GREEN；当前有效off证明的session/Dashboard/四跳，终态未知或失败/过期仍拒；CAS迟到不得覆盖 |
| TC009研究嵌套socket | `3f3dc0c4` | 4RED/1GREEN；真实HTTP授权、历史SDK websocket_url仍直连上游；需原有opaque reference relay，同host/device撤销；不改写正文中的任意URL |

Leader复跑TC012+usage/export为25失败/4通过；migration+memory为16失败/9通过。这些是明确待实现的RED，不是最新HEAD全绿。TC015审计count原测试误要求int，已由原作者按既有audit字符串契约修为严格int/str等值，`7fd845cc`；没有放宽数值/归属/失败断言。

### 当前分工与后续顺序

1. `existing-seat-memory-impl`：store/fleet_health/credential_maintenance，新增existing读取仅有效off proof，CAS竞争至多一次重测。seat_store/entitlement_store既有投影的existing=True由后续顺序bridge接，不与cleanup同写seat_store。
2. `usage-detail-impl`：usage_details持久paid观测与trial投影、用户/管理员路由页面和CSV。生成admission/完整终态、app注册、saas旧usage委托、数据库读失败503及账号注销清理由后续bridge；不得假称孤立模块通过就是全HTTP完成。
3. `retention-cleanup-impl`：seat释放原子入job，save_conversation登记代次，有限清理与scheduler；禁止真实共享资源删除。未知文件索引保持不删。
4. 后续必须实现migration rehearsal及research socket RED；接入权益后台通知、管理员用户页旧补时/解绑入口应引导明确权益操作；补request_id→管理员权益关联。
5. 最终仍需三次试用（第三次真实研究断线重启）、Plus/Pro双标签、图片/上传/Work提示、WS/connector/撤销、全FLOW01–10、1440/390及最终SHA全仓验证；TC011/015 Should覆盖矩阵如实记录。缺真RT样例维持NOT_VERIFIED，不能称全产品已验收。

全部写入继续helper独立job与原子commit；当前最新实现/分工以run.json与Git核验，不直接移动integration HEAD。最终只在契约阻塞项完成及本地浏览器全部流程后停READY_FOR_USER_ACCEPTANCE。


## 2026-09-18 文档对齐与部署前 checkpoint

本节取代较早恢复入口的即时状态。持续目标仍 active，阶段 `IMPLEMENTING`，未达到 `READY_FOR_USER_ACCEPTANCE`；未 push、合并 main、tag、部署或真实收退款。此次文档工作基于 `cc2e90c64e67a9d5e918d692b0de7a36d0597759`，没有修改生产代码、保护测试或批准决策。随后集成状态由 Leader 补充：`33f74167` 新增 legacy 退款 RED，独立实现正在进行。

### 最近集成

以下 SHA 已用 Git 历史核对；测试数量沿对应 Leader 集成记录，不外推为 HEAD 全绿。

| integration SHA | 增量与已记录证据 |
|---|---|
| `79912bafcd8bbd72083f973a707acc1a8b26cee4` | 运营 schema 初始化和注销私有记录清理 |
| `65263301a7ef51db19c99125551b0959de69c54d` | 页面夹具与现有鉴权、交互控件对齐 |
| `110ac7d1f628f6ab194dbd013ccd8e609ca74459` | 未配置管理员时导航路由明确响应；历史全仓受测点为 4186 passed / 9 failed；已被下述新全仓结果替代 |
| `4f3e3d193c03266aefcee2f72d2af3d83e362e32` | 旧研究数据缺执行标识时跳过恢复，不补造执行关联 |
| `395f2a1a9d243349cb5de396eacf4a3618407769` | 订单范围导出及可重看引导，commerce 初段实现 |
| `52b012bb2ebf5e63134540095d99e90b87c519de` | 修正历史夹具 SQLite 单元素参数元组 |
| `eaff445557bccc0b8ebe9a3328a1b55c4297c854` | commerce 首次事件统计及管理员筛选补齐，Leader 相关 41 passed |
| `cc2e90c64e67a9d5e918d692b0de7a36d0597759` | 旧用户 gift/unbind 经鉴权与 CSRF 后 409 引导明确权益预览；稳定 user_id 跳转及精确 paid/trial 请求号查询；Leader 相关 58 passed；随后该 SHA 完整全仓 **4241 passed / 175.40 秒**，原始日志 `work/predeploy-live/regression-cc2e90c6.log` |
| `33f74167`（Leader 后续集成记录） | legacy 退款独立 RED：9 failed / 39 passed；`legacy-refund-impl` 正在实现，不能用前一 SHA 全绿覆盖此待实现项 |

### 文档对齐及本轮局部验证

- `docs/ALGORITHM_POOL.md` 按 PRD v0.19/方案 v1.1 重写算法摘要，明确废止原到期日续费、隔离失败阻回池、未知文件硬门、释放后再购待决和“一号一 Seat”的旧口径。已到期续费从新付款时间起算；回收后重新分配；清理失败不阻供给，未知归属不删。
- `docs/SOLUTION_DESIGN.md` §9.1 增加 TC-011 逐入口覆盖矩阵，区分本地自动回归、代码可见但无专门断言、真实浏览器未验以及 Should 限制。没有将 `-k tc_011` 无命名测试误报为通过。
- 在上述 `cc2e90c6` 代码基准复跑矩阵所列 11 个测试文件：**141 passed / 18.14 秒**。精确命令见方案 §9.1，仅使用临时库与合成上游；未在共享真实账号删除资源。文档提交另运行 `git diff --check`。
- 保留事实缺口：当前未知 body conversation_id 判据仍可放行，自动测试明确允许未知 ID；文件库、独立文件/图片资源、研究嵌入及全部入站事件未有完整隔离证明。已有归属保护不移除；按已批准 TC-011 记录覆盖不足，不恢复整站或分配硬门。

### 仍需完成的部署前证据

1. **真实 Chat 与多域稳定性**：Plus 最近真实生成返回 422，`unknown model=gpt-5-3`；SSR 仍有间歇 403/SSL，正在诊断。Pro 曾在旧 SHA 完成一次普通发送及刷新，但不能代替最终 SHA 验收。核实模型目录、页面协议与当前凭据调用后，重新验证 Plus/Pro 正常发送与双标签。
2. **三次试用与研究恢复**：完成最终 SHA 的三次成功、失败不扣、第三次研究断线和进程重启恢复、原任务一次提交/结算，及在途试用不占正式容量、独享排除。合成上游通过不替代真实生成交付。
3. **资源与会话边界**：真实图片生成、上传、Work 切换提示/草稿、研究 WS/connector、设备撤销及双标签行为；按 §9.1 逐入口补证，文件 Should 未覆盖如实保留，不误删未知文件。
4. **本地迁移恢复与全回归**：真实隔离数据库副本已观察到 ready、重复执行幂等及 restore 指纹一致，但最终 SHA 还需重演并复核部署身份。`cc2e90c6` 已由 Leader 完整全仓跑得 4241 passed；其后 `33f74167` 新增 legacy 退款独立 RED（9 failed / 39 passed），独立实现尚在进行，不能称最新 HEAD 全绿。最终实现合并后须按最终 SHA 重跑。
5. **完整用户/管理员流程**：FLOW-01 至 FLOW-10、付款/续费/到期/保留/清理、公告客服、使用明细与订单、明确权益补时/换号/例外退款、导入到自动供给，均须在本地最终系统逐项验证。最终桌面 1440 与手机 390 页面和交互证据仍缺。
6. **真实 RT**：仍缺可用于 TC-018 的真实 RT 刷新证明，保持 `NOT_VERIFIED`。不得用 ST 成功、模拟 OAuth 响应或 RT-only 不具网页能力的样本冒充完整验收。

继续从 run.json 及 integration 最新 SHA 恢复；以上缺口解决前不声称交付完成。所有后续实现、测试与文档按独立 job 和原子 commit 集成，本轮目标止于本地可验收系统和部署准备，不包含生产发布。

## 2026-09-18 官网会话传输兼容修复（TC-018 局部证据）

- 本 job 从 `b0b7d4a2` 开始，仅更新官网会话 endpoint 的 TLS impersonation 与匹配 User-Agent：SSR `gateway/frontend_sync.py`、ST 持久维护及遗留 `sess2ac` 所用 `chatgpt/refreshToken.py` 均改为 Chrome 150。既有 `curl_cffi==0.16.3` 支持该 profile，无新依赖或配置。RT 传输、API 指纹、重试/退避、Memory 校验和身份匹配不变。
- Leader 实际对照：相同 Pro 账号和专用本机代理端口 `17898`，正常 SSR 固定 Chrome 124/UA124 在 Unix 时间 `1789699712`、`1789699713` 连续两次 `/api/auth/session` 返回 403，带 `cf-mitigated: challenge`；仅在隔离观察启动器改为 Chrome 150/UA150 后，`1789699846`、`1789699904`、`1789699966` 三次真实 auth GET 200、root 200，覆盖两次自然 prewarm，没有绕过 Memory、策略或退避。
- 以上真实 RED → 实验 GREEN 来自 Leader 的隔离观察器，**不是本提交正常产品服务的最终验收**。本 Worker 未访问凭据、启动服务或操作浏览器。Plus 的 `gpt-5-3` 未知模型问题仍待诊断，Work 未知模型拒绝不放宽；真实 RT 证据缺口不因 ST 兼容修复消失。
- 本 worktree 现有自动回归 **141 passed / 4.98 秒**；执行命令：`PYTHON_DOTENV_DISABLED=1 /Users/Zhuanz/chat-mirror/.venv/bin/python -m pytest tests/test_frontend_sync.py tests/test_refresh_token_security.py tests/test_session_challenge_classification.py tests/test_credential_maintenance.py tests/test_credential_bundle.py tests/test_refresh_bundle_cache.py tests/test_browser_session_rotation.py tests/acceptance/chatshare/test_tc_004_frontend_cache.py tests/acceptance/chatshare/test_tc_004_maintenance.py tests/acceptance/chatshare/test_tc_004_bundle_persistence.py tests/acceptance/chatshare/test_tc_007_frontend_rotation.py -o addopts= -q --tb=short --show-capture=no`。测试使用合成上游和临时库，不外推真实上游稳定性；未修改测试或添加仅验证常量的断言。`git diff --check` 通过。
- 集成后必须通过正常 serve 入口在最终 SHA 重验真实 auth/主页和自然维护周期，再完成 Plus/Pro 聊天及既定 FLOW 验收，不能以本局部修复标记 `READY_FOR_USER_ACCEPTANCE` 或 `LIVE`。


## 2026-09-18 部署前证据 checkpoint（27ab751f）

本节保留当时状态，最新恢复入口以页首为准。持续目标 **active / IMPLEMENTING**，部署前工作尚未完成；未达到 `READY_FOR_USER_ACCEPTANCE`，不部署、不 push、不合并 main、不建 release tag。本次只更新本路线图，不改 PRD、方案或 TEST_CONTRACT 的承诺。

### 代码、测试与运行身份

- 代码和完整全仓受测 SHA：`27ab751f9f5b965a0844cb76bcf20c1d0cc84d53`。Leader 执行既定完整测试命令，结果 **4313 passed / 192.51 秒**，原始日志 `work/predeploy-live/regression-27ab751f.log` 已核对。此前 `cc2e90c6` 的全绿和后续 legacy 退款 RED 都是历史状态，不能继续作为当前结果。
- 全仓复跑入口：在 integration worktree 执行 `env PYTHON_DOTENV_DISABLED=1 /Users/Zhuanz/chat-mirror/.venv/bin/python -m pytest -o addopts= -q tests --tb=no`；测试不加载真实 `.env`。
- 正常 serve 入口实际仍启动于 `befef4c`，HTTP8794 / TLS8795；后续集成没有自动重载。受测源码全绿不等于正在浏览器中运行最终版本，runtime/version.txt 也不能单独证明进程身份。
- 正式 run 仍为 `20260917-i0-policy`，恢复依据为现有 run.json 和 integration Git；此 checkpoint 后的集成需另核实。所有下述实验均是本地隔离环境，不能写成生产状态。

`6b1fdbe` 官网 Chrome150 传输修复之后的集成已逐条核对 Git：

| integration SHA | 本轮变更与证明边界 |
|---|---|
| `318543e`、`c695da1` | 官网会话失败与试用拒绝记录固定、脱敏的诊断原因；日志可排查不代表故障已消失 |
| `ec68013` → `e490d28` | 独立订单导出契约及实现：导出跟随已应用筛选，覆盖全部匹配订单；浏览器可见下载已复验，超过列表 200 行的边界由自动测试覆盖 |
| `00a5c08` → `befef4c` | 独立试用凭据轮换 RED 及实现：已授权 trial 请求跟随原执行账号的新凭据，不因轮换丢失准入；第三次研究恢复仍另有缺口 |
| `2a60fb9` | 找回密码采用不暴露账号存在性的准确请求反馈；手机设备操作按钮保持可读。已进入本次全仓，正常服务尚未运行本提交 |
| `632c777` → `971fa9d` | 帮助页本人脱敏排查信息，显式生成→预览→复制。独立验收及关联回归 93 passed；Worker 隔离真实 HTTP/SQLite 浏览器验证了复制、拒绝手选、匿名401和查询503，1440/390无溢出；仍待正常多域服务最终复验 |
| `16a2beb` → `27ab751` | 启动后及时恢复 Memory 维护，独立保护测试及相关检查 13 passed。尚需从正常入口重启，观察真实四项 off 读回和持续访问 |

### 本轮真实实验及未完成项

- **Plus 上传、Pro 生图和 Work 提示已有局部成功。** `upload-send-evidence.json` 记录 Plus 上传后真实发送 HTTP200，并读出测试文件标记 `ORCHID`；`work-block-evidence.json` 记录切换 Work 后保留草稿、没有 Work 请求。`image-pill-evidence.json` 记录保留正确图片工具 pill 后，Pro `gpt6pro` 真实 HTTP200 并生成 1254px 图片。旧 `image-send-evidence.json` 的失败不能继续概括生图当前结果，也不能因这次成功宣称全部图片入口、隔离或最终 SHA 已通过。
- **试用仍未完成三次成功的验收。** 新试用账号前两次普通任务均为一次 submission、delivered、settled；第三次普通 Web Search 已有真实来源，但被 `generation_incomplete` 误判并返还。后续真正的第三次 Deep Research 在官方侧已 completed，报告约1204字、15个引用；本地未绑定 tool/session，尚不能证明首次成功交付、一次结算或断线/重启恢复。已观察到 `resource_name` 从 connector ID 变成显示名 `Deep Research App_start`，实际 `invoked_resource.uri` 为 `/connector_openai_deep_research/start`；独立 RED 正在推进，不能标通过。旧试用错误返还不追扣。
- **Memory 手动核验与启动自动恢复分开记。** 真实手动读回四项 off 已有证据，及时启动维护的代码和保护测试已集成；需要正常重启后证明自动恢复，不能依赖手动置好状态代替。
- **RT 成功仍未知。** 三个闲置样例均得到真实401拒绝，未获得有效 RT 刷新成功。独立 CLI OAuth 私有流程到官方登录后要求 phone，未输入号码、未发短信。不能用拒绝路径、ST成功或模拟响应替代 TC-018 的 RT 实证；缺口仍为 `NOT_VERIFIED`，不能宣称全产品通过。
- **副本迁移恢复已做一轮，但不是最终版本。** 在 `00a5c083` 隔离数据库副本观察到 rehearsal ready、幂等重跑；restore 后另行 fingerprint 比较得到 equal。restore 返回只有 status，不读取不存在的 fingerprint 字段。主库没有修改；最终 SHA 还需重演。

除明示的 Worker 证据目录外，上述证据均在主仓库 ignored `work/predeploy-live/`；本节只记录脱敏结论，不复制私有原文、上游会话标识、凭据或完整聊天内容。support 的独立证据见 run 下 `worktrees/support-preview-impl/work/support-preview-evidence/RESULTS.md`。

### PRD FLOW-01 至 FLOW-10 证据映射

下表按 `docs/PRD.md` 的现有流程编号核对，不重新定义需求。“已证子集”表示对应动作已观察或有自动回归，不表示整个 FLOW 已在最终 SHA 验收。管理员和账号安全的原始报告分别在 `work/predeploy-live/admin-acceptance/REPORT.md`、`work/predeploy-live/user-settings-acceptance/REPORT.md`；报告中的旧缺口须与本节新集成一起读。

| FLOW | 已证子集 | 尚未完成的本地最终验收 |
|---|---|---|
| 01 购买与进入 | 既有真实页面本地 mock 下单/购买/续费、双卡；Plus paid/pending 在服务重启后自动交付，Pro普通发送已有真实成功 | 最终 SHA 从商品选择到付款、双档分别入口、精确起止与重复回调/刷新不重复交付的整条流程；付款仍用本地模拟，不真实收费 |
| 02 使用与续费 | Plus上传读取、Pro普通聊天/刷新与生图、Work提示保留草稿；续费和生命周期已有自动回归 | 最终 Plus/Pro 双标签独立使用、单档到期/保留/续费/释放，以及聊天故障反馈与恢复；研究/资源边界另见下文 |
| 03 导入与供给 | JSON多凭据解析/预览/提交、自动检测入池与容量契约已有实现及自动测试，Worker合成上游页面验证；管理员健康/容量可查 | 正常最终系统单个/批量导入到真实检测合格、自动供给再承接购买的浏览器流程，部分失败及重试不重复；真实RT成功未证 |
| 04 人工处置 | 管理员稳定user_id定位、双权益选择、Plus补时和Pro例外退款预览/取消真实通过；未发commit/refund | 最终隔离库中明确权益的补时、确认换号、mock例外退款提交及重复提交、审计/通知/恢复；不能把预览取消算执行通过 |
| 05 自动维护 | ST传输兼容真实对照、四项Memory手动off、轮换CAS/lease和到期清理自动回归；副本迁移恢复已演练 | 正常启动及时维护及自然周期、有效RT成功轮换并重启、到期释放/有限清理失败不阻供给。真实共享账号不做删除实验 |
| 06 三次成功试用 | 新账号两次普通成功各单次提交/交付/结算；不占Seat和独享排除已有自动测试 | 修复Web Search完成识别和研究tool/session绑定，验证第三次研究断线/重启恢复、完整交付仅扣一次及耗尽后购买；当前明确未通过 |
| 07 公告与消息 | 真实草稿→预览→发布→Dashboard可见→撤下不可见；临时公告已撤下。用户消息偏好/刷新和全部已读已验 | 最终 SHA 全文/已读持久、置顶、失败不误发布和关联个人通知边界；旧报告公告空态不能代替本次发布证据 |
| 08 订单与排查 | 管理员订单筛选/详情、可见CSV下载与已应用条件一致；503注入保留原筛选。帮助预览复制独立实现在隔离浏览器通过 | 最终用户侧本人订单筛选/复制、到期仍可查账但不能恢复聊天、正常多域帮助预览复制；不把管理员CSV等同于用户全流程 |
| 09 用量与处置追溯 | 管理员使用筛选、真实CSV下载、既有paid请求精确定位、未知请求404；双权益处置预览可达 | 最终trial阳性请求关联、用户明细/扣次与台账一致、处置后个人通知/审计和跨用户边界；完整提交见FLOW04 |
| 10 帮助与账号安全 | 真实注册、改密/旧cookie失效、单设备/其它设备下线、退出、注销确认/取消、邮件撤销及找回已通过；本地SMTP sink不外发，1440/390截图已看 | 正常最终服务重验修复后的帮助预览复制、找回反馈及手机按钮；本轮没有7天后物理删除或Chat WebSocket撤销证据 |

上述浏览器报告涉及 `b0b7d4a2` 加诊断覆盖、`00a5c083` 等旧运行版本；其正常表单/HTTP/SQLite证据仍有效，但不能替代最终 SHA。管理员订单超过200行的导出由自动测试保证；错误注入只证明对应失败反馈；本地SMTP sink仅证明本地邮件流程，不称外部投递成功。TC-011会话/文件/研究产物及入站事件仍按方案§9.1如实补覆盖，Should缺口不升级为整个分配硬门。

### 下一动作

1. 先完成研究完成识别与tool/session绑定的独立 RED → 实现 → 聚焦回归；重跑第三次真实研究，核实一次上游提交、断线/进程重启后交付及一次结算。保留原台账，不追扣旧错误返还。
2. 从正常 serve 入口运行包含新集成的 SHA，记录真实 listener 启动身份；验证启动Memory恢复与自然周期，再完成付费Plus/Pro双域、研究WS/connector/资源及设备撤销。以产品路径取证，不以官方侧完成代替镜像交付。
3. 按上表补齐剩余FLOW，完成1440/390关键页面和交互证据。继续寻找有效RT的合规可用验证路径；没有样例时保持实证缺口，不将其标为成功或据此停止其它工作。
4. 实现收敛后，绑定最终 SHA 重跑全仓与契约、全FLOW、隔离副本迁移/恢复及指纹对账，更新既有证据与本路线图。全部阻塞项具备证据后才可进入 `READY_FOR_USER_ACCEPTANCE`；本轮截止部署前，不执行发布。

## 2026-09-18 研究恢复与剩余验收 checkpoint（b723beeb）

本节取代上节的即时状态，保留旧实验记录。状态仍为 **active / IMPLEMENTING**；部署前工作未完成，不进入发布。PRD、方案与 TEST_CONTRACT 不变，不重新询问已经批准的实现决策。

- 本次核对的 integration 源码是 `b723beeb`；它已包含研究控制 socket 的待实现 RED，不能称当前全仓通过。最新完整全仓仍是 **4313 passed @ 27ab751f**，此后只有各增量聚焦检查。恢复时先读 integration HEAD/run.json，另核对正常服务 listener 的实际启动 SHA。
- `e2985f0 → 80c7cfd` 修复现代研究资源识别；`e453716 → 8d4ba93` 修复搜索 delta 完成识别及 metadata 安全状态；`3f9862e → 96c4588` 修复扫描中凭据轮换与原账号上下文。`search-stream-replay-evidence.json` 是真实采集流的离线重放：34 帧、完成标记及 DONE 正确，不能替代浏览器验收。
- `21031d9 → 26e44b1` 修复每档正式 Seat 的保留期投影；`4cea1ba` 修正旧保留期夹具；`cd16197 → 9a95a87` 保留支付时已落库的服务起点，补时不再平移起点或拆开连续窗口。`411da09 → b723bee` 修复同笔退款的重复通知投影。这些修复仍需整组商业浏览器复跑。
- **三次真实成功及研究恢复已有证据。** `final-trial-search-evidence.json`、`final-trial-plain-evidence.json` 记录新用户搜索与普通聊天各一次真实 HTTP200。第三次研究已绑定原执行，断开浏览器并重启应用后完成交付；`final-trial-ledger-evidence.json` 中三任务均 delivered/settled、submission_count=1，研究报告1420字、28引用、10个NASA来源URL。生成运行于 `96c4588c`，重启后交付运行于 `21031d99`；文件名中的 final 不代表最终源码验收。
- **第四次被正确拒绝，但用户提示未完成。** `final-trial-exhausted-evidence.json` 记录 prepare200、generation402；台账任务仍为3，没有第四次扣次或上游生成。浏览器仍显示通用连接中断反馈，`trial-exhausted-notice-red` 正在补独立回归，需修复后从耗尽提示走到购买入口。
- **正常启动 Memory 与帮助复制已有真实子集。** `memory-startup-evidence.json` 对应 `e453716` 正常启动，两档健康账号四项 Memory 设置均读回 false，未靠手动维护预热。`help-final-evidence.json` 同为 `e453716`：预览与真实剪贴板一致、不含邮箱，1440/390无横向溢出。最终 SHA 与后续自然维护周期仍须另验。
- **商业流程取得多数成功，整组尚未验收。** `commerce-acceptance/REPORT.md` 固定运行 `8f7cfc24`，真实本地 mock 购买、续费、补时、确认换号、模拟退款、释放重购和重启持久均有证据；没有真实收付款或上游聊天。报告的 C02 保留期、补时窗口及退款重复呈现已对应上述修复，原报告仍是旧运行的失败证据，须用当前收敛源码新库整组重跑；精确到期时间展示仍按既有 PRD 核对。
- **研究控制 socket 尚有直连缺口。** 实测 bound subscribe 的顶层 `_meta.websocket_url` / `meta.websocket_url` 未进入镜像；`104d8af` 独立测试为6 RED/2 GREEN，实现进行中。现有历史字段改写不覆盖该响应；不能宣称真实研究 WS 转发、设备撤销或事件隔离已通过。
- **RT 仍为 NOT_VERIFIED。** 用户已要求冷却后重试；`rt-cooldown-retry/evidence.json` 记录一次 token 请求401、reauth_required，RT/AT/版本未改变，未合格为 Chat 供给。继续按现有授权做有限重试与观测，不反复索要批准，不把拒绝路径当成功，也不因此停止其它验收或标 blocked。

上述证据根目录为 `/Users/Zhuanz/chat-mirror/work/predeploy-live/`，仅引用脱敏文件；私有请求原文、凭据和完整会话不进路线图。

下一轮按顺序恢复：

1. 集成研究控制 socket 与试用耗尽提示的独立实现并复跑原 RED；随后正常服务重启到明确 SHA，以真实 bound subscribe 验证同 host opaque relay、设备撤销和耗尽后购买路径。
2. 按现有 FLOW-01–10 补剩余业务、账号导入/自动维护与资源边界证明；重跑 commerce 整组新库、关键页面1440/390及帮助/通知，保留真实RT缺口的准确状态。无需重做产品或方案访谈。
3. 代码收敛后，在 integration 执行 `env PYTHON_DOTENV_DISABLED=1 /Users/Zhuanz/chat-mirror/.venv/bin/python -m pytest -o addopts= -q tests --tb=no`，另完成同 SHA 的正常启动浏览器流程、副本迁移/恢复与指纹对账。最终源码、测试及运行身份一致后，再更新验收状态；本轮止于部署前。

## 2026-09-18 导入实验收尾与正常服务恢复 checkpoint（ffe4e56e）

本节记录本轮主代理独自完成的部署前收尾，不改变 PRD、SOLUTION_DESIGN 或 TEST_CONTRACT 的承诺。集成代码仍为 `ffe4e56e6988e34661d68578cfa13b53f5689d5f`，状态仍为 `IMPLEMENTING`，不得标记 `READY_FOR_USER_ACCEPTANCE` 或 `LIVE`。

### 首次导入到供给

- 隔离新库使用固定 `ffe4e56e`、正常 lifespan、真实上游代理和独立 TLS。JSON 文本导入创建 1 个 Plus 账号，提交后自动检测为 `qualified/ok`；没有手写健康或资格。重复提交幂等。
- 本地 MockProvider 购买 Plus 3 人拼车 1 天，付款起点与服务开始一致，期限为 86400 秒；Seat 分配到刚导入并检测合格的账号。旧账号和旧席位未变化。
- 证据：`/Users/Zhuanz/chat-mirror/work/predeploy-live/fresh-import/REPORT.md`、`live-purchase-evidence.json`、`single-detection-proof.json`。该证据不等同于真实 RT 成功或完整真实聊天。

### 凭据归还和服务恢复

- 停止隔离 8861 后，读取最新轮换凭据并确认上游身份与源库一致；源库账号数为 2、Seat 数为 4、席位哈希未变。
- 使用正常后台导入流程归还凭据，结果 `updated=1 / created=0 / failed=0`；命令重放为幂等。恢复专用服务随后停止，正常 `serve.py --multi` 重新启动 8794，配置的 Host `/status` 返回 200。
- 归还批次第一次遇到上游 challenge，下一次自动调度达到 `qualified/ok`，证明恢复期间没有人工投用。Plus Memory 读回四项均为 false。证据：`return-import-evidence.json`、`restore-evidence.json`、`settings-read-diagnostic.json`。
- 真实浏览器恢复检查中，Plus Dashboard 入口可进入 `plus.chatshare.test`，页面和输入框返回 200；本轮没有发生成请求。Pro 当前上游 `/me` 与 `/settings/user` 返回 401，后台刷新返回 `ok/unchanged`，因此 Pro 仍显示不可用，不能把历史双档成功证据移作本轮结果。证据：`recovery-smoke-evidence.json`、`pro-refresh-evidence.json`、`pro-post-refresh-diagnostic.json`。

### 当前阻塞与下一入口

1. 先处理当前 Pro 账号 401：核对该账号的网页会话和可用凭据来源，不能把旧 AT 或历史双档发送当作恢复；恢复后需重新做双域浏览器证据。
2. 继续补齐最终 SHA 的 FLOW-01–10 页面和真实上游证据，尤其试用第三次研究的镜像任务、耗尽后购买提示、公告/通知、用户订单与用量、导入批量失败、帮助与设备撤销的收敛复验。
3. 重跑同一 SHA 的隔离迁移/恢复、商业整组和全仓测试，确保运行身份与源码一致；TC-011 保持非阻塞 `NOT_VERIFIED`，TC-017/018 保持 `NOT_VERIFIED`，真实 RT 成功仍 `NOT_VERIFIED`。
4. 只有工程阻塞条目证据齐全、浏览器流程完成后，才可转为 `READY_FOR_USER_ACCEPTANCE`；用户最终视觉及集成SHA验收后才标记 `ACCEPTED`；本目标不包含 push、tag、merge 或部署。

## 2026-09-18 正常维护观察补充

- `multi-server.log` 显示正常 lifespan 已注册并每 60 秒执行 `run_due_maintenance`，本轮连续执行成功。
- Plus 在自然维护观察中保持 `healthy`，Memory 四项读回 false；Pro 的正常刷新 HTTP 返回 200/`unchanged`，但用最新 AT 访问 `/backend-api/me` 和 `/settings/user` 返回401。后续差分已确认错误码为 `token_expired`，并非Cloudflare challenge；正常ST返回同一AT，强制session刷新返回 `RefreshAccessTokenError`。资格/Memory和页面组合门拒绝供给，不能据此声称数据库 accounts.status 已变成 unhealthy。
- 该观察证明调度器在运行且故障入口没有继续宣称可用，不证明 Pro 已恢复，也不改变真实 RT `NOT_VERIFIED`。

## 2026-09-18 Pro 凭据归还及最终 Dashboard 复核

- 使用同一 Pro 上游账号的网页会话 JSON 通过正常后台导入流程归还凭据；预览和提交均为 `updated=1 / created=0 / failed=0`，没有新增账号或移动既有席位。证据：`/Users/Zhuanz/chat-mirror/work/predeploy-live/fresh-import/pro-reimport-evidence.json`。该文件只保存脱敏计数和源码 SHA，不含令牌。
- 归还后正常自动检测仍对 Pro 账号返回上游 `401`，因此保持故障账号停止新增分配和 Dashboard 不可用状态；没有手写健康、删除账号或改变席位。对应诊断仍见 `pro-post-refresh-diagnostic.json`。
- 在正常多域 HTTPS 服务 `8795` 上重新登录浏览器，Dashboard 同时显示 Plus 与 Pro 两张权益卡；Plus 入口 `plus.chatshare.test` 返回 `200` 且输入框可见。Pro 卡片准确显示“服务暂不可用”，没有提供可用入口。脱敏页面观察另保存为 `dashboard-final.png`；本次未发送真实消息。
- 结论：双权益展示与故障降级行为得到当前运行证据，Pro 真实聊天仍未恢复，FLOW-01/02 的双档可用验收不能标通过；当前目标仍为 `IMPLEMENTING`，不进入 `READY_FOR_USER_ACCEPTANCE`。

## 2026-09-18 本地验收收敛 checkpoint（0de5290）

当前状态仍为 **active / IMPLEMENTING**。本节与页首为恢复入口，旧 checkpoint 保留当时事实。主代理独自完成本轮，不使用子代理；不改已批准契约语义，不执行发布。实现/受测 SHA 为 `0de5290d738e6a6bf32fc227dc5f40be1fb81810`；后续本路线图与契约证据索引提交只改文档。正常 `serve.py --multi` 已重启至此源码，8794 HTTP / 8795 TLS。

### 本轮提交及根因

- `6c98dd2`、`f30943e`：订单详情复制订单号、用户/管理员使用记录复制请求号；剪贴板失败选中文本并提示手动复制；不可读订单无复制按钮。`reference-copy/run.cjs` 实际经历浏览器RED再GREEN，`reference-copy/results.json` 在f30943e通过，包含本人/他人边界、键盘、真实剪贴板/CSV和1440/390六张截图。
- `799842e` → `0de5290`：Plus首屏发送竞态回归及修复。真实时序为输入框约1131ms可见、模型目录约4827ms返回；提前发送携带旧默认gpt-5-3，被服务端以 `protocol_unsupported` 拒绝。`plus-init-immediate-evidence.json` 保留失败证据；不是上游生成失败，不白名单放行未知模型。
- UI等待首次模型目录与init响应成功解析并交还应用渲染机会；提前点击/Enter/submit仅提示准备，保留草稿；就绪后用户再发送，不自动重试、不改模型。模型加载失败明确提示复制草稿再刷新。四个新浏览器回归先4 failed（均为提前提交进入应用），实现后连同原有UI/Work共14 passed / 8.80秒。
- 真实Plus `composer-readiness.cjs` 延迟真实init请求（不替换响应）验证提前点击/回车零生成、草稿保留；解除延迟后HTTP200交付，刷新后Enter续聊再200。两次生成均gpt-5-6-thinking、总计2次POST；0 pageerror、1440/390无溢出，截图已目检。证据 `composer-readiness-evidence.json` 绑定0de5290。

### 最新完整回归

在integration工作区运行 `env PYTHON_DOTENV_DISABLED=1 /Users/Zhuanz/chat-mirror/.venv/bin/python -m pytest -o addopts= -q tests --tb=no`：**4417 passed / 204.05秒，exit0**，受测0de5290，日志 `work/predeploy-live/regression-0de5290.log`。之前f30943e的4413 passed / 196.19秒保留历史，不冒充包含新增四项。未删除测试、放宽断言或新增skip；仅文档索引提交不重复全仓。

### 已完成证据及复用边界

全部路径相对于主仓库 ignored `work/predeploy-live/`，不将private文件、凭据或数据库纳入Git。

| 范围 | 证据 / 结果 | 运行源码与边界 |
|---|---|---|
| 商业七阶段 | `commerce-acceptance/f30943e/run-results.json`，purchase、inspect-admin、admin、expiry、refund、release、persistence全部exit0；progress无gaps | f30943e，新隔离库，含真正重启；支付/退款仅mock |
| 迁移/对账/恢复 | `migration-f30943e-evidence.json`，ready、幂等、无冲突、前后对账一致、restored、fingerprint一致 | f30943e，隔离副本；源库只读，无生产迁移 |
| 公告/试用用量 | `sideflow-final/results.json` PASS，置顶/全文/已读跨登录、跨用户隔离、三次成功扣次与精确请求查询一致 | f30943e；临时公告已撤下，不删除旧记录 |
| 管理员订单导出 | `admin-acceptance/orders-export-results.json` passed，实际下载跟随已应用筛选，503保留原条件和数据，1440/390无溢出 | f30943e；独立浏览器正常后台登录 |
| 账号安全 | `user-settings-acceptance/results.json`、`mail-results.json` PASS，注册、设备撤销、改密、重置一次性、注销撤销/重放 | ffe4e56e；本地SMTP不外发，0 pageerror |
| 帮助/页面 | `ui-final-ffe4e56e/results.json`，北京时间精确到秒、帮助预览/剪贴板、移动设备控件、找回反馈 | ffe4e56e；源码差异未触及这些页面/后端 |
| 真实研究/耗尽 | `final-trial-ledger-evidence.json` 三任务delivered/settled且submission=1；`trial-upgrade-evidence.json` / `trial-purchase-evidence.json` / `trial-purchase-ledger-evidence.json` | 真实生成/重启交付分版本保留；耗尽提示到购买和付款不改历史扣次已有证据 |
| 研究WS/设备撤销 | `socket-revoke-final-evidence.json`，parent/connector走镜像，撤销后935ms关闭，旧HTTP401而当前设备有效 | ffe4e56e；不外推全部入站事件隔离 |

f30943e到0de5290只改变 `gateway/chat_ui_policy.py`、对应新增测试和 `docs/WORK_POLICY.md`。交易、数据库、后台、账号安全、官网模板均未变化，因此复用上述商业/迁移/旁路证据，不谎称全部操作在0de5290重新发生。ffe4e56e到f30943e仅增加订单/用量复制控件及文档，其影响已独立浏览器验证。真实镜像注入影响由0de5290的提前发送、刷新及续聊和完整回归验证；已有研究/图片/上传实证保留原SHA。

### FLOW-01 至 FLOW-10 当前导航

| FLOW | 已满足的本地证明 | 当前剩余 |
|---|---|---|
| 01 购买进入 | 商业purchase、双权益卡、真实Plus进入/发送；付款时长精确到秒 | 有效Pro恢复后的真实双档入口复验 |
| 02 使用续费 | 商业expiry/release、Plus续聊刷新、已证上传/生图/Work提示、故障降级 | 当前Pro不可用；会话/资源Should覆盖见TC-011 |
| 03 导入供给 | fresh-import/REPORT.md：新库JSON→自动qualified→本地购买分配；批量/错误边界已有导入浏览器及自动回归 | 新有效RT样例真实刷新；Pro重新认证 |
| 04 人工处置 | 商业admin/refund：补时、确认换号、mock退款、通知/审计及重启持久；明确权益 | 无需重复原预览验收；不执行真实退款 |
| 05 自动维护 | 正常启动/周期Memory-off、ST维护、CAS/轮换自动回归、商业释放/副本恢复 | 有效RT轮换并重启后的真实证明 |
| 06 三次试用 | 三次真实成功，第三次研究断线/重启交付，一次提交/结算；耗尽提示→购买、用量核对 | 不盲目重发研究；保留分版本边界 |
| 07 公告消息 | sideflow-final：置顶全文、已读持久与跨用户边界；发布/撤下已有证据 | 最终人类视觉验收 |
| 08 订单排查 | reference-copy：本人筛选、详情复制、CSV及他人拒绝；帮助预览复制 | 最终人类视觉验收 |
| 09 用量追溯 | sideflow/reference-copy/admin：精确paid/trial请求、扣次台账、复制与CSV、权益处置 | 最终人类视觉验收 |
| 10 帮助安全 | user-settings、mail、ui-final、socket-revoke：密码/设备/邮件一次性/注销与帮助 | 物理7天清理由时间推进自动回归证明，不在真实数据删除 |

### 确认仍缺的外部资源

- Pro重导 `updated=1/created=0/failed=0`，未加号或换Seat。相同代理Plus `/me` 200，Pro不同指纹/有无ST cookie均401 **token_expired**；不是Cloudflare challenge。正常ST刷新unchanged；一次官方 `session?refresh=true` HTTP200却返回 **RefreshAccessTokenError**、AT未变化。`fresh-import/pro-api-differential-evidence.json`、`pro-force-session-evidence.json`记录脱敏结论。
- 页面Pro“服务暂不可用”且无可用入口。资格/Memory/页面组合门拒绝供给，不声称数据库accounts.status已自动变unhealthy；不手改健康或覆盖凭据。
- 按用户建议冷却后重试一个RT样例：`rt-evening-retry/evidence.json`仍401、reauth_required/credential_rejected，AT/RT/版本未变化，未合格为Chat供给。现有三个RT拒绝样例不能证明成功刷新；重复同一撤销凭据无新增价值。
- 已向用户请求新近有效的Pro会话JSON和带RT JSON本地路径（不粘贴令牌），尚待回复。当前受控浏览器没有可用官方登录态；不可冒称可从Chrome直接提取有效凭据。

下一步：取得有效凭据后通过正常后台重导/自动检测，复验Pro与Plus同时使用、真实RT轮换及重启；只复跑受影响范围。补齐TC-017/018后整理最终本地验收入口，交用户视觉和精确SHA验收。TC-011完整资源Should隔离继续非阻塞NOT_VERIFIED。不得用历史通过、mock或ST成功替代真实RT/当前Pro证据，不把目标标完成。

复跑入口：正常服务 `/Users/Zhuanz/chat-mirror/.venv/bin/python /Users/Zhuanz/chat-mirror/work/predeploy-live/serve.py --multi`（启动前先确认8794无人占用）；网站 `https://chatshare.test:8795`，Plus/Pro子域沿本地TLS与浏览器host resolver。浏览器脚本各自读取私有本地凭据，输出脱敏证据：`node work/predeploy-live/composer-readiness.cjs`、`node work/predeploy-live/reference-copy/run.cjs`；商业全量用 `COMMERCE_RUN_DIR` 指向新隔离目录运行 `work/predeploy-live/commerce-acceptance/run-all.py`，不要覆盖已有progress。全仓命令沿TEST_CONTRACT，凭据不进入命令行。


## 2026-09-18 本地操作入口与支付演练补全

主代理在67f4c44继续完成可复跑交付材料，未使用子代理。生产代码仍与受测0de5290一致；本批只修复既有演练脚本夹具和文档，不需要重跑无变化的全仓。

- 旧支付runbook仍列两个已修复代码缺陷为阻塞。实际原脚本重放9/10，S0/S7/S8通过，S3因旧网关未提供可信付款时间却期待权益立即起算而失败。证据 `work/predeploy-live/payment-drill-67f4c44.log`。
- 更新 `scripts/payment_switchover_drill.py` 的本地网关endtime、显式UTC时区、临时合成用户/供给，并增强S3/S7精确付款时间与30天秒数断言；不改支付实现，不关闭资格门。重放 **10/10，exit0**，证据 `work/predeploy-live/payment-drill-current.log`；相关付款回调/渠道时间自动回归 **59 passed / 1.36秒**。全为本地TLS网关/临时SQLite/假凭据，未触发真实资金或外部消息。
- `docs/MANUAL_ACCEPTANCE.md` 现为当前机器启动和演示入口，列明8794应用、8795 HTTPS/WS、17898 Clash和18025本地SMTP；说明真实维护与关闭lifespan商业演练的区别。README指向此入口，旧BROWSER_ACCEPTANCE头部明确历史范围，不再把旧5031环境或独立子Agent要求当当前入口。
- 本地ignored `work/predeploy-live/open-local.cjs --check` 已重放成功：用户Dashboard和后台登录均成功，口令不输出，只信任本地证书SPKI，过期证书明确拒绝。无`--check`可留浏览器供用户查看；该脚本只做本地登录，不生成聊天/付款。读取现有本机证书到期为2026-09-19 22:21:38（UTC+8），长期继续验收前应核实并按需更新本地TLS。
- 本轮没有新增可用Pro/RT凭据；同一外部资源缺口第二个连续目标轮仍存在。下一步仍是有效Pro重新认证与真实RT轮换证明，不用演练通过替代TC-017/018，也不重复无新证据的失效令牌请求。

## 2026-09-19 文档整理与 main 同步

用户授权把已完成工作提交 main 并推送，另要求协作者可读的 PRD、路线图、双侧说明书及简短产品 README。主工作区 main 已快进至 9dcbb8a，保留集成分支原有 214 个提交；没有重写历史。文档整理在 main 收尾，后续继续开发应以包含此批文档的 main 为起点，不能把旧 integration HEAD 当成最新交付。

- 产品承诺和编号维持 PRD v0.19；docs/IMPLEMENTATION_ROADMAP.md 为当前总览，本文仅作证据日志；docs/USER_ADMIN_GUIDE.md 对照实际导航、表单和处置规则编写。README 改为产品介绍，旧技术配置移至 docs/TECHNICAL_REFERENCE.md。
- 核对遗留 payment-time-impl 草稿：payment_store.py 与 ae9f66a 已集成版本完全一致，当前集成另有后续完善；三个文件没有仅存在于草稿的顶层符号。admin-usage-registration 的三个路由已由当前更完整的禁用路由注册覆盖。未将旧稿覆盖回 main，也未删除旧工作区。
- 本轮只整理文档并去掉一处模板行尾空白，沿用 0de5290 全仓 4417 项及 848bdc3 支付演练证据；不宣称本轮重跑所有流程。Pro／RT 和最终用户验收仍未完成，不修改契约结论，不部署。

本批检查：6 份文档的 73 个本地 Markdown 链接及锚点均有效，代码围栏配对、REQ-001–034 各保留一次；`git diff --check origin/main` 通过，模板 `git diff -w` 无行为差异。待推送历史 596 个 blob 的高置信凭据模式扫描无命中，Git 跟踪列表无 work/、私钥、数据库或 .env。此次只复用已有测试证据，没有重开 Chrome 或重跑真实资金操作。最终文档提交带 `[skip ci]`，防止当前 main push 工作流顺带创建 tag／发布镜像；保留工作流配置不变。


## 2026-09-19 官网交互补审

用户在真实 Plus 研究中发现 Start 倒计时重置，进一步要求按官网完整交互梳理转发。主代理单独执行，未使用子代理。Start 已实测修复；扩展修复暂停／停止／导出授权与真实客户端历史读取，并实际验证 PDF、Word、Markdown 和复制四项菜单。当前本地 main 为 0823b47，未推送／部署。135 项研究相关回归通过。

唯一覆盖清单：[FIDELITY_GAPS](docs/FIDELITY_GAPS.md)，深度研究细表：[DEEP_RESEARCH](docs/DEEP_RESEARCH.md)。官网目标会话遇 Cloudflare 验证，未完成官网逐项对照；镜像报告引用字段未丢失但卡片显示 0，需继续查证。不要把四项下载或静态 bundle 发现等同全站验收。

## 2026-09-19 RT 实证与导入身份修复

上一目标轮将 integration 快进到3450bbd；本轮主代理独自实现，未使用子代理。集成实现SHA为d058d5d：已知Codex JSON 自动补 client_id、冲突拒绝；凭据轮换同事务搬移导入身份索引，旧索引缺失按当前bundle身份提示匹配，仍保留身份冲突和资格门。RED和GREEN、全仓4447 passed及浏览器预览对照见当前实施路线图。

新文件原声明Pro，真实刷新后的AT及官方订阅却为Free，identity一致；不是可用Pro供给。RT已成功轮换并跨进程持久读回，浏览器网页登录仍未建立。正常本地服务现从integration启动，Plus显式代理已改为系统7897，8794/8795；测试Chrome CDP9232。进程是否存活须重新探测，不凭此记录重启。原始证据均在主仓库ignored work/predeploy-live/new-pro-acceptance/。

下一入口：继续docs/FIDELITY_GAPS.md未验证交互以及RT-only前端实验；不能借另一账号ST、伪造健康或用Free替代Pro。有效Pro是双档实证缺口，其余可执行验收继续推进。保留main不变，不Push/部署。

## 2026-09-19 用户补充 ST 后的恢复入口

ST 通过正常后台更新原导入账号，自动 qualified；独立官网已登录并真实回复。Session 显示 Pro，但同次请求的 AT claim 及 accounts/check 均为 Free（identity一致）。本地测试权益经正常后台确认换号，expiry不变；镜像后来因存量档位被同步为Free拒绝授权，不能宣称端到端完成。当前实施路线图末尾记录证据与资格检测／JWT同步冲突。下一步解决该冲突的检测和报告，不手工伪造Pro，也不把官网直连当镜像通过。原始证据：work/predeploy-live/pro-st-acceptance/。

## 2026-09-19 订阅冲突检测已修复

ffb5cb7为5项RED，f3f78b4实现同workspace实时订阅核验及后台明确原因，302相关测试通过。正常服务重启后真实UI重导相同ST，updated=1、rejected/subscription_mismatch，管理员进度文案已验证。原Session Pro / JWT与accounts-check Free的冲突未被掩盖，Pro完整镜像仍NOT_VERIFIED。下一步继续可执行Plus交互审计及最终契约对照，Pro付费资源需要一致的实时证据；不是因工具失败而blocked。

## 2026-09-19 新增提交同步基线

用户要求先把既有新增提交同步到 main／GitHub，再处理拼车账号菜单及 Logout。主代理在干净 5e87434 运行全仓：4452 passed / 202.93秒，原始日志在主仓库 ignored work/predeploy-live/regression-5e87434.log。此次仅同步代码，提交标记 [skip ci] 防止 main push 自动创建发布 tag 和推送镜像；未部署。后续菜单修复由主代理独自执行：上游账号管理入口关闭，镜像 Logout 回官网 Dashboard，不落入 seed 表单；用户站点自身的设置、帮助及退出仍按原职责运行。

## 2026-09-19 拼车账号菜单与退出修复

用户手动验收发现官方 profile 菜单仍能进入升级、个性化、Profile、Settings、Help，Logout落入旧seed登录页。用户明确要求关闭这些入口、Logout回Dashboard、先Push既有提交再开发，并继续禁止子代理。既有main已推送69a5f4b；本轮只在integration继续，未部署。

- e322507提交真实RED：21失败、7通过，覆盖退出/账号路径穿透与原profile菜单。主代理自行测试和实现，不声称独立Worker证据。
- 新account_surface集中处理退出与共享账号管理；Chat域在旧路由前拒绝敏感路径，传统catch-all亦复用。旧/login直接返回本站Dashboard。只读启动协议和合法theme值保留；其它settings写入拒绝。
- profile按钮用真实data-testid捕获鼠标、键盘与动态挂载，换为本站弹窗；退出不撤销网站或上游会话。手机侧栏modal曾把body弹窗aria-hidden，现挂到触发器所在dialog并补回归。
- 真实Chrome桌面1440/手机390：官方菜单0项、弹窗边界正常、草稿保留、Dashboard往返Plus成功；settings/pricing/help/auth-signin直达403，旧logout/login回Dashboard；0 pageerror。另实测Work提示、Enter开菜单、Escape关菜单、输入框仍可编辑。原始脱敏证据work/predeploy-live/account-menu-evidence.json，截图account-menu-desktop.png与account-menu-mobile.png。
- 本轮第一次全仓暴露theme协议兼容、旧ban日志及移动夹具问题；均定位修复，133定向通过；最终全仓4482 passed / 200.74秒（regression-account-surface-final.log）。4份文档本地链接检查及git diff --check通过。本修复不代表全产品验收完成。

## 2026-09-19 拼车／独享界面与转发边界

用户确认按推荐关闭拼车账号级功能，并要求独享最大化开放、Plus／Pro 四组合浏览器验证。主代理独自执行，无子代理。本地基线03f7b48保留密度RED；通知测试跨秒不稳定单独修复为c2be796，不夹入产品行为。

- 权限由当前正式席位density及owner/account/generation/released决定。认证后统一拦受限页面/API；试用默认共享。禁止以conversation中的project_id/gizmo_id绕过共享限制。
- 拼车移除个人空间、原生账号菜单、连接推荐卡与空More菜单；独享恢复原生菜单/设置、自定义指令、任务和gizmo真实转发。两者不开放上游账户所有权、Work、Memory及公开分享；Logout回本站Dashboard。
- 独享直接打开/刷新个人空间复用脱敏Chat HTML。真实浏览器查出GPTs/Images的根页面SSR缺少路由loader和模块，已补齐；Images配置实时读取官方loader并仅投影三项UI字段。放行启动所需optimized/check并复用本地identity投影；两种密度均可读取既有脱敏subscriptions路由（页面启动依赖），账单操作仍拒绝。
- 真实Plus/Pro × shared/solo：八个页面入口/直达、普通消息、搜索/研究/上传/生图菜单、原生设置（solo）和本地profile弹窗（shared）。solo两档实际切换Dictation设置得到200并恢复原值；手机截图及Work草稿保护/Logout另存证。独享使用SQLite副本，未改变原套餐；原号池通过Dashboard重新建立Chat会话。
- 证据主仓库ignored `work/predeploy-live/density-acceptance/`：`{shared,solo}-results.json`、`*-chat-results.json`、`*-menu-results.json`、`shared-api-results.json`、PNG截图、`regression-final.log`。外部账号授权、医疗数据导入、公开Sites发布、定时任务创建和第三方GPT全流程不在本次实际操作中；不声明这些已完整验收。无Push、无部署。

最终验证：全仓pytest 4549 passed / 392.08秒；其后只读订阅放行定向129 passed / 43.68秒，最后客户端下载入口的UI回归另记ui-final.log。前一轮出现的是并行执行期间夹具新增More而Node断言先更新造成的测试版本不一致；固定文件后重跑全仓通过，没有放宽功能断言。原multi-runtime已恢复，两档Dashboard重新进入、shared原生设置不泄漏、More隐藏及无订阅错误横幅均复验；只关闭本轮创建的额外测试标签，保留用户原有页面，健康Pro在前台。提交前git diff --check通过。

## 2026-09-19 Swiss 本地交付

按用户批准计划由主 Agent 独自实施；共用主题、用户核心、后台侧栏和号池、绑定工具及文案已更新。验证与限制统一记录在 `docs/UI_REFINEMENT_PLAN.md` 实施记录，启动入口在 `docs/MANUAL_ACCEPTANCE.md`。自有页待用户视觉验收；Plus 历史 GET 上游 429 不记为通过。无 Push、无部署。

## 2026-09-19 本地试用原生视口修复

复现两档账号菜单／回复后输入框被裁切，原因是人工接手浏览器仍使用 Playwright 固定 1440×900 视口，超过真实窗口内容区。改用原生视口，启动器纳入 Git；两个真实窗口尺寸的 RED/GREEN 和两档三轮连续聊天证据在 `work/composer-viewport-fix/`。完整复盘见 `docs/UI_REFINEMENT_PLAN.md` 末尾。未改反代、未部署。


## 2026-09-20：试运营目录与 Swiss 发布

在用户并行提交的 beta10 历史缓存修复之上继续，不回滚 main。旧商品直接删除，只保留 18 个新 SKU；7／30／90 天保留 1／3／6 天，不保留测试权益的旧规则。用真实生产 SQLite 备份副本演练替换、幂等、完整性和订单不变；本地浏览器覆盖 18 价、默认周期、购买和续费。发布身份和生产实测结果见 RELEASE_PLAN.md。


## 2026-09-20：beta12 上线收尾

用户取消管理员人机验证和 IP 白名单；实际白名单原本为空，保持关闭。移除后台 Turnstile，密钥、失败锁定、限流与写入 CSRF 不变。新增 167 项定向回归通过，线上输入密钥登录、后台 18 商品和手机检查通过。beta11 新定价与双档连续聊天证据复用；生产运行身份、备份、剩余上游 429 边界见 RELEASE_PLAN.md。两个专用试用测试账号已关闭，记录保留。


## 2026-09-20 号池重整：本地验证

用户接受完整体验并授权 commit、push、部署。主 Agent 独自实现，未使用子代理。统一身份和占位读取，库存页按账号展示健康／用途／席位并支持乘客反查；选号由创建订单、首次交付和管理员换号共用；批次预览可恢复、逐项幂等，暂停／归档与健康分开。

全仓 4,631 passed／223.04 秒；新增库存定向 14 passed。旧容量页面的固定全局人数、永久试用绑定显示断言随已批准产品语义更新，正式与试用分离仍有真实预留检查。合成浏览器通过列表、双权益定位、换号和管理操作；生产副本 4 身份／15 原始记录与真实乘客定位通过，未删除历史。400 账号／1,200 占位快照约 0.21 秒。原始证据位于 work/pool-implementation/；发布后续见 RELEASE_PLAN.md。


## 2026-09-20 Antiban 实现与本地验收收口

用户已批准 Chat Antiban 方案并要求实现、测试、部署。本轮主 Agent 独自完成，未使用子代理。账号稳定身份、凭据轮换、同号出口一致性、功能级退避、恢复探针、队列取消、研究 Start 幂等、控制响应脱敏和管理员保护视图已落地。

- 全仓 `4667 passed`，专项 flow `153 passed`；新增出口迁移／Sentinel 缓存与研究控制回归。
- 浏览器实测：Pro 完成真实深度研究，Researching→完成；Plus 完成真实深度研究；两档 Markdown／Word／PDF 下载、文件上传读取、生图通过，Pro 报告复制通过；Plus／Pro × 拼车／独享均在新鲜会话完成连续两轮、菜单策略和退出验证；等待取消和草稿保留通过。
- 已知上游边界：官方与镜像同一 Plus 账号历史冷读均可出现 429；不能把它记为镜像独有故障。研究报告导出依赖原任务绑定的会话与账号，历史暂时不可读时不会把未核验 ID 发给上游。
- 当前状态：实现已进入发布；生产开关将在 beta17 部署时启用。真实上游限流、凭据有效期和历史冷读仍按证据边界记录。


## 2026-09-21 当前执行：网站站内切换与预加载

用户已批准五项建议、push与部署。基线beta24，本地及生产验收完成，beta25已LIVE并push；导航中位数降至68–74ms，首次Pro403后复验两条成功，边界见RELEASE_PLAN.md。独立测试Worker只写tests/test_website_navigation.py和tests/website_navigation_browser.cjs；实现Worker只写gateway/website_assets.py、gateway/user.py、templates/base.html、templates/dashboard.html、templates/store.html、templates/reference_copy.html、templates/website_navigation.js；主Agent负责集成、真实本地/生产浏览器与发布。测试/实现使用独立worktree、串行集成；不派默认审查、不递归委派。保留现有付款登录态和待开通展示；生产账号已有正式占用，不操作席位。新私有缓存只是内存，不使用HTTP持久缓存或localStorage储存页面。

本轮测试初始11项RED；实现后真实浏览器9场景及交易刷新补测通过。全仓失败若为脚本从inline迁移至版本化资产，测试仍加载真实资产并保留原业务断言；不删除安全或库存检查。发布不迁移schema、不调整正式席位或商品。


## 2026-09-23 福利目标执行

基线main 9a68533a16aa80917daa6e8d8990d11c2e02bfb2；PRD原有dirty归本任务并保留。用户目标授权覆盖既定方案实现、commit/push、部署及验收，不重新征询已确定参数与视觉方向。
当前：建立独立测试RED和接口契约。顺序：测试Worker → 领域/Chat/支付Worker与页面Worker → 主Agent集成/全量/浏览器 → 发布/生产验收。所有Worker独立worktree并commit，不改他人路径。主Agent负责文档、集成和发布。不得将未完成标记LIVE。


### 2026-09-23 供给最新修订（覆盖此前共享全池候选规则）

用户明确改变计划：Plus与Pro分为福利号池和正式运营号池，各档只划少量账号给福利，其余正式；福利用户在福利池内按活跃挂载人数最少分配，不限正式车型人数、不占席位。普通1小时试用也属于福利流量；Free池不变。正式下单/分配不计活动人数，福利账号不计正式可售供给。福利不足不借用正式账号；不得截断现有正式权益，切入福利必须无正式活跃/保留/待付款占位，无在途不兼容任务；退出福利须先停止新增并等待当前福利权益/任务结束，不静默迁移会话。

只读生产库存2026-09-23：healthy Plus7、Pro2、Free8，另Plus1 unhealthy及ProLite1 unhealthy。首轮目标Plus福利1/正式6，Pro福利1/正式1，划分前复检健康及现有占用；不满足安全切换条件则显式报告而不强行挪用。默认新增账号正式，比例不自动扩大；后台提供各账号用途、两池数量及显式调整能力，原既有无标记账号视为正式。

支付：活动人数永远不能造成售罄阻断付款。用户要求先付款再分配；无立即可分配的正式账号时保留真实paid pending_activation并沿既有自动重试/待办恢复，不从福利池借号、不突破独享与正式车型承诺。校验商品/价格/车型冲突/用户状态仍正常执行。

实现和测试需增加两池互斥、福利最少人数选择（含>5活动用户）、同身份去重、用途调整边界、正式Checkout不因福利占用阻断、生产初始划分证据。旧single-pool fixture明确将合成账号标福利后继续验证原语义，不通过默认回退正式池让测试变绿。


## 2026-09-26 福利入口四项提速

用户批准性能报告四步方案并授权Commit、Push、部署；主Agent独自实施。基线main `ff955a2`，生产`v1.8.8-beta77`。本轮权威方案、验收和原始证据导航在`perf/报告.md`福利入口章节；执行顺序为初始化时效/模板缓存 → Dashboard预算/后台有界预热 → 定向回归/配对/真实浏览器 → 不可变tag发布/生产验收。保持分池、会话历史、权限和试用起算，不改数据库结构或用户权益。

四步已交付：`v1.8.8-beta78`已LIVE并Push，功能提交`daaa45e`、发布提交`1b88c22`。定向回归、十组慢初始化配对、生产双账号三档19项及ZAQ福利真实入口验证完成；收益与未达到秒开的边界统一记录在`perf/报告.md`，无后续自动部署任务。

## 2026-09-26 福利体验对齐续轮（进行中）

基线 main `046fdf3` / 生产 `v1.8.8-beta78`。用户授权继续优化福利达到正式服务体验，延续主Agent单独实施与既有性能验收。详细CDP实测锁定外部发送SVG7–9秒浏览器排队；预加载和高优先级fetch均不稳定，已弃用。保留候选为498字节精确官方图标随HTML交付，未知版本保留官方路径。当前正在执行十组真实交替测速，随后定向回归、固定双账号三档真实流，再按发布流程交付；不改动存量权益/账号挂载。证据：`work/trial-latency/`，汇总落`perf/报告.md`。

续轮补充：用户要求算法Agent通信下界分析并创建持续优化目标，已执行。当前本地`134452e`完成精确官方图标内联，尚未发布；主Agent继续实现Classic转换后的两个route提前发现，算法Agent只读核算剩余动态模块链。保持beta78生产，待整体同条件冷/热/弱网和功能验证后统一发布；不以图标局部收益结束。


## 2026-09-28 付费用户加载/空回复事件

真实源码主仓库~/chat-mirror；本轮隔离分支codex/paid-user-incident-0928，已快进保留beta82诊断和beta83并发策略。仅修复已证实的正式初始化无界等待，其他症状继续取证，不以2xx或test账号通过代替用户故障消失。授权与承诺见TEST_CONTRACT PI-01..04。顺序：独立测试RED → 独立实现Worker → Leader定向及真实浏览器 → 当前不可变tag发布/生产核验。保护用户历史、账号绑定和并发策略；不派默认review。独立测试e5e1437已产生8项真实RED，独立实现9437ebb集成到45980b6，Worker14项通过（含16个浏览器场景）；Leader复现RED并正在集中回归。证据work/paid-incident及work/e2e/paid-incident-0928（本地ignored）。


临时地址增量：beta84已上线，生产Plus/Free双账号14项通过，canonical刷新续聊通过。额外复现官方临时WEB地址刷新404；按PI-05独立RED→仅conversation_page实现→权限回归及真实浏览器→beta85。空回复客户端原因继续待新诊断。

PI-05实现集成3df3a91；Leader2RED复现、修复后93GREEN，beta85待发布。beta84镜像/指纹/数据/14项双账号真实流已通过，canonical刷新续聊通过；空回复仍需用户新一轮诊断。

最终：beta85/defcf3a已同步main、Push并发布。两项确定缺陷修复已完成，本地123+93定向检查、beta84生产双账号14项、beta85受控临时地址恢复/历史保留/零自动重放/再次回复通过。部署证据见RELEASE_PLAN首节。原用户空回复和半加载并未全部溯源：上游正文非空、首轮下行延后69秒、弱网初始化7.7MB/75秒；发布后无该用户新生成，下一步需其刷新复现时间/新诊断日志。不要冒称全部解决，也不要猜测性改账号或扩大重构。

## 2026-10-23 失联任务收尾（当前）
用户明确批准docs/SOLUTION_DESIGN.md中的失联状态流、900/1800/7200秒分类核验、上游未知时本地释放风险，并直接授权实施发布。主Agent单独实现与测试，不启动子Agent。既有feature/public-benefit隔离工作区，RED 08a522f5；另有真实连接清理RED证据。测试契约已追加。当前实施：site权威恢复元数据和原子审计 -> mirror执行资源所有权/有界核验 -> 后台和用户状态 -> 完整套件、准确镜像隔离、原Chrome公网、分批旧任务观察。失败不改成PASS，不将部署与全量截止观察混淆。


## 2026-10-23 工程审查十项整改

授权：用户明确要求按审查报告十项依次处理、分批commit/push/部署，节点及回滚清晰。主Agent单人实施；不启动独立Worker。范围以本次十项为限。基线791d75d4a8f6974ae39c275b3645afa6083b319b，已有独立worktree feature/public-benefit。

| 批次 | 范围 | 当前状态 | 验收重点 |
|---|---|---|---|
| B1 | VM2API最小权限 | 用户明确暂缓；不改运行配置 | 实际Docker调用最小化、合法业务成功、越界Docker操作拒绝、可恢复旧配置 |
| B2 | 加密异机备份与恢复 | 已部署ops.5；关键状态隔离恢复通过，非全机恢复 | 独立故障域、完整状态清单、隔离恢复、密钥不随备份公开 |
| B3 | 持久回滚 | 隔离真实Compose演练通过，部署工具 | 回滚后普通重建仍选择旧镜像，数据不倒退 |
| B4 | 发布排空 | v3.4.31已排空部署；首次超时拒绝、第二次自然排空；未强杀 | 停新任务、现有任务可完成、超时拒绝部署、不重复调度 |
| B5 | 反馈截图入口限制 | ops.1已部署，Chrome三图通过，>10MiB拒绝413 | 本机常用Chrome真实提交合法大图，超限拒绝 |
| B6 | 邮件耗尽后的恢复 | v3.4.27已部署，后台Chrome可见 | 5次失败后可见失败、受限重发、重复提交不刷信 |
| B7 | 通知与保留窗口 | v3.4.31含重试补丁已部署；Chrome确认/领取、SMTP后600秒通过 | 延迟发送不吞队次、不超卖、取消/重试安全 |
| B8 | 匿名身份创建限流 | v3.4.29已部署，Chrome进入Plus真实回复通过 | 保护新增身份，已有访客不误拦，未引用身份可安全清理 |
| B9 | 测试与发布证据绑定 | CI双套件通过，签名门部署并验证错SHA拒绝 | 缺证据/错SHA/测试失败均不能发布 |
| B10 | 锁依赖与构建身份 | v3.4.31 site/mirror已部署；全套2738、Chrome聊天/附件通过；worker旧版保留 | Linux制品可重复依赖、漏洞扫描、完整相关回归 |

逐项推进；若必要外部资源缺失，明确该项未完成并继续其他独立工作。部署记录写唯一RELEASE_PLAN，测试结果写work/engineering-remediation-20261023，不输出凭据。
