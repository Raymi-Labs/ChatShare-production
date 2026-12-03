# 排障经验与复盘手册

建立：2026-10-19。面向主Agent和获派执行者。本文件说明经验怎样写、何时归并、如何失效和归档；不是当前产品所有问题已解决的证明，不扩张派任或生产权限。

## 什么时候写，什么值得写

任务完成并通过适用验收后，正式整理经验作为收尾。任务包含部署时，必须等部署及相应线上验收通过；不能在尚未验收时转去写“已解决”复盘。纯本地或文档任务按其约定验收结束，不为写经验额外部署。

排查中必要的日志、复现、事实和未决项仍及时保存在任务证据或待办中，这不是正式经验条目，也不应等收尾才留证。线上故障先止血、恢复和验收，之后复盘。若任务失败、只临时绕过或原因未明，线索留在 [待办池](BACKLOG.md) 和任务交接，不冒充已解决经验；已有正式条目若被新证据推翻，应立即标记待重验，不能继续误导读者。

满足下列任一条件才值得沉淀：容易复发；现象容易误判；排查成本明显；涉及权限、安全、数据或资金风险。普通笔误、机械操作流水、每个变量改名不写。每项交付检查是否存在值得沉淀的经验；没有就注明无新增，不为凑数造条目。

## 谁负责

- 主Agent自己解决的，在整项任务适用验收通过后归并。
- 子Agent交付实现时附必要事实、验证证据及经验候选要点，不提前写成整项任务已解决的正式Wiki。主Agent集成、部署（若在范围内）和验收通过后核实归并；不让多个执行者同时编辑公共Wiki。
- 先搜索已有症状、根因和模块；同一问题优先补充旧条目，不再造同名版本。经验归并是交付收尾的一项，不替代验收、不提前标业务完成。
- 只记录可说明的调查与证据，不要求逐步思维过程或完整聊天记录。技术结论与人的产品决定分开；产品规则链接PRD，操作步骤链接所属模块权威说明，未完成项链接BACKLOG，测试链接TESTING或实际测试源码。

## 正式条目模板

使用稳定编号 `LESSON-001` 等，标题写症状而非“踩坑总结”。按症状/模块索引；先一份文件，积累多了再拆，保留原编号与链接。

```text
ID / 标题：
状态：有效（已验证解决） / 待重验（停止推荐） / 已替代 / 已归档
适用范围：模块、环境、版本或SHA、最后验证日期
关联任务 / 整项任务验收证据：

现象：用户或执行者看到什么，容易误判成什么。
根因：已经验证的原因；尚未证明的部分明确写未知。
解决：实际有效的做法及约束；相关错误做法为什么不适用。
验证：实际命令/用户路径、结果、反例与证据入口；未验证范围。
下次：最短识别方法、预防回归测试或权威操作入口。
失效条件：版本/协议/环境变化时重验什么。
归并者 / 维护责任：按任务写实际角色或可追溯记录，不虚构人名。
替代/归档：原因、日期、新条目或权威文档链接（若有）。
```

“重试后好了”只能证明某次恢复，不能据此捏造根因。临时目录可能清理，不能只靠一个失效的 `/tmp` 路径作永久证据；在项目既有证据目录保留最小脱敏材料，条目本身保留必要结论与定位信息，不复制大日志。

不放密码、Cookie、Token、完整账号材料、客户聊天正文或无关个人信息。命令不得夹带凭据；只引用已授权安全入口，不复制秘密。发现历史材料误含秘密时不继续传播，按安全处置流程处理，归档不是藏秘密的办法。

## 写法示例（教学示例，不是已解决条目）

以下来自本轮已发现的证明边界或规则冲突，用来说明选题；没有正式LESSON编号，不代表业务修复或公网验收已完成。

| 症状/误判 | 应留下的经验 | 当前依据 / 不能宣称什么 |
|---|---|---|
| mirror和carpool分别通过，就宣布集成通过 | 查测试另一端是真服务还是Fake；在自然服务边界补确定性集成，记录版本 | [测试地图](TESTING.md)的U1/O1/S1另一端不全是真服务；C2未完成，不写“集成已修好” |
| HTTP 200或研究面板打开，就宣布功能可用 | 入口、组件、任务终点分开验收；上传要模型读图，研究要报告可读 | [PRD](../docs/PRD.md)核心路径要求；这里不声称本轮公网实跑通过 |
| 测试一直绿，就认为当前产品限制合理 | 先对照人的批准，再查代码及断言；规则错误时保留有效安全保护、重订测试契约 | Free领取拒绝有效付费用户的差异见PRD V3-R13及 [BL-03](BACKLOG.md)；用户要求后移，未修 |
| 数据库恢复成功，就承诺聊天文件都能恢复 | 区分本站业务数据、镜像归属账本和上游正文；恢复必须验证关系与真实读取 | [PRD](../docs/PRD.md) V3-R10；完整恢复范围仍待验证，不声称整机灾备已完成 |

这些示例不是“现有问题的解决清单”。后续任务真正完成后，处理者按模板提交有证据的正式条目，不直接把示例改成PASS。

## 失效、清理与归档

1. 在相关模块升级、协议变化、再次命中同一问题或相关任务收尾时检查对应条目；不要求每次任务扫描整本Wiki，也不擅自设后台定时任务。
2. 缺证据、失效或适用性存疑时，先标“待重验”，从推荐操作入口撤下，说明原因与需验证内容；需要工作则在待办池登记。
3. 已有更准确条目或权威流程时，旧项标“已替代”，保留新入口。已不再适用或没有操作价值的条目移入本文件归档区，保留原ID锚点、原因和替代链接，避免旧链接失效；归档项不得当作当前操作建议。
4. 内容多到需要拆文件时，再使用 `agent-team/archive/`，原位置保留跳转，不在本轮预建空目录。过期经验归档不代表删除仍需运行的兼容代码或测试。
5. 本次只建立归档规则，不删除任何历史文件。永久删除需先核对引用、审计/安全保留要求及恢复方式，按明确授权处理；去重通常用合并和跳转，不直接抹掉来源。

## 有效经验索引

目前没有在本轮核实“整项任务完成并通过适用验收”的正式经验条目。上方仅为写作示例；不从旧会话摘要或局部测试结果自动生成“已解决”记录。

## 已替代与归档索引

暂无。本轮未归档、移动或删除既有材料。

## 排查中已确认的防错记录（2026-10-20，公益账号接入）

按用户本次明确要求，先记录可复用事实，整项发布仍未完成。排障前按症状、错误码和模块搜索本Wiki及关联任务证据；复现、修正后回写结论，不等下次再踩同一坑。

- **长ST不能直接写成单个Cookie。** V3/Linux Chrome中，本次ST长度4781字符，直接CDP `Storage.setCookies`报`Invalid cookie fields`；按NextAuth分片名`__Secure-next-auth.session-token.0/.1`及3933字符分片后写入、导航通过。真实浏览器持久化后仍须capture并验证账号、订阅及出口，不能把Cookie写成功当作账号上架成功。处理器若已有`|||`分片应保留；协议变化需重验。不得记录任何实际ST。
- **`chrome_config_invalid`未必是配置文件坏了。** 本次capture的受限诊断显示`ERR_NETWORK_CHANGED`、`chatgpt_page_missing`；属于浏览器页面层，不证明ST失效。先查runtime安全诊断，核对本任务session/profile，再定位；不擅自重启全局Chrome、修改健康字段或绕过验证。
- **一次内存ST替换不证明profile持久登录。** 当前`chrome_worker`的validate会用`linux_chrome.replace_session`只替换capture bundle；是否写回浏览器需另外验证。账号交付必须核对关闭重开后的身份及可恢复性，不能仅凭一次curl验证承诺后续调度可用。
- **笼统错误须定位后再归因。** 本次`operation_failed`经脱敏栈定位为export_validation的invalid cookie syntax：Google登录UI Cookie `g_state`含JSON引号。e0e3d95a仅排除准确的`g_state`，认证/设备/未知Cookie语法保护不放宽。真实RED 1失败/17通过，相关56通过、站点全套1046通过；5个账号在独立副本均验证Plus并commit。重开profile验证与正式部署仍另验，不据此宣称上线。

证据：独立worktree `/Users/Zhuanz/chat-mirror-public-benefit/work/public-benefit/` 下 `upgrade-validation-pythonpath.txt`、`upgrade-profile-prepare.txt`、`upgrade-profile-chunked.txt`、`upgrade-validation-diagnostic.txt`。正式方案为该worktree `docs/public-benefit/IMPLEMENTATION_PLAN.md`；Wiki不保存附件、Cookie或账号身份。

持久化补证：5个新profile在首次runtime结束后Cookie库无ST，不能把内存注入当持久保存。
本任务改为验证通过后经准确profile的CDP `Browser.close`正常关闭，再由runtime回收其余
子进程；同5个profile重开且不重新注入，全部再次验证真实Plus身份。证据
`upgrade-persistent-close.txt`、`upgrade-reopen-fixed.txt`。此结果证明本次操作路径；
尚未修改共享runtime关闭实现，也不把SIGTERM/磁盘flush时序的具体机制当作已完全定位。
本次状态仍是切换准备，正式域名未变。全池实时检查发现一个原Plus失登，恢复另验，
不得仅凭active/slot-ready或HTTP 200计入健康容量。


### 2026-10-20 公益正式切换复盘（v3.2.0 / e0e3d95a）

前段“切换准备”是历史状态；本次已获用户批准并完成正式切换。可复用经验：
- SQLite WAL源库只读挂入容器可能无法打开；在原宿主用SQLite backup取得一致性副本，
  仅将副本转DELETE journaling后只读挂载。失败重试复用原T0，不动封存源库。
- 真实研究探针还没退出时，不能因暂时没输出就另起一份。本轮误启动两份，均最终完成；
  保留两份耗时及额外资源消耗记录，先查进程与任务状态再决定重试。
- cookie-only探针signed_in/identity_verified不等于完整订阅验证；本轮最终使用session、
  bearer身份、accounts订阅、conversations和出口trace链路，确认12Plus/1Pro可用。
- 停旧调度时一并核验reboot恢复：旧sync.timer由enabled改disabled，保留原状态供回退；
  不能只systemctl stop就声称不会双调度。其他staging网站/镜像不受影响。
- 核心路径成功仍须披露日志异常。本轮有插件decode502、send.fail及ClientDisconnect；
  两份研究最终完成不能证明这些错误已修复。根因未定，后续排障先查原证据。

证据统一见独立worktree的docs/public-benefit/IMPLEMENTATION_PLAN.md末节及
work/public-benefit/production-*；不复制会话、凭据或账号邮箱到Wiki。


### 2026-10-20 后台ST发布：逐实例运行身份必须包含systemd drop-in

本次v3.2.1更新仅核对模板与槽位4路径，漏了槽位1的closeout-diagnostics.conf
和槽位2的fixed-four-source.conf。前者带--safe-diagnostics，新运行时不兼容而重启失败；
立即撤回槽位1本任务override恢复原运行时。核对两份现场service.py/capture.py与
Git 2015aad5内容SHA256完全一致后，将已有安全诊断、首页面就绪等待和app启动模式
合入任务分支；100项对应测试通过，后续以新tag v3.2.2发布，不移动旧tag。

护栏：发布前逐个实例读ExecStart/WorkingDirectory/DropInPaths，核对实际源码摘要；
“同模板”不代表同运行代码。先在隔离实例带真实参数验证，不能用restart命令退出0
替代各实例active与认证health。本次旧drop-in和旧代码均保留；不要删除别的任务配置。

另：浏览器pageshow在初始加载时清空输入，可能擦掉刚粘贴的ST。仅event.persisted时
清理返回缓存中的敏感输入，提交后立即清空文本框；真实页面填写/提交验证，不能只测API。
证据：独立worktree work/public-benefit/admin-*，正文见公益方案最新发布记录。

### 2026-10-20 公益恢复、生成资源与邮件预约排障

- 自动账号恢复的重试间隔必须从所有尝试计时，不能只看成功导出时间；否则失败会每轮重试。本次Pro历史接口429时旧worker每30秒再试，修复为失败也间隔30分钟，不能以直接改ready替代完整身份验证。
- 上游生成成功不代表本站可下载。生成图片的结构化tool消息可能返回`sediment://file_...`，须在已授权会话下登记图片归属，不能关闭跨访客鉴权。本次隔离公网已真实生成并显示蓝圆图。
- 部署前核对服务实际所在compose文件；worker在compose.cutover.yml，不在compose.yml。一次字段断言失败发生在变更前，保留原备份、核对实际容器后续行，勿盲重跑或覆盖备份。
- SMTP测试与应用必须使用相同TLS校验方式：SMTP_SSL与STARTTLS均显式create_default_context。SMTP接受不等于收件箱到达；本次自发自收得到用户明确收到确认。
- 限流采用request.client时，先核对实际启动命令与可信反代配置。公益site实际使用uvicorn CLI，不能据carpool.serve中的参数推断生效；Docker网关应窄信任，不任意相信客户端XFF。
- 正式域名有静态边缘缓存时，候选截图正确不等于生产样式已更新。公益新增queue-panel在生产遇到旧public.css；沿既有模式使用CSS内容哈希query，并验证真实生产computed style，不做全站清缓存。
- SSE判断必须覆盖真实协议路径。`POST backend-api/f/conversation/resume`先前误入JSON解码，线上JSONDecodeError导致重连502；只按已授权成功resume精确识别SSE，保持归属拒绝及凭据筛查，不能借修复开放任意路径。

## 2026-10-21 常用 Chrome 上传与任务占位复验

- 本地上传429且upstream_status=0可能是聊天占满共享准入，不等于用户网络坏。v3.4.8分离上传与生成计数；按用户授权各8路，真实任务仍保护席位。
- 已完成聊天可利用当前访客正常读取的已归属历史，以原有精确turn终态证明释放；不按时长取消未知或仍进行中的上游任务。
- Pro API能认证不代表HTML登录态正确。本次source凭据返回Pro页面、checkpoint返回匿名页面；严格身份/档位/出口/会话校验后保存新凭据版本，保留旧快照和绑定，经常用Chrome实际图片/TXT读取、完整回复、续聊及刷新验证。旧快照为何变化的上游事件仍未证明，不编造原因、不自动回退旧Cookie。
- 严肃最终E2E必须在用户本机活跃常用Chrome保留原身份执行；独立候选只作前置辅助。页面多个隐藏main/输入框、默认ResourceTiming缓冲区满，都可能造成误判；以AX可见控件、真实内容读取及服务端任务终态交叉核验。
- 本次证据与边界：feature/public-benefit 的 mirror-mvp/notes/2026-10-21-original-chrome-incident.md、docs/archive/root/RELEASE_PLAN.md；v3.4.8 SHA74969dff0ec9c00af3b203554111f50fb2ae1632。其他工作区内容未纳入本次提交。

## 2026-10-21 三项产品review修复验收

- 跨标签文档绑定不能包含短期grant_id：同lease再次进入会换grant但身份没变。HMAC只绑定account/seat/binding_id，授权仍单独校验当前grant；常用Chrome同档重入和跨档草稿保护已验证。
- Docker worker更新不等于宿主Linux Chrome runtime更新。本次现场旧runtime先检查启动网络错误页，未执行仓库已有的固定origin导航；核对每个systemd有效WorkingDirectory/ExecStart，独立runtime验收后逐个idle升级，保留profile/代理/端口，controller未来实例来源也须更新。
- 现有ST从受限凭据jar读取时可能为dict且分片存储；session_token列为空不等于账号失登。不要输出或截图ST；失败上游验证不得改成成功。正式资料入口：feature/public-benefit 的 carpool/notes/2026-10-21-review-fixes-acceptance.md。

## 2026-10-21 PRO会话、Work键盘与旧页错误分类（v3.4.10）

- Session HTTP200和非空AT仍可能携带RefreshAccessTokenError。错误响应会下发正值session Cookie；先解析成功状态再学习认证Cookie，真实删除/过期仍执行，不能自动回退旧凭据。本次source与checkpoint分歧有实测，最初历史污染事件仍未证明。
- 实际代理使用app._read_bounded→Upstream.stream；只测试Upstream.read会漏真实路径。会话专用检查需有界、仅完整响应提交；不缓存普通聊天SSE。
- pointer-events:none不能禁止键盘激活。灰置Work须复验Tab后Enter/Space/方向键，保留聊天输入与研究；不凭猜测增加DOM选择器。
- 缺少文档binding与真实不匹配不能同报seat_changed；授权失效也不等于切档或上游失登。日志分reason，仍保护跨身份写入。
- 服务端completed不证明客户端收到结果：DetachedStream能断线后继续。首轮PRO附件答案刷新可见、后续实时成功，不能抹掉首次实时显示异常；该异常待关联客户端收流/WS诊断，不标已修复。
- 证据：feature/public-benefit / mirror-mvp/notes/2026-10-21-pro-session-and-work.md；tag v3.4.10，1348项镜像测试通过；用户原Chrome实际上传读取、续聊、刷新、Work鼠标键盘验证。

## 2026-10-21 单对话429与共享冷却

- 原用户Chrome历史失败但binding204；具体conversations/{id}上游429且Retry-After14。不能把历史打不开归为掉登录或误说按钮被禁用：现场按钮pointer:auto、enabled。
- 列表、单对话、后台恢复各自冷却仍会争用同账号桶；正常同Gate共享截止，尊重Retry-After，缓存必须在身份/归属检查之后，运行任务不拿旧终态冒充实时状态。
- 缓存宽regex会将conversation/init或id字面路由误当内容。全套既有测试抓出19项403回归；复用policy.seat_content_id后修正，不删断言。
- v3.4.11虽降低重复读取，原对话遵循等待仍429，不能称用户故障已解决。后续v3.4.12补前后台共享冷却，全镜像1368通过；生产恢复结论以同原Chrome/原对话新鲜证据为准。
- 证据入口：feature/public-benefit mirror-mvp/notes/2026-10-21-conversation-read-rate-limit.md。

## 2026-10-21 历史重试DOM无空格拼接

- 原对话429恢复后，截图仍见侧栏Unable to load history，Retry的computed pointer-events:none、opacity:.45；不是同一个按钮：中央对话Retry与侧栏Retry必须分别定位。
- 实测status.textContent为`Unable to load historyRetry`；旧guard精确豁免英文只覆盖带空格，中文已覆盖两种。合成fixture人工加空格会漏掉真实DOM形态。
- 修复为仅补同一status/单button/nav/aria-busy=false下的英文无空格拼接；不要全局豁免Retry或放开Work。真实脚本回归RED→GREEN；候选实际提供的脚本在Chrome fixture鼠标点击通过，其他受限按钮保持禁用。
- v3.4.12原Chrome原对话恢复并刷新保留已证实；v3.4.13此按钮补丁的最终生产记录见公益worktree `mirror-mvp/notes/2026-10-21-conversation-read-rate-limit.md`，不可将此当全站永不429证明。

- 后续复验校正：原对话曾恢复不代表稳定修复；席位15分钟无业务活动过期时tab-binding的InvalidStateError会阻止fetch，应先检查顶部席位提示，不能把“Retry点击无请求”直接归因React。恢复原浏览器Pro席位后仍真实上游429，v3.4.13整项验收未完成；保留最后失败。

## 2026-10-21 生图恢复、UI语言与反馈验收（v3.4.14）

- 首次发送观察生成文件不够：resume SSE与历史顶层messages也可能首次提供已完成tool图片。复用相同严格归属检查，不能借resume认领新对话；用户上传/未完成/其他身份仍拒绝。
- 英文按钮不等于图片文字英文。上游正式oai-locale UI Cookie可独立选择zh-CN；真实en-US身份对照已验证，不改profile/navigator/身份语言以强行翻译。
- 后台Chrome lazy图片naturalWidth0可能尚未加载；短时focus emulation（不激活窗口）后再验截图。移动视口不是Android/iOS实机证据。ClientDisconnect日志不能忽略或称全站无错误。
- additive schema运行兼容不代表旧镜像schema_max标签通过发布门。保留旧worker必须说明实际兼容测试和版本发布路径，不能假标签、DROP新表或回写旧库。
- 证据：公益分支RELEASE_PLAN v3.4.14及mirror/site组件notes；1378/1252测试通过，常用Chrome生产真实生图/刷新/图文反馈后台状态回显已证实。

## 2026-10-22 席位“使用中被释放”的活动语义（v3.4.15）

- 先查release_reason、activity_at和任务跨回收时间；本次两次idle分别901/906秒，全部任务已结束，不能误判为账号掉登录或正在生成时被杀。
- 旧活动定义只涵盖任务开始/结束，与阅读/编辑体验不一致。用户批准前台真实输入/点击/滚动续期、10分钟提示、15分钟无任务回收；无响应不等于证明无人阅读。
- scroll事件也可能来自程序布局；用isTrusted的wheel/touchmove/键盘/指针输入，hidden页面与heartbeat不续期。服务端时间和有效绑定决定续期，禁止复活已释放lease；失败不能在UI伪造续期成功。
- 回收边界测试必须注入服务端时间并调用实际回收器。浏览器验收只调本次空测试lease的activity_at，不改真实用户记录；常用Chrome真实输入与按钮、生产短回复和刷新成功。
- 来源：feature/public-benefit carpool/notes/2026-10-22-foreground-lease-activity.md与RELEASE_PLAN v3.4.15，site1255/mirror1380测试通过；旧页面需保留草稿后刷新，不强制丢稿。

## 2026-10-24：首次进入 AUTH 也可能由客户端工作区提示触发

有效 HTML 的 sessionCookieContext 与残留 _account 不一致时，上游会先清空运行时登录态，再跳 AUTH；服务器未必先有401。保留原浏览器并检查导航调用栈，只输出存在性/相等性。修复在已授权成功 HTML 同步官方工作区提示，不能以 Cookie 提示替代认证。v3.4.32 原豆包与常用 Chrome 合成旧提示、真实回复、刷新重读通过。证据：chat-mirror-public-benefit/mirror-mvp/notes/2026-10-24-browser-workspace-context.md；残留最初来源未证明。
