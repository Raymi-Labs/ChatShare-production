# Chat Share 公益试运营版：实施与验收方案

## 2026-11-06 产品规则更新：账号内共享

用户明确批准：公益访客持有有效席位时，可查看、续聊、停止、改名和删除
该席位当前上游账号的全部会话及其附件。不再按匿名访客过滤账号内会话。
本文下方历史方案中“同浏览器历史私有”“不互看”“原商业历史不可见”等
旧内容隔离约定已被本节替代；商业产品的隔离规则不变。

保留有效席位、绑定失效、当前账号路由、管理后台与凭据隔离。
签名文件下载仍需当前账号已有文件证据，不能携带任意其他账号的签名地址读取；
未完成上传的写入目标不是共享会话内容。共享不改写历史创建者记录。
首页只提供本地已知会话快捷入口，当前账号的完整列表在聊天侧栏展示。
账号被释放后不再具有该账号共享操作权限，重新进入可能分到不同账号。

本地回归：mirror 1523 passed，carpool 1423 passed；覆盖同账号共享、
无席位拒绝、绑定失效、跨账号路由、上传写入与签名下载、任务归属及商业模式不变。
公网验收及发布结果以 RELEASE_PLAN.md 最新记录为准；原投诉缺少会话URL/时间，
本变更不是对原投诉根因已证实的声明，也不能消除上游429或网络超时。

更新：2026-10-20。本文是本次公益任务的唯一方案入口，不替代全局规则或项目安全规则。

## 0. 状态、证据和执行终点

**2026-10-20最新增量状态：v3.4.1已部署，核心生产smoke通过，12Plus/1Pro已全部恢复ready。**
正式入口 https://chatshare.tv ，三组件不可变tag `v3.4.1` / 完整源码SHA
`aac5dae931c32ea198b58a35bcfc91737c0a89cb`。邮箱预约确认、通知、领取和实际聊天已验证，生成图片可显示；
生成中刷新真实resume SSE200并完整结束，新首页CSS桌面/移动实际生效。最终版本Pro按已授权临时测试位
真实回复6.551秒，随后释放；不占用客户预约，不改正常10席与任务容量。
最后一个Plus于19:12按完整上游验证恢复。当前12个active/ready Plus、1个active/ready Pro，
合计120/10席；仅保留用户指定跳过的失登plus-10为paused。
原切换由用户批准：冻结125份有效权益、移交号池、停旧商业服务及重叠调度器，仅跳过失登plus-10。
本轮未重复冻结或迁移、不改DNS证书，原五slot runtime与账号绑定保持一致。当前证据及限制见发布记录末节。

以下是初始约束及逐批历史记录，不能将旧“尚未切换/待批准”覆盖上述最新状态。

- 用户已确认下面的产品行为，要求独立 GitHub 分支完成开发、测试及公网验收，最终等待正式切换批准。
- 当前为 IMPLEMENTING，独立分支 `feature/public-benefit` 已推送并有隔离公网候选。第10节保存逐批代码身份、证据和缺口；PB01–PB18 尚未齐，不是 DEPLOYMENT_READY。以下初始核查记录为历史快照，不继承旧测试 PASS。
- 只读核查时 `/Users/Zhuanz/chat-mirror` 在 `v3` 分支，HEAD 为 `6e37214c`，存在主线程未提交改动。接手必须重新核实，不能把这个 SHA 自动当作最佳实施基线。
- 重要纠正：前期对话查看过 `v2/chatshare/`，不能据此实施。当前 `DEVELOPER.md` 和 `agent-team/README.md` 明确活跃主线为 V3，主要源码为 `mirror-mvp/`、`carpool/`。V2 仅供历史参考。真实入口、数据库和部署拓扑仍需核查。
- 交付终点为 **DEPLOYMENT_READY / 待用户批准切换**，不是 LIVE。必须有远端分支及精确 SHA、可运行候选、公网功能和性能证据、发布与回退步骤。
- 未经本次最终批准，不改变商业域名、DNS、证书、路由、流量入口；不冻结真实客户权益，不停商业服务，不移交生产账号，不启动第二套生产账号恢复任务。

## 1. 已确认产品基线

1. 品牌沿用 Chat Share，全网公开，免注册、登录、购买和兑换。首页只有必要说明、Plus/Pro 容量及进入按钮。
2. 公益版独立 Git 分支、独立运行状态和号池调度；复用现有号池、代理、凭据身份、健康、镜像和日志实现，不重造底座。
3. 正式切换后所有现有账号资源交公益侧管理。商业和公益不同时调度同一账号。Plus/Pro 可用账号提供服务；Free 不冒充 Plus/Pro，不计入两档容量。异常账号不强行开放。
4. 付费保护旧方案已废止：不再保留部分 Plus 专供付费用户，不做公益组纳入/退出或双业务动态分池。
5. 在正式上线时间 T0 冻结有效付费权益剩余时长；原订单、账号关联、聊天归属保留。公益期结束后的商业策略另行决定，不在本任务中擅定恢复日。
6. 每个健康可接入 Plus 或 Pro 均为 10 个公益席位；首页只展示每档总量与空余，不展示账号明细。Pro 10 席已确认，不再作为开放参数。
7. 不设置访客日次数、累计额度、固定使用时长或默认单访客生成并发限制。账号承载并发与席位是不同概念；满载可明确报繁忙，不无限积压，不以防滥用为名偷偷加入访客配额或强制验证码。
8. 服务端匿名身份，安全 Cookie，同浏览器历史私有。清 Cookie/换设备/无痕窗口不承诺恢复；不采集浏览器指纹，不公开所有人的历史。
9. 连续 15 分钟无业务活动且无进行中任务时释放席位；页面心跳不续期，多标签活动合并。提供主动释放入口；回收不删历史。
10. 独立精简公益后台，复用管理员鉴权和业务逻辑，保留账号健康、维护、容量、会话、诊断；移除公告、营销、交易等公益端页面和接口。
11. 不做复杂排队，满员提示稍后刷新。已有有效席位显示继续使用，不能因总空余为零挡住原访客。
12. 测试用可控时钟/Mock 推进 15 分钟及临界点，不真实等待；日志可复用则复用；功能、隐私和性能均需负责并做真实公网 E2E。

## 2. 用户流与状态

```text
首页容量快照 → 选择 Plus/Pro → 获取匿名身份 → 原子申请席位
  ├─ 成功 → 复用镜像安全进入凭证 → 实际聊天/上传/研究
  ├─ 已有席位 → 继续使用，不重复占位
  └─ 无容量/故障 → 明确提示 + 重试入口 + 诊断编号（适用时）

使用中 → 主动释放，或无任务且空闲 15 分钟 → 释放 → 历史仍私有
再次使用 → 重获席位；续旧聊天须保留原账号关联
```

- 首页容量是快照；最后一个席位并发点击只有一方成功，其他访客收到已满提示。
- 身份创建和席位创建分别幂等；并发首访、多标签、双击、超时重试不产生重复租约。
- 建议一个访客每档最多一个有效席位，跨档状态独立；这是技术建议，接手核对切档体验后记录，不误称用户已逐项确认。
- 暂定状态模型：短期预留 → 活跃 → 已释放/到期。预留必须可超时回收；最终状态可按现有模型简化。
- 实际发送、上传、研究执行计入业务活动；心跳和自动列表轮询不计。浏览/编辑等活动是否续期需在实现记录中明确，不偷偷扩大为所有 HTTP 请求。
- 生成/上传/研究等真实长任务不误回收；断连不等于上游任务已结束。任务须有可核对终态和故障回收，不能永久标运行中。
- 原账号满员时续旧聊天明确提示；允许另开新对话用其他账号，不声称旧上下文自动迁移。
- Cookie 丢失提示身份与历史不可恢复；清除身份不代表上游聊天正文已删除。删除行为另核对已有能力，不承诺未实现能力。

## 3. 技术边界与代码核查

接手先读最近 scoped AGENTS、DEVELOPER、agent-team/README、DECISIONS、TESTING、RESOURCES，以及 V3 模块 README、CI、实际启动文件。资源文档只提供受限凭据位置，禁止把秘密复制进本文、日志、测试报告或提示词。

必须把以下事实定位到当前源码及测试，形成最小映射，再编码：

| 边界 | 核查和实施要求 |
|---|---|
| 网站准入 | 找到 V3 当前身份、购买权益、聊天票据入口；新增独立匿名准入，不全局关闭鉴权 |
| 分配 | 复用底层账号健康/身份/出口；公益租约不依赖伪造邮箱、假订单或补发付费权益 |
| 持久化 | 公益访客/席位/任务状态独立；数据模型与迁移必须兼容、可演练，不直接改生产数据库 |
| 内容归属 | 对话列表、详情、附件、研究、WebSocket/SSE、下载及签名链接都做服务端所有权检查 |
| 身份秘密 | ST/RT/Cookie/代理凭据不下发给访客；管理员身份与匿名身份严格分开 |
| 商业历史 | 原客户历史不因共享同一上游账号而暴露；公益仅列新匿名身份拥有的内容 |
| 任务 | 公益测试不得连接生产任务队列或重复执行恢复、清理、同步等写任务 |
| 日志 | 复用诊断编号和现有链路，新增公益环境、档位、租约/任务事件与耗时；缺失段标未知 |
| 日志隐私 | 不记聊天正文、上传内容、凭据、完整敏感链接；匿名 ID 访问受控，不借机建立指纹追踪 |

运行拓扑建议为独立公益网站/镜像进程及独立数据卷，复用代码，不运行时共享可写业务数据库。账号移交采用显式的一次性切换；迁移结构/数据所需生产动作全部留到最终批准之后。

## 4. 权益冻结与账号切换设计

实现工具和隔离演练，但准备期间禁止作用于生产：

1. 固定 T0，停止商业新交易和新聊天准入，核对已有任务。
2. 在一致性边界内记录有效权益剩余时长、原到期、权益状态、来源和批次；快照以权威数据库时钟为准。
3. 审计冻结批次、数量、总剩余时长及校验摘要。重试、重启、重复命令不得重复补偿；不要仅停止 cron，让绝对到期时间继续消耗。
4. 停止旧账号写任务/调度，确认没有双写，再把目标身份、持久 profile、ST/RT 对应与代理关联交给公益侧。
5. 开放公益入口并核验容量、匿名隔离、上游实际回复与日志。
6. 公益期结束如何恢复权益另行批准；提供合成数据的恢复演练，不擅定客户恢复方式。

命令至少支持只读预览、目标环境校验、备份/快照、幂等标记、结果核对、失败点定位。回退不能简单还原旧数据库，否则会抹去公益期间新写入；区分切流回退、租约处理、账号调度归还、权益冻结保留/恢复及内容归属。

## 5. 工作包和顺序

不自动派子 Agent。新主 Agent 默认独立执行；若确需委派，另取用户明确授权。

1. **基线**：核对 Git 根、当前稳定候选和主线程改动。在独立 worktree 创建建议分支 `feature/public-benefit`；若已存在先检查归属，不重置、不复用他人工作目录。只提交本任务文件。
2. **实现设计核对**：完成上节入口映射，确定公益数据、租约/任务终态、票据、冻结方案。本文产品与测试语义已获对话批准；新增核心行为/重大结构取舍需明确说明，不能自行声称已批准。
3. **回归基线与 RED**：冻结可观察验收语义，补真实失败用例；同一主 Agent 可按顺序编写测试和实现，不用为流程另启 Worker。
4. **匿名身份与席位**：实现安全 Cookie、10 席原子占位、容量快照、多标签幂等、15 分钟回收、任务联动、主动释放。
5. **镜像集成**：复用真实聊天/图片/研究，覆盖历史/文件归属、切档/重连/续聊、并发和故障语义。
6. **用户端和后台**：极简首页、满员/故障/身份说明；独立精简后台；关闭公益不提供的商业接口。
7. **切换准备**：冻结、账号移交、暂停商业入口和回退脚本只做隔离演练，记录差异和后置生产步骤。
8. **集中验证**：目标 suite、共享边界回归、浏览器功能、安全与性能、公网验收；修复再跑受影响项。
9. **交付**：原子提交、推送新分支（不 push main/v3、不合并、不改生产）；记录远端 URL、精确 SHA、候选镜像和一声批准后的操作清单。

## 6. 测试契约与证据

所有以下项均为阻塞项；没有执行、被验证码/凭据/环境阻止或仅用 Mock 的真实路径不得记 PASS。

| ID | 可观察承诺 / 测试重点 | 主要证明方式 |
|---|---|---|
| PB01 | 无注册/订单即可 Plus、Pro 进入并实际回复 | 两档真实公网浏览器 E2E |
| PB02 | 两档各号 10 席，首页汇总正确，维护账号不虚增容量 | 确定性规则测试 + UI |
| PB03 | 最后一个席位竞争无超卖；重复点击/多标签/重试不重复占位 | 并发真实数据库集成 + 浏览器冒烟 |
| PB04 | Cookie 身份跨刷新保留，丢失后为新身份，无指纹依赖 | 两个隔离浏览器 context |
| PB05 | 不互看对话/附件/研究/签名下载；猜 ID 和直接调用也拒绝 | 共享测试上游账号的双访客负例 + E2E |
| PB06 | 原商业历史对公益访客不可见，管理员入口不可匿名访问 | 合成旧数据负例 + 浏览器/API |
| PB07 | 899/900/901 秒边界、心跳不续期、多标签合并、主动释放 | 注入服务端时钟，不 sleep 15 分钟 |
| PB08 | 长任务不误回收，断连/崩溃任务有最终回收，进程重启状态正确；仅排除下述用户明确排除的无编号崩溃情形 | 可控时钟 + 故障注入集成 |
| PB09 | 已有席位满员仍能返回，回收后续原对话不假换上下文 | 集成 + E2E |
| PB10 | 流式、停止、刷新重连、图片实际识别、研究完成结果可读 | 真实公网 E2E，不以 HTTP 200/骨架屏代替 |
| PB11 | 429/失登/无效账号/断网/上游超时正确提示，可凭编号追踪 | 合成故障 + 日志关联 + 必要浏览器验证 |
| PB12 | 无访客配额，账号满载明确反馈，不无限排队 | 规则与并发集成 |
| PB13 | 冻结 T0 临界/过期/已冻结/重复执行/失败重试；订单权益不损 | 隔离数据库演练、前后校验 |
| PB14 | 旧新调度不能同管账号；切换和失败回退可演练 | 隔离部署演练，禁止真实生产演练 |
| PB15 | 商业页面/API 不开放，后台写操作保护与版本冲突不回归 | 鉴权、CSRF、契约及相关现有 suite |
| PB16 | 公益数据/任务/配置与生产隔离，商业域名和流量未改 | 部署配置核查 + 受控只读状态对比 |
| PB17 | 桌面/移动首页、满员、故障、可用按钮状态与辅助访问正常 | 后台有头浏览器截图、键盘检查 |
| PB18 | 性能无未解释明显退化，日志不会阻断聊天 | 同环境对比、并发与长流测试 |

PB08排除之一（用户2026-10-20明确决定）：上游已接收请求、尚未返回任何可信对话/任务编号时镜像进程崩溃，本次不处理、不作为阻塞验收项；发生后另议。不新增后台“待核验”或管理员审计释放流程，也不据此把未知状态伪记完成或增加自动超时释放。普通断连、已取得可信编号的任务恢复、上传生命周期与正常回收仍在验收范围。

PB08追加排除（用户2026-10-20在解释后明确批准）：已取得可信文件编号，但镜像崩溃后
上游持续不给可识别终态的极端上传故障，本次后置，实际发生后再处理。保留诊断及任务
保护，不做猜测终态、自动超时释放或复杂管理功能；正常ready、明确HTTP拒绝、同步
搬运恢复仍在验收范围。此批准不扩展到其他已编号聊天或研究故障。

时间测试：服务器时钟可注入，推进到临界点，实际执行回收器/原子条件；不可只改浏览器 Date。公网验证用隔离实例的测试时钟或短 TTL，显著标明与生产 900 秒参数的差异；测试控制口不可暴露公网或进入生产。以正常 900 秒配置再跑启动和参数校验，不真等 15 分钟。

性能：先采同环境基线，再比候选；分别记录首页/容量、进入跳转、分配锁等待、首字、流持续、研究启动到结果、错误率、日志开销、CPU/内存。报告样本数、冷/热、并发水平、p50/p95、最大值和首次失败，区分内部耗时与上游抖动。小样本 p95 不冒充可靠容量估计。内部测试可用可控上游加压，真实账号仅有界测试，不为测 10 席耗尽上游额度。观察到内部明显退化必须定位改进或说明量化残余风险；不得编造 SLA、用反复重跑到绿掩盖故障。

测试入口：从现行 V3 README、CI 和 `agent-team/TESTING.md` 查真实命令；不要照搬 V2 命令或把旧通过数当本轮套件。记录 cwd、命令、版本、结果、耗时与未测项。

浏览器：有头后台运行、不抢焦点；结束关闭任务自建实例和残留进程，保留用户原浏览器。公网 IP 可用于部分验证；Cookie Secure、TLS、跨域跳转、研究沙箱/动态子域不能因 IP 模式省略。需要时使用隔离的测试域名与有效证书，不能调整商业域名，不用忽略证书错误来冒充真实安全验收。

## 7. 准备期间权限和真实资源缺口

- 本任务授权开发、相关测试、Git 新分支 push、隔离公益测试服务准备；不授权提前正式切换。
- 对凭据使用遵守项目及宿主现行规则，消费受限 artifact 而不是复制内容。不能从旧对话密码推断现在可用或自动泄露。
- 测试服务不得在商业宿主上造成无界负载或修改共享防火墙/反向代理/任务配置。若需要新容量、独立真实测试账号、证书或必要认证，先尽安全替代，再明确请求该项资源。
- 最终账号将全部迁入公益，不表示准备阶段可先抢占商业账号。没有独立真实测试资源时，Mock 不能补成公网上游 PASS；如缺资源必须如实停在缺口，不能称已准备完成。
- 公网流量防护可保护服务和安全边界，但不得悄悄改变用户已确认的无访客配额承诺。新的产品级限流/挑战需单独确认。

## 8. 最终交付清单（全部满足才能报完成）

- GitHub 新分支 URL、完整 SHA、已推送核对，工作区无本任务未提交变更；没有合并到商业分支。
- 候选镜像/构建身份、隔离公网测试地址及配置差异，所有证据绑定同一代码身份。
- PB01–PB18 验收映射：命令、脱敏证据路径、结果；功能与性能报告区分真实上游和合成测试。
- 首页和后台桌面/移动截图、实际 Plus/Pro 聊天、图片、研究结果证据。
- 权益冻结和切换/回退演练结果、前后不变量核对，正式动作未执行。
- 已审查秘密不进 Git、管理员鉴权、访客隔离、测试控制口不可公开、任务不双写。
- 商业域名/入口未改，生产权益未冻结、账号未迁移的明确说明及可验证边界。
- 剩余风险和资源缺口清单；任何阻塞项不得写成“全部完成”。
- 后续只待用户批准的正式步骤：确认 T0/精确 SHA → 发布身份固定 → 备份与冻结 → 停旧调度/移交 → 切商业域名入口 → 生产 E2E/监控 → 必要回退。若域名特有行为只能切换后验证，预先列为生产 smoke，不声称切换前已完全证明。

## 9. 恢复与交接

接手入口为同目录 `HANDOFF_PROMPT.md`。实施中原地维护本方案的事实、决定和证据索引；运行日志/截图放项目既有 ignored `work/public-benefit/`。不得用多个 final/v2/copy 文档制造事实分叉。仅在真正达到终点或缺少必要外部资源/授权时最终交还；正常技术困难继续定位、修复、验证。

## 10. 本分支实施记录

2026-10-19：独立 worktree `/Users/Zhuanz/chat-mirror-public-benefit`，分支
`feature/public-benefit`，base `6e37214c25c0b429e7d8a0c1eaadf258d663d247`。
主目录未提交内容未纳入；仅复制用户指定的本方案作为任务基线。

当前为 IMPLEMENTING，PB01–PB18 尚未完成。第6节就是本任务已确认的测试语义；
没有批准新的产品承诺，也不继承旧发布 PASS。

已定位链路：`carpool.sessions` 是商业身份；`entry.issue_on/consume_on/validate_on`
强依赖用户、权益、商业绑定。`routes_internal` 为服务间鉴权边界。
`mirror.entry` 兑换票据，`seats.Pass/SeatBook/BoundBook` 与 `ledger_sync` 校验归属；
`app.py` 的 `research.authorize`、上传筛选、SSE/WS 均消费该归属。
`serviceability` 复用凭据、profile、出口和槽位可用性判断；不复制或打印凭据。
`admission.Sends` 当前默认单席位2并发，公益必须另行配置账号承载，不能继承该限制。
`carpool.app._sweep_once` 有商业结算，公益入口不能启动它。

实现选择：公益访客、持久内容身份、短期容量租约、任务分别存独立 PB 表。
内容身份不随900秒容量回收消失，不复用别人的内容身份；每档最多一个活跃租约。
占容量的是租约而非历史条目。真实业务活动只在任务开始/终态更新；列表、浏览、
心跳均不续期。所有写操作沿用 Db 的 BEGIN IMMEDIATE；临界点使用 clock.frozen。
测试先运行 RED，主 Agent 再实现；不使用子 Agent。

远端只读核查：生产和现有 staging 镜像不同，staging 正在运行其他候选，只有一个
Plus 账号，无 Pro。不得覆盖该 staging；独占 Plus/Pro 测试资源待用户确认。
没有变更生产服务、路由、客户权益、账号或调度。

2026-10-19 实施进度（尚未就绪）：
- 用户在本任务明确允许使用 OVH 商业版现有全部账号进行验收，沿用现有使用方式；
  此授权仅解决测试资源，不表示允许域名切换、账号迁移或重复恢复调度。
- 只读盘点8 Plus、1 Pro、5 Free；抽样Plus/Pro现有镜像探针signed_in=true，
  与旧健康表session_dead矛盾。尚无本候选真实聊天/图片/研究结果，不记PB01/PB10 PASS。
- 已提交独立SQLite访客/持久归属/容量租约/任务/一次性票据，以及独立HTTP装配；
  不建假用户/订单，不挂商业页面或结算器。账号处理容量暂定4，需性能实测校准。
- 已修复镜像upload资源绕过binding隔离的分支。首轮2个负例真实失败；修复后
  相关447测试通过（18.68秒）。只代表本地合成上游边界，非公网验收。
- 公益规则/HTTP/冻结局部12测试通过（5.01秒）；后续任务准入2测试通过。
  T0只追加冻结账本并保留订单，不代表正式停商业结算/切流已演练。
- UI三方向为ignored work/public-benefit/ui-directions下A/B/C HTML及桌面/手机PNG，
  待用户选择。使用后台有头浏览器；任务实例profile为gnYm0O，已退出。
  JNSFi4是其他任务先启动的实例，保留未动。
- 本地镜像任务生命周期接线进行中：已保护客户端断连后的流读取与Gate资源；
  研究终态、崩溃重建、任务失败回收尚未实现完整，不得称PB08通过。
- 尚缺：生产级公益页面/后台、完整日志接线、双服务集成、账号移交/回退工具、
  TLS隔离公网环境、PB01–PB18完整证据、真实浏览器与性能验收、远端推送。

复跑入口（从独立worktree对应服务目录）：
`PYTHON_DOTENV_DISABLED=1 /Users/Zhuanz/chat-mirror/carpool/.venv/bin/python -m pytest -q tests/test_public_benefit*.py`
镜像用 `/Users/Zhuanz/chat-mirror/mirror-mvp/.venv/bin/python`。
原始局部RED/GREEN输出位于ignored `work/public-benefit/`。正式候选需重新绑定最终SHA。

视觉方向：用户于本任务明确选择 A「薄荷延续」。实现沿用薄荷/暖白色值、双档容量卡片、
原生表单和移动单列布局；不是最终视觉验收。HTML/CSS均为本任务手工创建，无外部图像素材。

公益后台首批：独立 `/admin/login`、`/admin`、账号状态维护和退出；复用管理员验证、
会话、CSRF token及账号审计。维护采用revision乐观锁，不加载商业app数据库。
新增真实RED（登录入口404）后实现，公益局部14测试通过（4.64秒）。后台尚需健康、
诊断及桌面/手机实测，不能据此记PB15/PB17整体通过。

日志接线：发现缺少`/internal/log`会卡住镜像共享outbox，进而阻止任务终态递送。
已复用现有durable telemetry接收器/TraceMiddleware，公益仅启动日志writer，不启动
商业console.batch或rollup调度。日志与业务SQLite分库存储；当前环境由独立日志路径
区分。日志存储及公益HTTP/后台相关14测试通过（1.73秒），真实公网性能尚未验证。

本地实际页面验收：后台有头Chrome验证首页和管理员登录，桌面1280×950、手机390×844，
键盘Tab可达进入按钮、无横向溢出、无pageerror。截图为`home-{desktop,mobile}.png`、
`admin-{desktop,mobile}.png`。首轮键盘脚本漏算品牌链接，已修正；随后实测发现
no-referrer让表单Origin变null导致403，改same-origin后实际登录通过。
记录`ui-browser-first.txt`、`ui-browser-http-failure.txt`和`ui-browser.txt`。
这是localhost HTTP合成账号UI验证，不是TLS或上游真实功能验收。

上传流终态：异常中断此前可能误报completed；现仅正常读完才完成，错误HTTP记failed，
未知上游状态继续保留待恢复。6项镜像公益测试通过；持久任务恢复仍未完成。

独立运行入口现要求显式环境标记，防止沿用商业CARPOOL_DB后自动迁移。
先在空目录运行（以下地址均为需替换的例子）：
```
python -m carpool.public_environment --state-root /srv/chatshare-public/state \
  --public-origin https://public.example --mirror-origin https://mirror.example
```
将`CARPOOL_PUBLIC_STATE_DIR`设为该目录，`CARPOOL_DB`设为其中`public.sqlite3`；
再使用`uvicorn carpool.public_web:application --factory`。已存在非空未标记目录、
数据库路径或origin不一致均拒绝。该命令不复制客户、账号或凭据。
环境防误用和HTTP边界3项测试通过（0.39秒）；正式部署尚未执行。
本轮所有任务自建后台浏览器及localhost服务已退出，进程核查无残留。

完整回归（代码身份b895b352c1062b3307e1fc4166307d2701d25819）：carpool 1014通过、
1 warning（67.47秒）；mirror 1162通过（77.72秒）。对应`carpool-full.txt`、
`mirror-full-current.txt`。后续研究恢复改动需另跑受影响检查，不将这两次结果冒充最终候选。

研究恢复首批：从可信上游完整创建帧识别研究，而不是匹配用户正文中的connector名字；
即使发送前被归为chat，发现研究后也不因[DONE]标完成。持久任务引用与内容owner核对、
不可替换；镜像沿用持久research provenance，定期只读原会话，只有匹配工具的完整报告
才提交completed。不重放、取消或重启上游工作。17项公益站测试及22项镜像研究/公益
测试通过。仍缺无创建帧的崩溃、普通聊天未知状态、上传未知状态、研究停止终态的恢复，
以及真实上游恢复验证；PB08仍未通过。记录`research-*-{red,green}.txt`。

冻结操作工具（只在合成库演练，未读取/冻结真实客户权益）：
```
python -m carpool.public_freeze_cli preview --source /path/to/source.sqlite --t0 UTC_UNIX_SECONDS
python -m carpool.public_freeze_cli snapshot-freeze --source /path/to/source.sqlite \
  --directory /dedicated/freeze-batch --batch BATCH_ID --t0 UTC_UNIX_SECONDS
```
源连接强制只读；SQLite backup复制到专用0700目录、0600快照，迁移/冻结仅发生在副本；
发布快照前做WAL收拢、fsync，重跑核对source/batch/T0与完整性、外键。输出仅数量、
总剩余时长、T0和摘要，不输出用户行。快照含私有数据，必须留在授权宿主，不上传Git。
合成付费权益和幂等/边界/事务失败相关2测试通过（0.59秒），CLI preview已在本任务
合成UI库实际运行。正式T0前仍需停商业准入/结算并核对在途任务，本工具不执行这些动作，
也不代表账号移交/回退已完成。证据`freeze-cli-{red,green}.txt`。

隔离公网基础设施（尚非可切换候选）：
- 新测试DNS记录仅为`pb-acceptance`、`pb-chat`、`pb-runner`及后两者通配子域，
  都在chatshare.tv区域、DNS-only指向OVH；未修改商业现有记录。ID清单位于ignored
  `work/public-benefit/test-dns-records.json`，供仅针对本任务记录的后续清理使用。
- 独立有效证书在OVH`/home/ubuntu/chatshare-public-benefit/tls/config/`，只涵盖上述
  测试域；DNS01消费宿主既有受限token，临时INI已删除，没有改变商业证书。
- 空号池站点`https://pb-acceptance.chatshare.tv:18443`、镜像`https://pb-chat.chatshare.tv:18443`。
  独立nginx容器`chatshare-public-ingress`监听18443，阻止外部internal接口；没有编辑
  商业反代或防火墙。site/mirror仅发布到loopback60422/60421。
- Runtime目录`/home/ubuntu/chatshare-public-benefit/runtime`；独立secrets、site-state、
  mirror-state、Compose网络；没有导入客户或上游账号，沒有启动生产恢复/结算任务。
- 构建代码SHA `4897c7c8dd4b3c48bed14b30cda54d5a3a03d557`；site image ID
  `sha256:d13747a3c330ae9dba9d5a25e73154fa0f956676ee97450bbb3315ad0ec6d8e4`；mirror
  `sha256:96daff796130b3669c8cf8db17c58169cff8e6d38fe68584010c590a6324848a`。
  均核对revision label；这些是开发检查点构建，后续代码变更须重新构建/验证。
- 本地Docker没有compose子命令插件，使用已安装`docker-compose ... config --quiet`
  校验成功；OVH使用`docker compose`。启动与构建原始证据在`isolated-start.txt`、
  `site-build.txt`、`mirror-build.txt`。Python HTTPS探针证书校验成功、200、Secure Cookie。
- 完整mirror回归在研究恢复提交后为1164通过（77.47秒），记录`mirror-recovery-full.txt`。

公网第一轮真实进入失败（保留失败，不计PB01通过）：浏览器明确报CSP form-action，
停留公益站，没有到达镜像；服务端无上游请求。原`form-action 'self'`拦截303跨域跳转，
现仅额外允许配置的mirror_origin，同源POST校验仍保留；相关3测试通过（0.57秒）。
待按新SHA重建部署后重新验证。证据`public-plus-first.txt`、`cross-origin-red.txt`、
`csp-{red,green}.txt`。此前空池TLS浏览器检查通过：Secure/HttpOnly/Lax身份Cookie，
刷新稳定、两个context不同、商业路由404、外部internal404、匿名admin401。
截图`public-home-{desktop,mobile}.png`，结果`public-tls-browser.txt`。

按用户账号测试授权，已通过同宿主受信程序在内存中选取1 Plus、1 Pro的账号/出口/
profile/凭据及slot快照供独立测试库消费；未输出凭据、未复制任何客户/订单/商业历史行，
未修改源账号归属、状态、调度或生产凭据。候选中没有商业账号恢复worker。测试代码为
ignored `seed_authorized_test_accounts.py`，远端目标仍为专用public.sqlite3。

2026-10-20：候选修复重建到`6e73143befb2bad2ceafb52ca9dd7827bb8fa74c`，已推送。
site `sha256:65e6ba58f74c5de6f04520d711eefc7066cf18505a382430d567b760f8dfce4b`；
mirror `sha256:d84ae0f22793cc45377132def48aa304e83cd6dd5fcebfc6e49dd7b4dd84607a`。
跨域跳转恢复后，真实镜像页面出现nginx502；只读日志白名单确认2次
`upstream sent too big header`。独立入口补仓库既有32k响应头buffer，nginx -t成功，
仅reload `chatshare-public-ingress`。未修改商业nginx。模板已纳入deploy/public-benefit。
另有response.decode_failed待继续定位；当前仍无真实聊天回复，不能记PB01/PB10通过。


2026-10-20 本机空间恢复：按用户明确授权，使用uv自带cache clean清理17.5GiB
可再生缓存，删除未挂载、未打开的263MiB临时Chrome安装包；内置盘实测可用约19GiB。
保留正在使用的/tmp/chatshare-user-profile及所有原验收证据。外置机械盘专用目录
`/Volumes/FREE_STOCKDB_DATA/chatshare-public-benefit/`，未改外盘既有金融数据。
本任务后续命令先source ignored `work/public-benefit/external-env.sh`，TMPDIR、uv/pip/npm
缓存写外盘（挂载缺失即报错）；源码、Git、生产数据不搬迁。已实际运行后台有头浏览器，
其profile在外盘；pytest rewrite套件27通过（0.02秒），basetemp指向外盘。
公网续跑仍出现WS/CSP错误，未取得实际回复，不计PB01/PB10通过。诊断日志URL已脱敏。

公网WS端口缺失已用合成URL复现RED：`ws.chatgpt.com`不在URL规则内，随后裸hostname
规则吞掉子域但不保留18443。补入精确WS主机的URL匹配，未放宽CSP或改变hostname比较。
rewrite与WebSocket传输相关用例通过（数量见`ws-port-green.txt`），待候选重建后的真实验证。
另一次浏览器探针发现实际contenteditable没有prompt-textarea id；选择器必须依据当前DOM，
不能把等待旧id超时当成上游任务超时。公网真实回复仍未证实。

隔离候选已重建到`0e8763688800ddab70c0fd0e56d5c534aeb5c3d8`并推送。
site image `sha256:b180e2b9deabe01cb1babbd7653903e7131c372b3f8901ecf560758efc46782d`；
mirror image `sha256:4331df93ef7c74d4e14cbe68174f6e942d1397d18c5c809a34de99af0f03ab7e`。
真实公网Plus浏览器成功：填入测试提示、点击实际Send按钮，页面出现精确回复PB_PLUS_OK；
服务器核对1项chat completed、1项content归属。无忽略TLS；WS实测18443。
证据`public-send-button.txt`；此前错误选择器/Enter发送失败保留在原日志中。
尚未据此通过PB01（缺Pro）或PB10（缺完整图片/研究/停止/重连等）。

Pro真实公网浏览器也取得精确PB_PRO_OK回复（`public-pro.txt`），服务端后续只读统计
3项chat completed（Plus、Pro和未附图的测试消息），无running任务；不输出客户行。
图片首轮错误选取隐藏input，实际没有上传，助手明确说未收到图片；保留失败，不记通过。
已查仓库`carpool/tools/walklib.py:attach`：上传编排必须经菜单和真实file chooser事件。
正在适配其CDP/Accessibility路径至后台有头测试，绝不沿用旧函数的activate_tab。
外置盘一次Chrome启动超时，活动profile改用已腾出空间的SSD专用ignored目录；
通过`TMPDIR="$PB_BROWSER_TMPDIR" node ...`运行。其余pytest临时目录、缓存和大文件
仍使用外置盘专用目录，不改全局TMPDIR，不移动用户资料。已清理5个关闭的本任务外盘profile。

诊断候选`5eef718f4dbc711004e0c4a0e3e50bab01d807ff`上，真实菜单file chooser上传PNG，
经upload_reservations、files、process_upload_stream后发送，实际识别出蓝色圆形与黄色矩形，
提示词未含答案。截图`public-vision-main.png`裁掉上游身份侧栏，结果`vision-result.json`。
首轮claim_and_finish路径502仍待复现定位，不能用此次process_upload_stream成功覆盖失败。
本轮仅增加解码错误类型/codec诊断，不记录响应正文；相关11测试通过（19.05秒）。
镜像构建身份在`decode-candidate-build.txt`；全套最终证据仍未齐，状态IMPLEMENTING。

上传认领边界补充：claim_and_finish的流式合成回归RED为1失败/1通过，公益预留任务计数
回归RED失败；修复仅对该准确路由族的POST成功event-stream选流式codec，沿用逐帧凭据
过滤，并对预留与认领过程建立公益任务。共享处理路径/所有权相关420测试通过（87.39秒），
证据`upload-finish-green.txt`。临时文件在机械盘，耗时不能和此前SSD测试直接作性能对比。
真实重复认领仍需按新候选复验；此前JSONDecodeError与正常上传成功均保留。

候选`56550f0ebd9a5d59fcf0956805adccf41848fa81`已推送并隔离部署，构建身份见
`upload-finish-build.txt`。正常图片上传与实际识别再次成功（`public-vision-fixed.png`）。
两个真实匿名访客共享同一Plus账号（专用库只读统计：1账号、2租约）；B初始无历史，
A的对话本人200/B403，B的对话本人200/A403，A文件simple本人200/B403。
证据`public-isolation.json`仅保存状态与计数，不保存对话/文件ID。研究、签名下载、
完整双向文件路径等仍未齐，不能据此宣称PB05全部通过。

沙箱origin校验真实故障修复：上游F6模块用hostname比较含端口的常量，并拒绝所有显式
端口，导致18443隔离TLS上的研究面板报初始化配置缺失。先提交RED，再仅对绑定沙箱
常量的准确validator结构改写配置端口及host比较；保留TLS、userinfo与域名边界拒绝。
`tests/test_rewrite.py tests/test_upstream.py` 37通过（0.35秒）。候选
`f47fff588db0e28a77905870321006e5e3b2ee27`已推送并隔离部署，身份见`sandbox-port-build.txt`。
真实既有研究报告重新加载成功：11963字符，完整比较表、代码、性能说明和结尾三个
Python官方文档来源；页面显示完成1分钟、3引用、22搜索。截图位于外盘专用artifacts目录
`public-research-main.png`，脱敏结果`public-research-result.json`。不以该单样本作为研究性能基线。
同Pro第二匿名访客对本人可200的研究get_state和对话均403，证据`public-research-isolation.json`。
PB05/PB10仍缺其余路径，不整体计PASS。

重新准入复验发现失效席位误跳商业/dashboard形成404。RED已复现，公益模式改回匿名首页，
商业模式仍dashboard；`tests/test_nobody.py tests/test_rewrite.py` 63通过（10.75秒），
证据`expired-entry-red.txt`/`expired-entry-green.txt`。该修复尚待下一候选公网验证。

多标签首访修复：GET首页不再设置匿名Cookie，点击一次进入时由浏览器Web Locks串行调用
同源POST /identity（HttpOnly身份只存Cookie）；避免较慢首页覆盖已开始使用的另一标签身份。
定向RED 2失败/1通过，公益相关19测试通过（36.34秒）；候选
`3406f2c3d192d5639a999c4694fe80594eed1782`已推送部署。公网两个全新标签同时进入Plus，
仅1个Secure/HttpOnly身份Cookie、同一租约，两边均显示继续使用；已主动释放该测试席位并
关闭新context。证据`public-multitab.json`、`multitab-build.txt`。未登录镜像跳回公益首页
实测通过；移动390px无横向溢出，外盘截图`public-mobile-home.png`已目检。

公益后台增加匿名会话/任务分组与实时可分配布尔摘要，限制100条，不传递访客token/hash、
租约访问标识或凭据；账号健康旧记录仍单独标时间，不能冒充实际观测。定向RED/GREEN完成，
1测试通过（9.52秒）。接近30天的有效公益凭证增加续签，必须已通过服务端租约授权；
不更新业务活动、不放行过期/伪造Cookie或错误身份，413相关测试通过（95.18秒）。
这些后续改动尚待下一候选部署/公网验证。

普通聊天恢复：可信SSE助手消息引用绑定访客所属对话，写入新message_id列；只读恢复器
仅在同对话、同message_id、assistant角色、finished_successfully且end_turn=true时结算。
不拿其他轮次或用户消息作终态。镜像相关12测试通过（25秒），站点相关16测试通过
（19.60秒）。候选`b8587131cf25a3f7e8442da93bd9d3565b7dc2cd`已推送部署，身份见
`chat-recovery-build.txt`。此前真实Stop点击后任务短暂仍running，后续已由流排空正常
收敛到completed；未证明Stop真的取消上游生成，不能把此行为记作停止验收PASS。
没有可信消息引用的崩溃、上传未知状态等仍待解决，PB08未通过。

权益恢复演练增加明确resumed_at，把冻结剩余秒数加到恢复时刻；拒绝T0/恢复时刻漂移和
权益/订单关联变化，重复执行不重复补时，故障注入事务回滚。只提供临时副本演练命令，
不向源库写入、不替换源库、不确定真实客户恢复日：
`python -m carpool.public_freeze_cli rehearse-restore --source /isolated/frozen-directory --resumed-at <UTC秒>`。
`--source`必须是snapshot-freeze生成的目录，不能指向生产数据库文件；临时副本自动清理。
冻结/恢复/CLI相关4测试通过（14.18秒），源冻结文件SHA前后相同，完整性及外键检查通过。
完整账号移交/切流回退仍未演练，PB13/PB14不据此整体通过。

真实旧会话在候选重启后刷新、续聊取得精确PB_RESUME_OK，URL仍是原对话，证据
`public-resume.json`。后台桌面/移动截图使用独立合成数据，位于外盘artifacts下
`admin-desktop-synthetic.png`/`admin-mobile-synthetic.png`；手机无横向溢出，输入和
选择控件实测高度44/46px。合成服务和该context已关闭，未使用真实客户数据。

整池调度互斥原语已做真实双进程与exec继承/进程崩溃测试，3通过（11.61秒）。
将来的商业/公益前台服务须以同一主机共享文件为锁，从入口包装前台命令：
`python -m carpool.public_pool_guard --lock /pool-authority/scheduler.lock --owner public -- uvicorn carpool.public_web:application --factory`。
商业侧owner使用commercial。已有持锁服务时新服务退出75；不删锁文件，不自动抢锁，
拒绝符号链接。锁跨exec持有，服务进程退出后方可接管。两容器必须挂载同一宿主目录，
禁止各自overlay里创建同名文件。**未通过包装器运行的旧服务不受锁约束**，首次接管仍须
先停旧调度并核验进程/外部worker，不能拿本地互斥测试冒充完成了生产切换。当前生产和
公网候选均未启用该包装器、未启第二套账号调度；完整隔离移交/回退工具仍待集成。

用户2026-10-20已明确排除极端故障：上游已接收、任何可信对话/任务编号返回前进程崩溃，
本次直接不处理，发生后另议。已同步第6节PB08唯一排除；不新增“待核验”管理流程，
不实现假终态或超时释放，不扩大为排除正常断连、已编号恢复或上传生命周期。

本轮最终站点公益/调度保护回归25通过（89.32秒），冻结manifest摘要追加防篡改回归
2通过（16.44秒）。候选`4df4d163286ae703cf72d22fc843880474b252ed`已推送并隔离重建，
镜像身份见`current-candidate-build.txt`。独立公网TLS探针200/校验0仅证明入口，不能
替代该SHA上的完整浏览器复验。本轮浏览器PID74340及其profile已关闭/清理，精确核对
无任务profile进程残留；用户浏览器未动。商业容器只读身份见`commercial-runtime-readonly.txt`，
carpool/mirror-mvp启动时间仍为2026-10-19 09:21 UTC，未由本任务重启。

本地性能对照：baseline 3406f2c3，candidate 4df4d163；真实SQLite、ASGI、并发4，
capacity与repeat-entry各120样本，无真实上游调用，日志启用。机械盘测试保留失败：
capacity p95 2304.635→3336.059ms，candidate最大18571.179ms；repeat-entry p95
3091.472→2662.615ms。首个与回归同时运行的pilot明确排除，未用它作比较。
改为同机SSD活动数据库做诊断对照后，capacity p50 3.230→3.202ms、p95 4.351→4.852ms；
repeat-entry p50 3.626→3.612ms、p95 6.308→5.640ms，均0错误，进程CPU 0.449→0.444秒。
原始输出perf-before/after.log与perf-ssd-before/after.log均保留；摘要同名json。
这证明本地机械盘fsync路径的影响，不能用来声称公网性能已验收；PB18仍未完成。
后续活动SQLite测试目录使用ignored SSD db-tmp（PB_DB_TMPDIR），大缓存、Git归档、
截图和批量产物继续外盘；不能为腾空间把用户数据或生产数据库搬到机械盘。

回收后重入账号漂移已复现RED：两个同档账号时原入口按最空闲分配，导致原历史暂不可见。
现默认重获该访客同档最近租约的原账号，原账号无容量/不可用时明确提示，只有显式
“另开新对话”才按可用容量分配；已有有效租约仍幂等复用，原内容归属不迁移。
站点HTTP/租约/任务相关17通过（1.37秒），证据reentry-red.txt、reentry-green.txt。
合成数据桌面1440与手机390后台有头截图reentry-desktop/mobile.png已目检，无横向溢出，
按钮54.5px且键盘焦点可见，证据reentry-ui.txt。浏览器与预览服务已关闭。
本批尚未公网复验；跨多个历史账号的全部历史入口仍需核对，PB09不整体标PASS。

账号移交准备工具增加同主机冻结快照→空公益库复制，保留账号身份/profile/凭据版本与
出口绑定，清空副本客户独享关联与备注；客户、订单、商业历史、旧队列均不复制。
存在未完成号池任务则拒绝；复制事务中故障完整回滚，同快照重试不覆盖公益新内容。
`tests/test_public_pool_transfer.py tests/test_public_benefit_freeze_cli.py tests/test_public_pool_guard.py`
9通过（0.86秒），证据pool-transfer-red/green.txt。仅合成数据库演练，未迁生产账号；
正式独立worker接线、完整移交/回退部署演练尚未完成，PB14仍未通过。

重入修复候选已隔离部署：c3eac80d6e8cb618c00a638866b36cfb6d118f33，镜像身份见
reentry-build.txt；真实匿名首页与Plus编辑器可用。停止探针保留两次失败：错误Send
选择器超时（live-stop-selector-failure.txt）和等待不存在的assistant DOM属性超时。
立即Stop仅证明页面停收，未证明上游取消；后者继续核对实际DOM，不记PASS。

真实停止根因确认：发送期间点击Stop，浏览器发POST /backend-api/stop_conversation，但
候选返回403，正文从第2条继续生成完整100条；证据stop-403.json，不能将该旧路径计PASS。
新增精确停止路由与前置归属校验：仅POST、无query、必须真实owned conversation_id；
缺失/空/伪造local ID/他人ID拒绝且不初始化上游worker。定向RED复现403，相关66测试
通过（0.17秒），证据stop-red/green.txt；真实取消效果待下一候选复验。

停止修复候选a23e080fe47befad8ccb8f4d423c6e1ec6432562已推送并隔离部署，镜像身份见
stop-build.txt。真实生成过程中Stop返回200，实际body含conversation_id/exclude_async_types。
目标100条回答在点击时38条、收敛62条，刷新仍62条且Stop消失，证明实际取消而非仅隐藏UI。
stop-public-verification.txt保留结果与随后读取终态的相对URL脚本错误，后者不记通过；
服务器只读任务统计全部completed、无running，尚需补读具体消息终态。

独立公益worker入口已接现有三路slot worker，配置必须0600、库路径匹配公益marker；
只在显式cutover profile启用。验收副本仍不启动worker。新增子进程/多进程持锁传递，
真实父进程崩溃、spawn子任务存活及退出后的回退锁接管，连同既有worker回归17通过
（0.70秒），证据public-worker-green.txt。site/worker镜像schema上限纠正为当前25；
旧上限23/19不能描述本分支迁移。部署overlay未用于生产，Linux容器演练仍待执行。

停止终态补读成功：同一上游对话200，助手消息finished_successfully/end_turn=true，仍62条，
没有Stop按钮；截图stop-fixed.png已目检（第62条半句截断），stop-terminal.txt记录结果。
测试匿名席位已主动释放、浏览器已关闭。脚本相对URL和标题大小写两次失败独立保留，
修正后仅重读同一对话，没有重复生成。此证据属于a23e080f候选。

4eddc651ee1031de9a3fde3c30f245ffffdb0da0的真实Linux worker镜像构建完成：
sha256:c5d8e1d454330cbf026beb933f3c90558b2ec0cf12af3f4bad0639db21482b34。
无网络、无生产挂载的容器内冻结/恢复/移交/锁/配置测试14通过（1.97秒）。两个独立
容器共享临时锁：商业持锁时公益退出75，停止旧容器后公益接管成功；所有演练容器删除，
源生产worker未启动/停止/重配。证据worker-linux-drill.txt；仍非完整流量切换演练。

补获二进制上传生命周期缺口：/__upload实际传输绕过了普通任务分类。真实处理路径RED
证明上传时无任务；现先验证签名资源归属，再准入upload任务，随后才读客户端请求体并
传字节，上游接受/拒绝或传输异常后结算；后续异步处理请求仍独立计任务。相关395测试
通过（8.80秒），证据blob-task-red/green.txt。进程强制退出的已编号处理恢复仍待补证。

旧对话URL增加原账号重入：镜像席位失效或当前号不拥有该对话时，仅将安全格式的对话ID
交回公益首页；首页按当前匿名身份查持久归属，只有本人显示“继续原对话”。POST重入
必须同源，当前不同账号若有任务则拒绝，无任务时在同事务释放并重获原账号；原号满员
事务回滚，当前席位不丢失。镜像最终跳转仅允许本地/c/路径且再次核对归属，无开放重定向。
站点相关16通过（1.34秒），镜像相关60通过（11.75秒）；证据resume-link-green.txt、
resume-mirror-green.txt。初次镜像测试夹具缺必要Settings字段已修正并重跑真实RED，
保留resume-mirror-red.txt与resume-mirror-red-fixed.txt。跨账号公网复验仍待完成。

候选已更新至1f54e267186d03e65ef6fffe5e39b0bdff3126c2；site镜像
sha256:ce36dde96460243e8a733aae12d78bf5ce5461f56f71e286e9b0b3cb2ba29279，mirror镜像
sha256:0bbdc4fc823dbb707caa390b1aa99cb83d28631f9bdae8140876f7dc61a0b7e5。
仅替换公益候选，构建证据resume-upload-build.txt。更新前任务均completed、无running。

新增跨模块协议回归tests/test_public_recovery_protocol.py，需同时安装V3两个服务依赖。
在carpool目录用既有carpool解释器执行该文件及test_public_benefit_tasks.py、
test_public_benefit.py，15通过（2.09秒），证据recovery-protocol-green.txt。
真实uvicorn HTTP、SQLite、镜像LedgerSync落盘和重建、任务引用重放及reconcile_once贯通；
仅外部上游history reader用合成响应。未终态及其他轮次完成不释放；准确终态后899秒
保留、900秒回收、901秒不重复回收。不是完整公网故障注入，也未覆盖上传崩溃恢复。

公网性能对照保留失败：a23e080f与1f54e267各发Plus/Pro短提示一次，串行有头后台浏览器。
Plus均实际回复；发送至完整短回答14977.73→16207.32ms，首次流字节10338.11→11113.94ms，
协议字节不是首字；可见前缀14976.43→16207.17ms。Pro两轮均等待页面预期回复20秒超时，
尚未定位，不计PASS。结果perf-public-before/after.json及txt，浏览器finally关闭。
此前SSE finished等待探针失败单独保留perf-public-stream-wait-failure.txt。
OVH loopback容量接口80样本/并发4/日志开启，p50 27.530→50.720ms，p95
39.548→65.301ms，0错误。两轮均与少量浏览器流量重叠，候选刚重启，且宿主共享；
尚不能将差异归因代码或上游，PB18未通过。docker stats仅瞬时采样而非峰值，原始证据
perf-capacity-before/after.txt。仍缺长流、研究和日志开销完整对照。

只读调度核查发现生产还有chatshare-onboarding-sync.timer/service外部观测写链路；
正式切换预检必须纳入，不能只停旧slot worker。backup/edge-maintenance与其他任务staging
不属于本任务停机范围。证据scheduler-readonly.txt；本任务未停止或重配这些服务。

Pro等待失败定位为探针误选旧main：客户端保留旧首页与新对话两个main，原
querySelector只看旧区域。修正为包含本次提示的对话区域后，真实PB_PERF_OK回复可见，
截图pro-diagnostic.png已目检，pro-diagnose-fixed.txt记录200、无Stop、无重试提示。
原超时与诊断strict locator失败均保留，不倒填成功耗时。手机原对话链接重入首次等待
编辑器超时保留resume-public.txt；后续取得同URL续聊，初读历史早于页面加载返回false，
再以只读脚本等待完整内容：原PB_PERF_OK与PB_REENTRY_OK均在历史API和页面可见，
另一匿名访客POST重入403，席位主动释放。resume-readonly.txt与外盘
resume-public-history.png证明该事实；截图目检390px无溢出。未借此声称跨两个真实上游
账号的切回已测。基于c52c82bb代码的完整镜像1179通过（77.85秒），站点公益37通过
（3.93秒），证据mirror-current-full.txt/site-public-current.txt。

上传恢复补持久文件引用表（migration26）：process_upload_stream与claim_and_finish
已过归属检查的文件引用在调用上游前进入持久outbox，站点复验归属并固定文件集合；
重建恢复器只读准确文件元数据，所有文件id匹配、归属有效且state=ready才结算。
未知/processing/404/错误身份不当作完成，不重发上传、不删除文件。真实已完成图片
元数据两项观察到ready（file-state-readonly.txt），但真实处理中状态和崩溃注入尚未验证，
不能以完成样本证明全部上传异常终态。二进制搬运崩溃、未知上游错误状态仍是PB08缺口。
站点公益39通过（4.43秒），镜像相关441通过（8.27秒），两条实际处理路由引用顺序
另3通过，证据upload-recovery-site-green.txt、upload-recovery-mirror-green.txt、
upload-recovery-route.txt。原RED独立提交7be7da66；公网尚未运行本批改动。

候选b4595b8331e6840c4a25d5278f1aadded1abc70a已隔离部署，镜像身份见
upload-recovery-build.txt。真实菜单上传与图片识别成功，提示不含颜色/形状答案；
截图upload-current.png。菜单现用按钮“Add photos & files Upload from computer”，
旧文本点击未触发chooser，两个失败分别保留upload-current.txt/upload-current-cdp.txt。

PB05真实发现最终签名下载漏洞：文件metadata/simple/download入口本人200、B403，
但返回的/backend-api/estuary/content?id=...签名链接本人和B均200，2510字节。
证据upload-current-isolation.json；仅本任务合成图形，不涉及客户文件。签名只证明
上游存储访问权，不是匿名访客归属。新增真实RED提交627e0608，补精确路由id提取，
拒绝缺失/重复/非法id，在worker初始化前验证归属；GET/HEAD共享同一检查。
相关435通过（8.20秒），signed-download-green-fixed.txt。首轮缺re导入失败保留
signed-download-green.txt。必须重建候选并复验同一签名链接，未复验前PB05不通过。

账号回退副本准备新增public_pool_return：来源必须是已验证冻结批次及其公益移交库，
拒绝未排空任务与账号清单变化。以冻结商业库生成新副本，只合并公益期号池、profile、
出口与现存凭据，保留商业客户分配/备注/用途，撤销旧凭据不复活；匿名内容留公益库。
输出独立0600文件及摘要回执，不改任何源库、不启动调度、不恢复权益。相同输入幂等，
源变化/输出变动拒绝覆盖。合成freeze/transfer/return相关8通过（1.09秒），
pool-return-red.txt/pool-return-green.txt。尚非整套业务切流回退演练，PB14仍有缺口。

签名下载修复候选411077997467dc7bf69a7433188cbf61fcde7245已部署：site
sha256:a597aa6f722fb2a294ea58ade0b145f3cfe0e758410e7f1e4243d290e44a5166，mirror
sha256:6fd6fdfc15d2b0aa4af49aa7252972755bbb3948e9c88e146edc1c565d8c62d0。
对之前实际泄露的同一签名链接重新请求，本人200/2510字节、另一匿名访客403；
signed-download-public-fixed.json，两个测试席位释放、浏览器关闭。其他PB05路径仍须补齐。

53badc1d2bf1c63298756fd30bb619dc6b0bf451 worker构建
sha256:36755bef3cf68fd503069845784035ff7d2f7a5942e592a589669fbf1874552c；
真实Linux容器（network none、无生产挂载）freeze/return/transfer/guard/worker16项通过
（2.68秒），两个独立容器互斥、旧退出后新接管成功，演练容器删除。证据
worker-return-linux.txt；没有启动任何真实账号调度。公网站点仍为41107799。

修复后自动化真实上传回归upload-fixed.txt：预留、files、process_upload_stream均200，
提示不含答案而实际识别蓝圆/黄矩形；metadata/simple/download本人200、B403，最终签名
本人200/2510字节、B403。截图upload-current.png绑定41107799（覆盖前一候选同名截图）。
完整镜像1183通过（79.02秒），mirror-signed-full.txt。

为定位公网容量单轮差异，OVH无网络独立临时容器按相同1CPU/768MiB、合成账号/真实SQLite、
相同ASGI脚本、日志开启，交替baseline/candidate顺序执行固定3轮，每轮每端点120样本、
并发4。a23e080f容量p95为52.993/57.732/61.861ms，41107799为56.435/56.270/61.178ms；
repeat-entry基线62.750/57.078/53.658ms，候选56.294/54.266/61.875ms。全部零错误，
CPU总秒基线1.992/2.446/2.271，候选1.917/2.219/2.423；maxRSS约72MiB（Linux KiB）。
数据保留perf-ovh-controlled.txt，未挑最佳轮次；没有重复出39.5→65.3ms的单轮差距。
仅支持合成容量/准入未见稳定明显退化，不是公网长流、研究或日志开销验收。

反向文件隔离已完成：B新上传图片，simple/download/最终签名链接本人200、A403，
签名内容2510字节；file-bidirectional.json及file-bidirectional-refreshed.txt。首轮因
测试观测过期入口无按钮而超时保留file-bidirectional.txt，只读刷新真实slot快照后继续，
没有启动新账号同步器。匿名席位与浏览器已清理。

现候选原研究报告get_state与PDF导出本人200、B403；导出不是空200：返回encoded_data，
严格base64解码得到82752字节PDF，7页、11908字符、官方Python来源。pdfinfo/pdftotext
验证可读，首页PNG目检；证据research-export-detail.txt/research-export-pdf.json，外盘
artifacts/research-export.pdf。无需重新生成研究或消耗新研究任务；新研究启动/停止尚待补齐。

日志开销对照：41107799同OVH独立无网络合成容器、1CPU/768MiB，每模式每端点120样本、
并发4、两轮反转顺序。仅测试脚本删除TraceMiddleware作off参考，不改候选/生产配置。
日志off容量p95 2.800/4.219ms，on为63.500/63.783ms；repeat-entry off4.298/4.339ms，
on69.461/59.433ms，均零错误。CPU off0.280/0.288秒、on1.071/0.776秒，内存增加约4MiB。
当前DurableWriter每次submit要求FULL同步落盘，开销没有藏在上游耗时中；没有据此关闭
持久日志或改变丢失承诺。perf-logging-controlled.txt保留全部结果；聊天长流仍缺对应测量。

全合成Docker部署演练通过：实际商业服务/login200→停止源服务→T0冻结1份权益/
移交1个合成账号→实际公益服务/capacity200、/login404→写匿名内容和新版合成凭据→
停止公益服务注入nginx504→生成商业回退副本/合成恢复时刻补回剩余2591998秒→
实际商业服务/login200、/capacity404。原商业历史保留、公益新历史保留在独立库，
新版凭据保留。internal网络、无生产挂载/宿主端口/真实上游调用，所有容器与网络清理。
证据cutover-deployment-drill-timeouts.txt；前两轮缺at参数、代理默认超时超过探针的失败
保留。部署操作脚本整理为deploy/public-benefit/rehearse.py，要求明确已构建镜像身份。
镜像为53badc1d worker；真实Chrome/profile和外部timer接管、正式域名仍不由此证明。

可重跑rehearse.py操作入口实跑通过，输出rehearse-operator.txt；真实nginx配置验证使用
该演练自身的-c /drill/nginx.conf，所有演练容器清理。该脚本没有生产目标参数，源库由
合成fixtures在随机临时目录创建，不接受生产state挂载。

PB11发现并修复明确上游拒绝导致任务泄漏：401/429/500聊天错误响应提前return，绕过
末尾公益任务结算。RED三项失败（05757385）；现在收到明确>=400状态即持久记failed，
再处理错误正文，避免错误解码再次绕过。未知网络超时不冒充已失败，不改变用户排除项。
相关回归结果见rejection-task-green.txt；公网尚待下一候选更新。

最新隔离候选为1d18b0c7f35886627eb6284a4696de664967e488，拒绝响应修复已部署；
site sha256:d32e214af57153e763014812ab382c9415d01792798148deabde18027a5db08b，
mirror sha256:21eb1c7ab6c6874db2cfa9d52aa4870b111ee626e42ba9eb33110eac7d751445。
rejection-task-build.txt保留身份，相关45项通过；没有改商业入口或生产调度。

PB08协议测试进一步增强为独立子进程落盘后os._exit(23)，无finally、未送HTTP；
重建真实站点socket与镜像outbox后重放claim/observe，准确终态与其他轮次区分，
实际sweep验证899/900/901秒。3项通过（1.68秒），recovery-process-crash.txt。
上游history仍为合成响应，不冒充公网进程重启验收。真实长回复探针chat-crash.txt
因等待main li超时，尚未执行docker restart；只读核对该任务有可信引用且最终completed。
该失败保留，不重复发长回复、不将它记为重启成功。

PB06新发现置顶旁路：新匿名访客普通历史为空，但/backend-api/pins返回账号旧置顶标题。
仅记录结构和数量，不保存标题/正文。RED 44ff6efe覆盖普通/尾斜杠路由、他人/商业条目及
未知结构。公益响应现按嵌套item.id持久归属过滤，未知顶层结构拒绝，响应no-store；
不通过隐藏UI代替权限。21项相关通过（0.09秒），pins-green-corrected.txt；首轮误写测试
文件名导致未运行，保留pins-green.txt。公网需重建后核对标题不再返回，再继续研究验收。

6e67ed4e99dd128250d5e0bb6e5cc238755d8b76已隔离部署，镜像身份pins-build.txt。
同一新匿名身份再次读pins为200/空数组/no-store，页面旧置顶消失；pins-public.json。
完整镜像1190通过（78.08秒），pins-full.txt。实际空号池public_worker入口启动loop的
sync/browser/export三路，commercial竞争锁被拒，停止后锁可再获得；无网络容器自动删除。
worker-loop-smoke.txt绑定53badc1d worker，不冒充真实账号/profile/timer接管。

研究新启动探针前两次fill擦除了输入框中的应用mention，实际只完成普通聊天，不计研究PASS。
保留Deep research mention后真实取得可信tool/session，沙箱显示计划并自动开始；点击
Stop research后UI显示Research stopped，同一工具history widget_state.status=user_stopped，
含research_stopped_at，证据research-stop-public.json、外盘research-stopped.png。
现恢复器新增对这一实测终态的严格判断，匹配持久parent/tool/session/binding；不把
其他任务、运行中、无停止时间或未知状态当取消。48项相关通过（0.12秒），
research-cancel-green.txt；真实站点HTTP/outbox/SQLite/reconcile/sweep的4项通过（2.05秒），
research-cancel-protocol.txt。上游响应合成仅用于集成；真实停止证据独立保留。

取消恢复修复候选deb906bffa07bb328fd7192ec7323f5f9fcea603已部署，精确镜像见
research-cancel-build.txt。更新预检仅允许刚刚实测user_stopped的那一个可信研究引用；
若存在其他running任务即拒绝。重启后恢复器自行把该任务标cancelled，未手工改任务表，
research-cancel-runtime.txt。新研究保留应用mention后真实启动、刷新恢复、计划执行并完成：
report status=finished_successfully/end_turn=true，页面5387字符，仅docs.python.org来源。
research-full-result.json记录发起至观察完成226405ms（含计划等待与采样间隔，非精确耗时）。
新报告get_state/export本人200、B403，导出465013字节真实PDF，5页、提取5715字符；
research-full-isolation.json及外盘research-full-export.pdf。两访客席位和浏览器已释放。
B首次进入因真实slot快照过期无按钮，刷新只读观测后执行，不计该超时为PASS。

隔离公网后台：随机测试管理员仅在公益候选创建，真实登录后桌面/390px移动截图已目检，
匿名/admin401、错误CSRF403、旧revision409、无横向溢出；admin-public.json与外盘
admin-public-*.png。测试结束该管理员禁用且会话吊销，admin-public-cleanup.txt。
没有维护/禁用真实上游账号。输入按钮首次选择器误用type=submit超时，修为实际登录按钮。

deb906bf两档各1次串行短回复，实际PB_PERF_OK：Plus发送至可见完整短回复15404.76ms，
Pro15398.50ms；首次流字节10390.20/10119.53ms，18/18chunks，最大间隔479.70/615.39ms。
首页1961.36/1706.09ms，进入11206.99/9738.57ms，均200；perf-public-latest.json/txt。
探针修正多main选择和waitForFunction参数位置，finally释放席位并关浏览器。
协议首字节不等于首token，小样本不报告可靠p95，尚不能代替长流/研究同环境性能对照。

同步blob搬运恢复增加public-transfers.json：准入后、读取字节/打开上游前持久记录，
已知终态先落本地再入既有outbox，之后才删除日志；outbox故障不会把已知成功变失败。
Pool取得state目录单写者锁后，启动时重放旧进程的搬运失败/已知终态。仅同步字节传输，
不把异步文件processing按进程退出或超时标完成。os._exit(23)真实子进程测试、路由顺序、
Pool启动恢复已通过；双服务HTTP/outbox/SQLite和实际sweep 5项2.26秒，
transfer-crash-protocol.txt；路由/检查点36项0.15秒、启动4项0.07秒。
初轮工作目录写错未运行记录transfer-crash-red.txt，修正后真实RED为
transfer-crash-red-corrected.txt。仍不以此宣称真实上游文件的所有错误状态已观测。


### 87037b4c 候选集中验证（2026-10-20）

已推送运行代码 `87037b4c9e5ca702270d23b32071504b3fa76cd2`，分支
[feature/public-benefit](https://github.com/hotsu32/chat-mirror/tree/feature/public-benefit)。
隔离入口 `https://pb-acceptance.chatshare.tv:18443`，镜像
`https://pb-chat.chatshare.tv:18443`；有效 TLS，未忽略证书错误。只读商业账号观测的
测试快照15分钟失效，无测试号池调度；过期容量归零是环境差异，不能伪造时间续期。

| 构建 | 精确 image ID | 证据（均相对 ignored `work/public-benefit/`） |
|---|---|---|
| site | `sha256:92cf3d1d76a47d2f39855554392c4355b986ca1da0ea423af154c213d652bc3c` | `transfer-current-build.txt` |
| mirror | `sha256:2beab013cc92c38b904971bc3cd24dcbb42cbf1b2f2efaa76571f5116f2ebeb4` | 同上 |
| worker | `sha256:3147cb7648478269905a1dddb0a0cbc2d961f31287d71530da1c014929ddf481` | `worker-final-linux.txt`；只用于合成演练 |

全套命令在各服务目录，以既有 `.venv/bin/python -m pytest -q` 运行，
活动临时数据库使用 `TMPDIR="$PB_DB_TMPDIR"`，依赖缓存及大产物使用外盘。
镜像1202通过/79.93秒（`transfer-current-full.txt`），站点1041通过/73.14秒
（`site-candidate-full.txt`）；站点有1条Starlette/httpx弃用warning，无skip或放宽断言。
最新真实图片上传、实际识别及metadata/simple/download/最终签名链接本人200、B403
见 `upload-transfer-latest.txt`；外盘 `artifacts/upload-current.png` 现绑定87037b4c。

公网短回复首次探针30秒等待超时、零完整样本，保留 `perf-public-transfer.json/txt`。
失败探针没有保留响应诊断，不能追溯为特定上游或DOM问题。增加分阶段状态观测后做一次
有界诊断，两档均实际PB_PERF_OK（`perf-public-diagnostic.json/txt`），每档n=1、串行：
Plus首页2114.07ms、进入12427.13ms、完整短回复15730.48ms，Pro分别1774.10/11617.56/
17401.47ms；首次协议流字节11124.40/11396.27ms，19/21chunks，最大gap556.53/732.03ms。
不能用后次成功删除首次失败；协议首字节不是首token，n=1不计算可靠p95。

同OVH固定依赖镜像、只读挂载a23e080f与87037b4c源码，network none、1CPU/768MiB，
真实uvicorn/socket/镜像路由/持久日志；外部Gate上游及site task seam为合成。
每轮每版本4个500×20ms长流、并发2，两轮反转顺序；全部200、501chunks、84014字节、
4项任务结算，零丢块/错误。TTFB p50/p95基线30.74/36.02、31.12/43.04ms；候选
32.80/35.32、38.60/70.73ms。总时长p50/p95基线11831.72/11852.84、11895.09/11921.44ms；
候选11379.61/11429.42、11287.35/11351.78ms。原始CPU/RSS/gap见
`stream-bench-ovh-controlled.txt`，入口 `stream-bench-remote.py` / `bench_stream.py`。
共享宿主第一轮与一次图片smoke重叠，第二轮无该探针；保留70.73ms尾部样本，不说零退化。
小样本nearest-rank p95不是生产容量估计；只支持未见稳定总时长退化。最初缺httpx失败
`stream-bench-ovh.txt`及Host不匹配的本地pilot保留，不算性能证据。真实研究已完成样本
绑定deb906bf；该次启动至观察完成226405ms，不存在同请求的前后研究性能对照。

87037b4c worker Linux隔离16项通过/2.49秒，双容器排他及旧退出后接管通过；
`worker-final-linux.txt`。用同SHA fixtures执行 `deploy/public-benefit/rehearse.py`
全流程切流/冻结/移交/公益写入/504/回退演练，`rehearse-candidate.txt`，全部合成数据，
旧历史与新公益内容分别保留，最新合成凭据回传，演练容器清理。没有真实账号第二套调度。

容量UI使用87037b4c真实public_web/SQLite、合成两档各10席，localhost18912：
两档满员新访客按钮disabled；持有者仍可继续；桌面1440与手机390无横向溢出，键盘焦点
可见、按钮52.5px。注入identity503显示可读错误、恢复重试按钮，aria-live=polite。
`capacity-ui.json`、`capacity-ui-fault.json`；外盘截图`capacity-full-{desktop,mobile}.png`、
`capacity-held-mobile.png`、`capacity-fault-mobile.png`。这是合成故障UI，不是真上游503。
服务与浏览器已关。另清理28个确认已关闭的任务profile，逻辑大小352MB，未碰用户profile。

生产只读身份 `production-final-readonly.txt`：商业site/mirror启动时间仍分别
2026-10-19T09:21:57.006194343Z / 09:21:58.805396686Z，image ID与前基线一致。
正式外部timer/profile接管仍是批准后步骤。不会因合成演练通过而宣称生产切换已完成。

本轮状态仍IMPLEMENTING：PB08的真实已编号崩溃恢复正在补证；未知异步文件终态不能
假记完成；PB18的失败归因与研究对照仍须明确。deb906bf的研究/后台真实结果保留原SHA；
87037b4c只改同步blob搬运及Pool启动接线，不能把旧浏览器运行说成新SHA实跑。


87037b4c真实公网已编号聊天强制重启补证：测试提示开始生成后，受信远端程序核对
候选revision、全部running任务恰好为本次对话且message_id非空，才执行
`docker restart -t 0 chatshare-public-benefit-mirror-1`。同一URL重连，31.9秒观察到
finished_successfully/end_turn=true，刷新可见17646字符，主动释放席位。
`chat-crash.cjs` / `chat-crash-current.txt`，外盘`chat-crash-recovered.png`；没有重启生产。
这只证明该已编号普通聊天样本，不冒充全部上游失败终态。

异步文件恢复协议测试增强：文件归属与observe-upload在独立子进程落盘后os._exit(23)，
不执行finally或HTTP投递；重建SeatBook/outbox后通过真实站点HTTP及SQLite重放。
processing仍保留席位，精确ready后实际sweep在899/900/901秒为0/1/0；5项协议测试
通过/2.78秒（`upload-process-crash-protocol.txt`）。只替换外部元数据读取，不冒称真实
上游处理中强杀已经覆盖。损坏PNG公网探针被浏览器在请求前拒绝（0上传请求/0文件ID），
`upload-rejection-public.txt`，不能据此推断上游失败metadata schema。


### PB01–PB18 证据导航（滚动更新，非最终全通过声明）

下表本地测试均已包含于87037b4c全套；新增文件崩溃协议增强另见19f5c406。
`tests/` 相对对应服务；运行命令为该服务解释器 `-m pytest -q <文件>`。
浏览器脚本使用任务后台有头启动器、真实TLS；输出文件均在 `work/public-benefit/`，
截图/PDF在外盘专用artifacts目录。旧SHA实跑保持其身份，不倒填成当前SHA的E2E。

| ID | 可复跑入口 / 证据 | 已证明范围与剩余限制 |
|---|---|---|
| PB01 | `node perf-public.cjs`，`perf-public-diagnostic.json` | 870两档真实回复；前次超时保留且未归因 |
| PB02 | carpool `test_public_benefit.py`；`capacity-ui.json` | 10席、维护排除、合成汇总UI |
| PB03 | 同上last_seat_race；`test_public_benefit_web.py`；`public-multitab.json` | 真实SQLite竞争；3406f2c3双标签单身份/单租约 |
| PB04 | `test_public_benefit_web.py`；`public-tls-browser.txt` | 两context身份不同、刷新稳定、Secure/HttpOnly/Lax；TLS实跑为早期候选 |
| PB05 | `upload-current.cjs`、`upload-transfer-latest.txt`、`file-bidirectional.json`、`research-full-isolation.json` | 870图片/签名隔离；历史双向及deb研究本人/B负例；保留旧签名泄露RED证据 |
| PB06 | mirror `test_public_pins.py`；`pins-public.json`、`admin-public.json` | 6e67旧置顶不返回、普通旧历史空；deb匿名后台401 |
| PB07 | carpool `test_public_benefit.py`、`test_public_recovery_protocol.py` | 注入服务器时钟及真实sweep 899/900/901；心跳不续期、释放幂等 |
| PB08 | `test_public_recovery_protocol.py`、mirror `test_public_transfers.py`；`chat-crash-current.txt` | 870真实已编号聊天强杀恢复；真实子进程+协议上传恢复；未知异步文件失败终态仍未证实 |
| PB09 | `test_public_benefit_web.py`；`resume-readonly.txt`、`capacity-ui.json` | 原账号回归/满员事务回滚；手机同URL续聊；跨两个真实账号切回未测，合成集成覆盖 |
| PB10 | `upload-transfer-latest.txt`、`stop-terminal.txt`、`chat-crash-current.txt`、`research-full-result.json` | 870图片与重连；a23真实Stop；deb完整研究/刷新/停止/PDF，记录精确旧身份 |
| PB11 | mirror `test_public_rejections.py`、`test_public_benefit_mode.py`；`capacity-ui-fault.json` | 401/429/500结算及故障提示；未知网络异常不假终态；真实首次短回复超时归因未定 |
| PB12 | carpool `test_public_benefit_tasks.py`、`test_public_benefit.py` | 无累计访客额度，账号准入容量，终态不重开 |
| PB13 | carpool `test_public_benefit_freeze*.py`；`rehearse-candidate.txt` | T0/重复/回滚/恢复合成演练，真实权益未冻结 |
| PB14 | `test_public_pool_{guard,transfer,return}.py`、`test_public_worker.py`；`worker-final-linux.txt`、`rehearse-candidate.txt` | 同SHA Linux互斥及完整合成切流/504回退；真实profile/timer留批准窗口 |
| PB15 | `test_public_benefit_{web,admin}.py`；`admin-public.json` | 商业路由404、admin鉴权/CSRF/revision；deb真实后台测试管理员已撤销 |
| PB16 | `production-final-readonly.txt`；部署compose/独立state核对 | 商业身份未变，候选不启账号调度；正式域名未切 |
| PB17 | `capacity-ui.json`、`capacity-ui-fault.json`、`admin-public.json`、外盘截图 | 870首页满员/持有/故障，deb后台桌面移动；无横向溢出、焦点及按钮检查 |
| PB18 | `perf-ovh-controlled.txt`、`perf-logging-controlled.txt`、`stream-bench-ovh-controlled.txt`、`perf-public-diagnostic.json` | 合成准入/长流同环境对照、真实短回复和单研究耗时；未有匹配真实研究前后对照，未宣称可靠生产p95 |


### 本轮补证与剩余决定

87037b4c研究报告只读复验：使用原匿名身份在当前候选进入，get_state/export本人200、
第二匿名访客403，`research-current-readonly.txt/json`。导出两份元数据的encoded_data
相同，严格base64解码为465012字节PDF、5页、pdftotext5715字符，含docs.python.org；
`research-current-pdf.json`、外盘`research-current-export.pdf/txt`。首次解析误把重复的
_meta/meta字段当作两个不同PDF，断言失败；核对字节相同后按单份解析，未再次生成研究。
这是既有报告的当前版本回归，完整新研究启动仍绑定deb906bf。

研究内部链路性能补证：同OVH、固定依赖镜像、只读源码a23/870、1CPU/768MiB、无网络，
合成20ms创建流→真实归属处理→完成history读取→get_state，4样本/并发2、两轮反序。
基线总链路p50/p95为39.01/47.32、38.77/46.18ms；候选38.82/45.88、38.96/46.09ms，
全部200、创建引用每轮4项，无错误。CPU基线0.0759/0.0743秒、候选0.0734/0.0733秒，
RSS约64–65MiB。证据`research-bench-ovh-controlled.txt`；脚本`bench_research.py`、
`stream-bench-remote.py`。不模拟真实研究计算耗时，不把finished=0的合成任务冒称已通过
站点恢复器结算；此实验仅量化镜像请求链路开销，终态结算另有真实协议集成。
结合长流、准入及日志对照，未观察到稳定内部明显退化；真实上游样本不足以给出可靠p95
或将首次30秒超时归因上游。PB18有受控基线与真实耗时样本，保留上述统计限制。

损坏PDF探针被上游接收，upload_reservations/files/process_upload_stream均200，文件
metadata=ready（`upload-document-rejection-public.txt`）；没有诱发可证明的失败终态。
因此不添加猜测的failed/error枚举、超时释放或管理员强制释放。

最终只读核查`final-readonly.txt`：商业carpool/mirror revision均为e61e4ca1806f2d1284c8795772a06331652259ed，
image及启动时间与原基线相同；商业库pb_freeze_batches/pb_frozen_entitlements/
pb_pool_transfer/pb_visitors表均不存在。候选仍运行87037b4c，running任务=0、活跃租约=0。
当前分支后续提交只增强测试与文档；`git diff 87037b4c HEAD -- carpool/carpool mirror-mvp/mirror`
为空，不伪称镜像已构建于文档HEAD。商业域名入口、证书、真实权益与账号移交均未执行。

仍不标DEPLOYMENT_READY：PB08对已经有可信文件编号、镜像崩溃后上游持续返回未知或
非ready终态的路径，当前只能保留任务，无法证明最终释放。现有可用真实资源只观察到ready，
两次有界异常文件实验未得到权威失败结构；需要可复现的上游失败样本/接口终态契约，或用户
明确决定把此极端故障也留待发生后处理。此前无编号崩溃排除不能自动扩大到此路径。
主Agent没有放宽这一阻塞项；正常已编号聊天恢复、上传ready恢复、同步搬运崩溃、明确HTTP
拒绝和研究完成/停止均已有对应证明。正式切换操作单及回退工具已准备，但不得据此提前切换。


2026-10-20用户最新批注：明确接受上述已编号上传未知终态的极端情形后置，取代前段
“等待该项决定”的状态；接受真实研究样本量及无法给出可靠生产p95的限制。要求复用
既有日志体系继续分析短回复超时，并按代码影响核对旧候选证据。用户先查看隔离公网
链接，确认无问题后再正式切换；尚未取得看完候选后的确认，不提前变更正式入口。

版本影响核对：deb906bf→87037b4c的生产差异仅同步blob传输journal和Pool启动重放；
研究分类/完成/取消判定、研究代理、独立后台及站点源码未改变。旧研究新建/停止与后台
E2E保留deb906bf身份，结合870全套、真实进程重启、当前报告导出隔离及新图片上传
覆盖受影响路径；不为凑同SHA重复消耗研究额度。后续19f5c406只增强协议测试，
4cba94bb/74883b14仅文档，实际运行身份仍87037b4c。


现有日志补查（`timeout-log-readonly.json`）：按失败产物mtime和请求时间，读取候选
20:34–20:37 UTC白名单日志，仅1条send.start链。trace 1e8f138a3cb47762：上游响应
1529ms、send.first_byte1606ms、send.complete5455ms，status/upstream_status均200，
无error_class。这排除了该服务端链路持续30秒未完成；浏览器接收/渲染/探针识别仍未区分。
原探针未保存request/trace ID，关联基于唯一时间窗，不能冒称精确端到端绑定。
不读取聊天正文、Cookie或凭据；用户人工验收前已刷新两档真实观测，无合成时间戳。


### 正式切换批准与全量账号接入（2026-10-20）

用户已查看公网候选，明确确认无问题，批准正式域名切换、生产验证、全部原商业账号
上架及附件5个旧Free ST更新。当前重新盘点8 Plus、1 Pro、5 Free；附件5条唯一身份
与旧Free逐一匹配、文件声明均Plus，尚待实时上游验证。目标为13 Plus/1 Pro，不能以
文件声明代替实际可用性。6个空闲Linux Chrome profile足以安排5个账号，无须新购资源。
附件仅由程序消费到Git外0600资源，正文/凭据不进入日志或文档。

现有chrome_imports.create_on无条件拒绝旧Free，无法走升级验证。先提交866b7517
真实RED，再允许明确确认且显式指定空闲profile的映射；预览不改tier，现有实时
validate身份/订阅/出口及CAS commit全部保留。32项相关测试通过4.18秒，
free-upgrade-red.txt/free-upgrade-green.txt。不跳过验证直接改标签；正式发布尚未执行。

账号导入排障（2026-10-20）：真实Chrome产生的Google登录UI `g_state`含JSON引号，
严格HTTP jar验证因此报invalid cookie syntax。RED 1失败/17通过，修复只丢弃该准确UI
cookie，认证/设备/未知cookie的语法与作用域断言保留，不转义或伪造cookie。相关安全
反例同批验证。另ST超单cookie长度需NextAuth分片；写入profile不等于账号验证通过。
已按用户要求在主仓库现有Agent Team Wiki追加脱敏防错记录，未把其余未提交Wiki打包。

### e0e3d95a正式切换前复验与真实资源缺口

代码SHA `e0e3d95a50a6b77648261d1209054cbfc7f1c2a0`，已推送新分支并部署隔离公网候选。
站点全套1046 passed /74.93秒、1条既有弃用warning（release-site-cookie-full.txt）；
Cookie边界及导入/worker相关56 passed /3.97秒，未删或放宽安全反例。
三镜像分别为：
- site `sha256:934b3e5954c5b48355c3c85a8d7b012bf3ea6d1ca7bbd25a8d0dee48f081ea36`
- mirror `sha256:108bfc5982bf6d5b63b209eac01d501b481c6d5f4d7843236d7e68e4ca2754c1`
- worker `sha256:9c051b8731decb4db833ad0e452acc7418c26d57e6ed0e852b4b388508d9a113`

镜像源码未变；本批改变旧Free预览准入及准确g_state排除，原研究/上传隔离证据保持各自
原SHA，未冒称重新跑全部上游研究。当前公网两档实际短回复通过，Plus19.14秒、Pro18.49秒，
各n=1、串行、真实TLS，perf-release-cookie.json/txt；不据此生成生产p95。后台有头浏览器关闭。

5附件账号逐一以真实Linux Chrome、指定出口及上游身份/订阅校验后commit到独立upgrade库，
未修改商业库。首次重开未保留ST失败保留upgrade-reopen-verification.txt；验证后经CDP
正常Browser.close，重开不注入ST的5项全部通过（upgrade-persistent-close.txt、
upgrade-reopen-fixed.txt）。仅证明该操作路径，不宣称已修改共享runtime关闭机制。

全池只读实时验证14项中13项成功：12 Plus、1 Pro，1原Plus session_dead。
证据pool-live-verification.txt；原Plus对应vm-plus-pool-3/plus-10，数据库与商业库同版本，
商业镜像探针signed_in=false、identity_verified=false，原profile重新capture后仍session_dead
（original-plus-recovery.txt）。不能用HTTP200/active/slot-ready掩盖失登；已请求新登录或
安全ST资源位置。5新增Plus不属于失败项，未把失效账号计为可用。

其他任务staging调度器chatshare-staging-onboarding-worker-rc15与商业池重叠2账号，
其中1 active、1 paused，当前无排队/运行任务。其网站和镜像须保留；停止这个重叠调度器
需解决此前“保留其他staging”边界，已单独请求确认，未自行停止。商业onboarding timer也未停。

正式空目标/home/ubuntu/chatshare-public-benefit/production已准备：独立site/mirror状态、
新的服务间密钥、正式origin、60432/60431 loopback、worker独立配置及既有chatshare网络。
compose config通过，未启动正式服务/worker。preflight-backup留同宿主0700/0600原容器配置、
三个nginx入口和SQLite一致性副本，integrity ok、外键0。此为预检备份，不是最终T0冻结批次；
切换时仍须排空、停写、固定T0和重新做冻结/镜像state备份。无DNS/证书/路由/真实权益改动。

用户要求可复用错误写入现有Agent Team Wiki，已追加主仓库agent-team/LESSONS.md且保留
他人原文；该目录原本未跟踪，未打包进本任务分支。个人偏好已按明确授权写官方Codex Memory。


### v3.2.0 正式切换与生产验收（2026-10-20）

用户最终确认只排除 `vm-plus-pool-3/plus-10`，不是排除两个重叠账号。
正式公网为 https://chatshare.tv 、https://chat.chatshare.tv ；生产目录
`/home/ubuntu/chatshare-public-benefit/production`，loopback 60432/60431。
镜像ID与上一节三项一致，均已绑定不可变v3.2.0；后续文档提交不是运行源码。
未合并商业v3分支。隔离候选 https://pb-acceptance.chatshare.tv:18443 保留，无独立生产调度。

T0=1792467106，批次public-20261020；125份有效权益，总剩余36426937402秒，摘要
`a71f30f66ba0b0b88ebcbee57b61cfe52645921fc24605123c7f509b80b9647a`。
冻结在独立snapshot.sqlite3中，商业原库封存。原商业与冻结快照的users345/orders135/
entitlements126/conversations315/seat_bindings127逐表全行摘要一致；新公益客户表全0。
移交14个账号，其中失登1个暂停；5个附件升级账号经正式真实校验后commit。
13个启用账号再验证session、身份、订阅与出口：12Plus/1Pro、failed0。

本轮证据均在 `work/public-benefit/`（Git忽略），PNG/PDF在外盘
`/Volumes/FREE_STOCKDB_DATA/chatshare-public-benefit/artifacts`。PB01–PB18规则、集成、
故障与性能基线仍使用本节前文绑定的原始SHA证据；下表补正式域名增量证明，不假称全部重跑。

| 项目 | 实际结果 | 脱敏证据 |
|---|---|---|
| 全池、冻结、唯一调度 | 12Plus+1Pro；旧商业服务与重叠worker停，其他staging网站/镜像运行；新worker持锁、三容器零重启 | production-live-verified.txt、production-final-audit.txt |
| 两档真实聊天 | Plus9.735s、Pro4.805s；首流字节7.953/3.768s，非首token；各n=1串行 | production-perf-fixed.json/txt |
| 上传与访客隔离 | 实际识别蓝圆黄矩形；metadata/simple/download及最终签名owner200/other403 | production-upload-fixed.txt、production-upload.png |
| 停止、刷新、续聊 | Stop200；20条收敛且刷新一致，少于请求100；同会话实际续聊回复 | production-stop.txt/png |
| 研究、刷新与PDF | 两项完成178.453s/111.256s；导出owner200/other403；真实TLS四frame | production-research.txt、production-research-search.txt |
| PDF内容 | 最后保存报告7页、120748字节，pdftotext13245字符且含docs.python.org来源 | production-research.pdf/png |
| 正式Cookie与关闭商业入口 | 两域Cookie Secure/HttpOnly/Lax；login/register/buy及两域internal404、匿名admin401 | production-cookie-check.txt、production-edge-check.json、production-ui.txt |
| 后台 | 真登录、错误CSRF403、logout；desktop/mobile无溢出 | production-admin.txt；后台截图不公开账号字段 |
| 桌面/移动 | 首页真实截图、390px无横向溢出 | production-home-desktop.png、production-home-mobile.png |
| 重启保护 | 旧sync.timer原enabled，现disabled/inactive；原商业unless-stopped且已人工停止，重叠worker restart=no | production-reboot-guard.txt |
| 数据写回与清理 | chat5/research2/upload4均completed，无running；outbox0；slot_jobs10done；已保存测试身份释放席位 | production-final-audit.txt、production-cleanup.txt |

复验入口：远端sudo python3运行已留存的production-final-audit.py；本地node运行
production-cookie-check.cjs；浏览器脚本production-{ui,perf,upload,stop,admin,research}.cjs
经后台有头launcher运行。真实研究脚本有上游消耗，不能作为无副作用健康探针反复运行。
所有任务浏览器已关闭，清理仅本任务profile，不关闭用户浏览器。

失败与证据边界保留：
- 首次只读挂载WAL源库无法打开；改用宿主SQLite backup一致性副本，副本切DELETE journaling，
  同一T0重跑成功，未修改原库。首次compose启动失败原因未确定，后续准确镜像三服务正常。
- 第一轮聊天/上传探针因中英文按钮选择器及pending promise关闭顺序失败，日志保留；修正后真实完成。
- 未确认第一研究探针终态就误启动第二份，两份真实研究最终均完成；未隐藏额外资源消耗。
- cookie-only Gate.probe的identity_verified=false不适合作订阅判据；最终采用真实验证完整链路。
- 最近30分钟日志有20次研究插件响应解码失败（上游200、代理502）、2次send.fail（unknown），
  及15次ClientDisconnect调用栈。真实研究和聊天最终完成，但这些异常未被消除或确定根因，
  不声称零错误，不自动归因上游；详见production-log-summary.json、production-error-detail.json、
  production-exception-summary.json。未追加未验收代码到生产。
- 生产性能为少量样本，不给可靠p95；瞬时CPU/RSS不替代持续压测。原受控性能对照仍保留。
- 两项已批准极端未知终态崩溃排除继续有效。失登plus-10仍暂停，恢复需重新登录。

首次生产核心路径smoke通过，状态LIVE；现存异常作为后续排障项公开保留。回退工具、
合成故障演练与生产备份均保留；未为证明回退再中断刚上线的公益服务。


### 后台ST导入与紧凑布局增量（2026-10-20，待确认验收语义/视觉方向）

用户要求后台粘贴ST一键导入；新Plus固定落入现有四个Plus VM槽位，向账号较少者补齐，
使用对应槽位代理；界面对照商业后台变紧凑、增强可视化。不是另建商业系统或新号池。
当前代码基线3fbb5cf873799ffc7b7202c1c12515b9ef133cdc，工作区干净后开始只读核查。

实时账号归属数4/4/3/2，可用数4/4/2/2，第三槽位含暂停plus-10；profile成员数4/4/3/3。
因此下一新账号应落第四槽位唯一空profile。当前不能把“已有profile导入成功”当成未来
无限新增已解决；需允许在同四槽位内安全登记独立profile，保持metadata同步不覆盖登记。
Runtime.open已有按profile建目录能力，现有chrome_imports限制必须属于pool_members；
实现应明确持久profile登记来源，避免篡改外部VM面板或绕过profile独占校验。

复用chrome_imports预览/验证/CAS提交、chrome_worker、linux_chrome runtime和slot_egress；
新增ST消费步骤需支持NextAuth分片、准确清理旧ST分片、正常关闭并重开验证持久性。
新导入使用独立profile，真实身份/Plus订阅/出口确认前不计席位，不覆盖现有账号；重复ST
或已存在身份必须明确返回已存在，不增加容量。已存在账号更新另走明确绑定的更新操作，
校验身份一致，不自动迁移或覆盖运行中profile。

ST仅管理员POST，经Origin/CSRF校验，不能进入URL、日志、审计详情、页面回显或浏览器
storage。后台任务有进度和明确失败，使用现有唯一worker，不新增第二个调度器。临时
输入在成功/失败/取消/到期后清理，保留正常运行所需受限凭据和profile。

UI依据商业admin_base、admin_pool与app.css：紧凑导航、统一绿色、表格行状态、四槽位
分布与导入面板。临时A/B/C样稿在work/public-benefit/admin-directions，示意数据不连接生产。
A商业版延续为推荐；B导入优先；C密集工作台。未选定，不标UI_DIRECTION_APPROVED。
未改生产代码、未部署、未导入真实新账号。下面验收增量待用户确认后执行单主Agent实现。


2026-10-20 用户已接受A版及PA01–PA07，明确要求直接实现并部署。UI_DIRECTION_APPROVED /
TEST_CONTRACT_APPROVED；主Agent单独实施。首个RED为新public_st_import模块不存在，
原始输出admin-import-red.txt。实现复用现有chrome.st worker队列/租约与验证/CAS提交；
新增0027仅追加profile登记表及请求幂等表，现有快照同步合并登记成员。固定四槽位按
账号（含暂停）+待导入数分配；所有新导入使用pb-独立profile，避免碰旧会话。
更新ST仅允许已暂停且无运行任务的Plus，沿用原槽位/代理且身份匹配；成功后保持暂停。
失败/过期/取消清ST材料并排队删除本次临时profile；已上架profile不删除。
生产源代码当前尚未更换，后续须隔离公网实际验证、按不可变版本发布与生产smoke。


### 2026-10-20 后台增量正式交付：v3.2.2 / LIVE

用户接受A版及PA01–PA07并授权实现部署。正式后台 https://chatshare.tv/admin/login ，
源码 `09dd124af30801d69a6741235463ab0f1e18d224`，不可变tag `v3.2.2`；分支
`feature/public-benefit` 已推送，未合并商业分支。上方“待确认/尚未更换”为历史记录。

粘贴ST后点击“验证并导入”，提交即清空输入，进度自动刷新。四个Plus槽位按已有账号
（含暂停）加进行中预留数分配，平局按slot ID，沿用槽位代理；无导入进行时归属数4/4/3/2，
下一账号优先slot4。独立profile验证真实身份、Plus订阅和出口后才原子上架。重复身份明确
拒绝；更新原账号ST需先暂停且无任务，使用该行更新入口，身份匹配后仍保持暂停。

生产镜像身份（Docker image ID）：
- site：`sha256:36b7500975e04e0436c208ed9b506b93b95ff4e49d50eee5f1777464475d10a0`
- mirror：`sha256:027434f82bd334a7995faf5be27b3ea0e2329ecce1cc26ec27de0afafddf1319`
- worker：`sha256:36c9980c342faef35b77b01969f7a218974577e5527179789b1ae06a70628611`

证据位于本worktree的ignored `work/public-benefit/`，不含凭据；截图位于外盘
`/Volumes/FREE_STOCKDB_DATA/chatshare-public-benefit/artifacts/admin-st-final-{desktop,mobile}.png`。

| 验收 | 验证与证据 |
|---|---|
| PA01 | 管理员/Origin/CSRF/脱敏回归；admin-import-full.txt、admin-final-regression.txt。真实登录、提交清空、浏览器JS错误0：admin-final-production-ui.txt |
| PA02 | 固定四槽位、含暂停计数、并发预留、代理错配集成；最终生产导入选slot4：admin-final-state.txt |
| PA03 | 隔离真实导入committed：admin-st-live-import.txt；该账号实际回复：admin-import-reply-fixed.txt；最终runtime持久化重开captured=true：admin-http-diagnose.txt |
| PA04 | 幂等/并发/身份绑定回归；生产最终重复身份account_exists、容量未增：admin-final-state.txt |
| PA05 | profile登记/同步/重启与清理回归；生产临时payload长度0；候选测试账号已暂停、专属runtime删除：admin-final-cleanup.txt |
| PA06 | 桌面和390px手机真浏览器截图已目检；页面无横向溢出、内部表格滚动：admin-final-production-ui.txt |
| PA07 | RED：admin-import-red.txt；完整相关回归1134 passed/81.41s（1既有warning）：admin-ready-full.txt；最终聚焦65 passed：admin-final-regression.txt；runtime兼容100 passed：admin-runtime-ready-tests.txt；生产两档真实回复：admin-final-production-perf.json |

本地命令入口：`PYTHONPATH=carpool:mirror-mvp /Users/Zhuanz/chat-mirror/carpool/.venv/bin/python -m pytest carpool/tests`；
Chrome runtime测试为 `PYTHONPATH=carpool:mirror-mvp /Users/Zhuanz/chat-mirror/carpool/.venv/bin/python -m pytest carpool/tests/test_linux_chrome_runtime.py`（具体环境与原始结果保留在上述日志）。
生产复验：SSH后 `sudo -n python3 /home/ubuntu/chatshare-public-benefit/production-final-audit.py`；
浏览器脚本 `admin-st-e2e.cjs` / `production-perf.cjs` 运行于后台headful launcher。
ST脚本需安全文件输入，不能为复验盲目重复提交或重新启用已清理的候选worker。

生产最终两档各1个真实短回复、并发1：Plus10.474秒、Pro5.506秒；首流字节8.558/3.597秒，
包含协议元数据，不等于首token。样本不足以给p95。最终日志10分钟窗口site/worker无ERROR，
mirror有1次ClientDisconnect；保留异常，不声称零错误。

部署中v3.2.1漏查slot1独有drop-in的`--safe-diagnostics`参数，造成该runtime短时启动失败。
立即撤本任务override恢复旧服务，再核对现场代码身份，保留安全诊断/页面就绪等待，发布
新tag v3.2.2。四Plus runtime现均active/ready、NRestarts=0，目录releases/v3.2.2/runtime。
已将逐实例DropInPaths检查和pageshow误清空输入教训写入主仓库Agent Team Wiki。
隔离测试曾发生chrome_runtime_failed/import_inject_failed，尚未完全定位；失败证据保留。
后续真实成功及重复拒绝通过，失败不计容量、不覆盖原账号；不承诺偶发失败已根治。

最终生产审计：admin-final-audit.txt、admin-final-state.txt。12 active Plus、1 paused Plus、
1 active Pro，容量120/10；plus-10未启用。旧客户/订单/权益/历史摘要与冻结副本一致，
T0=1792467106、125有效权益不变，商业服务和重叠worker仍停止，旧timer不活跃，
公益唯一worker持锁；其他staging网站/镜像仍运行。生产验证使用已有ST验证重复拒绝，
没有把隔离成功副本作为新真实资源加进生产。

收尾：候选import-tester禁用及会话撤销，唯一新导入测试账号暂停，候选槽位元数据恢复；
本任务独立runtime、临时profile/token和本地测试浏览器清理；正式管理员本次测试session
定向撤销，未撤销用户其他session，未关闭用户浏览器。备份和回退限制见CUTOVER.md。

### 2026-10-20 ST提交错误诊断增量（本地验证，尚未发布）

用户报告session_invalid。生产只读核查：最近四次/admin/imports记录为303，error_class为空，
没有对应新chrome_imports任务；输入校验在分配任务和上游调用前拒绝。现有日志不含具体
长度/字符类别，不能追溯此次输入到底为空、超长或带额外字符，更不能推断ST已失效。
本地修复保持原准入规则不变：页面区分空输入/长度/格式，附请求诊断编号；拒绝时沿用
admin.action事件记录ok=0、invalid_request和固定原因码，不记录ST或字符片段。
真实app回归RED已复现旧提示/日志缺失，GREEN连同公益web回归20 passed/1.56s，
证据work/public-benefit/admin-input-{red,tests}.txt。仍需独立公网验收后才能发布，
当前生产仍v3.2.2。此次用户输入的具体格式及有效性仍未验证，不将诊断修复等同导入修复。


### 管理员槽位生命周期增量（2026-10-20，方案基线）

本轮集中探索/访谈结论、三个结构主题、六步交付顺序、SM01–SM12验收与回退方案，
统一维护于 `docs/SOLUTION_DESIGN.md` 的“公益槽位管理增量”。产品选择及批准边界见
`docs/PRD.md`末节。沿用本文件为公益项目总索引，不另建重复实施计划。

### 槽位管理实施中：隔离验证记录（2026-10-20）

本轮用户已授权单主Agent实施、借用既有ST/代理并恢复、隔离验收后发布。
新增schema 28、私有宿主controller、动态relay与槽位CRUD。候选已真实完成空槽
创建→改名→停用→恢复→删除；两档测试槽已就绪。生产仍v3.2.2，尚未发布本增量。

- 本地全套：`work/public-benefit/slots-carpool-release.txt` 1161 passed；
  `slots-mirror-release.txt` 1205 passed。后续controller端口避让补丁另跑定向验证。
- 维护中的任务通过仅限精确running task的私有凭据通道核验；此通道不进入普通服务池，
  不能恢复访客准入。研究停止仅用已记录的tool/session关联，不能用HTTP200冒充终态。
- 代理配置启动失败恢复旧文件、保持停用；新槽分配避开其他controller占用端口/display。
- 首次ST隔离导入失败：手动worker使用host网络，宿主NAT将访问私有relay的源地址改为
  公网IP，被relay网络白名单拒绝。已定位为测试执行器网络问题，不放宽relay白名单；
  改用候选Docker桥接网络。失败证据`slots-borrow-test.txt`；finally已恢复借用两账号。
- 迁移/adopt顺序启动故障已修复：数据库migration必须先于读取public_slots。
  空库TestClient真实lifespan测试覆盖；旧故障日志保留。

上述仅为进行中证据，不代表SM01–SM12全部验收或生产上线。

隔离ST第二次失败为 `import_inject_failed`；固定阶段诊断进一步定位新profile初始
导航错误 `ERR_NETWORK_CHANGED`。导入拥有新profile，因此先导航固定ChatGPT origin再
执行页面检查；捕获路径仍只读且不放宽页面选择。回归增加“错误初始页先导航后guard”，
导入/诊断/槽位定向116项通过。第三次含诊断证据亦保留；不靠吞错或自动反复注入。

槽位删除恢复补充：确定性RED证明controller已标deleted、路由尚未清理时重试被拒绝；
现允许相同delete幂等补齐relay/routes清理，不允许inspect/ensure复活。定向槽位23项通过，
证据`slots-delete-red.txt`、`slots-delete-green.txt`。公网Pro性能探针另发现首字Promise
提前30秒reject可能污染最终成功判断，已改为单独记录首字超时，完整回复仍要求真实assistant
文本。一次本机后台Chrome启动超时未进入网站，已恢复借用账号，不计服务失败或PASS。

### 槽位管理与生成文件下载：集成验收进展

候选应用源码18a7ab1b，后续c46948ed仅增加转移/字节保真测试；尚未生产晋级。
- 集成全套：carpool 1165 passed/173.45s；mirror 1219 passed/128.29s。
  证据slots-carpool-integrated.txt、slots-mirror-integrated.txt。测试后另增转移定向16 passed。
- 强制停用真实生成：任务与维护释放同秒确认终态，管理worker完成停用，旧入口401；
  恢复槽位为就绪，原手工暂停保持。slots-stop-current.txt保留浏览器response.finished
  不返回的首次失败；slots-stop-final.txt、slots-resume-final.txt为后续状态核验。
- 真实Plus转移至新槽并回原候选槽，两次ST/身份/出口验证提交成功；临时空槽删除。
  slots-move-real.txt；生产原绑定未改，借用结束恢复。
- Pro实际回复已截图核验（perf-timeout.png）。旧data-message-author-role选择器失效，
  并非此样本没有回复；该样本首字计时不可追溯，不补造。
- 生成文件下载故障：已授权interpreter描述符没有登记新文件归属，下一跳estuary403。
  修复仅接受已授权会话的成功同源描述符，保留跨访客、外域、重复ID及已有归属保护。
  真实候选已恢复描述符与内容200、预览可读；原生保存仍在核验，不能标全部解决。
  过程发现文件链接先开预览，右上另有下载动作；HTTP200与点击链接都不是落盘证明。
- 无真实Free账号，本轮不声称Free真实上架通过；后台档位规则采用确定性集成验证。

证据统一为忽略目录work/public-benefit，截图在外置盘artifacts；不入库会话、ST、签名链接。


### v3.3.0 最终候选证据（2026-10-20）

不可变tag `v3.3.0`，源码 `d8630962b81148a67384e78bfece5087405f6979`，
分支 `feature/public-benefit` 已推送。发布前先在 https://pb-acceptance.chatshare.tv:18443
完成验收；当时生产仍v3.2.2。以下通过项与限制按证明层次记录，不把确定性回归替代真实资源。

| 项 | 实际证明与边界 |
|---|---|
| SM01 | 公益web/slots集成覆盖鉴权、CSRF、版本冲突、敏感字段不回显；公网bad CSRF403（slots-admin-faults.txt）。ST输入校验错误与上游失登分开诊断。 |
| SM02 | controller/slots定向23项含重复/恢复/端口避让；公网创建空槽和两档槽成功。删除中断RED→GREEN保留（slots-delete-*）。 |
| SM03 | SOCKS5链接/分字段/转义/IPv6/无认证及危险地址规则有确定性测试；真实既有认证代理已导入并检测出口。无真实无认证代理，不声称公网验证。 |
| SM04 | 真实Plus、Pro在指定新槽导入并实际回复；独占/混档/重复身份/guest规则由回归覆盖。无真实Free账号，仅后台规则验证，公众首页仍Plus/Pro。 |
| SM05 | 真实Plus移入新槽再移回，期间身份和出口验证成功（slots-move-real.txt）；失败保留原身份、成功版本变更且保持暂停的16项回归（slots-move-integrated.txt）。 |
| SM06 | 公网停用完成、旧入口401、恢复ready，生产借用原位恢复。两次任务分别在维护释放同秒/早1秒完成，不能据此宣称中断了仍运行的上游。DetachedStream、研究精确停止、维护凭据由确定性测试验证；未单独完成真实研究/上传强停。 |
| SM07 | 公网坏代理不发布，恢复旧代理并保持手工暂停；档位不能孤立已有账号的回归通过（slots-admin-faults.txt）。 |
| SM08 | 非空/任务/导入删除拦截回归；公网空槽完整停用删除、临时转移空槽删除；controller重试补齐路由清理23项。 |
| SM09 | 同步/worker重启/旧槽兼容回归；正式晋级前12 active Plus、1 paused Plus、1 active Pro，五旧runtime健康；发布前后另核账号绑定和unit/config摘要。 |
| SM10 | 后台真实创建→导入→修改→停用→恢复→删除；1440与390px截图，移动无横溢出。最终仅菜单下载策略变更，不影响这些后台代码，沿用真实证据。 |
| SM11 | 同host隔离数据各10次管理页请求：基线p50/p95 254.7/1103.1ms，候选234.9/1137ms；槽位221.2/233.3、详情216.8/225.2ms。Plus/Pro各1次真实短回复23.452/20.799秒，首流11.263/10.619秒；13/14段，最大段间隔445/657ms。首流含元数据，不是首token；非随机配对、样本不足聊天p95。资源快照单列，未做可归因的负载/日志成本对照。 |
| SM12 | 副本增量迁移schema28，业务行摘要不变，新site与旧v3.2.2启动通过（slots-migration-drill.txt）；TLS正常；保留应用回退，不覆盖新数据，worker/controller及schema28继续保留。生产身份和smoke见发布记录。 |

最终相关全套：carpool `1165 passed/173.45s`（slots-carpool-integrated.txt，后续只有mirror菜单及测试变更）；
mirror `1223 passed/84.19s`（slots-mirror-final.txt）。真实DOM菜单点击/键盘拦截回归通过：
`MIRROR_TEST_PYTHON=/Users/Zhuanz/chat-mirror/carpool/.venv/bin/python node mirror-mvp/tests/generated_file_menu.browser.cjs`。
carpool工作目录仓库根，`PYTHONPATH=carpool:mirror-mvp ...python -m pytest carpool/tests`；
mirror工作目录mirror-mvp，`PYTHONPATH=. ...python -m pytest -q`。

下载两处根因均已候选实证：授权描述符登记文件归属；精确放行“原始文件/Original file”，
保持分享/项目迁移禁用。`slots-download-final.txt`记录完整预览→下载菜单→原始文件，
Chrome native completed、落盘22字节完全匹配。page fetch200不替代落盘证据。
保持跨访客/外域/重复ID/已有归属保护。过程中并行刷新污染的样本不采用；旧失败记录保留。

三镜像（slots-build-final-integrated.txt）：
- site `sha256:2c18321a9b197321ae7a8ad4bace74b3c9bc28b854195d8bc61757eab0e9c3cd`
- mirror `sha256:eda959932944c2b5282e3fa12c7d5effc87a03a4287b0f163542b5cbc5e5ac4b`
- worker `sha256:02ee3c00e4b79d02e5fc72aa71aab3832e66cc5a857964247e0aafc533705456`

借用原账号已恢复，binding不变；生产plus-10继续暂停。生产发布和首次smoke另行追加，
上述候选结果不代表已上线。证据在work/public-benefit，截图外置盘artifacts，不包含可入库秘密。


### 正式后台、下载及日志补丁（v3.3.0–v3.3.2）

正式后台 https://chatshare.tv/admin/slots ，槽位CRUD、槽位内ST导入/更新/转移、代理修改、
停用恢复与空槽删除已部署。生产实际空槽创建→就绪→停用→删除，以及登录/鉴权/CSRF、
桌面/390px页面检查通过。真实Free与无认证代理资源仍缺，真实研究/上传强停未另行验证，
不得将确定性测试当作这些真实资源证明。

site/worker继续d8630962（v3.3.0）；mirror于v3.3.1修复日志事件循环阻塞，再于v3.3.2
晋级c705c62e8412444bf6e0934943a38ecfd234eb2b，镜像
sha256:301df089c37d36d15c97aa539138d10a3a1885dea195d5300cff0eec5116f36c。
完整运行身份、备份/回退路径见RELEASE_PLAN。原账号12 active Plus、1 paused Plus、1 active Pro；
原账号绑定及五runtime的unit/config摘要仍与首次发布前一致。

- 正式生成文件下载：logbuffer-production-download-final.txt，Chrome原生保存完成，落盘22字节
  与期望完全一致；预览菜单精确放行Original file，跨访客归属断言保持。
- 日志补丁：积压7000的同OVH微基准100样本/并发1，append p50/p95由23.516/30.904ms
  降至1.410/1.485ms，保留SQLite FULL；不是全站倍率。生产匿名本机请求12次由709–4436ms
  降至18.63–58.33ms。拒收58158为补丁后首样本且后续不增长，历史丢失不抹除。
- 任务恢复缺陷：原恢复器仅认被捕获的assistant消息，工具轮最终答案可能是另一条同轮消息。
  v3.3.2通过权威parent graph确认同轮最终后代；跨用户轮次、兄弟分支、错误绑定、循环和
  未终结消息均不能释放。首次夹具binding非法已修正，真实RED为2 failed/9 passed；
  定向46 passed、双服务HTTP/outbox/进程重启/真实回收器7 passed、mirror全套1237 passed/82.35s。
  隔离公网Plus真实回复16.194秒、首流8.665秒，借用后恢复原绑定。
- 无引用旧占位：用户明确批准一次审计释放。发布前精确预览40条，全部早于v3.3.1启动，
  无conversation/message/tool/file引用；在线备份后写cancelled及每条审计，含“上游UNKNOWN、
  本地放弃跟踪”，没有写成功、删历史或改账号绑定。工具仅显式执行，未加自动超时清理。
  unknown-release-production.txt；隔离工具测试保护有引用/新任务/历史并验证幂等。
- v3.3.2启动后127秒核验，发布前4条有引用running任务均已通过恢复流程成为completed；
  当时新发送8条未再出现本地429。观察窗口短，后续端到端证据另记，不宣称长期零故障。

首次发布发生有界stop维护中断，SSH挂起后按备份阶段续行；不承诺无损热更新。
测试与观测失败全部保留。work/public-benefit为本任务忽略证据目录，截图仍在外置盘artifacts。


2026-10-21 原 Chrome 故障修复：上传 I/O 与聊天/研究分开准入，各自沿用账号容量4（生成4+上传4），不再用生成满载拒绝文件传输。所有运行任务仍保护租约。已读取到的本访客真实对话终态立即进入原有 durable finish，不额外请求上游，不按时间释放未知任务。修复与最终验收状态见 `mirror-mvp/notes/2026-10-21-original-chrome-incident.md` 和发布记录；本段不是上线声明。
