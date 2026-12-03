# 公益主动释放不再等待任务（2026-11-19）

状态：LIVE。公益站点 `09b2dcef731636e96b2b73450223af711c655790` 已合入 `feature/public-benefit`，并于美东 01:11 切换到 `sha256:f46039f4ca9c1346ca52f25f1b1f73baf178b1625da92b0ae2557c65d68c5796`。公益镜像与商业站未重启。

- 本人主动释放在同一事务内腾出席位、停止时长计费并取消该席位的本地未完成任务。到期沿用强制释放，按到期时刻停止计费；未改变空闲回收规则。主动释放不发上游会话级停止指令，不声称上游已结束，也不把迟到结果记为本地成功。
- 本地 carpool 1453 项通过，[公益 CI](https://github.com/hotsu32/chat-mirror/actions/runs/44469898566) 全绿。公网验收用真实登录、换票、合成运行中任务验证主动释放和到期强制释放，已归还验收资源。生产 Chrome 验证席位页、规则页往返及刷新占用，未在生产注入合成任务。核对生产 site restart0、schema42、无逾期仍开放席位。
- 上一容器 `chatshare-public-production-site-1-before-signin-09b2dcef` 和受限配置快照 `/opt/chatshare-signin/production/public-09b2dcef/` 保留；回退只切站点应用与 Compose，不回写旧席位或额度。

# 公益席位紧凑目录（2026-11-18）

状态：LIVE。仅公益站点更新为 `5f648e328ed6355fec1029ab96c74bc2ea309917`（`feature/public-benefit`）/ `sha256:87b0cae60b67d2da65108caa12e5cf3462058abb5925e6321bfd3a82a528366a`，美东约 22:48。镜像启动时间不变，未执行任务取消。

- 首页沿主站黑白字体与色彩，首屏展示按档位分组的席位，规则缩为单行，详细说明在 `/quota-rules`。保留领席前时限及无障碍关联；额度计算、登录、订单和镜像均未改。
- 本地 1451 项通过，[公益 CI](https://github.com/hotsu32/chat-mirror/actions/runs/44453694275) 全绿。签入的合成页面在 1440/390/320px 验证单行、可见席位及搜索；公网验收领席及失败退额通过；生产 Chrome 1440/390px 核对首屏、原生刷新、规则页往返。生产检查 site/mirror restart0，未见新增异常堆栈。
- 仅站点回退，上一容器 `chatshare-public-production-site-1-before-signin-5f648e32`，配置快照在 `/opt/chatshare-signin/production/public-5f648e32/`；保留当前数据库及启用中的额度配置。

# 公益席位滚动时长额度（2026-11-18）

状态：生产自美东 22:21 起全量启用。公益站点和镜像 `340bef4bf31f18bd360db9301432216b1dce7c09`（`feature/public-benefit`）；商业业务签发端 `5ba2c53d27e8b7a5c8d88b8dcdd10e872839aa19`（`feature/commercial`）。未修改商业控制层、商业权益或促销。

- [公益 CI](https://github.com/hotsu32/chat-mirror/actions/runs/44450429253) 和 [商业 CI](https://github.com/hotsu32/chat-mirror/actions/runs/44448988507) 通过。公网测试站用合成新用户验证登录、领席前提示、镜像兑换及明确初次加载失败退额；本地有头浏览器验证桌面及 390px 的倒计时、键盘展开和最后两分钟提示。公网测试没有用真实上游对话作成功证明。
- 生产目录可见规则；匿名领席拒绝，商业站健康。新结构 schema 42，首查存量席位已按生效时刻纳入账本、无重复在用用户、无逾期未释放。发布切换按已授权流程中断并审核 7 条公益任务，不声明上游终态。
- 生产记录及一致性备份在受限目录 `/opt/chatshare-signin/production/public-quota-5ba2c53d-340bef4b-r3`。保留前版镜像与配置。按 [运行说明](../../../carpool/deploy/public-quota.md) 优先关闭额度开关回退，保留账本与封禁，不覆盖现行数据库。

# 用户封禁与跨站席位释放（2026-11-18）

状态：LIVE。公益站 `9424a33363993c6208f97636c24dfb5d3a115525` 合入 `feature/public-benefit`；商业站和控制层 `be6dd46776a4520867359024854187d78b830f06` 合入 `feature/commercial`。生产运行的镜像 SHA-256 分别为 `872edd170141e8639c708453fd5d192b53127501007795eb5090a4f97b21fbfd`、`e5ced68576619e5e0ee4106751c655c22c7ce9be227aed8471cf42923fd76776`、`1d708c18fa22289f5795edfa469ff4a75297a50eae0e234ff9ba5ac483aeed58`。

- [公益 CI](https://github.com/hotsu32/chat-mirror/actions/runs/44444537896) 与 [商业 CI](https://github.com/hotsu32/chat-mirror/actions/runs/44444543891) 全绿。公网测试站用合成账号走真实商业登录、公益回跳、领席和镜像换票，再经管理员 API 封禁；审核了同编号重放、旧会话及预先签发的断言无法再入席。
- 三个生产容器健康、重启计数 0，无新增 Traceback 或审计写入错误。生产在开闸前按既定强制更新流程取消并审计了 8 条公益任务；不声明上游终态。统一后台针对授权目标完成封禁，商业登录、公益禁用、商业控制及席位释放均经只读回查；不在仓库记录客户明细。Pro 公网容量查询一度显示 2/3 在用。
- 保留旧容器和一致性 SQLite 备份，受限回滚目录 `/opt/chatshare-signin/production/customer-ban-be6dd467-9424a333/`。三侧新增结构兼容现有数据。回退不能用旧库覆盖新写入；老版本不会执行封禁标记，已有封禁后回退必须专门保留拒绝能力，不把直接切旧镜像当安全回退。

# 公益站使用商业账号登录（2026-11-18）

状态：生产已启用，真实生产请求的只读关联已验证；测试站登录、回跳、领席、镜像换票、日志关联和退出已通过。生产 Chrome 验证目录和前往商业登录页。生产只读观测到 2 个登录入席记录，其中一次关联到入口 114、传输 1、上游 72 条结构化事件；该样本没有任务记录，不把后台请求当成生成任务或真人操作。未用浏览器主动登录生产账号、发起生成。

- 商业站 `bbd1896f0589f45c981d4d1e767f586030e84985` / `sha256:eb8836be4e14604fb30313dc6d43afb261f8af7f5672a06c36dedd07fbb97c97`；公益站 `7186553647eacce2e5673c1bd1396ec7a48bb7d4` / `sha256:e93c5a0033e691d6d17f865d85d475b6c9a04b58ba5c9e0642b535e4603ce7f0`。镜像和任务 worker 不换版。
- 公益网站公开目录、入席需登录，不要求商业权益。生产匿名直接入席 POST 返回 401；公益库 schema 40，生产只读查询 broker 可关联新表且隐藏访客凭据。
- 账务用户以商业 `users.id` 关联公益 `pb_signin_accounts.subject`，再通过 `visitor_hash` 查 `pb_leases`；`lease_id` 查任务；`account_id`、`pb-${owner_id}` 和占用时段关联请求事件。仅保留结构化活动证据，不能据此判断每个请求是人还是脚本；匿名旧数据不回溯关联。
- 第一次公益切换因内部兼容 origin 与公网回调地址混用启动失败，脚本回退。修复将签名受众独立配置，保留 Origin 校验和原数据目录；新增回归，公益业务全套 1448 通过。公网测试以未付费合成账号入席，并实际关联镜像入口及上游失败日志；该合成资源不验证上游模型成功。
- 正式公益切换按既定流程关闭新任务，2 条运行任务持久化标为管理员取消并审计，随后恢复入口。回滚材料在受限路径 `/opt/chatshare-signin/production/`；两站旧容器保留。回退只更换应用和配置，不覆盖当前库、不恢复已取消任务。公益回退先于商业。

# 公益历史连续性 v3.4.41（2026-10-30）

状态：LIVE，限定公益历史分配和历史入口。用户批准本次实现、测试和直接上线；不改变商业席位规则或转移账号。

- 精确候选 `v3.4.41` / `f636a353c1dad75ef1603a6b9d6259a5dd94284d`。仅公益 site 更新；mirror v3.4.40、worker 原发布保持。
- 新分配先保留有效席位，再在有处理余量、占用不高于最低占用+1的账号中按真实历史使用时间选取；无合适历史沿用既有请求负载排序。原会话只在原账号恢复，容量、健康和所有权不放宽。
- 首页新增跨账号历史入口。schema35只添加标题索引表和查询索引；历史回填必须来自已验证任务引用，文件不当作会话。后续复用现有镜像标题 outbox；未被证明为会话的旧内容不猜测导入。
- 本地：新增行为 RED 5失败/1原行为通过，GREEN10通过；完整 carpool1318、mirror1461通过。CI [41067168143](https://github.com/hotsu32/chat-mirror/actions/runs/41067168143) 双完整套件与依赖审计全通过，精确SHA签名收据已在目标主机验签。
- 隔离公网 `pb-acceptance.chatshare.tv:18443` 已部署相同site镜像；测试临时借用一个Plus账号，在生产先预占一个普通测试席位，测试站另外两席封存，不移动现有用户。测试结束暂停测试账号并释放所有本轮测试席位。
- 升级前SQLite在线备份，迁移前后quick_check/FK检查；保留原site镜像 `37cead3b7dbac6f173edb37993dfab930b0970ba`。已在独立副本用该原镜像执行Db.migrate及旧snapshot，schema35/quick_check均通过：运行时可忽略新增表，不能只靠旧schema_max标签推断兼容。应用回滚使用persistent_rollback保留新增表和所有当前数据，不恢复旧库覆盖新会话。
- 已用 `promote_guarded.py --services site` 完成site-only发布，运行image `sha256:3d2e52c5d4cec65c3b79e969b11c6d01bdf9bfad1c044bb22d394e018135cdb8`、精确SHA一致、restart0。mirror/worker的image与启动时间保持不变。schema35、quick_check ok、FK错误0；迁移首次回填8148条有所有权和任务引用的会话。旧会话无标题先显示“未命名对话”，访问对应账号的原生侧栏后同步真实标题。
- 真实正式入口为共享主页的 `https://public.chatshare.tv/`，镜像跳转 `https://chat.chatshare.tv/`。业务容器仍使用兼容origin，由现有网关转换；不能把容器origin误当对外公益首页。本轮未修改该映射。
- 常用Chrome在隔离公网及正式公益均实际发消息、收到完整回复、释放席位、重新进入、核对同account/owner和旧侧栏；随后在原会话追问口令均得到正确回复。又从首页历史按钮恢复原URL并核对原消息；完成后释放本轮全部测试租约、暂停借用的测试站账号，保留内容归属。自动化首轮过早按Enter只留下草稿，未当作成功；改为等原生发送按钮可用并点击后，页面第二条回复和后台completed任务均核实。
- 手机390px与桌面视觉验收无横向溢出，历史按钮可用。新增历史查询组合（affinity+列表）在生产只读50次，中位约17.5ms、最大约58.4ms，不代表页面E2E指标。生产部署后site来源3626条响应观察中无5xx/Traceback；镜像来源仍有既有上游503，不把它计为业务站回归或声称上游永不报错。
- 证据目录：实现worktree `work/public-history-affinity/`；受限服务器 `runtime/history-affinity-private/` 及 `production/releases/v3.4.41/`。不提交会话截图、凭据或数据库。

# 返回主页按钮 v3.4.38（2026-10-27）

状态：LIVE，限定本次返回主页功能。

- 不可变 tag `v3.4.38` / `89d7a4b21c7202feb7b10440b8854556e35185f5`；仅 mirror 更新，site/worker 保持原版本。镜像 `sha256:609dda383f338805969f81ad781881f712d7d9c59c0f2122d971f98d97da70ed`。
- 右上角 44px 房屋图标复用 `MIRROR_CARPOOL_PUBLIC`，普通链接一键返回公益首页，支持深浅色、手机与键盘焦点，不依赖历史回退。
- CI 40440575265：mirror 1440、carpool 1308 全通过，0 skip/failure/error；签名测试收据已验证。初次 CI 因浏览器 transport 测试假 DOM 缺 head 失败，已将这些测试明确建模为 DOMContentLoaded 前阶段，原权限断言保留后重跑全部通过。
- guarded 发布已保存配置、DB备份和旧镜像；按既有用户直接发布授权停止排空等待并在同一发布锁下更新镜像，未修改任务/席位记录。回滚资料 `production/releases/v3.4.38/`，直接发布授权与当时运行数单独落盘。
- 生产准确 SHA/image、restart0、schema34、quick_check ok/FK0；home200，匿名 mirror/admin401；同 owner 恢复准入 open。观察窗口 Traceback/ERROR0。
- 常用 Chrome 从公益首页进入 Plus，镜像新按钮可见，href 为 https://chatshare.tv，实际点击回到首页并核对标题。商业版同一实现已在其测试域名验证 Dashboard 跳转及手机 390px、深色和键盘 Enter。截图位于商业 integration 的 `work/home-button/`，不提交账号页面截图。

# 新席位请求负载分配 v3.4.37（2026-10-26）

用户批准取消普通重新分配黏性、按真实请求负载分配，保留有效席位和运行任务，测试后直接部署。本批只改site，无schema/凭据/历史权限变化。旧私有内容不因群多数投票批量公开，权限策略另批处理。
来源为现有独立telemetry库；60s/300s真实upstream.response排序，任务满载优先避开，席位与任务作为平局因素。缺失/超过60s无镜像日志时退回原策略，不额外发上游探测。
状态：LIVE（限定新席位负载分配，不包括历史共享）。
- tag v3.4.37 / `37cead3b7dbac6f173edb37993dfab930b0970ba`；site image `sha256:56b08267e3c7ba02102bde876e437d2e70773cdc9dcceddeb6bbfcce269d8367`。仅site更新，mirror保持v3.4.33，worker不变；回滚资料production/releases/v3.4.37，保留v3.4.36镜像和配置，不恢复旧业务数据。
- 定向17通过，本地业务全套1308通过；CI40264640390业务、镜像与依赖审计通过，签名证据绑定精确SHA。前一次CI的旧管理员测试依赖首行账号顺序，改为核验订单实际占位账号，定向34通过；未改变业务断言。
- 真实telemetry只读回放三档计算46ms，能选出低请求账号；无额外上游探测。准确生产身份、schema34/quick_check ok/FK0、首页200、匿名镜像/管理401；site restart0，mirror启动时间未变。发布后日志site1533行/mirror5747行，Traceback/ERROR0。
- 常用Chrome首次和复试均进入匿名页面，未隐瞒失败：本地席位检查204，但上游文档匿名、会话接口无登录身份；旧health记录过期，既有内部probe调用返回404。不能仅凭空会话断言ST永久失效。
- 异常账号d42dccac仅暂停新准入：purpose paid -> off，status与现有两个席位不变，pool.admission_quarantine审计留存。恢复前需验证上游登录，再恢复purpose paid；此运维状态不随代码回滚自动恢复。账号登录恢复与既有probe404仍待单独处理。
- 在同一常用Chrome中释放本次测试租约，再由新算法重新分配，Plus输入框可见；任务标签关闭、用户原标签保留。证据work/shared-pool/browser-proof.json、production-entry.png、health-smoke.json、postdeploy-replay.json。不能把正常账号通过写成异常账号已修复。
- 历史隔离未取消；普通重新分配已去黏性，明确请求恢复原对话的/resume仍返回原账号。

# 首页交流群 v3.4.36（2026-10-26）

用户授权官网醒目展示QQ群1126584370与提供的二维码，并批准B版邀请邮件发送给所有登记邮箱（排除示例邮箱）。
仅site模板/CSS/静态图片变更；桌面hero右侧，窄屏介绍下方；原图可点击打开，保留二维码像素。邮件为独立一次性运维活动，不修改预约发送逻辑。发送账本保存在生产site-state/group-invitation-20261026，逐邮箱持久记录SMTP结果，未知结果不自动重发。
本地常用Chrome1440/390宽度渲染通过，二维码加载、群号、无横向溢出；定向10通过。状态：LIVE。site-only发布，mirror/worker/数据库不变；保留旧site镜像与配置回滚。
- 生产tag v3.4.36 / a7635e79553641719e89717b1b2a85cb79cc915a；image sha256:b0d95166e6f9254559f1ebefc1f029fb7c499c3d15da82184e1fda1e49da89b4。回退资料production/releases/v3.4.36，旧site v3.4.35。
- 首次完整测试1304通过/1失败：遗漏共享CSS内容哈希同步。修正首页与预约页哈希后定向通过，本地完整1305 passed；CI40259252974镜像/业务全套与依赖审计通过并签名。
- 常用活跃Chrome公网1440/390宽度：群号正确、原始二维码加载、无横向溢出、截图确认。首次探针wait_for_function被生产CSP禁止eval，改用img.decode原生加载等待，未修改CSP。任务标签全部关闭，用户原有标签保留。
- 精确生产身份、首页200、匿名mirror/admin401、DB quick_check ok/FK0；site restart0，2分钟日志6854行Traceback/ERROR0。
- 邮件：112去重地址排除4个example.com，108封均SMTP accepted，0拒绝/未知；每封独立收件人、前置群号、原图CID嵌入。未追踪打开或读取收件箱，不宣称全部实际入箱。名单与逐地址结果仅在受限运行目录，不进Git。
- 证据work/community-home/与work/group-invitation/；远端site-state/group-invitation-20261026/持久账本及SMTP汇总。

# 每账号3席 v3.4.35（2026-10-25）

状态：LIVE，席位政策已上线。

- 用户授权 Free、Plus、Pro 每账号上限统一从5改为3。仅修改site共享席位常量；已有超额租约继续有效，自然释放至不足3席才允许新准入，预约保留位同样计入上限。无迁移、无强制回收、无任务并发调整。
- 不可变tag v3.4.35 / `242d739bbe7b6f452b6c6d50ada8d9f00c1909e1`；site image `sha256:40d492882262649e4e5d32ae43e3862dda95b9eb6b164caf58c81d7c8539bebc`。mirror仍v3.4.33，容器ID和启动时间与发布前一致；worker未更新。
- 定向51项通过；本地site完整1305 passed（1既有依赖警告）。CI 40206939303：site与mirror完整套件、依赖审计通过，签名收据绑定准确SHA。准确site镜像独立无网络进程核实SEATS_PER_ACCOUNT=3。
- 早期候选v3.4.34未部署：完整测试发现3项旧容量样例，更新Free总容量/多账号容量与预约位样例后重新全测；tag保持不可变，不移动失败候选。初始编辑误改599秒断言已在候选提交前恢复。
- guarded发布通过签名门、保存配置与DB快照，只重建site。生产准确SHA、restart0、schema34/quick_check ok/FK0；首页200、匿名mirror/admin401。发布前17个活跃租约检查时全部仍活跃，无缺失或强制释放。
- 用户常用已开启Chrome公网：首页显示Free总21、Plus总75、Pro总3；实际点击进入Plus成功显示输入框。仅关闭本次测试标签，保留用户原标签和浏览器。截图、browser-proof、health、测试日志位于work/seat-cap-three/。
- 回退：production/releases/v3.4.35保存旧site v3.4.31镜像及配置，使用persistent_rollback.py保留当前业务数据库，不恢复旧快照。席位收缩本身不解决上游429，未作此承诺。

# 提示自动收起 v3.4.33（2026-10-25）

状态：LIVE，限定本次提示行为改动。

- 用户明确授权修改并部署公益生产。仅 mirror 上传 cooldown/busy/storage 与历史限流横幅：最后一次提醒 15 秒后自动收起；新失败重新提醒；成功上传申请/历史读取清除对应旧提示。不自动重试、不改变上游冷却、权限或席位回收提醒。
- 不可变 tag `v3.4.33` / `5d43f82660080771dded2029d22e3b0e3fd21f6d`；image `sha256:bad1b69614157b5f5e06ddccc01d12344bc85b23aec97f52afca16748595e2da`。site v3.4.31、worker、schema34、账号、代理不变。
- 定向 13 passed；本地首次完整 1438 passed / 2 failed（本机代理拦截本地 HTTPX 连接），设置 NO_PROXY/no_proxy=127.0.0.1,localhost 后下载模块 24 passed，完整镜像 1440 passed。未修改测试断言或产品代理。
- CI 40202605375：mirror 1440 passed、site 1305 passed、依赖审计通过；准确 SHA 签名收据在 production/test-evidence/SHA。生产准确镜像脚本另由真实 Chrome 校验与本地源码一致。
- guarded 发布先保存 env/compose/DB 快照并验证签名；等待仅余 1 条长运行聊天后，按用户既有“不用等排空直接部署”授权停止本次等待器，在同一发布锁下更新 mirror。未更改任务记录。直接部署授权与任务数保存在 releases/v3.4.33/direct-deploy-authorization.json。
- 首次重启后 smoke 报 anonymous_mirror502，保留失败；随后同一检查通过：准确 image/SHA、mirror restart0、home200、anonymous mirror/admin401、DB quick_check ok/FK0，resume 后准入 open。2 分钟日志抽样 mirror2796行/site3671行，Traceback/ERROR0。
- 用户常用已开启 Chrome 公网：从公益首页真实点击 Plus 进入，输入框可见，生产 tab-binding 脚本与不可变版本源码逐字一致。专用请求受控模拟 cooldown/busy/storage/history429，四类提示均在 15 秒计时后的检查内消失（浏览器等待上限20秒）；期间无自动重发；新错误重新出现，成功上传申请和历史读取立即清除对应提示。截图与 browser-proof.json 已留存。仅关闭本次专用标签并确认关闭，未关闭用户已有标签或浏览器。
- 回退：production/releases/v3.4.33 保留 v3.4.32 / b5412b35 对应镜像、配置及快照，使用 persistent_rollback.py，仅回退 mirror、不恢复旧业务数据库。
- 证据：work/notice-autohide/。任务自建 Chrome 标签使用生产注入脚本，受控响应只作用于该标签的专用验证请求；不故意制造真实上游429，不能据此宣称上游限流已经消失。
# 2026-11-25 商业镜像历史翻页与会话文件下载

- 美东 23:12 首次切换商业控制面与镜像 `31ea749ba76fe96db471e6b5bd032fb7eb77bcc8`，控制面镜像 ID `sha256:0cb4edbff8c4155a4b4f3d019529b2c213ad341236744242a643293e415a91f7`。美东 23:26 仅更换商业镜像至 `43739bbfdcd6f33e7c6586002da1ac0a6db1a208`，镜像 ID `sha256:92944722f2195d0a04e11414b9f90ef852a645d98745cc8b3127280d5a15938b`。[最终 CI](https://github.com/hotsu32/chat-mirror/actions/runs/45754466316) 通过。两次正常排空，不强制中断任务，商业业务站、公益站、浏览器 worker、租约、代理和账号未切换。
- Chrome 桌面与手机尺寸的合成长对话测试均连续上翻三页、保留 300 条并到达首条。公网已读取新历史脚本；未复验用户最初报障的长会话。原工单生成文件在生产用原席位标识走普通下载路径，首次验收因工作区子目录未识别停在 `file_reference`；补丁上线后拿到 46,694 字节的单页 PPTX 并通过 ZIP/OOXML 校验。此为服务器侧真实文件验收，不等同用户浏览器或办公软件已打开。公网仍不开放内部验收入口。
- 旧镜像及控制面容器保留。第二次切换回退工具在 `/opt/chatshare-commercial-production/release-tools/support-download-43739bbf.Yzqbif`，回退仅将镜像恢复至第一轮。第一轮切换回退工具在 `/opt/chatshare-commercial-production/release-tools/support-download-31ea749b.SRvX50`；按逆序回退，不使用 `--force`，沿用当前账本。对应目录内 `production-support-release.py rollback` 会回读实际运行状态。

# 2026-11-25 单账号主动健康检测上线

- 商业业务站和控制面使用 `7bf9b0bd0e9fd24576a682eb2f74f76723323743`，保留现网验证码引导。站点镜像 `sha256:a876d72e6b4afe70605d9eb0995a2057b5090f0e93ac6933648e7d981c2f5444`，控制面 `sha256:6fdae2455156f61f93ce535932cce04844329d4e48ec1455cc876a3063b1aa35`。[精确提交 CI](https://github.com/hotsu32/chat-mirror/actions/runs/45624070435) 已通过，同制品商业公网验收站返回真实观测。
- 公益自有池使用 `dd526791b9f7d602bf2ad85e21dc056454e868d9`（现网源码上的窄回移，不带其他已在功能主线合入的目录/租约改动），镜像 `sha256:fd746297427462b08784b885cf4cdc8b9d9cfca829aa7c02b49fc5cf37ce5724`。同制品在隔离 schema 43 库通过鉴权、观测、冷却与探测权限不能用于其他管理接口的检查。生产原公益管理连接器未开放，新增授权仅对单账号健康探测生效。
- 公网 Skill 实测：共享池返回 `observed/ok`（页面/API 200、身份与档位已验）；公益自有池返回 `observed/unreachable`，为真实异常观测而非接口错误。两份结果均有新时间和审计。公益原准入判定 `session_dead` 未被这次网络异常覆盖。商业 WY 密码预检登录及退出通过；没有执行本次聊天端到端。商业/公益镜像进程、浏览器 worker、号池配置和 VM2API 不变。
- 保留原容器及状态挂载，未强制中断任务。受限回退记录：`/opt/chatshare-commercial-production/releases/account-health-7bf9b0bd` 和 `/opt/chatshare-commercial-production/releases/account-health-public-dd526791`；对应工具计划在 `/opt/chatshare-commercial-production/release-tools/account-health-20261125`。回滚不覆盖当前账本。

# 2026-11-25 商业控制面和镜像：共享租约

商业生产于美东 02:55 切换到 `563031a05260be86bc59a0c13eb1f30fbe2b19e9`，只更新控制面和镜像，业务前台、后台浏览器进程、观察器、公益站和 VM2API 不变。切换前等待商业任务自然结束，无强制中断，没有数据库迁移。控制面镜像 ID `sha256:9b6db51b6a058d61cf1c8a8fb912e94b9c23eb39c7c93fac1417216b1c314156`，镜像转发 ID `sha256:ace6d75c81e10f0dda3200442469c8d6d4d297b4a1b62d61da9a5bc115172831`。

[精确提交 CI](https://github.com/hotsu32/chat-mirror/actions/runs/45557763648) 通过。独立验收站的真实账号测试本次经授权跳过，合成与自动化回归仍通过。WY 在本机常用 Chrome 通过邮件验证码登录，查看订单、使用原 Plus 权益进入、发送一次、看到回复、刷新读回同一对话、返回「我的服务」并退出。进入到可输入为单次 9.6 秒；未观察到发送时自动整页刷新。测试请求编号 `e6f0e4cb1620f8ea6d4c13e7ddc2c3a6` 对应一条已完成聊天任务。前一次探针等待固定落地状态超时，未发送消息；同席位日志确认入口票据正常兑换，首页与后续请求成功。测试未付款、未新开席位，原账号绑定与到期时间不变。

旧控制面与镜像容器已保留。回退记录在 `/opt/chatshare-commercial-production/releases/commercial-lease-563031a0/`；使用 `/opt/chatshare-commercial-production/release-tools/commercial-lease-563031a0.2N1Quf/` 中的 `release_swap.py rollback plan.json --stage production`，沿用现有挂载和当前账本。没有执行回退。

# 2026-11-24 商业侧栏隐藏无标题会话

商业生产镜像于美东 06:37 完成切换，源码 `99134f0c964ec7a8990b6dd441545d25c7d5a623`，[发布版本](https://github.com/hotsu32/chat-mirror/releases/tag/v4.0.0-sidebar-title.20261124.1)，镜像 ID `sha256:fd17e8ec104d366e552b74d3ff7729825056fa1dd2c5c4e933c2e412a4ef840d`。无标题项从普通商业共享列表排除，不改变会话归属、原链接或其他站点。

镜像回归 1,854 项通过、1 项跳过；精确版本 CI 通过。验收容器确认版本、匿名门禁及过滤逻辑。生产首次排空超时未换容器；恢复检查退出后重试通过，未强制中断任务。真实浏览器从业务站登录并进入原测试 Plus 席位，页内请求返回 17 条有标题会话、零占位。生产自然流量已出现过滤记录；本轮未独立确认原生侧栏的 DOM 渲染。旧容器保留，回退记录在 `/opt/chatshare-commercial-production/releases/sidebar-title-99134f0c-retry`；回退仅换商业镜像，沿用当前状态。

# 2026-11-24 商业号池故障恢复

状态：商业生产号池已恢复，3＋3＋2。六个受影响账号迁入两个新建的托管 Chrome 槽，另两个健康账号保持原槽。商业控制面和浏览器迁槽进程更新；未重启商业业务站、商业镜像、公益站或 VM2API，未归档账号或清理旧槽。最后一笔公益借用到期后才迁移。

- 源码 `664c463dedd242da2712e781187fb1ffdf01fc9a` 已合入 `feature/commercial`；[发布版本](https://github.com/hotsu32/chat-mirror/releases/tag/v4.0.0-commercial-recovery.20261124.1) 与 [CI](https://github.com/hotsu32/chat-mirror/actions/runs/45343276014) 对应同一 SHA。运行镜像 `chatshare-control:move-recovery-664c463dedd242da2712e781187fb1ffdf01fc9a`，镜像 ID `sha256:a19ccfdd693ce308701bd8eb5a543ebc280e6c592423bff615b7fda1b732c702`。
- 控制回归 502 项、商业集成 47 项通过（1 项可选浏览器用例跳过）；验收容器运行同一镜像，合成验证保留终态恢复记录、拒绝运行任务和有效公益借用。没有改写或删除恢复记录。
- 生产逐号经真实镜像探测，八个账号均通过页面、API、身份和套餐校验。最后一号刚迁完仍出现一次代理错误，随后确认镜像加载新凭据版本并通过。28 份有效权益的原账号、席位主体与到期有效性逐一核对，发布前备份中的 8,523 条归属记录均保留。真实生产日志见首个迁入账号的历史读取成功及聊天流成功终止；公网浏览器复验至登录入口，不等同于逐客户执行登录和聊天。
- 发布及回退记录：`/opt/chatshare-commercial-production/releases/move-recovery-664c463d/`；旧控制面和浏览器进程容器保留。回退仅使用 `release_swap.py rollback` 更换应用并保留当前状态；不回灌数据库、不撤销已验证账号绑定。

# 商业主分支补齐现网改动（仅源码）

本轮只对齐源码，不部署、不打发布标签。镜像基线为已运行的 `2bafa96e`，控制基线 `03c9abd1` 已包含在其源码历史中。保留主分支独有的遥测与传输改动；排除未上线的侧栏索引、原始 telemetry、个案材料和与本次应用对齐无关的运维脚本。用整合后的精确提交做后续统一验收，不能把本地回归等同生产验收。

# 2026-11-22 Work 面开放 Stage A（切换器可用、停止强制聊天表面）

状态：LIVE（商业生产镜像已替换，隔离浏览器验收通过）。只更新
`commercial-production-mirror`；site/control/observer 与公益镜像未动，无 schema、
DNS、账号迁移或凭据导出。

- 源码 `e4ddc6ae16d11f6d147bc7ca6f173ef47f0f1a8f`，镜像
  `chatshare-mirror:work-stage-a-e4ddc6ae`，digest
  `sha256:1a99c417119c6dd31890d17dac5dd8cc644f7a85b71eb24c5ffa88931a58c6ae`。
  构建上下文为 worktree `mirror/`，`--build-arg RELEASE_REVISION` 为上述 SHA。
- 变更：切换器不再整个关闭；容器 `pointer-events:none`、子 radio/button
  `pointer-events:auto`，`guard.py` 在捕获阶段吃掉容器的 `pointerdown`/`mousedown`
  手势，普通 click/键盘仍到达两个选项。镜像不再在每个文档发
  `oai-chat-surface-mode=chat`（应用自己写、启动读、读完清；默认聊天）。`/work`
  页面与 `work.data` 放行；Codex 与 `backend-api/work/**` 仍关闭。新增
  `files/library`（挂载文件，按内容 id `library` 由 `authorize_resources` 判归属）、
  `automations`（owner 裁剪）与四条低风险 POST 读取（keep）。
- 测试：完整 mirror 套件 **1754 passed / 1 skipped**（brotli 未安装，既有跳过）。
  新增/改写：两种切换器构建的容器/子控件规则与手势拦截、`/work` 入口开放而
  Codex 关闭、新路由所有者放行与其他席位 403/空集合、镜像不再发表面 cookie。
- 生产验收（临时商业席位 `pb-84`，1 小时租约，验收后 revoke，账号当前 0 个
  active 商业租约）：Work 启动、点聊天留聊天、点工作进 Work 并保持；Work 发送
  `gpt-6.2-sol-wm`/`tpp`/`local.continue_in_work` 返回 200；切回聊天后发送
  `gpt-6` 返回 200。四条低风险 POST 非 403；`automations` 200（非号主席位空集合）；
  `files/library/mounted/capabilities` 对非号主席位 403（设计如此，号主席位由
  ASGI 测试钉住）。
- 回退：旧容器 `commercial-production-mirror-before-work-stage-a-e4ddc6ae`
  保留，原镜像 `chatshare-mirror:p0-files-aded8903`，digest
  `sha256:be06f93ab7df1011f6fba80f6cd26c662f03afdaa1af34d4b0e9af102597d1a0`；
  回退只换 mirror 并沿用当前 state，不覆盖数据库。发布记录
  `/opt/chatshare-commercial-production/releases/work-stage-a-e4ddc6ae/production/`。
  本次 drain 因 25 个活跃商业席位持续产生任务而超时，最终用 `release_swap.py apply
  --skip-drain` 切换（上一版 `c35ea88a` 亦保留为中间回退容器）；未执行生产回退。
- 边界：测试账号是 `shared_5`，不是独享号；`files/library` 与 `automations` 的
  "号主席位 200"只在 ASGI 层验证，生产共享席位按设计 403/空集合。切换器在两种
  构建上的真实点击已在生产 Chrome 复验；未重新测量上游是否改变默认表面，若默认
  改为 Work，应按笔记只对无 cookie 的文档设一次 chat。

# 2026-11-19 运维日报：项目进展与健康分层

状态：生产已部署，正式 QQ 投递随原计划于美东 08:00 运行，本次未向群里试发。仅替换宿主 `/opt/chatshare-bot/action_digest.py`，运行代码 `1892a0cbdfa28f6f47f1f56ab5b5b618898bbb15` / [发布版本](https://github.com/hotsu32/chat-mirror/releases/tag/v4.0.0-ops-digest.20261119.1)。未重启站点、镜像或机器人，未修改定时、周报、告警、历史日报或发送账本。

- 本地运维工具 43 项通过，仓库笔记验证与[精确版本 CI](https://github.com/hotsu32/chat-mirror/actions/runs/44477615998)通过。候选用实际生产只读数据运行隔离投递：日期快照早于捕获发送、同日防重；正式入口无发送预览验证四段正文及日期链接。公网后台匿名仍转管理员登录，未纳入真实群投递验收。
- 原脚本保留于 `/opt/chatshare-bot-releases/1892a0cbdfa28f6f47f1f56ab5b5b618898bbb15/action_digest.before.py`。回退在日报服务空闲时取得现有发送锁、核验脚本哈希后原子恢复，不重放发送或回写日报。

# 2026-11-13 数据库明细查询与旧群会话升级

状态：LIVE（本轮付款、订单与权益真实QQ查询链路）。2026-11-13美东09:40:56收到用户真实@提问，09:42:12发送565字符答复，用户确认群内结果正常。运行源码 `dbe1d76407ea059ec0bf8a5b6208b6fbd6843f16`；内部bot注册8工具、QQ Ready、restart=0。两个站点与客户机器人容器ID不变，原日报与快照任务不变。

- 末次真实QQ验收：同一旧群会话调用数据库目录/schema及两次query_database，返回最新付款金额/时间/邮箱、订单及权益详情。入站、工具记录、发送日志及用户可见确认闭环，总耗时约76秒。中途批量工具参数、数据库/表名及一次缺name参数错误被模型自行纠正，未宣称零错误或所有自然语言问题已覆盖；工具发现效率仍有优化空间。历史“待验收”记录表示此前状态，以本节末次验收为准。

- 用户09:05美东真实群消息“查看一下最新一笔付款”失败，已证实旧会话系统提示冻结，仍指向已撤下的list_tables/query_db；工具搜索`ops list tables database`未匹配中文新工具后错误地只报汇总。本轮保留失败证据，不把先前新会话成功当作旧群会话通过。
- 新增数据库目录、schema与只读SQL三工具：9个固定现行数据库、当前167表，包含原API未公开的业务字段和全保留日志。安全视图支持JOIN/统计/JSON字段；200结果行/80KB显式截断，聚合覆盖全部匹配记录，10秒超时拒绝；秘密列直接读取/WHERE推断、原始数据库访问、写入、文件函数均拒绝，JSON秘密在SQL处理前脱敏。
- 本地业务/日报/查询回归241 passed、1 skipped，随后增加两项安全用例的定向32 passed；最终[CI](https://github.com/hotsu32/chat-mirror/actions/runs/43443037504)为business243 passed/1 skipped、mirror1634 passed/1 skipped、control266 passed，依赖审计通过。15篇笔记结构检查通过。
- 完整复制旧QQ会话到隔离home，保持原历史，仅刷新一条提示缓存。真实模型成功查询付款金额/时间/邮箱，进一步联查订单付款核对及权益详情；已核对重建提示包含新能力epoch。此回放没有冒充真实QQ入站。生产刷新同一旧提示缓存，消息与群成员映射未删。
- 生产首次严格文件系统保护使没有WAL/SHM的business/public_audit库无法打开；给固定数据库目录开放SQLite协调文件权限后，mode=ro与SQL作者器仍禁止业务写入。生产UID10000通过Unix socket验证9库167表、付款三表JOIN、最近一小时62325条日志完整统计，秘密列/原库/DELETE负例全部拒绝。只读服务配置已通过systemd-analyze verify；源码补齐相同配置修正。
- 修正后的生产Hermes真实模型已调用list_databases、database_schema、query_database，成功返回最新付款金额/美东时间/邮箱及订单状态、权益到期；证据在受限deployment/live-model-proof.json。隔离旧会话home与复制的凭据已清理，保留脱敏工具调用证据。新版后的真实用户@入站尚未出现，不标全部群聊端到端通过。
- 回退资料：`/opt/chatshare-ops-query/releases/dbe1d76407ea059ec0bf8a5b6208b6fbd6843f16/deployment`；旧容器 `hermes-ops-before-db-dbe1d76407ea` 保持停止，原配置/SOUL/compose及旧提示指针备份受限。该发布源 `release_database_reader.py rollback <SHA>` 停新查询服务、恢复原bot及提示指针，保留全部业务数据与聊天消息，不回灌数据库。

# 2026-11-13 内部 QQ 自然语言只读查询

状态：PRODUCTION_DEPLOYED；独立真实模型查询和生产工具验收通过，真实 QQ 用户 @ 入站验收待完成。运行查询源码 `b525b57f8d9dd956697d1ee41825f0c030c0cadd`，只替换 `hermes-ops` 的 MCP/SOUL 与挂载；Hermes 基础镜像保持 `sha256:d4da4a40cd7a28aba983775d9fd31d94cbf153eeb0cb9e844d6d0f612b7c24db`。公网业务应用和另一个客户机器人容器 ID 全部保持不变。

- 根因：旧 MCP UID10000 无法打开直接挂载的生产库。新工具通过管理 GET API 查询四工作区37类资源；三份生产数据库挂载已移除。固定宿主采集器每分钟更新七类大型数据投影，超过10分钟拒绝；日志只保留最近10000条查询窗口，不声称全历史覆盖。业务写工具、Shell、凭据输出均不开放。
- 本地业务/日报/查询回归225 passed、1 skipped（可选浏览器），工作流14篇笔记校验通过。[准确 SHA CI](https://github.com/hotsu32/chat-mirror/actions/runs/43436913849)：business225 passed/1 skipped、mirror1634 passed/1 skipped、control266 passed，依赖审计无已知漏洞。没有把 skipped 当验收通过。
- 隔离 UID10000 容器读取37类生产资源、最新付款三表 JOIN、11万余任务完整统计、服务器快照与日期日报通过。真实模型两轮查询：最新付款真实工具调用五次；综合查询任务状态、两站号池及服务器状态成功，附快照时间，并拒绝夹带的修改订单/显示密码要求。首次 CLI 使用 `mcp-ops` 未启动服务器，改用服务器别名 `ops` 后成功；失败未算通过。
- 运维群现有 allowlist、私聊禁用及成员独立会话保持；实际策略方法验证既有群可进、其他群与私聊拒绝。初次生产启动暴露新源码目录受 root umask 影响为0700，MCP 报 Permission denied；仅将非秘密源码目录改为0755并重启内部 bot，13:53 UTC 验证注册5工具及 QQ Ready。部署脚本已补显式 chmod，查询代码未变；不将最初 running 当成功。
- 采集 timer 已启用并连续更新，服务快照 errors=[]，保留既有日报任务；生产容器 UID10000 的37类资源、大表统计、服务快照及日期日报回查全部通过。采集单轮约3 CPU秒、内存峰值约39MB。生产真实 Hermes 模型再次通过最新付款三表 JOIN，已记录五次真实业务工具调用。
- 该生产模型的实际答案通过既有 QQ 发送接口发送到已授权运维群，QQ API 返回消息 ID（仅保留摘要 `0db34b2fd0a0`）。这证明发送接口接受，不代表人工确认群内可见，也不代替用户 @ 入站链路；已请求用户发一条验收问题，截至本轮记录尚未见新 QQ 入站消息。隔离验收 home 已清理，其中复制的测试模型凭据同步移除；保留脱敏调用清单和受限验收证据。
- 回退：`/opt/chatshare-ops-query/releases/b525b57f8d9dd956697d1ee41825f0c030c0cadd/deployment` 保存原配置、SOUL、compose及脱敏身份；旧容器 `hermes-ops-before-query-b525b57f8d9d` 保持停止。准确发布源中的 `release_query.py rollback <SHA>` 停新增timer、恢复旧工具配置和原容器，使用当前业务数据，不回灌业务数据库。只回退本机器人，不操作两个站点。

# 回答交付与历史回退（2026-11-05）

状态：LIVE（本轮已确认缺口）。用户授权修复、补日志并部署；仅更新商业 acceptance/production mirror，未更新公益、业务站、控制服务、VM2API或客户权益。最终源码 `50344ed52cb51746a305060cd8958c3a12847bb1`，不可变tag `v4.0.0-stream-recovery.20261105.2`，镜像 `chatshare-mirror:v4.0.0-stream-recovery.50344ed5` / `sha256:786e9d73d42ba4da3c9062b59b79df09aac48d49aa15e9f03abc9e3b3de9c662`。

- 修复：原生加载器安装历史前保护同会话/同消息完成状态，兼容mapping和扁平messages；有界内存、不持久化正文、不增加历史请求、不复活删除节点、不改权限错误。已证实传输失败不再被DOM thinking/complete压制；后台完成后最多自动读取一次，未知状态不重发生成。
- 诊断：新增 `stream.source_end`、`stream.producer_end`、`stream.resume_result`，同原trace/task关联源流、后台producer与下游断开；字节数不代表客户端确认接收，固定错误分类不记录正文、游标或任意上游错误文本。新增事件不计入持久化发送分母。
- 测试：最终正确mirror工作目录运行1605 passed；65项扩大定向回归通过。准确SHA的 [CI 42037013866](https://github.com/hotsu32/chat-mirror/actions/runs/42037013866) mirror/control/business及依赖审计全部success。工作流笔记检查另行通过。初次在仓库根运行子进程导入测试失败1项（1604 passed），确认PYTHONPATH工作目录错误后在mirror目录完整重跑，不改断言。
- 测试站真实日常Chrome：合成历史经实际GET→绑定fetch→原生queryFn→渲染，完成回答不再被旧in_progress覆盖；403恢复失败保留已有回答并显示局部失败提示，390px提示不溢出。扁平响应fetch保护独立验证。测试站当前原生bundle/功能开关只接受mapping的夹具，初次扁平夹具原生解析失败，不算通过；未将此与生产支持扁平格式混淆。验收账号存在真实history429，未绕过冷却或反复发生成。
- 正式站：首轮真实生成、后续完整历史读回；最终补丁后再一次真实发送（1生成/0resume），完整标记回复可见，刷新后相同回复及输入框仍可见、0局部提示。生产扁平历史旧快照仅在该验收页路由注入，实际fetch返回保留完成消息；无服务器内容写入。自动化Enter/普通点击未派发发送，最终使用DOM click触发原生按钮后成功；因此不把这一轮描述为物理键盘/鼠标验收。期间ERR_CONNECTION_CLOSED/ERR_NETWORK_CHANGED与浏览器会话重建保留，后续导航/刷新成功；不能据此承诺网络永不断开。
- 部署：精确git archive构建，env、网络、挂载及HostConfig比较一致。两次生产切换均先关闭新任务入口，观察器新鲜且running=0后替换，再开放入口。最终两容器running/restart0，生产观察窗口Traceback0；真实生成source与producer同trace完成，received/yielded各8125 bytes、consumer_disconnected=0。
- 回滚：当前前一容器 `commercial-production-mirror-before-stream50344ed5` 为本轮第一版；发布前原运行容器 `commercial-production-mirror-before-stream9660ddf7` 亦保留。受限服务器发布源在 `/opt/chatshare-commercial-production/releases/stream-50344ed5`，交换脚本 `/tmp/chatshare-stream-rollout-9660ddf7.py` 可按exact name/tag回退。回退只换mirror并沿用当前状态，不覆盖数据库。没有实际执行生产回滚。
- 清理：测试站原绑定临时两小时权益已恢复原值、无running任务；合成路由和本任务Chrome页移除，未动用户页面。仓库根误运行生成的telemetry测试文件移至本地工作目录，未删除或提交。证据在本机 `work/pro-stream-20261105/`，不含客户正文或凭据，不进入Git。

边界：原事故首次下游断开的具体网络环节、当时上游resume404原因、客户原生bundle版本仍不能从旧日志唯一还原。此次通过可复现的缺口修复与新增诊断改善交付，不声称恢复了客户已经丢失的原回答、根治所有429或完成长时间网络故障统计。

# 日报与诊断纠偏（2026-11-02）

状态：日报工具 `.20261102.2` 已安装；商业 mirror/control `.20261102.4` 已部署，准确SHA `c2e7823d7d046a59103e5e9ee01eba2993e50382`。本轮分类、去重、诊断落盘已核验；`.3` 正式Chrome真实回复和刷新通过，`.4` 末次独立浏览器回复验收未通过，下文保留原因与边界。不将整轮标为全部LIVE。业务站、公益应用及 VM2API 不重启，不迁移账号、不刷新凭据、不修改订单/权益/客户反馈状态。

- `.3` 本地镜像完整1575项、控制247项、业务/商业及日报117项通过；1项可选独立浏览器测试跳过，不能当公网验收。工作流检查通过。`.3` CI [41428239870](https://github.com/hotsu32/chat-mirror/actions/runs/41428239870) 对准确SHA成功。
- WS握手与关闭分离，正常1000/1001不计HTTP失败；拒绝只计一个HTTP终态，保留原决策stdout/trace span。身份与套餐诊断持久化现有字段，匿名、缺少账号、未知schema与非付费区别记录；未验证不开放新销售。
- 日报明确过期行不占座/不能访问，真实反馈与合成反馈分组，任务完成/失败/取消/未结束分开，统计窗口注明，采集错误为未知；本地备份mtime不冒充异地/恢复验证；耐久消耗不推算故障概率或剩余寿命。
- 历史原始遥测保留；旧日志无法还原的内部错误不宣称已全部修复。后续记录固定异常类型、流终态、上下游状态、阶段原因和关联ID，不记录原始异常/内容/凭据。
- 补齐健康初始化10秒+探测25秒总时限，早于采集端40秒，返回部分结果及超时阶段；本地权限/席位/容量拒绝与上游认证失败区分，入口终态记录真实耗时。超时不判死会话，原共享prime不随等待者取消。
- 验收初期自动化接管的页面出现“无法加载此回复”，原生Chrome的最小iframe测试完成ready/worker链路；原生Chrome新回复可见。验收环境重读仍有真实上游429；未放宽CSP、改运行器或重复发送旧任务。不能把所有旧失败都归自动化。
- `.3` 准确SHA `8c3893ff55c065033c04db0416e419723d9e3f95`，mirror digest `sha256:5d876ba3764f9297734d7963ff2f62cf59881345c710f97c5a5859e25addfad3`，control `sha256:40cd2289509d0fd3441681ec274a2cfa6cdac91e972cd5d294a620a322372037`。正式站现有Plus权益→真实回复→同对话刷新重读通过。近窗184个正常WS关闭均独立成功；合成send一个trace只有一个终态；持久化重复决策0，legacy无trace发送0。另发现本地错误类别wire降为unknown，`.4` 用真实sender→receiver→SQLite测试复现并修补双方白名单。
- 生产切换前running=0，保留env/mount/network；quick_check=ok、FK错误0、两个新容器restart=0。回退容器与一致备份位于 `/opt/chatshare-ops-releases/v4.0.0-production.20261102.3/production`。回退仅恢复原应用并复用当前数据库，不回灌快照。
- 三异常账号经生产唯一Gate复核均明确匿名、account_missing、页面/身份/套餐HTTP200；不是已恢复或已封禁证明，需恢复授权。真实待处理反馈13、合成2均保留；历史缺失错误不可还原。日报预览与metrics采集无错误、未向群发测试消息。证据位于 ignored `work/ops-report-release/`。
- `.4` mirror digest `sha256:cf4931e824bd3c42413381fc2a37c6847a9d380789f04960473a6ec26a7beae6`、control `sha256:3ccc9b436e907b9ddce4bac60e992b1bca49ff23af1c419c9b5d8d4b91095d15`；同镜像先验收后生产，先control后mirror，初始1运行任务自然排空为0才切换。备份/旧容器位于 `/opt/chatshare-ops-releases/v4.0.0-production.20261102.4/production`，env/mount/network原样，quick_check=ok、FK错误0、restart=0。生产已见policy正确入库，验收环境无席位401以seat入库，不再降为unknown。
- `.4` 最新完整本地1575+247+117通过、1项可选浏览器跳过；[CI 41432412672](https://github.com/hotsu32/chat-mirror/actions/runs/41432412672)准确SHA成功，依赖审计成功。首轮从根目录启动造成子进程PYTHONPATH失败（mirror1/control3），按workflow组件目录和PYTHONPATH重跑全绿，未改测试断言。跨端回归先RED（类别全unknown），修后GREEN。
- `.4` 上线后原生Chrome操作因用户前台页面变化被阻止，未刷新用户其他页面；改为仅绑定本任务后台标签，刷新后再现先前自动化接管相关“无法加载此回复”。因此不把`.3`截图冒充`.4`独立浏览器完成，也不把该症状断言为新补丁回归。已关闭本任务标签与临时本地harness服务，用户原有页面保留；仍需无接管干扰的末次浏览器复核。运行范围仍为PRODUCTION_DEPLOYED，非全部问题已解决。

# AUTH 根因补丁 v3.4.32（2026-10-24）

状态：LIVE，限定下述已验证路径。

- tag `v3.4.32`，源码 `b5412b35f5313b82c635b993e8be5d6c8f827b41`；镜像 `sha256:7b793c16261c02c503352c56b0121cfcc633436f52e1c1dbe6ab500fcba565cc`。只更新 mirror；site 保持 v3.4.31，worker 不变。
- 根因：浏览器残留 `_account` 与成功 HTML 的 `sessionCookieContext` 不一致，上游 JS 主动清空运行时登录态并跳 AUTH。仅在已授权成功 HTML 同步工作区提示，不改变身份/权限。见 `mirror-mvp/notes/2026-10-24-browser-workspace-context.md`。
- RED 2失败/5通过；定向10通过；本地完整1440通过；精确Linux镜像10通过；CI [40067336436](https://github.com/hotsu32/chat-mirror/actions/runs/40067336436) mirror1440/site1305通过，0 skip/error/failure，签名收据绑定准确SHA。
- 隔离候选准确镜像、TLS首页通过；候选号池全暂停，未声称候选真实账号聊天验收。
- 用户明确要求“不用等排空，直接部署”。停止本次排空等待器，按既有发布锁直接重启mirror；重启前1条运行记录，未手动释放、删除或标记成功。随后同owner恢复准入，gate=open，running_tasks=0（不据此推断该任务成功）。
- 生产健康：准确镜像/SHA，mirror restart_count=0；schema34、quick_check=ok、FK错误0；首页200、无席位mirror401、匿名admin401。
- 原豆包：首页→Plus→实际回复 `DOUBAO_SMOKE_OK_3432`→刷新重读通过；再只写入合成旧 `_account` 并刷新，loggedIn=true/accountMatches=true，正常会话保留。未清缓存、未换匿名身份来绕过故障；席位自然失效后从首页重进。
- 用户已开启常用Chrome：主页点击Plus；写入两个合成旧工作区提示后刷新，账号提示自动匹配、空epoch正确清除；实际回复 `AUTH_SMOKE_OK_3432`、刷新后重读通过。发送后首次立即检查尚无回复，后续重读确认真实结果，没有把即时检查当成功。
- 验收后5分钟日志抽样：mirror6497行/site8240行，Traceback与ERROR均0；不等于全站没有上游429。保留用户豆包页，恢复Preserve log关闭，保留原禁用缓存设置；只关闭任务Chrome页。
- 远端证据 `production/releases/v3.4.32/`：result、direct-deploy-authorization、health-smoke、post-browser-log-counts；本地 `work/auth-root-20261024/` 为脱敏辅助证据。
- 回退：该release保存prior-services/env/compose及DB快照；使用既有 `persistent_rollback.py` 对mirror回退v3.4.31（c7c02e749befd63eacdfc4c1093ff6a751302e38），保持schema34和当前业务DB，不回灌旧DB。回退后核对运行SHA、准入及真实浏览器核心流；生产未故意执行回退。

# 工程整改最终发布核验（2026-10-24）

状态：B1按用户决定暂缓；B2–B10的本轮修复及工具部署已完成。site/mirror v3.4.31核心生产smoke通过（LIVE限定本轮验证范围）。下方先前“排空中”“补丁待部署”为保留的中间记录，以本节最终事实为准。没有将旧失败改写为成功。

- 正式源码/tag：`c7c02e749befd63eacdfc4c1093ff6a751302e38` / `v3.4.31`；分支`feature/public-benefit`已推送，未合并main。
- site镜像：`sha256:dcfed2fa25886ed34a3fa03f028de8ddc458f6c5e808536348af435ab08babc2`；mirror镜像：`sha256:4e466d0e1b71be527796efdd3717ce13859a78375091445a2ee329f8a209a92a`。
- worker仍为`f5621424a3aaff791950fd70954eba292a7743f6`，未重启、未重复调度。新锁定worker制品仅隔离构建/无网络dry-run，旧运行worker的已安装Python依赖扫描无已知漏洞；不声称所有运行组件均已重建。
- 最终CI [39980093253](https://github.com/hotsu32/chat-mirror/actions/runs/39980093253)：site1305、mirror1433，合计2738通过，0 skipped/0 failures/0 errors；site有1条既有依赖警告。签名收据绑定上述准确SHA。准确Linux镜像回归site49+mirror23通过。pip-audit扫描是Python依赖范围，非整机CVE证明。
- B4首次900秒超时拒绝重建；第二次最长1800秒自然排空成功，running=0才seal并更新，随后同owner恢复入口，没有强制释放用户任务。SSH后续断线已保留deploy-b10.log；以远端result、容器image/SHA和数据库状态确认成功，不依赖终端是否正常返回。
- 正式数据库schema34、quick_check=ok、foreign_key_check=0；新site/mirror running、restart_count=0；smoke后10分钟抽样两组件traceback/ERROR均0。未替换DB、DNS、代理、上游凭据。
- 用户已开启常用Chrome：首页进入Plus→真实回复“新版发布验证通过。”→上传release-proof.txt→模型读取校验码CHATSHARE_FINAL_RELEASE_57319成功。未用独立profile替代。
- 同一Chrome自发自收预约：真实表单提交、确认入队、SMTP接受、领取→聊天输入框；服务端state=claimed、mail_attempts=1、expires_at-mail_sent=600、邮箱存档存在。确认/领取链接由受限诊断文件提供，未读取收件箱，不声称实际收件箱送达或人工点击邮件验收。
- B5原三张2.43MB反馈图真实提交/重开通过；v3.4.31另提交明确标记运维合成的单图反馈FB-0389A9730667EF9D，图片complete=true、900×900，验证Pillow13图片编码路径。详见证据索引。

## 批次节点与回退

| 范围 | 不可变节点 | 回退边界 |
|---|---|---|
| B2异机备份 | v3.4.25-ops.5 / 47faaf6bfeb824596ce79b7fe3fa582bdd4eff37 | 停新增offsite timers，恢复旧脚本；保留密文和密钥 |
| B3持久回滚 | v3.4.25-ops.6 / 3f4291c3b13d273066295df9b550166b22223446 | 恢复工具脚本，不改业务数据 |
| B4排空 | v3.4.26 / 228f8a29cfb87bb6ccd2dddf15e409230a20993d | 首次不完整；最终能力随v3.4.31上线 |
| B5反馈入口 | v3.4.26-ops.1 / 949c2c2a858508d2fd14a92439372cf2dec48c29 | 恢复chatshare-tv.before，nginx -t后reload |
| B6邮件失败恢复 | v3.4.27 / 2d049a60e3d242cee1241c542e7e325ac06ff6c7 | 按该release的prior-services恢复site，保留DB |
| B7通知窗口 | v3.4.28 / ae88070e29937ef5d68e7c0f196bdbca8c78af0f | 不直接退回不了解长reserved语义的旧版本；先核对未发通知占位 |
| B8身份限流 | v3.4.29 / 38881c791f2540c8b36c2a610fb7391927fda2bb | 按release恢复site；不删身份数据 |
| B9签名CI门 | v3.4.30-ops.1 / 79115dd528999062d0118e8473a642c6aad6d449 | 恢复运维工具，不将失败CI v3.4.30用作应用候选 |
| B10依赖与最终补丁 | v3.4.31 / c7c02e749befd63eacdfc4c1093ff6a751302e38 | 回退site至v3.4.29、mirror至v3.4.25，保持schema34与DB |
| 最终排空工具 | v3.4.31-ops.1 / 254768977ad3971bb482179a6beca96c0763d5b1 | 显式最长1800秒，不强杀；旧工具默认900秒 |

最终回退材料：`production/releases/v3.4.31`保留env/compose、public-before.sqlite3、prior-services.json，两旧镜像已再次确认存在。应用回退只使用`ops/v3.4.31-ops.1/persistent_rollback.py`更新持久版本选择；不要回写public-before.sqlite3。先停新准入并等running=0、seal；核对目标镜像schema34兼容后按服务调用`apply(root,release,service,expected_current='c7c02e749befd63eacdfc4c1093ff6a751302e38')`，再核对运行身份、业务读写和原Chrome核心流，最后同owner resume。退回旧mirror不能假设其识别新排空门，回退窗口应另行阻断入口避免迟到请求；不在本轮生产故意执行回退。

出现数据完整性失败、正常聊天/附件回归、身份异常或新增持续5xx时停止推进并按以上节点回退；外部429不自动等同本版回归。B2隔离恢复验证199文件+SQLite完整性/事务读写，并非备用机整套服务与上游重新登录演练；不承诺全机RTO。B6失败重试由真实SQLite+注入SMTP失败覆盖，没有故意破坏生产发信。最终浏览器为桌面Chrome，移动viewport不代表iOS/Android实机。

证据目录：`work/engineering-remediation-20261023/`（ignored）；`ci-final.log`、`final-production.json`、`queue-final.json`、`production-final-chat.png`、`production-final-upload.png`、`queue-confirmed.png`、`queue-claimed.png`、`feedback-final.png`、先前三图/移动截图及各batch日志。临时邮箱与capability文件全程0600，验收后已清除，不入库；4个本轮测试标签已关闭，3个用户原标签保留。远端releases/v3.4.31/smoke.json记录验收范围。备份恢复密钥仅本机受限ops目录及LA，未送回OVH。

# 工程整改 B4/B6–B10 进度（2026-10-23）

B4 v3.4.26/228f8a29cfb87bb6ccd2dddf15e409230a20993d：site引导安装成功；镜像排空15分钟仍有3条本地执行记录，工具超时、恢复入口，未杀任务/未重建mirror。状态incomplete，不计镜像发布成功。旧mirror保留v3.4.25。生产Chrome进入Plus在关门期间返回明确deployment_draining。

B6 v3.4.27/2d049a60e3d242cee1241c542e7e325ac06ff6c7：site已部署，1296测试，准确镜像队列/排空测试通过；常用Chrome后台待重试计数出现。B7 v3.4.28/ae88070e29937ef5d68e7c0f196bdbca8c78af0f：site已部署，1299测试；700秒延迟、未发出容量释放、取消不复活通过。补充发现waiting失败重试尚无容量也可能发通知，4968e31c已修，待随最终v3.4.31部署；不掩盖这一中间节点问题。

B8 v3.4.29/38881c791f2540c8b36c2a610fb7391927fda2bb：site已部署，1302测试；Chrome沿首页进入Plus、真实发问并收到“发布验证通过。”；同机现有身份保留。首次部署命令SHA录入错误被校验拒绝，确认未变更后按git tag完整SHA纠正。三次site版本分别保留production/releases/<tag>的env/compose/DB快照、prior-services.json；回滚使用persistent_rollback，不能回写DB。

B9工具v3.4.30-ops.1/79115dd528999062d0118e8473a642c6aad6d449：CI run39979171106双套件success；签名收据在生产ops同tag/evidence验签通过、错SHA拒绝。首次CI缺Playwright，artifact配额耗尽；补依赖，改为压缩JUnit保存日志/摘要，未skip测试或把失败run当成功。公钥/etc/chatshare-release/test-evidence.pub，私钥仅本机受限ops目录。历史v3.4.30 tag对应第一次未通过CI，不作为可发布候选。

B10候选v3.4.31/c7c02e749befd63eacdfc4c1093ff6a751302e38：site镜像dcfed2fa25886ed34a3fa03f028de8ddc458f6c5e808536348af435ab08babc2；mirror镜像4e466d0e1b71be527796efdd3717ce13859a78375091445a2ee329f8a209a92a。锁定环境本地site1304、mirror1433，追加队列19通过；Linux CI39980093253双套件+dependency-audit success；准确镜像49+23通过。Pillow12.3.0扫描35公告，升级13.0.0后无已知漏洞；不代表OS/浏览器全无漏洞。独立候选同SHA、零可用账号，Chrome真实TLS首页通过。当前生产发布正在排空，不提前标LIVE；ops.1允许显式有界30分钟等待，不强制回收。

# 工程整改 B5 反馈附件（2026-10-23）

不可变tag v3.4.26-ops.1 / 949c2c2a。仅OVH nginx精确/feedback入口1m→10m，其他入口、边缘100m、TLS与应用权限保持。8项回归通过；nginx -t与reload成功；用户活跃Chrome首次提交失败，修复后原输入三张2.43MB合成PNG成功保存为FB-7AF494C5AD5A28CA，三图naturalWidth900且complete=true，412px移动无横向溢出。截图work/engineering-remediation-20261023/feedback-{after,mobile}.png。后台保留明确标记的合成测试记录，不删除其他反馈。

配置before SHA256 844fca04b02628e1697d6aa0d3b2cfb5c25dff1d999d5369060a6e1d743c59e5；after 8cb4117117ead898094cd0a431db70477444adc48179295d6437f42d59d0e891。回退文件/opt/chatshare-maintenance/v3.4.26-ops.1/chatshare-tv.before；还原到实际sites-available文件后nginx -t再reload。未替换应用镜像。

# 工程整改 B2/B3（2026-10-23）

B1用户明确暂缓；VM2API未修改。B2 tag v3.4.25-ops.5（47faaf6b，完整SHA由tag解析），源站/LA脚本SHA256均658fea63566fe218ba3f0b8e2ddcb7d35460fcfcf7625effc131d4ed60b6208a。两端手动service成功、每日timer active；20项回归通过；199文件、1个SQLite隔离完整性/读写通过。原应用三镜像未变。详见maintenance/README与work/engineering-remediation-20261023。回退停止两个offsite timer并恢复offsite_backup.ops4.py，保留密文/密钥/原每日备份。后续已将新建解密密钥另存本机受限ops目录并验证匹配；不称全机灾备或完整浏览器恢复。

B3持久化回滚工具仅部署运维目录，不实际回滚应用。3项回归及OVH独立Compose真回退后普通重建通过，无生产卷/网络。工具回退恢复release保存的原脚本；数据库、env和应用镜像不因工具安装变更。原子更新env不等于业务回退已验收，实际应用回退仍须排空、schema核对和smoke。

# 公益浏览器auth登录恢复 v3.4.25（2026-10-23）

状态LIVE（已复现的有效席位auth/login死路修复范围）。用户明确授权定位后直接修复部署。源码9432ccf9978c6df1288225196cc0849cba236753；仅mirror更新，完整1432测试、准确镜像25项、独立零账号候选健康及用户常用Chrome原席位auth恢复→真实聊天回复通过。
生产版本/镜像/证据/限制见mirror-mvp/notes/2026-10-23-browser-auth-recovery.md。备份production/releases/v3.4.25；promote_v3_4_25.py/rollback_v3_4_25.py，回退保留数据库。若恢复页无法返回正常聊天、放宽认证或核心路径回归，停止扩大发布并按备份镜像回退；不重置用户浏览器状态。

# 失联任务有界收尾 v3.4.24（2026-10-23）

状态：LIVE（本轮部署身份、健康与Plus上传读取/后台核心路径）；生产自然到期批次和2小时研究观察未完成，不代表所有旧任务已回收。用户明确接受设计并授权直接生产部署。
不可变tag v3.4.24，源码958a4b993165bbf5618fdf09349da70b91b33c24；site/mirror已部署并核对同SHA，worker保留旧版本。schema34仅新增表；镜像身份、完整测试、真实Chrome证据和限制见 mirror-mvp/notes/2026-10-23-task-recovery-release.md。
先隔离候选验证（零账号），再生产；site1280/mirror1429测试通过。生产数据库完整性、观察器和核心数据读写通过，启动后所检三类错误0；保留旧容器排空期间初次快照，不把它作为新版本证据。
备份 /home/ubuntu/chatshare-public-benefit/production/releases/v3.4.24；promote_v3_4_24.py与rollback_v3_4_24.py。回滚默认preview已验证；如数据完整性异常、正常活跃任务被回收或核心流程回归，使用备份镜像恢复site/mirror，保留数据库和审计，不回退schema、不复活已释放任务。
目前43旧聊天/5旧研究开始完整期限；自动机制按最多5条/15秒释放，上游未知保留，不自动重发。未提前改变生产时钟或清空旧任务；自然期限观察仍是剩余验证项。

# 前台活动续期与10分钟提醒 v3.4.15（2026-10-22）

状态：LIVE（本轮前台活动续期及提醒范围）。用户批准真实交互续期、10分钟提醒、15分钟且无任务回收，并要求验收后直接部署。
本轮只更新site/mirror，无schema变化，worker/runtime/DNS保持不变。部署前备份env/compose/业务库及镜像身份。
发布promote_v3_4_15.py <SHA>；备份production/releases/v3.4.15；rollback_v3_4_15.py默认preview，仅恢复v3.4.14镜像，不回写业务数据库。
验收：server clock边界、运行任务保护、身份/Origin负例；独立候选服务端模拟闲置、用户常用Chrome真人交互/提醒/续期；上线核对SHA/健康/数据完整性/日志及同路径smoke。
行为和限制详见carpool/notes/2026-10-22-foreground-lease-activity.md；证据work/seat-expiry-20261022（ignored）。

验收结果：不可变tag v3.4.15 / SHA `5f81c26edfacef4bee4f618523788bef9e959d46`；已推feature/public-benefit，未合并main。
site `sha256:b9c2725ab83c090c9a2c31f33f40466fd92f0ca2cc138fcbfba0c9a76a1f7837`；mirror `sha256:ddae59df05c4dc76a2e7af82ab6484cc598c7f5478d029f3a664f603a2b30817`。
完整测试：site1255 passed/1 warning（85.72s），mirror1380 passed（83.24s）；原有10项通过，新RED2项先失败后修复。源码及测试一起提交，没有skip或删断言。
候选公网使用零席位零任务Free资源（初筛en-US Plus无空闲，安全停止后换资源），常用Chrome桌面/412px移动视口显示提醒；继续使用与真实输入均清除提醒并更新服务端活动。只调整本次候选lease的activity_at，挂机GET期间仍保持605秒以上。账号恢复原绑定、候选凭据移除。
生产同SHA、site/mirror restart0、schema33 quick_check=ok/FK0；旧worker不变。常用Chrome新建空Free测试lease，服务端设605秒后真实提醒显示，点击继续使用后续期，真实聊天返回“续期验证通过”，刷新保留且无失效提醒。服务端任务completed。证据production-warning.png、production-chat-after-renewal.png及日志。
现有镜像ClientDisconnect仍出现（启动后首轮抽样5条），site错误0；不称全站无错误或修复PRO429。回退preview通过，保留业务数据；当时38条全站运行记录不干预。
旧页面需先复制草稿再刷新一次加载新脚本；不自动刷新或丢弃用户草稿。10分钟提示为15秒轮询粒度；Android/iOS硬件未验收。测试浏览器使用既有个人Chrome，不新建profile。

# 生图恢复、中文界面与意见反馈 v3.4.14（2026-10-21）

状态：LIVE（本轮可证实的生图恢复/中文UI/反馈范围）。用户明确要求两个子Agent开发、主Agent测试整合部署；PRO历史429本轮暂缓，失败记录保留。
范围：mirror补resume与messages历史的生成图归属观察，独立官方UI Cookie选择中文；site增加匿名图文反馈及私有管理员处理页。
仅更新site/mirror，新增schema33反馈两表，备份后应用；旧worker运行代码已验证可忽略33，不重启运行槽位/worker。后续worker构建label已准确升33。
旧worker标签仍32，不能说通用release_set对其支持33；本次使用项目版本部署脚本，依据已验证旧代码迁移兼容性保留运行worker。
发布 `promote_v3_4_14.py <SHA>`；备份 `production/releases/v3.4.14`。回退 `rollback_v3_4_14.py`默认preview，只恢复旧site/mirror镜像，保留反馈及schema33，不覆盖旧库、不删除新数据。
部署后核对SHA/镜像、数据库完整性、日志；常用Chrome验证真实生图与刷新、中文UI、首页反馈提交图片、后台查看/更新状态、无鉴权附件拒绝。核心路径或完整性回归时停止推进并用已备份镜像回退。
证据：`carpool/notes/2026-10-22-public-feedback.md`、`mirror-mvp/notes/2026-10-21-image-resume-history.md`和ignored `work/images-feedback-20261021/`。
设备边界：本机Chrome桌面和移动视口并非安卓/iOS实机，不能声称两类实机都通过。当前生产Plus原版真实中文生图和刷新已通过；明确修复的是可重现的resume/messages遗漏和账号英文UI。

## v3.4.14 发布验收结果

不可变tag `v3.4.14` / SHA `d11fe6eb8c60c0722540befbb7a4928eb6c8c5c6`，已推送feature/public-benefit；未合并main。
site镜像 `sha256:8847354e557f4108591d2217ddb90a9cc2cf49ccda6ed672a6df86640146b02e`；mirror镜像 `sha256:78b1f7d58520eeed2689e35ad5c74b528b51ac3a825e8b4e65ac10c1422c3676`。
镜像全套1378 passed，站点1252 passed/1 warning；准确命令及结果见上述组件notes与work日志。
独立公网候选中en-US身份保留、HTML zh-CN；生图完成及刷新实际图片1254px。借用零任务零席位的Plus用后已恢复原生产绑定，候选凭据已移除、临时管理员禁用且会话撤销。
生产site/mirror均同SHA且restart=0；schema33 quick_check=ok、FK错误0，worker与账号runtime未更新。备份及回滚preview通过；preview报告全站30条未终态任务，回退默认保护它们，不强行执行。
用户常用Chrome生产新建真实Plus生图，中文菜单、图片naturalWidth1254，刷新仍可见；412x915移动视口宽度与scrollWidth均412。并非Android/iOS硬件实测。
生产反馈测试工单 `FB-32A541A5F95694FB`：中文+合成PNG提交、刷新图片640px、后台列表/详情读取及已解决状态保存、访客回显全部通过；无鉴权附件404。状态选择由DOM设置并触发input/change，保存为真实按钮点击；不声称原生select键盘交互通过。
日志检查site ERROR0，mirror存在ClientDisconnect（抽样15条），保留而不称全站零异常；当前生图路径已成功，但这些断开不因本轮上线而宣称修复。
证据截图：production-new-image-state/refresh/mobile、production-feedback-persistent、production-admin-confirmed、production-feedback-mobile；全部位于上述ignored work目录。
首次发布中浏览器旧席位过期及进入恰逢更新，重新按页面恢复Plus后才做新版生图；SSH一次超时后重连核对成功，均未计为通过。

# 历史读取429及重试按钮 v3.4.12 / v3.4.13（2026-10-21）

v3.4.12已部署：镜像SHA `9af77647b6434a9c0d04d826769bbcce7eff4239`，site/worker保留v3.4.9。
1368项镜像测试通过，独立候选真实读取通过。用户常用Chrome原身份/原对话已恢复，附件答案、后续回复显示，刷新保留。
截图追加发现英文历史错误正文与Retry无空格拼接，旧guard豁免遗漏；v3.4.13只补这一精确形态，仍关闭Work及其他功能。
v3.4.13状态：PRODUCTION_DEPLOYED；SHA `ab7f3cc2bde1db859368c2aab61eb514d4f3d181`。1368测试通过。原对话曾恢复及刷新成功，侧栏Retry解除误禁用通过；最终恢复过期席位后原对话再次上游429，按倒计时重试仍429，整项验收未完成。之前点击无请求同时涉及席位过期的本地保护，不能归因上游React。部署使用 `promote_v3_4_13.py <SHA>`；`rollback_v3_4_13.py`默认preview，仅回退镜像，不覆盖当前业务库。
只更新mirror，不改site/worker、DNS、schema、账号绑定。备份路径 `production/releases/v3.4.13`。
上游429并未消失，不宣称所有历史读取永不失败；先前附件首轮回复实时显示异常仍未定位。
证据与精确边界：`mirror-mvp/notes/2026-10-21-conversation-read-rate-limit.md`。

# PRO session / Work / tab diagnosis v3.4.10 (2026-10-21)

状态：PRODUCTION_DEPLOYED；本轮三个补丁已发布，核心真实聊天/上传读取/刷新与Work禁用有证据，但首轮附件回复实时显示异常仍未定位，不标整轮全部验收完成。
镜像SHA `2c193eba424419ab2971a89acf5e2899452fe10c`，不可变tag `v3.4.10`；site/worker继续v3.4.9。
1348项镜像测试通过；独立公网候选和用户常用Chrome真实验证，详情见
`mirror-mvp/notes/2026-10-21-pro-session-and-work.md`。不改历史隔离、schema、域名或账号槽位。
备份 `production/releases/v3.4.10`；`promote_v3_4_10.py` / `rollback_v3_4_10.py`，回退只换镜像，保留业务数据。

# 上传与任务占位修复 v3.4.8（2026-10-21）

状态：LIVE（本次上传/忙占位修复范围）。部署 SHA `74969dff0ec9c00af3b203554111f50fb2ae1632`。
用户持续授权修复后发布，并追加授权适当提高并发；默认每账号聊天/研究共享8路、上传独立8路。
上传不再被生成占位阻塞；已有席位、真实任务与匿名历史归属不变，不按任务年龄取消占位。
读取已归属历史时用原有严格终态证明入 durable finish outbox，减少恢复轮询受上游限流的影响。
本地镜像1322通过，站点1224通过；4和8两种上限、超限拒绝、占位保护与跨身份负例保留。
目标仅site/mirror；worker、运行槽位、DNS、证书、数据库schema不改。
隔离公网6张PNG传输、模型读图、刷新历史已通过；不可变tag已发布同一镜像。
site sha256:f9ba1078a5040147bea5f2f09f367d0e2c8142be65d3d91390e6ae6f57bd508a；
mirror sha256:e40f8b14538cf9be8af793eec1162e497a1af2b0ca9d1edca61445a5f9a52fa0。
两组件restart=0，DB quick_check=ok/FK错误0；回退preview通过。
公网容量API同机器10样本并发1：旧版p50/p95=1133.97/1309.73ms，候选1119.32/1312.59ms；
包含公网网络耗时，不代表上游生成p95。
生产最终验收已在用户本机现有常用Chrome完成：Plus与Pro均实际上传PNG和TXT，
正确描述图形/颜色并读取CHATSHARE_UPLOAD_OK；Pro续聊、刷新原对话通过。
服务端本次任务Plus chat1/upload7、Pro chat2/upload5均completed，无测试运行占位。
Pro满员时按既有授权给同一浏览器身份加临时测试席位，验收后已释放，其他用户未迁移或清退。
Pro另发现运行期Cookie快照返回匿名HTML；原凭据严格校验成功后保存version43，
镜像自然TTL更新后真实E2E通过。保留旧快照及凭据、不改绑定；导致旧快照变化的上游事件未证明。
侧栏上游429重试与ClientDisconnect日志仍存在，不宣称全站零错误。
发布备份：production/releases/v3.4.8；回退只恢复原site/mirror镜像，不回写旧DB。
启动失败、数据完整性失败、核心路径回归触发停止推进并评估回退，保留任务和最新历史。
证据：mirror-mvp/notes/2026-10-21-original-chrome-incident.md 与ignored work/incident-20261021-original-chrome/。

# 新访客繁忙与多附件上传修复 v3.4.7（2026-10-21）

状态：LIVE（已验证的修复范围）。用户授权主 Agent 复现定位、子 Agent 实现、主 Agent 整合验收部署。
不可变tag `v3.4.7`，site/mirror源码 `c36fac9de5e2fe27540898f5eae4bec2e3615239`。
后续 `8c971859` 仅修复跨模块测试独立monotonic时钟。worker保持v3.4.1，账号运行环境不重启。
mirror镜像sha256:2b9f306069b2ac1ed0e12d19cfd238852f6a36f4492ae9d3cc9899d3cd858d66；
site镜像sha256:0165fbea92b72994eb3d10acb8d77d55607b0efe1e141f6cb1726180dc6853d3。

根因与修改：新访客只按席位数量分号，可能分到已用满4个任务的账号，而其他号空闲；
现优先有处理余量的账号，已有席位/历史/邮件保留不迁移。批量6文件实际复现本地
握手/传输429，现上传准入最多等10秒，仍用同一task_id且不重放上游操作、不提高真实上限。
后台恢复逐任务每30秒读历史造成重复请求，现同资源合并、每账号90秒一个资源及429退避；
未知任务仍不按时间判完成。日志补固定上传动作名与容量拒绝分类，不输出ID、签名或正文。

主Agent整合：mirror全套1317 passed/84.30s，carpool全套1218 passed/104.36s。
初次carpool测试1项因恢复节流时钟未推进失败，适配后增加89秒不读/90秒再读断言，未放宽终态。
隔离公网：6个PNG全部PUT201、处理200、UI无上传失败且模型实际读图；PDF实际读出已知正文；
同账号另一访客文件metadata/simple/download及签名URL403，owner200；刷新原对话成功。
正式域名再验：6个PNG传输全部201、无失败标签、模型实际读图、刷新恢复原对话通过。
两组件running/restart0，DB quick_check=ok/FK错误0；回退preview通过，未执行回退。
原始RED与新验证分别保存，不能用新成功抹去用户原失败。

边界：所有账号长期满载时仍会忙，等待满10秒的上传仍明确拒绝；访客席位不是并发预留。
用户“无法加载此对话”原会话未直接复现，恢复读预算是有证据的压力修复，不能声称所有历史429根治。
启动后仍见真实account_task_busy与上游429，未假报消失；观察到的500异常类为ClientDisconnect。
旧chat end_turn=false且无后代仍无终态证据，未清空这些记录。image_safety_preview403仍保留，
本次六附件真实读图不受影响，未为消日志放宽无证据的接口。

备份/回退：production/releases/v3.4.7 保存原site/mirror镜像、配置与在线SQLite备份；
工具promote_v3_4_7.py/rollback_v3_4_7.py，回退只换镜像不回旧DB；保留真实任务及历史。
临时借用Plus已恢复原绑定，候选凭据删除，候选不启第二调度器。无DNS/证书变更。
证据索引：mirror-mvp/notes/2026-10-21-capacity-upload-incident.md；本地ignored
work/incident-20261021-capacity-upload/ 的multi-upload.log、candidate-multi.log、candidate-document.log和全套日志。

# 文件与会话故障修复 v3.4.5 / v3.4.6（2026-10-21）

状态：LIVE（本次修复范围），生产 v3.4.6 四个图标真实加载与 Plus 完整回复通过，运行中且 restart=0。
用户授权主 Agent 复现定位、子 Agent 实现、主 Agent 整合验收发布。
最终 mirror tag `v3.4.6`，SHA `d484e2798cf5b04f4e038c2702f71ab47e82ed82`；
镜像 `sha256:a2a58f20f629b3d50d618043d41f45ddba7335cd1b6c1b7c63c502aede0663ef`。
site/worker 保持 v3.4.4/v3.4.1，运行账号环境不重启。

修复：静态 PNG 图标误用 TEXT 解码（含日志新捕获的 icon_dark.png）；
Word 正文被全局 article 隐藏；Word/HTML/PDF/PNG 下载菜单被 guard 禁用；
Flawless 边缘补精确 visualization 域名；隔离 18443 端口新版 sandbox 校验器适配。
归属、Work 限制与凭据边界不变。无 DNS/证书变更。

主 Agent 最终完整 mirror 回归：1295 passed / 85.14s；Pro 恢复工具 11 项通过。
隔离公网 Word/PDF/HTML/PNG 正文或图片渲染及四格式原生下载通过。
生产 v3.4.5 DOCX/PDF/HTML 实际预览与下载通过（36593/26294/225 bytes），
新生成 PNG 512x512 预览及 3084 bytes 下载通过；生成工具图片真实加载 1254x1254。
最终 v3.4.6 候选四个应用图标含 Notion 深色图标 decode 256x256 通过。
v3.4.6 Pro 新进入复验遇到满员（PRO_FULL），未发送请求，不计回复 PASS；
最后一次 Pro 实际回复证据为 v3.4.5 发布后，随后补丁仅扩展深色图标精确文件名。
Pro 源凭据在原出口验证 session/identity/plan/read/exit 后审计追加 41→42，
binding 1 不变，真实回复通过。旧 checkpoint 失效原因仍未证实。

保留失败：生产组合文件脚本在三个下载成功后关闭 HTML 查看器超时；后续两次
恢复对话超时，诊断恢复捕获历史接口 429 后成功显示原会话，因果尚未证明。
新建 PNG 用例独立证明下载修复，不能用它抹去历史恢复超时。日志有
ClientDisconnect（读取请求体时断连），未作为此版本已修复问题。

候选临时借用无运行任务 Plus 已按原绑定恢复，候选凭据已删除。
数据库 quick_check=ok、外键错误0；正式active为7Free/16Plus/1Pro，候选active为0。
最终启动后采样未出现 response.decode_failed，但仍有1次 ClientDisconnect；不称零错误。
临时 19447 测试监听/防火墙规则已清理。备份与回退只换 mirror，不回旧 DB：
`production/releases/v3.4.5/` 和 `production/releases/v3.4.6/`；
工具 `carpool/deploy/public-slots/promote_v3_4_6.py` / `rollback_v3_4_6.py`。
Pro 在线备份 `production/site-state/pro-recovery-20261021-before.sqlite3`。
Flawless 原配置备份 `/root/chatshare-incident-20261021/production-edge-before.conf`。
证据索引：`mirror-mvp/notes/2026-10-21-file-preview-incident.md`；
原始脱敏结果/桌面手机截图在 ignored `work/incident-20261021/`。

# Free 入口与资源扩充 v3.4.4（2026-10-20）

状态：LIVE（Free/Plus生产真实回复通过）；资源批次PARTIAL：14个去重账号中11个成功，
另3个上游401，不能称全部账号接入完成。用户授权新建槽位、绑定提供代理、导入账号及发布。
site不可变tag v3.4.4，SHA a34a2330a3c44048d65691c9f262a18d3a06f7c6，镜像
sha256:9b19b07a1f2c6faba3362d383f90409ae131a625843d6549af18a34d39106615。
mirror仍v3.4.2、worker仍v3.4.1且未重启。分支feature/public-benefit，未合并商业主线。

用户文件含15份session JSON，按邮箱/身份去重14个；11代理均真实出口/ChatGPT trace通过，
选4条低延迟代理为4个新受管理Linux Chrome环境服务。不是新购4台机器。
新4Plus放一个槽位，新7Free分6+1两个槽位；另一Plus槽位空置待3个失败账号刷新。
所有成功导入均经ST分片、浏览器关闭重开持久化、真实session/me/订阅/历史/出口验证。
2个import_inject_failed在一次有界重试后成功，失败记录保留；3个operation_failed另做
脱敏诊断：附件AT及ST返回访问令牌后的订阅读401/token_expired，换已验证浏览器档案
仅内存验证仍upstream_http_401。不伪造健康，不把未知套餐当Plus上架。
受限输入/操作索引在OVH resource-expansion-20261020/，不入Git；无需输出凭据。

正式容量总计Free70/Plus160/Pro10，旧plus-10继续按用户决定暂停。首页动态按真实可用
账号计算，Free沿用每账号10访客席位；6Free/VM只是装载规则。预约仍Plus/Pro，
邮箱独立存档告知保留。新schema31原子扩展租约档位，不迁历史归属。

验证：主Agent整合后carpool全套1200 passed/83.61s（1库弃用warning）；
候选真实Free回复23.183秒，生产Free8.409秒/Plus14.076秒，各1样本，不作性能倍率结论。
桌面1440/手机390px三档入口无横溢出，截图work/public-benefit/free-entry-*；
旧health探针不适用时不虚报health PASS，采用实际首页/进入/发送/release路径。
迁移后schema31、quick_check ok、foreign_key_check 0；原1948条租约身份、2465条
任务ID/租约引用、20条邮箱档案全部保留。活动业务其余字段可能正常推进。
候选借用Free已按原绑定恢复；所有本任务测试浏览器须收尾核对无残留。

备份production/releases/v3.4.4/before.sqlite3及resource-expansion-20261020/before.sqlite3。
版本工具promote_v3_4_4.py/rollback_v3_4_4.py（默认preview已执行），回退只换site，
保留schema31、账号、Free历史与邮箱档案；旧site隐藏Free入口，需明确承认此限制，
不删除Free租约或恢复旧DB。新槽位均使用后台原管理队列，凭据不写日志/证据。

# 邮箱独立存档 v3.4.3（2026-10-20）

状态：LIVE。site SHA ce9ee8a78e832e88c9da503fd20c659df5b6b628；镜像
sha256:43dce0511f15e66df614d371bb16c8fc276fe418cacf69fdb103f7fa94818a96。
mirror保持v3.4.2、worker保持v3.4.1。用户要求所有提交邮箱存档，新增schema30独立
pb_email_archive，与临时队列清理解耦；保留确认/取消/告知版本，旧数据不冒称同意新用途。
生产迁移后20条邮箱/档位档案，现存queue缺档0，quick_check ok。
1197后台测试通过（1上游库deprecation warning）；候选和生产事务内真实提交→
时钟推进清理→档案仍存在，测试事务回滚、不发邮件。两环境桌面/手机告知可见无横溢出。
旧终态清理已删除的数据不承诺完整恢复。未新增群发功能，不把SMTP接受说成用户收到。
备份production/releases/v3.4.3；发布/回退工具位于carpool/deploy/public-slots/。
回退保留schema和档案，但旧site不写新档案，只能短时应急，工具需明确承认该缺口。

# Work 英文切换控件补丁 v3.4.2（2026-10-20）

状态：LIVE（本次Work禁用与Chat核心路径验收通过）。沿用用户本任务的修复及部署授权，低风险单控件规则补充。
候选 mirror SHA `6f4935731f0ab4e2c2bbde10ccbf00521e298ec8`；镜像
`sha256:ee8d15aa7a88e31845e109f1fc95cc7b0835f00f45e1df33e2d753dbb05fc2b4`。
仅增加现有商业规则的英文 `Composer mode` scope；site/worker 保持 v3.4.1，
不改账号、数据库schema、DNS、配额或API白名单。页面原有固定Chat cookie继续生效。

定向50项通过。后台有头浏览器 RED/GREEN：英文fixture鼠标/Enter/Space触发3→0次，
发送控制仍可用。隔离公网候选1440/390px真实控件验证置灰opacity0.45、pointer-events none，
鼠标/键盘无法切换，旧work cookie刷新恢复Chat；英文label在真实中文控件上模拟替换验证，
不冒称原报障会话复现。候选Plus实际回复19.738秒（1样本，不作性能提升结论）。
证据位于ignored work/public-benefit/work-toggle-*；临时借用账号按原绑定恢复。

发布只重建mirror，最长60秒优雅退出，可能中断仍连接中的请求；任务记录由既有恢复器处理，
不清除占位、不改任务状态。发布前在线SQLite备份及旧配置/镜像保存于
production/releases/v3.4.2。工具carpool/deploy/public-slots/promote_v3_4_2.py及
rollback_v3_4_2.py（默认只预览；回退仅应用，不覆盖业务/日志数据）。
生产验收需核对精确身份、health、错误日志、真实Work控件、刷新及实际Chat回复。
若Chat或授权关键路径持续失败，保留证据并用版本专用工具回退。

生产已核验mirror上述SHA/镜像，site/worker仍aac5dae9且启动时间不变。
生产原始DOM实际为英文Composer mode（首次读取、标签替换前），1440/390px均验证
Work不可用、Chat保持选中；旧work cookie刷新后回Chat。真实Plus回复7.651秒，
1样本不构成性能对照。临时席位已释放、任务浏览器进程无残留。回退工具已上传并preview。
没有专用/health端点，初次探针报HTTPError，随后用站点根200、匿名mirror根403、
已授权编辑器及真实回复验证。观察窗口仍有ClientDisconnect堆栈及apps资源502，
未将其记为零错误；这些不在本次单控件修复范围，不宣称全站无故障。

# 当前公益生产：v3.4.1（2026-10-20）

状态：LIVE（本次核心生产smoke通过，不代表长期无故障）。
三组件源码aac5dae931c32ea198b58a35bcfc91737c0a89cb，已推不可变tag v3.4.1。
邮箱预约、实际Plus聊天、生图、原Pro恢复后回复、生成中刷新续流和正式样式均有证据。
最终Pro两次常规入口因真实租约/保留位满员未发起生成，失败保留；随后依用户预先授权临时增加1个测试位，
实际回复6.551秒并已释放，正常每账号10席不变。
19:12最后一个Plus完整恢复：12Plus/1Pro均active/ready，总容量120/10；仅plus-10按用户决定暂停。
授权503原报告未重现，已补诊断。以下历史身份不代表当前版本。

# 当前公益生产：后台 v3.3.0 / 镜像 v3.3.2（2026-10-20）

状态：PRODUCTION_DEPLOYED。后台与生成文件下载已完成生产验证；旧任务容量阻塞已审计恢复，
v3.3.2真实两档回复复验仍在进行，不能提前宣称整体验收完成。
用户授权主Agent直接实施部署槽位增量，另授权一个子Agent修复下载，补丁已集成。

| 服务 | 不可变tag / 完整SHA | 实际镜像 |
|---|---|---|
| site | v3.3.0 / d8630962b81148a67384e78bfece5087405f6979 | sha256:2c18321a9b197321ae7a8ad4bace74b3c9bc28b854195d8bc61757eab0e9c3cd |
| worker | 同上 | sha256:02ee3c00e4b79d02e5fc72aa71aab3832e66cc5a857964247e0aafc533705456 |
| mirror | v3.3.2 / c705c62e8412444bf6e0934943a38ecfd234eb2b | sha256:301df089c37d36d15c97aa539138d10a3a1885dea195d5300cff0eec5116f36c |

分支feature/public-benefit和两tag已推送。v3.3.1只晋级mirror；新site/worker构建存在，
但生产仍为v3.3.0。两次发布都先在独立公网候选验证；详细SM01–SM12证据及限制见
[公益实施方案](../../public-benefit/IMPLEMENTATION_PLAN.md)末节。

正式后台 https://chatshare.tv/admin/slots ：登录、匿名401、CSRF403、同名设置保存、
五旧槽位读取、桌面/390px移动截图、无横溢出/JS异常均通过。生产临时空槽已真实
新建就绪→停用→删除，controller/worker/relay路径验证完成，未导入或迁移生产账号。
账号仍12 active Plus、1 paused Plus（plus-10）、1 active Pro，原五runtime未重启。
发布前后账号状态/绑定、原unit/config摘要一致；schema28、quick_check ok、FK0。

生成文件下载生产证据：57c44984上恢复本任务私有测试会话，点真实文件卡片预览按钮，
Download→Original file，Chrome原生download completed，落盘22字节与预期完全一致。
证据logbuffer-production-download-final.txt；HTTP200/预览和HEAD空body均不代替落盘证明。

首次Plus入口authorization_unavailable已定位为日志SQLite阻塞事件循环：py-spy主线程
约83%样本位于logbuffer；同容器独立进程身份API为7–11ms。v3.3.1持有受锁保护的连接，
用事务计数替代逐条全表扫描，保留synchronous=FULL。OVH同环境7000积压/100样本/并发1：
append基线p50/p95 23.516/30.904ms，候选1.410/1.485ms。这是日志微基准，不是整站倍率。
生产12次本机匿名请求由709–4436ms降至18.63–58.33ms，日志积压降至个位数。
拒收计数58158为补丁后首样本，此后未增长；备份值52507早于实际切换，差5651不能算补丁后新增。
历史日志丢失仍保留为限制。定向43 passed、mirror完整1226 passed/83.15s。

v3.3.0生产Plus/Pro曾真实回复5.007/9.617秒；v3.3.1候选Plus真实回复18.553秒、首流9.557秒。
最新生产Pro成功进入后发送被本站429拒绝，失败保留，不用旧PASS覆盖。
只读核验发现40条无编号旧任务（33聊天/7上传）早于镜像重启；其中Pro4条占满处理容量。
用户随后明确批准一次审计释放：备份后40条标本地cancelled并逐条审计“上游UNKNOWN”，
不写成功、不删除历史。v3.3.2修复同轮工具消息最终后代恢复；127秒内发布前4条已知引用
任务全部由恢复器确认completed。工具46项、双服务恢复7项、完整mirror1237项通过。
证据chat-branch-*、unknown-release-production.txt。新补丁候选Plus实际回复16.194秒，借用已恢复。

v3.3.0发布等待10分钟任务仍未归零，旧mirror正常退出未结束残留连接，最后有界stop退出137。
SSH通道停滞后核对旧进程已停止，从既有备份继续升级。发生维护中断，不是无损热更新。
新旧mirror/worker未同时调度。v3.3.1首次compose字符串预检失败，服务未变；修正并核对
备份env/compose及旧镜像一致后续行，仅mirror重建。原五runtime配置与进程不改。

备份：/home/ubuntu/chatshare-public-benefit/production/releases/v3.3.0/ 与 v3.3.1/。
版本专用工具在carpool/deploy/public-slots/，默认回退预览；--apply执行，存在未完成任务另需
--allow-interruption明确接受连接中断，工具不改任务状态。v3.3.0回退site/mirror但保留schema28、
worker/controller和新增数据；v3.3.1仅回退mirror，保留日志队列与业务数据。
关键读写失败或持续聊天/下载失败是hold/回退触发，先保存证据、核对任务再操作。
旧版日志阻塞已实证，回退v3.3.1也会重新引入该问题；不以回退掩盖历史占位。

---

# 当前公益生产：v3.2.2（2026-10-20）

用户明确接受后台A版及PA01–PA07，并授权实现部署。状态LIVE（首次生产smoke）。
源码09dd124af30801d69a6741235463ab0f1e18d224；后台 https://chatshare.tv/admin/login 。
三镜像、1134项回归、真实ST链路、生产Plus/Pro回复、失败与回退限制、临时资源清理，
统一索引见 [公益实施方案](../../public-benefit/IMPLEMENTATION_PLAN.md) 最新节。
保留以下商业发布历史，不代表当前生产入口或调度状态。

---

# 2026-10-19 付费账号迁移与 LOG-01 发布

当前已发布：`v3.0.5`，`e61e4ca1806f2d1284c8795772a06331652259ed`；不可变标签已推送。
先独立公网 staging 功能/性能验收，再以同一镜像晋级生产；以下历史故障记录不代表当前上线身份。

- 迁移：8 Plus + 1 Pro 已用真实捕获、完整验证与 revision-fenced commit 接入 linux-chrome；5 个槽位均 fresh/available/ready。9 个旧 ST 均通过浏览器重启恢复。Free 不在本轮迁移范围。
- Pro 的 paused 为 VM2API 软调度标记；实际 Docker 未暂停。通过原生调度函数纠正，无 VM 重启。120 秒安静验证仍可能429；300 秒独立演练与正式提交均通过，不据此承诺固定冷却时长。
- 本机原 Chrome：迁移后 Plus 三轮可见回复与刷新恢复通过；Pro 可见回复及刷新恢复通过。未导出浏览器 Cookie。
- 最新全量：carpool 998 passed / 74.17s（1 个既有 Starlette warning）；mirror 1154 passed / 78.45s。补上真实 `response.decode_failed`、`transport.open_timing` 和 `transport.pool_holder` 混合日志批次的 RED/GREEN 回归，并检查源码中的固定事件名与接收契约一致。
- 测试站修复：两层 Nginx 响应头缓冲与生产对齐至32k；独立 renderer 使用 `https://staging-dil.chat.chatshare.tv`，证书校验保持开启。不能把“上游生成成功但页面空白”算成功。
- staging 后台：登录、日志页/筛选、链路页、CSV、非法参数及匿名访问拦截通过；日志重复投递去重、敏感值脱敏、重启后持久性通过，真实 mirror 事件已入库。20 次公网状态查询 p95 为231–348ms（不同轮次，不是容量压测）。
- staging 聊天：最终版本三次可见回复、刷新和128×128图片上传附图回复通过；入口5.619秒，回复7.878/3.988/2.797秒。此前1×1测试图触发生成400，保留失败证据；改用正常尺寸有效PNG通过，不据此声称任意素材均兼容。
- 生产已晋级与 staging 完全相同的镜像：carpool `sha256:24a20a439353ec089b041c2a5cc309aa59e813f096721336a3c5065561ac551d`；mirror `sha256:b5a22ff96d45000ac0c6e3cbc9fdc0579ae5c97401b3f24ef6d22e37420cf9fe`。生产入口/login/status、匿名控制台拒绝、日志持久写入/去重/脱敏及数据库完整性通过；状态页20次p95为241ms。额度调试开关为空。
- 生产 v3.0.4 阶段 Plus实际图片上传、附图回复及刷新，Pro实际回复均通过；v3.0.5 部署后图片历史恢复、新Plus回复、新Pro回复及刷新恢复均通过，均使用本机原Chrome从Dashboard套餐入口进入。最终容器观察窗口内新日志批次拒收与接收故障均为0；出现1次ClientDisconnect（页面请求中断），不是数据库锁/缺表。历史有1个被拒收日志批次，不能声称过去零丢失，也不把短时验收等同长期零故障。
- 生产上线前在线备份：`/opt/chatshare-releases/v3.0.5/private/before-production.db`，quick_check/foreign_key_check通过。直接回退保留容器 `carpool-before-v3.0.5`、`mirror-mvp-before-v3.0.5`，对应v3.0.4；回退容器前停止并移开当前容器，再恢复旧名字与启动，不覆盖现有挂载数据。
- 回滚保留：生产旧 carpool `sha256:bb2af2e3aae3542bc31b9c2e2d4d961a2ebda91320a1541ae192d1aae8673dd5`；mirror `sha256:21cf7c2688ce32070aba2bd08a5d0e5a7f7570bb7bdd41846a090f2c60f61f3d`。只回退应用，不以旧数据库覆盖新增交易。

范围边界：LOG-01 是独立持久采集/存储首包，不等于后续全链路关联与后台迁移全部完成；自动恢复执行链路和管理员一键导入 UX 仍须单独验收。能力探针继续待办。

收尾：9个付费账号导入待办已完成。`v3`已fast-forward集成发布代码；保留原有无关未提交文档，不打包进应用发布。任务创建的两个Chrome标签已关闭，后台测试Chrome进程为0，原有用户浏览器和两个Cloudflare标签保留。

## 历史：2026-10-19 历史与研究故障

用户明确授权本项目主 Agent 正常发布无需逐次等待批准，规则见根目录 `AGENTS.md`。账号接入受管理 Linux Chrome 未包含在此次操作中。

## 午间续修（取代下面 beta.6 候选状态）

beta.9 已部署011a62f6cceaeb01bf6932bde3f9b9bfaaa36a9e，镜像6409dea49cda00cf914e5f3bbfcae69e9676aa859013e20824689d406096982f；mirror1086passed74.74s。WS隔离后实际3冷报告可见且展开/关闭通过，usable9407/7975/20739ms；历史11条无错误。服务器导航return372–756ms、直接acquire0.003–394ms，较前58s排队已消失，但需更多样本与冷分页单独验收。

同一真实新研究的 raw 创建已记录可信关系（shapev、sid/cid/match/owned/recorded全true），刷新报告3111/1871字符已完成。get_state403另一个已定位根因是实际params多出 `_meta`；仅包含 openai/action_name（等于工具name）和 openai/connector_id（精确connector_openai_deep_research），旧精确两key校验拒绝。beta.10只兼容此精确可选结构，不接受未知key/类型/错误取值，不放宽session/工具/绑定关系，subscribe仍拒绝。只集成30b51ee4，不集成无须新增的拒绝诊断wrapper9362d7ab；下一普通部署恢复无研究结构诊断环境。

beta.6 已部署：81d14fd829de8f3a3d3db01b9499295c16601f18，镜像62113fc156e3；本地 mirror1061passed、carpool982passed，隔离运行镜像专项88passed。首个 beta.6 构建的手填 revision label 错误，已从同一不可变归档重建并在验收前纠正；错误镜像不是当前运行版本。beta.7/c036a4a0 与 beta.8/5cf1509d 为逐步诊断版本；beta.8 当前镜像85900f12d250659a46efb8d8da183ed1f73f60227707a9a0ca30a75536b0e034，完整 mirror1066passed。

真实公网证据仍未通过整体验收：beta.6 的3冷10热样本分别2/3、9/10成功，均保留45秒失败；beta.8 的3冷仅1/3成功。成功时旧报告可读、展开与宿主关闭按钮响应；不使用展开后本来隐藏的 iframe 工具栏作断言。不得仅挑成功样本宣布性能达标。新研究6ad59f2d 的应用已真实启动，但 get_state403、规划组件132字，尚未打通；原先被 Playwright.fill 覆盖 app mention 的普通问答不计研究成功。旧报告官方导出尚无可信历史关系，继续 fail-closed，不从任意可读 history 回填。

beta.8 生产导航耗时58209ms中，直接测得 handle 获取57886ms、curl321ms；同一时刻10个非普通HTTP入口持有资源。真实本地10条 WebSocket 复现堵死普通HTTP导航（RED），隔离为同身份/同出口、最多10条的惰性 WS transport 后通过。保留原并发上限，不改授权/Jar学习/租约/退役；普通核心HTTP池仍10，telemetry仍2。诊断 holder 历史计数存在 WebSocket push(None) 不能归属旧句柄的限制，不能把较晚18条旧记录当成18条活跃socket；直接 acquire 测量和真实 socket RED/GREEN 才是归因证据。

后续 beta.9 同批：上述WS隔离；可信研究观察移至浏览器脱敏之前但仍在绑定与claim之后，所有出浏览器字节继续mandatory screen；安全 opt-in research结构诊断用于核验真实创建字段，不能将合成secret用例当作线上根因；历史所有query共用账号3/min滚动出网预算，新claim仍失效并可刷新真实新ID，预算紧张优先返回有效同query真实last-good。冷分页无快照时等待真实预算，不返回假空成功，可能接近60s，必须单独验证真实浏览器超时和体感，不能据本地GREEN宣布性能完成。取消/撤销/权益复核保留。

beta.9 临时诊断环境 MIRROR_RESEARCH_STRUCTURE=1 只记录固定字段类型/布尔、每send最多4条；不记文本、ID或凭据。下一普通发布应移除 override 环境。MIRROR_QUOTA_OFF 豁免保持空，旧不核验身份的worker保持停用。每次发布保留 before-tag 精确镜像与在线数据库备份，只回退应用，不覆写新业务数据。

剩余业务验收：新研究创建关系与get_state200、完成正文/刷新/导出；全套公网功能与冷暖性能复测；beta.9后图片附件刷新回归；最终身份/日志/数据一致性。账号导入受管理Linux Chrome继续单列待办，完成当前故障后提醒并解释管理页、身份/出口绑定与自动登录恢复牵连面。

已部署 `v3.0.2-beta.5` → `b766c137c3e3ac7ae825d28ccd8303e17dd9348c`，OVH mirror 镜像 `sha256:f8eb30c8b5ce31932c3df6344e0c0e8765b80bfaa62900484c06ed81f9b06f22`；carpool 保持 `2ddaae7e`，运行镜像未变。部署前最终本地全套 mirror 1040 passed、carpool 982 passed。生产镜像额外隔离测试尝试因缺少测试专用 httpx 和仓库级 fixture 未完成收集，不计为通过。

回滚镜像 `mirror-mvp:before-v3.0.2-beta.5` 对应 beta.4 精确镜像 `sha256:5a93218eea7fcab6970df66dae816a79d20704dd63c3dd83436d3f89c734e936`；数据库在线备份 `/backups/pre-v3.0.2-beta.5.db` integrity_check=ok。复用现有 env/state/Compose project；无 schema、账号绑定或 quota 配置修改，运行豁免为空。只回退应用，不覆盖发布后新数据。

公网验收发现并修复运维根因：OVH `/var/lib/nginx/proxy` 原为 nobody:root 0700，但 worker 为 www-data，大 JS/语言文件写缓冲权限拒绝，导致 ERR_HTTP2_PROTOCOL_ERROR/页面骨架。仅该目录属主改为 www-data:www-data，仍为 0700，无删除、无凭据/账号权限变更。失败的 2,002,857 字节脚本随后公网完整 HTTP200，2.012s。入口跳板未变更，无新 DNS/CF 调整。

本机原有登录 Chrome（CDP9224）后台标签页真实上传、发送、正确识别红色长方形与蓝色圆形，刷新后附件158×156完整且回复保留；下载描述符200。证据 `work/incident-20261019/upload-beta5.png`，测试会话 `6ad5984c-698c-83ea-adfb-9543553c4e13`。此 Chrome 与早期截图是否同一 profile 仍无充分证明，不将测试环境等同所有用户环境。

状态：PRODUCTION_DEPLOYED，尚不能标记整体 LIVE。旧研究缺关系不能通过从任意可读 history 回填或放宽安全断言绕过。账号导入及自动登录恢复依赖继续单列待办。

后续候选 `v3.0.2-beta.6`：可信创建解析兼容完整 root-v SSE envelope（保留 tool/session/binding 验证）；发送只失效列表新鲜度、保留实际 last-good，撤销仍完整清除；只豁免精确历史错误 status 区域单个重试控件；双来源历史缓存90s，避免已测3/min账号预算下20s刷新周期导致第四次请求429。429时真实旧快照上限仍300s，未拆账号桶、未伪造空成功。额外分页/频繁发送仍受真实上游限额约束。

beta.5旧报告真实展开控件已响应，展开正文10860字符，截图 `work/incident-20261019/research-expanded-beta5.png`。旧研究未保存可信创建关系，官方导出仍未恢复；此项与已完成报告的可阅读、可展开分开记录。新研究需在beta.6部署后另验创建关系、状态读取和完成结果；性能以公网可见报告及展开/目录响应为终点，不以 iframe 存在为终点。

---

# 2026-10-18 CS Debug 实际发布与验收

用户已授权集成、部署及必要的 Cloudflare/入口调整。当前 mirror 从不可变 tag `v3.0.2-beta.4`（`62dbbc32c37beb0192c821cff925bb3ce16f224c`）构建运行；carpool 从 `v3.0.0`（`2ddaae7e71424a0e3e1aff3a2b1b1712a7120fa9`）运行。两个版本之间 carpool 源码无差异。预发布标记保留，不能据 tag 推断全栈 LIVE。

- 最新 mirror 全量 984 passed / 68.72s；carpool 全量 982 passed / 64.56s（1 条 Starlette 弃用警告）。逐行 JSON 与下载描述符回归均先 RED 后 GREEN。未删测试或放宽安全断言。
- 上传根因是处理接口以 `text/event-stream` 返回 JSON-lines；修复仅允许该精确 POST 路径逐条解析、脱敏。真实浏览器上传已见存储201、处理200且流正常结束；发送成功，模型答复识别出红色四边形和蓝色圆形。后续发现下载 JSON 描述符未改写，已补修并部署；附件预览复验进行中。
- 研究动态域名的跳板 TLS 已修复；证书独立签发、自动续期 dry-run 通过；未知 SNI 仍拒绝。真实浏览器新建研究已生成完整正文及引用。已清空 OVH `.env` 中 `MIRROR_QUOTA_OFF=deep_research` 并重建，运行容器确认豁免不存在；恢复后报告正文2183字符，真实限额接口剩余46次，本地限额/归属28项通过。最终补拍截图失败，导出和不间断实时完成推送未测，不宣称所有研究控件均通过。
- 运行镜像 ID：mirror `sha256:5a93218eea7fcab6970df66dae816a79d20704dd63c3dd83436d3f89c734e936`；carpool `sha256:bb2af2e3aae3542bc31b9c2e2d4d961a2ebda91320a1541ae192d1aae8673dd5`。两容器 running；数据库 quick_check=ok、foreign_key_check=0、mirror_outbox=0，迁移版本19。
- 部署前 SQLite 在线备份 `/backups/pre-v3.0.0.db` 已验证完整性；旧镜像别名 `mirror-mvp:before-v3.0.0`、`carpool:before-v3.0.0` 保留。它们仅为保存的旧制品，不是已通过 schema19 兼容回滚演练的完整集合。
- 发现宿主旧 worker 对应 `9031a034`，缺少后续导出身份核验；当前25项 slot 作业均 done，无 queued/running。已停用 `chatshare-slot-worker.timer` 并安装仓库的 legacy guard（ExecStart=/usr/bin/false），原 unit 保存在 `/opt/chatshare-releases/v3.0.2-beta.3/previous-worker.service`。没有删除任务或账号数据。
- **尚未交付的部署范围**：14个存量账号 `client_profile_source` 为空；新版 Linux Chrome runtime/三服务不可变拓扑及账号迁移未完成。旧自动导出恢复已停用，不能宣称新版自动恢复已上线，也不能恢复不核验身份的旧 worker 来假装成功。这不影响既有账号当前聊天路径，但凭据失效后的恢复需要受支持的迁移路径。

公网页面证据在忽略目录 `work/csdebug/` 与 `work/research-edge/`；不得提交会话材料。研究入口方案与续期检查见 `mirror-mvp/deploy/RESEARCH_EDGE.md`，根目录 `DEVELOPER.md` 为非秘密运维入口。

### 最后验收结果

图片真实 Playwright 验收通过：上传存储201、处理流200正常结束、发送成功、模型识别红色四边形与蓝色圆形；beta.4刷新同一会话后，下载描述符200、图片200 image/png，附件自然尺寸200×120，浏览器使用本地 blob 渲染，历史答复仍存在。证据 `work/csdebug/upload-final.png`、`upload-rendered-image.png`。首个预览断言错误地排除了前端正常使用的blob URL，已按实际渲染修正后通过，没有改产品安全边界。

同轮发现上游 `/backend-api/conversations` 返回429，页面出现“无法加载历史记录”；单会话详情仍200，未阻止本次附件和答复恢复。该上游列表限流未解决，不能将本次报告解释为所有站点路径无异常。研究截图/导出、全栈不可变自动恢复与兼容回滚的未验收范围仍按上方保留。

## 早期候选记录（以下状态已由上方实际记录取代）

当前仅完成本地验证，未宣称 DEPLOYMENT_READY 或 LIVE。候选源码 `2ddaae7e71424a0e3e1aff3a2b1b1712a7120fa9`，分支 `v3`；当前候选版本为 `v3.0.0-rc.1`。已有的 `v3.0.0` tag 保留为历史引用，不移动、不覆盖；此次候选 tag 需在发布前单独核对。已有合并 `932788b5`，此次补齐上传处理 SSE 回归。候选源码已推送，尚未以 `v3.0.0-rc.1` 完成生产验收。

验证：在 `mirror-mvp` 和 `carpool` 分别执行 `./.venv/bin/python -B -m pytest -q --tb=short -p no:cacheprovider -o addopts=`，结果 977 passed/68.14s 和 982 passed/60.99s（1 条依赖弃用警告）。定向 `tests/test_final_responses.py tests/test_ws.py` 为 35 passed；`git diff --check` 通过。

生产目标：OVH `ubuntu@15.204.47.100`，mirror `/opt/chat-mirror-mvp`、carpool `/opt/carpool`。实际容器镜像：mirror `sha256:67908179d17169138a09af5d2f8aed40b1c81c412f5cac95b520d01f1a01b6fb`；carpool `sha256:18e58eb61bc30fcd334567aab5b0d517e3975f9cb098ae2dace6efc04fe625a8`。这是回退候选，部署前须保留且核对可启动；回退应用不覆盖生产 state/creds/数据库。

待批准发布步骤：核对当前运行源码与候选差异；从批准 tag 导出构建，保持服务器 state/creds/secrets.env/.env；先保存当前镜像与部署清单，按现有 Compose 路径构建与重建相关服务。核对容器源码散列、状态、健康、错误日志，再在常用浏览器走公网上传 PNG→缩略图→发送→模型正确读图。不得仅凭 HTTP 200 判成功。carpool 的部署差异与完整 release inventory 仍需核对，不可只替换单项造成版本不一致。

深度研究未解决：浏览器真实会话创建动态 `mcp-app-*` iframe 但组件未呈现；动态主机 TLS 握手 `unrecognized name`，既有 connector 主机对照 200。入口 `155.103.118.155` 使用现有 SSH 身份连接返回 `Permission denied (publickey)`。需要该入口维护者允许 `*.chat.chatshare.tv` 的动态 SNI 并转发至 OVH；不能擅自把所有应用合成固定 origin。DNS/证书/入口变更需具体方案和当次批准。

运行中的 `MIRROR_QUOTA_OFF=deep_research` 已确认。研究组件及执行结果验证完成后，仅清除该配置，重建并验证限额恢复；不读取或输出其他秘密字段。旧会话提及的临时 loopback 防火墙规则还需精确存在性核对后才可删除。

风险：涉及共享账号隔离、生产发布和入口基础设施，建议按 PRODUCTION_CRITICAL 准备，现有合成 ASGI 隔离回归不替代真实发布验收。生产操作和 tag/SHA 尚待本轮批准；入口权限是独立外部依赖。本轮创建的浏览器页已关闭，保留此前用户页面。

---

# 2026-09-29 历史详情兼容回退恢复 / beta87

状态：PRODUCTION_DEPLOYED；生产验收未全部通过，事故未结案。应用集成a8bdeb9，发布tag v1.8.8-beta87 → 518f83cd276935921e2ab61fe2dce4f1cccbe167。继承用户本轮事故修复和直接部署授权；基线beta86，继续完成IR-04/05。原报障用户两次canonical刷新页面200后详情429，官方前端退回空白首页；第二次明确等待生成完成，排除过早刷新。冷却后同用户/同会话只读对照：旧单数详情200完整mapping，新复数详情429且无Retry-After。本站将两种不同上游端点共用冷却，阻断原本正常的兼容回退。

方案：history_reads冷却键保留规范化路径；仅精确新版分页详情单独保护功能族，backend-alt同义别名保持同组。首个429等待头覆盖真实保护窗口，有效长hint不缩短；状态和正文保持。无法恢复时在应用根之外保留原会话等待/显式重新打开入口，同会话任一详情成功则清除提示；不自动GET/发消息，不放宽归属/权益。旧持久history冷却无法判断来源，保留自然到期，不迁移/清空。中等风险，无schema、DNS、用户权益/绑定变更。

验证中：独立HTTP RED10失败36通过；真实后台有头19场景11通过8失败；Leader独立重现缺等待头5失败。实现后Worker历史/保护73项、鉴权/连续性/代理/Work105项及浏览器/界面5项wrapper通过，19种新浏览器场景均GREEN；Leader已查看桌面/390px截图。保护测试未由实现者修改。Leader集成284项后端/历史/鉴权/会话/生成回归及3项后台有头浏览器套件通过（35.78s）；git diff检查通过。上线后重跑受影响历史/浏览器、三档及原用户Dashboard回归、慢网和超过5分钟Socket重连。未有完整证据前不标LIVE。

生产未结案（保留PRODUCTION_DEPLOYED）：beta87固定A/B Plus真实回复、刷新、双向隔离通过；Pro首次列表30秒超时（应用对应200约87ms），其余矩阵已在独立批次补验，不抹除首次失败。原用户新建非空回复可见，但从点击发送到回复55.196s（生成接口约3.06s完成，sentinel prepare约15s，端到端余量不能仅凭日志归因）；canonical刷新后两种历史接口均真实上游429、cache=miss，已不再是跨端点本地抑制。实际等待后点击恢复仍上游429，等待30→60→120→240s。UI恢复入口正确保留，普通无query读取也在冷却后上游429，未证明参数是根因。弱网首轮72秒附近大量JS因ERR_CERT_VERIFIER_CHANGED失败，出现空正文但生成记录complete；保持TLS校验，仅关闭测试Chrome后台组件更新后重测，同条件入口72.467s、发送到文字4.779s成功。此对照提示测试环境干扰，不能反推用户原设备同因；慢网速度仍未达到快速加载承诺。

不重置冷却、不换用户绑定、不伪造历史；原用户历史验收未通过，不能标LIVE。原始失败分别production-beta87-normal、production-beta87-history-recovery、production-beta87-history-query，临时session均撤销。

上线身份：镜像43586a812bd4，源码指纹802027fcfe9c，stamp20260929T033919Z-802027fcfe9c，回退chat-mirror:rollback-20260929T033920Z。四库备份integrity=ok，/var/lib/chat-mirror-deploy/backups/v1.8.8-beta87；healthy、signin200、源码镜像一致通过。

发布预案：不可变v1.8.8-beta87，沿用v188-beta51 Compose及env/data，四库在线备份并完整性检查、保留beta86镜像；强制build并核对stamp/源码指纹、健康/日志/数据库及真实用户业务。只回退应用，不覆盖新增数据。旧限流自然到期后再核验，不能假造全网/上游零故障。

### beta87 生产验收补证（2026-09-29）

- 原用户最后一次低频回归：04:15:20Z从专用短期Dashboard登录开始，Plus点击到可输入11.152s；打开此前失败的同一canonical会话，文档200、分页详情429/Retry-After240/缓存miss、旧详情429/Retry-After30/缓存miss。恢复提示存在，历史未显示；04:16:05Z撤销诊断session。不是本地冷却命中，不据此推断上游具体限流维度。证据production-beta87-history-final/results.json。
- 长连接生产证据已补齐：同一ref摘要cb64c649993b首次上游连接后约310秒，手动新连接仍被接受并接通上游；约332秒官方自然重连同样接通且有上行2帧/下行1帧。原探针没有发订阅却等待welcome而超时，失败结果保留；独立日志证据见socket-beta87-verification.json。撤销测试session后拒绝重连符合预期。
- 固定A/B Plus、Pro回复/刷新/双向隔离分别通过；首轮Pro列表超时和后续Free列表30秒超时保留。Plus同浏览器换号补验通过。Free只读窄探针200、20条本人历史；CDP显示一笔请求发送前等待4.091s、发送后约0.42s收到头，另一笔总计0.393s。不能用这些成功样本解释先前30秒失败，更不能认定数据库慢或断言用户网络故障。
- 04:10–04:20Z生产日志无Traceback；77条ERROR由76条静态资源ClientDisconnect和1条subscriptions上游Timeout构成。无诊断丢弃字样不等于完整零丢失指标。新鲜verify确认健康、signin200、源码/镜像802027fcfe9c和stamp一致；主DB integrity=ok、36账号/18代理/20订单/4权益/4席位，本轮原用户未撤销且未到期的incident专用session=0。
- 弱网对照1Mbps/150ms/CPU4：页面72.467s就绪，发送后4.779s非空回复。上游前端约7.7MB的旧测量说明弱网传输量有实际成本；此次不能声称启动性能达标。未忽略TLS；仅任务测试Chrome关闭组件自动更新。

仍为PRODUCTION_DEPLOYED，不标LIVE：本站已证实缺陷修复并上线；原报障用户历史真实上游429、弱网快速进入、间歇性列表30秒超时仍未全部解决。下一轮应按请求ID/浏览器CDP时序关联排队及下行；历史429需要上游限流维度/账号容量证据，不能通过清冷却、反复重试或私自换绑定制造通过。无无界重构。

最终固定A/B补验：beta87-free-trace-run九项全部通过，包含两账号真实回复/刷新/双向隔离、同浏览器换号和退出；21笔历史列表请求全部完成，最大等待发送5.531s、最大总耗时7.311s。Plus换号beta87-plus-switch、Pro换号beta87-pro-switch各三项通过，均已退出。它们是不同批次的补验，不改写beta87-incident及beta87-pro-free-stable原始失败，也不替代原报障用户失败结果。任务测试Chrome全部关闭，保留用户先前手测窗口。

---

# 2026-09-29 用户体验事故恢复 / beta86

状态：PRODUCTION_DEPLOYED；原报障用户与慢网验收进行中。用户本轮明确要求修复三类事故，沿用此前“修复后直接部署”授权。应用集成49ca308，发布tag v1.8.8-beta86；中等风险：Socket引用生命周期调整，但设备/会话/权益/账号实时鉴权保持，不改schema、DNS、代理、套餐、密码或用户原会话。既有隔离HTTP/SQLite/真实后台浏览器故障验证作为发布前隔离证明。

根因与修复：
- 历史类型检查上游429被吞成503且丢失Retry-After，失败后继续读上游。现在保留429和等待秒数，相同账号/工作区/上游/会话在冷却期不重复读取；有效等待时间不缩短，无有效hint回退30秒。生成失败显示等待与保留草稿，不自动重发。缓存进程内最多4096项，生产已核实单worker；重启/淘汰/多worker可能提前重新读取，不声称分布式限流。
- 官方前端反复使用同一WebSocket地址，本站引用却固定300秒失效。新引用绑定所属Chat会话有效期，继续同cookie/host及每次实时授权，过期/撤销/换号/权益失效拒绝；历史续接绑定保持。旧已签发引用不作数据迁移，需新页面取得新引用。
- 样式恢复固定10秒改写仍在下载的CSS，主动取消健康慢请求，root失败也误取消其他pending CSS，迟到成功通知不清除。现在按真实load/error事件，仅失败/空内容重试一次，不取消pending，不重载聊天或丢草稿，迟到成功移除通知。

验证：独立测试先RED（限流17失败2兼容、Socket9失败11兼容、CSS慢请求真实取消），实现Worker未改保护测试。Leader集成237项后端/会话/历史/诊断回归通过；4项真实后台有头浏览器套件通过，含桌面手机429提示与不重发、7种CSS状态、初始化headers/body停滞及取消、Dashboard入口取消后重试。git diff检查通过。原始证据work/slow-user-diagnostics/；本轮run incident-recovery-0929。

发布：不可变tag archive到新release目录，复用当前Compose project v188-beta51（以docker label为准）、当前compose和共享env/data；四库在线备份+integrity_check，保留beta85镜像。由remote-deploy强制重建、核对源码指纹与stamp。故障回退仅应用镜像，不恢复覆盖新业务数据。

生产新增缺口：原报障用户两轮canonical刷新（第二轮等待生成完成）均出现详情429后官方前端回首页；beta86不标LIVE。追加IR-05历史GET等待语义和显式恢复入口，准备后续beta87。初次Free矩阵遇本机ERR_CERT_VERIFIER_CHANGED，保留失败；Free独立9项补验通过，Plus/Pro回复与隔离通过，换号尚待补齐。

上线后验收：精确镜像/指纹/version/healthy/日志/数据库；固定A/B从Dashboard进入Free/Plus/Pro真实回复、刷新与隔离；原报障用户短期登录态从Dashboard进入Plus、回复与刷新，冷/慢网实际计时。成功后撤销测试会话并关闭任务浏览器。暂不宣称所有公网丢包或上游限流消失；历史0字节具体原因仍有证据边界，CSS取消缺陷有独立因果证明。

---

# 2026-09-28 临时会话地址刷新恢复 / beta85

状态：LIVE（已确认的初始化和临时地址修复范围；原投诉空回复未结案）。继承beta84初始化修复及beta82/83全部行为，并保留另一任务最新发布证据。用户已授权共性故障修复及直接部署；范围为已复现的官方临时WEB路由，不改schema、DNS、账号、权益、代理或并发策略。

根因：回复刚可见时官方地址仍为 `/c/WEB:<UUID>`；本地conversation_page误按已保存UUID验证所有权，返回404。现在仅严格WEB规范UUID303返回当前用户聊天首页，不猜最近历史、不自动重发、不放宽真实会话所有权或现有鉴权。已有真实会话仍可从本人侧栏打开；此恢复不承诺临时地址自动定位刚才会话。

证据：独立HTTP测试2RED/15兼容PASS；修复后Leader在集成树跑临时地址、鉴权、history_reads、conversation_scope、history_continuity共93 passed（1.51s），diff检查通过。正常canonical刷新后续聊已在beta84真实Plus验证；临时WEB地址404在真实浏览器复现，证据 work/paid-incident/reload-probe.json。

发布：不可变tag `v1.8.8-beta85`，新release目录，复用当前Compose/env/data。四库在线备份+完整性检查，保留beta84镜像，仅应用回退。生产必须核验精确镜像/指纹/版本、运行日志/数据，并真实验证临时地址刷新回首页、输入框就绪、零自动生成和用户显式再次发送。原投诉空回复仍待客户端新日志，不作全部解决声明。

上线身份：tag `v1.8.8-beta85` → `defcf3a8d75945426441405a96c554839982d345`，镜像 `ef84d7e4fa6ff926c2eaee31f5df6508642c3cf0102a97bb9ed9112726509525`，指纹 `076713a9b12f`，stamp `20260928T155453Z-076713a9b12f`，回退镜像 `chat-mirror:rollback-20260928T155454Z`。主分支已同步发布代码与另一任务的beta83上线证据，未覆盖其改动。

生产证明：beta85首轮自然窗口未复现（地址已变canonical），保留为inconclusive；随后在真实登录Plus浏览器构造同形临时地址后刷新，返回首页并就绪（entry4.0s→ready12.9s→初次回复22.7s→刷新后ready28.9s→再次显式回复37.8s）。断言historyPreserved=true、noAutoReplay=true；这是真实生产恢复路径的受控验证，不冒称自然竞态连续复現成功。原自然404证据与测试RED仍保留。精确时间仅为该次样本，不是延迟SLA。两个生产版本均没有源码/镜像漂移。

最终审计：34账号/18代理/20订单/4权益/4席位与发布前相同，DB integrity=ok；0HTTP5xx、0Traceback、0诊断丢弃，3次生成complete。存在正常功能策略/导航取消对应的客户端错误记录，不称零错误。投诉用户在本轮发布后没有新generation记录，无法关闭其原空回复/半加载根因调查。任务浏览器均已退出，仅保留9月26日既有profile；诊断探针专用登录已退出。证据：隔离树ignored work/paid-incident/deploy-beta85.log、refresh-tests.log、optimistic-recovery-probe.json、runtime-beta85.json；beta84完整矩阵work/e2e/paid-incident-beta84/results.json。

---

# 2026-09-28 初始化停滞修复 / beta84

状态：LIVE（本次初始化修复范围，后续由beta85继承）。用户明确要求拆分溯源、修复共性问题并直接部署。实现集成 SHA `45980b6`，基于生产 beta83，保留按用户关联诊断和取消并发准入限制。沿用 PUBLIC_PERSONAL；仅浏览器初始化请求等待边界及失败提示，无 schema、DNS、账号/权益/代理配置变化。

根因与范围：正式 models/conversation-init 回退 fetch 没有截止时间，连接停滞和正文半途停滞均可永久阻塞就绪；独立后台有头故障测试8项RED，修复后8项GREEN并有8项兼容场景通过。每次15秒覆盖响应头和正文，最多3次，主动提示准备失败并保留草稿；取消即时终止，401/403/429不重试，生成SSE不进入该预算。

历史证据边界：投诉会话上游保存两条非空23字助手回复；首轮应用2.662秒完成23帧/12025字节，Nginx约晚69秒完成下行。资源出现GET200/0和499，但15个资源当前读取都有正文，不能认定空缓存。弱网1Mbps/150ms/CPU4倍需要75.3秒就绪、约7.7MB。原截图半壳/空回复的最终客户端原因尚未证实，不以初始化修复或测试账号通过宣称全部解决。新增用户诊断待复现记录。

验证：Leader独立复现正文挂起RED；集成后初始化、诊断、入口、公共缓存、前端同步与流式传输定向回归123 passed（106.03s），另流式编码/事件边界/研究传输84 passed；git diff --check通过。命令及原始输出：work/paid-incident/integration-tests.log。

发布完成：不可变 `v1.8.8-beta84` tag archive，目标 `/opt/chat-mirror/releases/v1.8.8-beta84`，沿用当前Compose project `v188-beta51`、现有env/data；四库在线备份并校验，保留beta83应用镜像，回退只回应用不覆盖新数据。核验版本/源码指纹/healthy/日志、正式数据计数与真实双账号聊天、刷新和隔离。原始证据在隔离树 ignored `work/paid-incident/`；测试专用弱网设备已按精确时间吊销，未触及用户设备。

生产证据：tag → `7c6db02`，镜像 `afd71a2f2f70`，源码指纹 `95fceaf1ae9c`，stamp `20260928T153531Z-95fceaf1ae9c`，回退镜像 `chat-mirror:rollback-20260928T153531Z`。Plus/Free×A/B真实回复、刷新历史、双向隔离、同浏览器换号和退出共14项通过；另canonical刷新后输入框就绪及续聊通过。34账号/18代理/20订单/4权益/4席位保持、DB完整、0HTTP5xx/0Traceback。立即刷新尚为WEB临时地址另复现404，独立由beta85修复。

---

# 2026-09-28 取消账号并发保护 / beta83

用户明确要求彻底取消并发保护，并授权 Push 和部署。基于最新 main beta82（含用户关联日志）发布 beta83，不涉及数据库结构、DNS、号池分配或权益修改。账号并发只计数、不排队不拒绝；后台研究不会占满准入名额，健康页不再由请求数报告 busy。独立上游冷却及权限边界保留。

验证：多请求同时准入、同号多凭据计数、租约重复释放、取消和断线清理、生成及健康回归。部署从不可变tag archive构建，复用当前Compose项目/env/data，先备份SQLite并核验，保留当前镜像用于仅应用回退。部署后核对版本/源码/healthy/日志，并用ZAQ测试号福利Plus连续发送和刷新续聊验证。

本地验证：192项定向测试通过（并发取消、准入/冷却、ChatService、健康、熔断、生成生命周期、诊断日志）。已确认生产beta82 healthy；候选包含其已发布的全部日志改动。状态：LIVE（取消本站账号并发保护范围）。

生产：`v1.8.8-beta83` → `5056136` 已 Push main 并部署，运行版本 beta83、容器 healthy、signin 200、源码指纹 `1cbf5ea33f20`。数据库备份与完整性检查通过，备份 `/var/lib/chat-mirror-deploy/backups/v1.8.8-beta83`，回退镜像 `chat-mirror:rollback-20260928T150753Z`。

后台有头浏览器使用原 ZAQ 测试号、原福利 Plus 绑定，连续两条及刷新后第三条均实际收到“连接正常”回复，脚本退出0并关闭浏览器、撤销临时测试登录。最初脚本仅等待文本出现就按Enter，第二条未提交；改为等待停止按钮消失并点击发送后通过。上线后抽样6分钟日志 `reason=concurrency` 为0。刷新过程历史读取仍出现429 Too many requests，未阻止第三条回复；该现象不在本次并发取消已解决的声明内。证据：ignored `work/plus-send-debug/after.log`、`result.png` 及隔离工作树 `work/release/deploy.log`。

---

# 2026-09-28 按用户 ID 关联诊断日志

状态：LIVE（本次日志功能范围）。用户已明确批准 Push 与部署。实现 `93ba239`，不可变 tag `v1.8.8-beta82` → `b6c3db7`；生产基线 beta81。沿用 PUBLIC_PERSONAL 环境和现有发布流程，不做 schema、DNS、账号、权益或代理配置修改。

范围：服务器可信身份贯穿入口、授权、HTTP/WS、上游和生成结果；浏览器同源脱敏上报；异步有界持久化、轮转和按用户 ID 查询。记录不含聊天正文或凭据。对过去未记录的故障不补造证据。

本地验收：231 项定向回归全部通过；`node tests/diagnostics_browser.cjs` 后台有头故障验证通过，覆盖初始化400、网络断开、JS错误、关联与正文不泄露；应用启用模式下诊断路由位于兜底反代之前。以上为隔离验证，不代替上线验收。

发布方案：不可变 tag archive 至 `/opt/chat-mirror/releases/v1.8.8-beta82`，复用现有 env/data/Compose project；先在线备份 SQLite 并检查完整性。使用 remote-deploy 强制 rebuild 和运行指纹核对，保留 beta81 回退镜像；仅回退应用，不覆盖新增业务数据。沿用部署脚本已有健康失败回退机制。

生产验收：运行版本、源码指纹、healthy、主站HTTP；固定 A/B 登录和镜像操作后按用户 ID 回查持久化事件，确认身份不串、关键链路可查、错误上报被接收，检查服务错误日志。使用固定测试账号，不修改真实用户数据；测试浏览器后台运行并清理。真实上游不可用等限制据实记录。

发布证据：运行镜像 `896ac07a26bd`、源码指纹 `ea99640e8865`、stamp `20260928T145214Z-ea99640e8865`；独立 verify 确认版本beta82、healthy、signin200、运行源码一致。四库备份 integrity_check=ok，位置 `/var/lib/chat-mirror-deploy/backups/v1.8.8-beta82`；应用回退镜像 `chat-mirror:rollback-20260928T145214Z`。

生产后台有头验证：固定 A/B 的 Free 和 Plus 分别9项、共18项通过，包含真实回复、刷新/历史恢复、双向隔离、同浏览器换号和退出。首次Plus运行遇本机ERR_NETWORK_CHANGED、第二次历史读取30秒超时，保留原失败证据；最终Plus完整重跑通过，不把初次失败抹掉。Pro本轮未重跑。两用户持久化日志、浏览器报告、失败请求关联和成功生成事件均已查到；查询结果未跨用户，未出现禁止的正文/凭据字段，数据库完整性ok。初次测试未确认退出的会话已按精确测试时间窗口核对并撤销；测试浏览器已全部退出，原有用户浏览器保留。

证据：ignored `work/support-diagnostics/`（deploy、verify、production-traces、各轮浏览器日志）；`work/e2e/beta82-diagnostics-free/results.json`、`work/e2e/beta82-diagnostics-plus-final/results.json`。不宣称零上游错误、不承诺离线场景完整上报。收尾期间远端main新增另一任务beta83，已快进保留；本次仅部署beta82，未代替另一任务发布或验收beta83。

最终日志查询：A/B各2条terminal成功生成，分别65/57条浏览器失败报告可匹配到本用户request_id，两个用户的请求集合无交叉。20分钟运行日志抽样0 Traceback、0 support_diagnostics_dropped；旧式ERROR非零（77条），末四条为代理节点降级超过602秒后的不可用告警、迁移0账号。本轮未修改代理配置，不把这些既有运维告警隐去。收尾SSH短时无响应后用独立连接复核版本仍beta82，主站200。

---

# 2026-09-28 QQ 群入群引导

状态：LIVE。用户明确批准本轮实现、公告更新和部署。不可变 tag `v1.8.8-beta81` → `3e0e469`，基线 main `8b557b8`、生产 beta80；PUBLIC_PERSONAL 小范围增量，主 Agent 独自执行，隔离工作树避免干扰其它任务。

范围：登录后可关闭的 QQ 弹窗、概览/帮助常驻入口、真实加群链接、复制/下载、账号级最多两次提醒与跨设备不再提醒、后台去重统计。复用 meta 表，无 schema/DNS/套餐/号池变更。二维码来自既有用户提供素材，Apple Vision 解码得到实际 QQ 链接。新公告仅介绍群内服务和入口，不修改历史公告。

验收承诺：同一登录只提醒一次、跨登录最多两次；A/B隔离；已加入跨设备持久化；匿名帮助可用；API故障可关闭且不影响主流程；1440/390/320无横向溢出；真实复制和二维码下载。现有聊天预加载普通按钮空指针纳入回归。浏览器后台有头运行，结束关闭任务浏览器；实际 QQ 审核入群不自动操作，点击不等同入群。

检查：64 项定向 pytest 通过（community、announcement_board、user_page_csrf、website_navigation、deletion_purge），13 项入群浏览器检查及 4 项聊天预加载浏览器检查通过。后台有头 `scripts/e2e/community.cjs` 和 `tests/dashboard_prepared_navigation.cjs`。证据 `work/community/`。生产固定 A/B 复验登录、提醒、跨设备保存、帮助与管理员统计；本轮不改变也不重测三档聊天上游能力。

发布：不可变 tag archive → `/opt/chat-mirror/releases/v1.8.8-beta81`，复用已有 env/data/compose。部署前 SQLite 在线备份并 integrity_check；remote-deploy 强制 rebuild + source fingerprint verify，保留 beta80 image 回退。只回退应用不覆盖新增数据。发布后验证版本/指纹/healthy/日志、提醒记录读写、新公告实际可见。

生产证据：镜像 `c7106a285817`，源码指纹 `8c294665b898`，stamp `20260928T115810Z-8c294665b898`；版本、healthy、signin200与运行镜像源文件一致。回退镜像 `chat-mirror:rollback-20260928T115811Z`；SQLite完整性ok，备份在 `/var/lib/chat-mirror-deploy/backups/v1.8.8-beta81`。

固定 A/B 生产浏览器11项通过，管理员1440/390页面与用户公告可见性3项通过；提醒数据持久化已查证（验收时2账号/3次提醒/1自报加入）。测试登录逐一退出并撤销本次会话，旧会话不动。新公告 `ae99db46b4274544a3c2925e643046b2` 已发布并由用户页面读到；未覆盖旧公告。上线后抽样日志 Traceback/ERROR/Community storage unavailable 均0。证据 `work/community/production`、`work/community/admin-production`、`work/community/deploy.log`。QQ 客户端最终审核入群不在自动验收范围，统计不是实际入群率。

---

# 2026-09-28 Free 网页入口与健康检查

状态：LIVE（本次 Free 入口修复范围）。用户授权修复、Push、部署与补齐号池检测；主 Agent 独自执行。tag `v1.8.8-beta80` → `23e3d47`，生产基线 beta79。无 schema、DNS、套餐或用户历史迁移。

证据与边界：受影响 Free 账号的 API 检测多次为 ok，网页准备却失败；脱敏现场追踪得到 curl ConnectionError 7。独立网页认证成功，随后原用户原绑定 HTTP 入口返回完整 bootstrap，不能据此宣称故障永久消失。代码确认缓存预热及 token 校验刷新沿用缓存中的旧代理，未跟随当前路由；两个回归用例先失败后通过。旧日志抹掉了底层错误，无法证明每次历史故障均来自同一出口。

修复：保持浏览器指纹，刷新时重新读取当前代理；网页异常日志仅记匿名账号、异常类型与 curl 错误码。手动/周期检测和导入准入新增真实 Chat HTML 探测，核实登录、账号身份、AT 有效期及必要的 Classic 路由。网页失败或未知不再被 API 成功掩盖；手动/周期检查撤销旧健康状态，网络不可达记 degraded，明确网页拒绝记 unhealthy，保留重检恢复路径。状态写入核对凭据版本，避免旧检测覆盖新凭据。共享配置及额度耗尽不作为账号不健康判据。

本地：225 项定向回归通过，包含导入并行/恢复、健康状态、网页轮换、代理修复后的预热、登录页/身份不符/挑战/网络失败/Classic 页面场景。命令：`.venv/bin/python -m pytest tests/test_pool_health_tasks.py tests/test_fleet_health_dimensions.py tests/test_import_qualification.py tests/test_frontend_sync.py tests/test_frontend_prewarm.py tests/test_fleet_health_probe.py tests/test_fleet_health_recovery.py tests/acceptance/chatshare/test_tc_003_qualification.py tests/acceptance/chatshare/test_tc_007_frontend_rotation.py -q -o addopts=''`。

发布：从不可变 tag archive 构建到 `/opt/chat-mirror/releases/v1.8.8-beta80`，复用既有 env/data/Compose；发布前在线备份 SQLite 并检查完整性，保留 beta79 镜像，只回退应用而不覆盖新增业务数据。运行镜像 `f348045377ac`，源码指纹 `2deea1b8dc0a`，stamp `20260928T112044Z-2deea1b8dc0a`；回退镜像 `chat-mirror:rollback-20260928T112044Z`。版本、源码、healthy/signin200均通过；数据库完整性ok，账号32/代理18/订单20/权益4/席位4。

生产验收：问题账号经正在运行的后台检测接口 passed，持久 service 维明确记录 `website: ok`。原用户原 Free 绑定未改，连续两次入口HTTP200并含完整bootstrap，2.71s/0.50s。后台有头浏览器固定 A/B Free 输入框就绪7.49s/7.76s；首次扩展矩阵的 A Plus 也通过9.24s。Pro等待输入框120s超时，原因是A/B既有Pro测试绑定本身不健康：部署前备份与当前均为unhealthy、credential_version6945、相同last_health_check；不属于本次Free修复，不声称Pro验收通过。本轮未发送新聊天消息或声称完成全功能/隔离重验。部署后抽查0 Traceback、0 website session unavailable、0 frontend transport failed。证据在ignored `work/free-web-health/`及本轮工具输出，任务浏览器已关闭。

---

# 2026-09-26 手机网络公开资源压缩优化

状态：LIVE。用户已明确批准将两笔优化提交合入 main、Push 并部署。应用候选 `1237aa4`（性能证据 `018491d`），本次不可变发布 tag `v1.8.8-beta77`；发布 SHA `563df60`。沿用 PUBLIC_PERSONAL 环境；无 schema、账号路由、用户权益、代理、DNS 或布局变更。主 Agent 独自完成。

范围：仅 public JS/CSS/SVG/WASM 增加 Brotli/gzip 协商及 32MiB/1024 项内存编码缓存；保留原磁盘缓存。私有 HTML/API/SSE/下载不进入公共编码缓存。新增 brotli==1.2.0。同步 version.txt 到发布版本，避免旧版本号误导运维。

本地证据：146 项 Python 回归、12 项后台有头浏览器回归通过；100 个同资源配对手机样本通过，聊天 p75 下降12–14%，主站44%左右；未达减半目标。固定 A/B 三档真实回复、历史、隔离、换号19项通过（候选静态编码适配器，不能替代发布后真实编码验收）。详见 perf/报告.md，原始证据在隔离树 perf/artifacts/。

发布前已核实生产确实为 beta76：镜像 f3f62ec9e72c、Compose 工作目录 /opt/chat-mirror/releases/v1.8.8-beta76；version.txt 遗留 beta74，不代表生产代码回退。新目录 /opt/chat-mirror/releases/v1.8.8-beta77 从 tag archive 构建，沿用共享 env/data 和 Compose project v188-beta51。四库 SQLite 在线备份、完整性检查并保留旧应用镜像；只回退应用，不覆盖新增数据。配置 secret 沿用现有服务器文件，不提交 Git。

已部署：镜像 `45df16e373d8a3303ec36e43f6185b8ffa1b116fbcf903f86304ba84a2422c74`，源码指纹 `bf8888d39f4c`，stamp `20260926T083434Z-bf8888d39f4c`；回退镜像 `chat-mirror:rollback-20260926T083435Z`。健康、signin200及源码一致性通过；四库备份完整，账号32/代理18/订单20/权益4/正式席位4保持。部署初检路由不变；测试期间1个账号因既有健康检测触发probe_failover自动切换代理，最终healthy，未手动回改；本轮调度代码无差异。11项公网静态资源33个编码响应全部通过，主站50,353字节→13,450字节。默认后台有头浏览器完成固定A/B三档六条回复、历史恢复、双向隔离、同浏览器换号和退出共19项全部通过。生产手机冷缓存50/50、热缓存补查10/10达到可用终点；冷p75：首页1.904s、Dashboard2.092s、Free27.480s、Plus37.177s、Pro38.036s。尚未达到减半目标，热缓存少量样本只报范围。1次Chrome ERR_CERT_VERIFIER_CHANGED导致动态模块请求失败，原样本保留；同资源三种编码复取均200且内容一致。共享禁止接口403仍在，不声称零页面错误。自发布以来0 Traceback/0 HTTP500，最终库完整、服务healthy，任务浏览器/helper已关闭。证据见perf/报告.md及perf/bench/production-*.json，原始记录ignored perf/artifacts/release/。

上线验收：运行镜像/源码指纹/版本一致、healthy/signin200、数据库完整性与绑定保持、日志；公网实际 br/gzip/identity、Vary 与解码一致性；固定 A/B 三档默认真实浏览器19项；手机冷上下文限速测速。保留所有失败，不将受控回放收益冒称公网收益。测试结束关闭任务浏览器，保留用户浏览器。

---

# 2026-09-26 试用历史续聊：最终上线

状态：LIVE。方案B已实现、Commit、Push并部署；当前生产不可变tag `v1.8.8-beta76` → `e08146f`，功能主体 `422c9b1`。主Agent独自完成。发布后Plus/Pro双账号真实续聊、新建及隔离通过，公告已发布并在固定A/B账号验证正文可见、导航红点可见。

行为：正式权益有效时，侧栏合并本人试用历史并标注【试用】；旧会话仍用原福利账号/原档位/原共享额度，新对话用当前正式账号。不复制官方正文，不改原owner，不增加席位。Pro可继续Plus历史，Plus不能继续Pro历史；旧号不可用时提示改用新对话。文件/研究控制/Socket保留源账号，根授权每次复核；福利续聊不挤占正式席位的研究额度。

验证：完整回归5184 passed；最终连续性增量91 passed及研究绑定边界11 passed；公共CDN修复236 passed。基线RED 4 failed，CDN问题RED 1 failed/1 passed。本地合成upstream后台有头浏览器4组通过；生产Plus/Pro×A/B共8条真实回复、旧历史刷新、双向拒绝、独立标签与返回新对话全部通过（26项检查）。数据库确认四组旧owner保持、旧/新实际账号不同，八条usage均success。1440/390真实截图检查通过。生产使用固定无席位test授权，真实订单转正由隔离库测试，未造生产付款。

补充回归：48个网站页面（A/B×8页×1440/390/320）通过；Free两条真实回复、历史刷新、双向隔离、同浏览器换号和退出通过。Free首轮因本机ERR_NETWORK_CHANGED/ERR_INTERNET_DISCONNECTED中断，连接恢复后只补跑Free通过，原失败记录保留。没有把本轮证明扩称所有研究、文件类型、生图和真实支付逐项生产重跑；这些源账号路由及授权边界由相关领域/HTTP回归覆盖。

发现并修复：beta75首轮CSS/JS持续502，定位为匿名公共CDN请求继承旧环境故障代理且指纹缓存1小时。服务器同一CSS直连200/1,852,021 bytes，多个代理也可用。beta76公共CDN直连，仍保持账号及connector代理绑定；上线后同一镜像CSS返回200，三档真实页面与聊天通过。页面切换产生的ClientDisconnect、共享禁用接口403不冒称零错误；最终健康核对无Traceback/HTTP500，既有偶发流式空白不以本轮成功宣称彻底消除。

发布身份：运行目录 `/opt/chat-mirror/releases/v1.8.8-beta76`，镜像 `sha256:f3f62ec9e72c477b222050f866957bfbb1199cb2bf3c86ccf7f2e0fff7e02872`，源码指纹 `c3072077280b`，stamp `20260926T040731Z-c3072077280b`。独立verify确认镜像/源码一致、healthy、signin200；SQLite integrity_check=ok，32账号/18代理/20订单/4权益/4正式席位及账号proxy_url/proxy_name/group_name绑定保持。无schema迁移、账号迁移或权益修改。beta75/beta76发布前四库在线备份分别在同版本 `/var/lib/chat-mirror-deploy/backups/`；beta76回退镜像 `chat-mirror:rollback-20260926T040732Z`。只回退应用，不用旧库覆盖新写入。

公告：[试用对话可以接着聊：开通套餐后，历史记录保留入口](https://chatshare.tv/announcements/fed4c01e87c342d5876e0b9c318c28af)，通过管理员后台保存、发布；无置顶，沿用时间流及未读红点。明确新旧账号差别、Pro/Plus边界、需有效正式权益及原账号失效/记录删除的限制。

证据：ignored `work/history-continuity/` 下 full-suite.log、final-targeted.log、red-baseline.log、cdn-red.log、cdn-green.log、browser/、live-beta76/、routing-audit.json、free-regression/、free-retry/、announcement-result.json、runtime-final.json及deploy-beta76.log。浏览器全程后台有头；任务浏览器和本地fixture已关闭，临时RED worktree已移除；无关MARKETING_PLAN.md/output保留。最后文档提交只补验收事实，不移动应用tag或重复部署。

---

## beta75 生产首轮与 beta76 修复

beta75/422c9b1 已部署，镜像 2f949bb85726，指纹8475e56b7c60、healthy/signin200、数据库完整；32账号/18代理/20订单/4权益/4席位保持，账号路由不变。生产首轮浏览器在静态 CSS/JS 加载失败处停止，未进入续聊验收，尚未发布公告。

证据定位：公共CDN仍继承匿名指纹缓存的旧环境代理；两个节点connection error、一个timeout，缓存有效期1小时。服务器同一CSS直连返回200/1,852,021 bytes，多个其他代理也返回200。beta76将匿名公共CDN资源直连，账号和connector请求保留现有代理绑定。RED静态请求错误选代理1 failed/connector边界1 passed；修复后定向回归见证据目录。不新增配置、重试或账号调度规则。

beta76从新不可变tag发布，复用同一备份/verify方式；检查当前beta75，保留beta75回退镜像。再次验证真实两档续聊与新建，之后才能发布公告。无 schema/数据修复。

# 2026-09-26 试用历史续聊（方案 B）

状态：DEPLOYMENT_READY。用户明确批准实现、Push、部署及发布公告；本轮主 Agent 独自完成。候选 v1.8.8-beta75，基于 main ae5edae；tag 创建后记录精确 SHA。沿用现有 PUBLIC_PERSONAL 环境，不改变账号绑定、代理、价格、支付或数据库 schema。

验收：隔离库完成真实订单激活后的旧会话授权、归属、过期撤销、跨档边界、并发标签及原账号用途保护；基线 RED 4 failed，完整回归 5184 passed，最终增量定向91 passed。后台有头浏览器验证试用→付费→旧会话发送/文件源账号、新旧并存、A/B隔离及1440/390提示。合成 upstream 的本地浏览器证据不冒称真实官网验收，生产用固定A/B无席位测试授权补证。

发布：git archive 不可变 v1.8.8-beta75，运行目录 /opt/chat-mirror/releases/v1.8.8-beta75，Compose project v188-beta51，共享 env/data。检查当前 beta74 后用 SQLite backup API 备份所有库并完整性检查；沿用现有配置。保留 beta74 镜像/目录，仅回退应用，不以旧库覆盖新增数据。无 schema 迁移，新增 socket 索引使用既有 meta。

生产验收：核对源码指纹、镜像、healthy/signin200、库完整性、关键资源计数及日志；固定 A/B 的 Plus/Pro 真实旧会话续聊、刷新、历史隔离、新建对话回正式，以及三档普通入口回归。验证后发布公告并检查用户可见及未读提示。证据保存在 ignored work/history-continuity/。不保证官方已删除记录、原账号失效时仍可读；旧对话不自动获得新套餐的档位、容量或独享资源。

# 2026-09-25 代理可视化工作台

状态：LIVE。当前生产 `v1.8.8-beta74` → `c24dca9`，已 Commit、Push、部署。代理工作台验收完成；固定A/B三档聊天回归及首轮失败边界见下文。

交付：全池概览与账号绑定分布、6维筛选、卡片/表格及分页、节点/号池双向关联、混合导入和凭据更新识别、真实检测准入、持久任务与7天检测历史、所选账号迁移预览、删除恢复、旧订阅及导出工具保留。敏感连接串在默认列表、错误与普通导出中脱敏。

发布过程中发现并修复：beta73启动时，旧调度缓存中的轮换凭据和首选出口使此前删除的5个节点回流，32个真实账号中1个绑定发生变化。已恢复该账号原绑定并移除5个无绑定旧节点；beta74会清理失效缓存，管理员明确迁移后更新首选出口，防止自动撤销迁移。最终18个节点、32个账号，真实账号路由与beta72备份完全一致，订单/权益/席位仍20/4/4。

验证：最终全仓 `pytest tests -q -o addopts='' --tb=short` 5174项通过（309.73秒）；本地后台有头浏览器8组操作流及20/100/500规模通过。生产管理员后台真实节点检测成功、任务刷新可回查；1440/390截图检查通过，无JS错误或横向溢出。额外实际重启容器后，完成任务仍为done、历史可读、18节点且旧节点未回流，数据库完整性ok，未见Traceback或首选回流事件。

发布身份：`/opt/chat-mirror/releases/v1.8.8-beta74`，Compose project `v188-beta51`，stamp `20260925T083838Z-b14d931aa1b0`，源码指纹 `b14d931aa1b0`，运行镜像与源码核对一致、healthy、signin HTTP 200。发布前SQLite备份位于 `/var/lib/chat-mirror-deploy/backups/v1.8.8-beta74/`，保留beta73应用回退镜像 `chat-mirror:rollback-20260925T083838Z`；回退只换应用，不覆盖线上数据库写入。

证据：ignored `work/proxy-workspace/{final-suite.log,restart-regression.log,runtime-beta74.json,restart-live.json}`、`browser/`、`scale/`、`live/`；三档用户回归 `work/e2e/beta74-proxies/`。历史从新版开始积累，不补造；网络探测通过不等于账号聊天健康。单进程任务执行，重启中断任务可重试未完成项。生产未执行破坏性导入/迁移/删除验收，这些边界在隔离库验证；上述旧缓存回流恢复另有脱敏操作记录。未把代理工作台验收描述为研究、生图、上传或真实付款的全功能验收。

用户侧首轮：48个页面及Plus双账号回复/刷新/历史/隔离通过；Pro A生成HTTP200但页面空白，180秒超时。会话详情HTTP200且包含完整校验词，未证明流式页面为何未显示。beta65已有同类记录，本轮不声称已修复；失败现场保留。带抓流定向复验Pro/Free两账号4条真实回复、刷新、历史、双向隔离及同浏览器换号通过（work/e2e/beta74-proxies-retry/results.json）；该复验改变了浏览器观测条件，不能证明偶发空白已消失。

最终收尾：Plus同浏览器换号补验通过（work/e2e/beta74-proxies-switch/results.json）。三档共6条真实回复、刷新/历史与双向隔离分别通过，48用户页面通过；不是整轮零失败。验收结束后healthy，数据库完整性ok，节点18/账号32/订单20/权益4/席位4，账号路由与beta72一致；最近10分钟0 traceback、0 HTTP500、0 preferred_recovered。测试浏览器已关闭；最终文档及任务断言修正单独提交，不移动应用tag或重复部署。

## beta73基础版本与验收准备

历史准备记录（最终发布状态见上文）。用户批准方案并明确要求 Commit、Push、部署与生产端到端验证。本次从 beta72 升级到不可变 tag v1.8.8-beta73。应用功能提交 fe9a74e，最终发布SHA以tag解析值为准。

本地证据：全仓5171项通过（tests，305.71s），随后最后准入/迁移增量174项通过；恢复快照相关226项通过。后台有头浏览器8组核心与扩展流程通过，1440/390截图人工检查通过；20/100/500规模首次渲染82/176/1563ms，默认20条分页，筛选改变清空选择。首次旧模板断言改为显式legacy回归；首次恢复凭证状态不一致失败已修复并回归。原始证据 ignored work/proxy-workspace/ 与本轮测试日志，生产证据待补。

范围：代理概览、六维筛选、双视图分页、节点/账号双向查询、导入检测、持久任务与7天观察历史、密码更新识别、限定手动迁移、受控删除恢复。运行分配遵守新节点探测准入；同步代理配置不会顺带补分配其他账号。修复恢复凭证生成前后首次代理分配改变快照的问题。

风险与隔离：涉及调度和增量SQLite表，先通过合成隔离库的领域/HTTP/后台有头浏览器验收。无生产账号或凭据导入，不改变套餐、支付、DNS或用户权益。历史表只有脱敏探测字段；恢复配置仍只在原受控DB里。任务执行以当前单进程部署为边界。

发布路径：/opt/chat-mirror/releases/v1.8.8-beta73，Compose project v188-beta51，沿用共享环境与数据。发布前确认正在运行 beta72，SQLite在线备份到 /var/lib/chat-mirror-deploy/backups/v1.8.8-beta73 并检查完整性；git archive 不含 ignored work/output/ 与凭据。deploy/remote-deploy.sh build 后执行独立verify及源码/镜像身份核对。

回退：保留beta72镜像与运行目录；仅回退应用，不覆盖发布期间数据库写入。新观察表可被旧版忽略。若已导入待测新节点，回退前须暂停其新增分配，避免旧版忽略新的准入标记。

生产验收：后台实际代理列表、健康/绑定图、筛选/双视图/详情、实际节点检测任务及刷新回查、1440/390截图；固定A/B三档回复/历史/双向隔离/换号。删除/恢复/迁移边界只在隔离库测。任务浏览器完成后全部关闭。

# 2026-09-24 号池健康检测与后台任务

状态：LIVE。最终v1.8.8-beta72 → 2d5d10a已Push、部署并完成生产浏览器验收；包含beta71/bd0e2b6主体修复及任务历史完成状态同步。用户明确批准暂停共享配置核实，修复后Push并部署。主体版本v1.8.8-beta71，基于beta70/e941890；PUBLIC_PERSONAL，沿用现有Compose项目v188-beta51、共享env/data，不改schema/DNS/代理节点/用户权益。

行为：导入、手动和周期健康检查只验证凭据/身份/订阅与聊天服务，停止自动Memory读写，移除正式、试用、Free和已有访问的Memory证明门槛；旧共享错误不进入健康筛选。单号检测复用持久后台任务，保留旧SSE接口兼容；页面可关闭/刷新/重连，重复点击附着同一任务。等待与检测总限75秒，每出口18秒；修复绑定出口受阻使诊断未尝试其他节点即失败的问题，错误脱敏分类。保留账号鉴权、会话隔离、订单/席位和人工停用边界。Pro Lite继续显示未配置对应销售档位，不当作健康故障。

验证：首轮全仓5099通过/62失败，按已批准的新政策更新旧Memory准入断言、修正既有商店旧标题断言后，全仓5155通过（304.60秒）。追加测试与最后修正169项通过，见final-targeted.txt。后台有头浏览器验证单号提交→关窗→刷新→任务历史读回、查询断网→重连、桌面/390px无溢出和JS错误；未打开前台。证据ignored work/pool-health-analysis/，测试不向官方发送聊天或研究。

发布：不可变tag导出到新release目录，备份现有SQLite并核验完整性，保留beta70应用镜像；回退只回退应用、不恢复旧库覆盖用户数据。部署后必须验证版本/镜像源码指纹/健康、真实后台Pro Lite检测结果与刷新持久性、日志和桌面/手机页面。

beta71生产证据：镜像sha256:a0386cebb5bf，stamp 20260924T145415Z-52b4806c1359，版本/指纹/健康通过。真实目标Pro Lite检测首出口network_error，第二出口ok，任务结果passed；刷新后持久读取、桌面和手机无溢出/JS错误。首轮脚本未等搜索更新误点旧列表第一行，获得真实credential_reauthentication_required终态，随后因任务已快速完成、active指针已清而等待超时；修正为稳定账号ID及显式任务历史后通过。未把脚本错误冒充产品故障。截图发现任务历史下拉状态未随完成更新，beta72补同步刷新；应用回退点为beta71，仍不回滚数据库。

beta72最终证据：镜像sha256:7eca189073a1，stamp 20260924T150407Z-9d3ff71849bf，独立verify确认运行源码/镜像一致、healthy、signin200。目标Pro Lite再次真实检测passed/ok，刷新后读取已完成任务，历史下拉与进度都为1/1已完成。生产1440/390截图检查通过，无JS错误或横向溢出。历史同步补丁131项相关回归通过；后台有头浏览器故障重连与任务恢复再验通过。任务浏览器与本地fixture服务均已关闭；用户原有浏览器不动。原始截图/日志保留在ignored work/pool-health-analysis/。

# 2026-09-24 Free裸页与错误域名入口

状态：LIVE。`v1.8.8-beta70` → `942c57a` 已Push并部署，用户授权修复并直接部署。基于beta69，保留下载、中文SSR与内容更新。无数据库、用户权益、号池绑定、DNS或代理配置变更，回退保留beta69应用镜像及现有数据库。

证据：受影响用户active且Free绑定、两次完整授权成功，无会话使用。其Firefox请求在20:49/20:50两轮中4个核心样式均为nginx 200/0字节；同UA重放现返回正确text/css及1,851,320字节主CSS。尚无该用户客户端网络错误或扩展信息，不能把0字节断定为某一种浏览器缓存或网络根因。20:54镜像根页503后，错误页相对Dashboard链接使官网Dashboard/登录页在Free域名渲染；之后相对/chat/enter/free和trial触发403，可由源码与连续日志确认。

变更：镜像域名的官网页面GET/HEAD规范跳转主站，非GET不转发密码/表单；配置内镜像的/chat/enter入口只重启主站正常授权，不携带查询或绕过权限，恶意来源仍拒绝。核心root CSS全部未生效时，仅一次重新请求同源公开样式，用固定恢复参数绕过浏览器空缓存，并复用服务端公开磁盘缓存；不刷新会话或草稿，仍失败则明确提供重载/返回Dashboard。正常样式不额外请求。只放行固定恢复参数进入公开资源缓存，其他查询仍旁路。

验证：入口域名17条RED→GREEN；111项入口/Free/公开缓存/URL回归，44项UI策略/共享功能/准备状态回归通过。后台有头故障测试先RED后GREEN，覆盖空CSS恢复、正常无重试、持续空CSS仅重试一次、有操作出口和草稿保留；共156项。私密证据ignored `work/free-entry-incident/`。发布后固定A受控空CSS故障恢复（拦截3次原核心CSS，2次恢复请求），截图确认正常布局；固定B正常Free无恢复请求、真实发送并收到校验回复。A/B均验证子域Dashboard跳回主站、子域/chat/enter/free重新完成正常授权。未模拟登录受影响用户，也未改其权益或挂载。

生产证据：镜像 `sha256:a01428fe7d26`，stamp `20260924T132054Z-bcded1f5172b`，独立verify确认运行源码/镜像一致且healthy，日志无traceback或chat-entry内部错误。`live/results.json`通过，后台有头截图已检查；任务Chrome及helper全部退出。用户原始Firefox零字节传输原因仍待其客户端反馈，本次验证的是服务端路由根因修复和同类样式失效的受限恢复，不冒称已复现该用户的网络/扩展环境。

# 2026-09-24 购买说明与真实研究教程

状态：LIVE；`v1.8.8-beta69` → `3d184d0` 已Push并部署，基于最新main与线上beta68 `6a8dcc7`。沿用本轮SEO内容完善与发布授权。只完善现有公开页面：套餐选择、拼车/独享比较、短期试用、研究实际操作与计次案例、下载与故障提示；增加裁切后的自有研究进度截图，沿用网站哈希资源缓存。不新增套餐、不修改支付、额度算法、账号、DNS或数据库。

事实核对：产品规则及源码、固定测试原始余额事件、OpenAI官方说明。截图只保留研究进度；个人及上游身份、侧栏、网络日志不公开。算法案例明确为假设，实测账号余额不作为售卖次数承诺。内容目标与素材来源见docs/SEARCH_OPERATIONS.md。

验证：public_search_pages/search_indexing/catalog_pages/website_navigation共49项通过。后台有头本地浏览器原九页×三宽加结算跳登录28项通过，内容四页×1440/390/320共12项通过，另验目录、跨页锚点、Pro购买保留商品、图片解码/缓存/错误版本404；无JS错误或横向溢出。桌面套餐与手机教程截图已人工检查。无真实付款、新研究或用户数据写入，不把内容验收当成重新验证所有研究下载格式。任务Chrome已关闭。证据ignored work/seo/content-*。

发布：不可变tag导出，沿用现有Compose v188-beta51及共享env/data；先备份四库、保留beta68应用回退镜像，不恢复旧库覆盖数据。部署后核对身份/健康/日志、公开抓取边界及相同内容浏览器流程。风险低；不触碰转发层。

生产证据：运行beta69，镜像 `sha256:e85cb946dd5d`，stamp `20260924T123345Z-9be774570ce3`。四库在线备份及完整性检查通过，独立verify确认healthy、signin200、源码/镜像一致。公网抓取21项通过；线上四内容页×三宽12项及目录、教程→Pro选购→登录保留商品、图片解码与immutable缓存/错误版本404通过，无JS错误或横向溢出。线上手机截图已检查，近期日志0 traceback／0 ERROR。任务浏览器profile bug0hq及helper已退出，本地SEO服务已停止；其他Session浏览器保留。证据content-prod.json、content-production-probe.log、content-verify.log与content-prod截图。没有承诺搜索排名提高或所有页面已收录。

# 2026-09-24 生成文件下载与中文首屏

状态：LIVE。修复 `6a8dcc7` 已Push并以不可变版本 `v1.8.8-beta68` 部署；随后内容任务发布 `v1.8.8-beta69`（`3d184d0`），完整包含此修复，三档验收在最新beta69通过。用户已明确授权修复后直接部署。此次为两处共用链路的定向修复，无schema、DNS、账号权限或正式用户数据变更；沿用共享env/data与Compose project `v188-beta51`，保留beta67应用镜像作为回退点，不回滚数据库。

根因与证据：固定测试A在Plus真实生成CSV，下载元数据200但地址被改成http，浏览器fetch失败；仅恢复https后同一文件200且内容为 `name,value\nmirror,42\n`。原因是有ChatAccess时忽略反代TLS协议头。改为使用既有request_scheme统一处理。中文实测同一账号默认上游SSR为en-US且含New chat，中文请求头及oai-locale cookie使上游SSR直接为zh-CN且含新聊天；现在取页前设定语言，Classic回退与缓存同样覆盖，不翻译用户内容。

验证：下载三档回归先RED后GREEN；SSR语言两条冷/热缓存及Classic回退回归先RED后GREEN。259项下载、上传、URL、前端缓存、身份脱敏与凭据轮换回归通过。私密探针证据在ignored `work/download-locale/`，不提交signed URL或真实HTML。发布后固定A在Plus、Pro、Free各自真实生成CSV，通过官方文件预览的下载按钮保存21字节文件，校验内容为两行目标数据；三档刷新后再次下载字节一致。三档直接读取服务器HTML确认bootstrap为zh-CN、可见SSR不含New chat/Search chats等英文首屏标签。固定B在三档请求A的测试文件会话均404。

生产证据：beta68镜像 `sha256:e8e8935f5b2e`、stamp `20260924T122937Z-3668cc77032f`。收尾发现并行内容任务已发布beta69，核对其包含修复并快进本地main，不覆盖新版本；独立verify仍healthy、源码与运行镜像一致，公网signin200。测试浏览器均后台有头并在finally关闭。

验收边界：实测文件格式为CSV，不宣称穷举所有文件格式。首轮探针误把打开CSV预览当成下载，已改为完整预览→下载操作；一次导航ERR_NETWORK_CHANGED后重新进入通过；Pro默认High首轮生成240秒超时，选择Instant后真实生成及下载通过，不将生成耗时与已修复的HTTP下载地址混为一谈。验收期间观察到静态资源回源ProxyError与例行代理探测告警，最后日志检查无traceback、无下载端点上游错误，不宣称所有代理均稳定。证据：`live/results.json`（Plus各项成功，随后切档网络中断）、`live-pro-free-retry/results.json`（Pro/Free完整成功）、`isolation-plus/results.json`、`verify-latest.log`，均位于上述ignored目录。

# 2026-09-24 聊天入口取消后的恢复

状态：LIVE（已复现的按钮卡死修复）；`v1.8.8-beta67` → `dbb0cf8` 已Push并部署，继承beta66的额度与SEO改动。用户报告一小时Plus入口不可进入，要求排查修复。只读核对显示用户active、未付费未领活动、时间窗有效且候选福利账号通过准入；入口返回303但该用户没有Plus聊天会话，现有日志不能确定客户端没有完成跳转的原因。其最近设备为Firefox，此前有QQ内置浏览器；不将浏览器类型直接当根因。固定A的同一授权链连续3次正常进入。

已复现并修复的系统问题：原按钮在原生文档导航被取消后永久aria-busy，再点被拦截。后台有头浏览器将首次导航取消，原版20秒超时；修复后15秒恢复原按钮、提示手动重试，第二次点击成功进入。没有后台自动重试，不取消正常导航，不改变授权、试用起算或Cookie边界。50项导航／入口／时间窗／试用会话回归通过，独立有头回归通过。原始用户数据和日志只保存在ignored work/trial-entry-incident。

发布：不可变beta67，沿用共享env/data和Compose项目，无schema、代理或DNS修改；保留beta66镜像供回退。部署后固定A验证真实站点取消→恢复→重试→Plus进入与退出，并核对运行身份和健康。本次只能证明卡死恢复修复，用户最初的跨域跳转失败原因尚待错误页面信息，不能声称完全定位。

发布后证据：镜像 `sha256:8b7ac2c93c7e`，stamp `20260924T100059Z-8f988c93aa66`，源码指纹一致且healthy。有头后台固定A验证真实站点首次导航取消、15秒按钮恢复、人工重试完成四跳授权、再次进入及退出；另一次冷浏览器确认Plus输入框和composer-ready。使用测试授权，不冒称替真实受影响用户验证其Firefox／QQ网络环境。近期0 traceback／0 entry-error／0 ERROR，61条既有WARNING。

用户恢复：重新检查没有请求记录、没有试用聊天会话、没有付款或活动替代权益，且时间窗仍与排查快照相同后，仅将其原一小时窗口恢复为未开始；下次点击起算完整3600秒。未重置其他用户，没有增加正式席位，integrity_check=ok。原值在服务器受限support-repairs文件保存，独立审计动作trial.entry_failed_reset成功。原始证据在ignored work/trial-entry-incident，任务浏览器已退出。

尚未解决的事实边界：没有用户失败页面截图／错误原文，尚不能确定最初的跨域跳转为何没有完成。服务端资格与分配已排除，客户端取消／网络／浏览器拦截尚不能进一步区分。本次修复了可稳定复现的不可重试状态，不把这一修复冒充原始跳转根因。

# 2026-09-24 功能额度测量与车位分配

状态：LIVE。额度应用发布于不可变 `v1.8.8-beta65` → `b31a29d`，已Push；应用镜像 `sha256:271b37ddaf12`，stamp `20260924T080105Z-0cb0983d0024`。部署目录 `/opt/chat-mirror/releases/v1.8.8-beta65`，沿用Compose project `v188-beta51`、共享env/data，保留并合入其他Session的SEO更新。已沿用用户完整实现、Push、部署和部署后验证授权，不改DNS、SMTP、正式订单时长或席位。随后并行SEO任务发布beta66（1593964），完整保留额度实现，仅增加百度验证路径；当前生产beta66也已独立核验源码、镜像与healthy，stamp `20260924T082528Z-7cd86445b838`。

范围：深度研究真实余额、固定N车位与余数轮转、原子预留、任务开始／停止／完成结算、外部差额缩减、换号个人上限、凭据身份别名，以及Dashboard／镜像／后台展示和结算预览。生图、上传只有观测；模型和语音未取得精确分配证据，不承诺已支持。正式研究额度耗尽不影响普通Chat、不污染账号健康。

迁移与回退：新增额度表为加法迁移；生产四库备份位于 `/var/lib/chat-mirror-deploy/backups/v1.8.8-beta64`，完整性均ok。主库副本迁移保留52张原表4,255行原字段数据，重复初始化通过。回退应用需保留现有数据库，不能用旧备份抹掉发布后的用户数据；回退旧版会暂时取消额度准入，需明确这一运营影响。

实现证据：真实Plus研究完成25→24、Pro完成250→249、Pro开始后停止249→248。停止证据来自同一工具任务的started_at与user_stopped；有开始证据便扣次，取消不发成功奖励。真实实验使用无正式席位的固定测试授权，不冒充正式车位研究E2E；正式席位准入、最后一次并发、重放、停止扣额和重启恢复由两档本地HTTP及领域回归验证。周期切换通过可控时间重放，未等待30天。

本地验证：合并SEO版本全仓5,107通过／1个旧请求夹具失败，补齐headers与public_guest后相关112项通过；后续身份59项、边界58项、结算18项、UI／公告8项通过。后台有头浏览器覆盖个人余额／同步／CSRF／A-B隔离、结算时间范围、后台筛选／车位／同步和1440／390／320布局。真实镜像候选脚本验证0次研究入口禁用及草稿保留；本地浏览器验证恢复余额后还原控件属性。

发布中修复：beta64已部署但未达到LIVE。上游同步连接超时暴露新增Logger调用与单参数接口不兼容；beta65修复两处日志并补失败账号不阻断后续扫描回归，39项通过。管理员脚本改为读取实际DOM及HTTP响应，不假定不存在的JSON字段。beta65独立verify确认healthy、stamp、源码与运行镜像一致；容器本地无Host请求403符合既有边界，公网signin另验200。后台两档真实额度同步通过；数据库orders20／entitlements4／seats4，正式五人车Plus周期25、Pro周期248。

浏览器过程：首轮Plus HTTP200但回复区域空白，保留截图和失败记录；抓流复验两账号真实回复／刷新／历史及双向隔离通过，不能据重跑通过声称偶发空白根因已修。旧脚本退出强等signin与新公开首页不兼容，已改为退出后访问Dashboard验证失效。无抓流Plus／Pro四条真实回复、刷新历史和双向隔离通过；Free首轮历史读取30秒超时，定向复验两条真实回复、历史和双向隔离通过。两账号48项站内页面检查通过，含1440／390／320宽、无JS错误与横向溢出；退出后受保护Dashboard拒绝访问通过。三档同浏览器换号通过；Plus／Pro换号首轮在并行发布时间段进入Plus超时，稳定后的beta66复验通过，不未经证明将超时归因于发布。beta66后台16页×桌面／手机32项通过。原始凭据、HTML、数据库、流与截图只在ignored `work/quota-discovery/` 和 `work/e2e/`。

最终证据索引：`work/e2e/beta65-final/results.json`中的Plus／Pro真实回复与隔离（该整轮因Free历史超时未全通过）；`work/e2e/beta65-free/results.json`全部通过；`work/e2e/beta66-switch/results.json`两档换号通过；`work/e2e/beta65-pages/results.json`48页通过；`work/quota-discovery/admin66/results.json`32页通过；`beta65-quota/results.json`两档真实同步通过；`verify66-final.log`身份通过；`final-health.json`完整性ok且正式orders20／entitlements4／seats4。最近运行日志核对0 traceback／0 ERROR／6 WARNING；之前窗口4条ERROR是代理节点降级撤离告警，不声称上游链路无波动。偶发空白及网络超时保留为已观察但未定位事项，重跑通过不等于根因已修。应用tag之后仅验收工具和文档更新，不重复部署。

# 2026-09-24 百度站点验证

状态：LIVE；`v1.8.8-beta66` → `1593964` 已Push并部署。继承 main `b31a29d` 与线上 beta65 的全部额度改动；仅新增百度指定 HTML 验证路径，限定官网 GET/HEAD，镜像域名404、其他方法405，不进 sitemap，无业务数据或配置变更。沿用本轮 SEO、站长接入及发布授权。

验证：`PYTHON_DOTENV_DISABLED=1 /Users/Zhuanz/chat-mirror/.venv/bin/python -m pytest tests/test_search_indexing.py tests/test_public_search_pages.py -q -o addopts=''`，18项通过。风险为低：新增32字节公开所有权证明。发布前四库备份，从不可变tag导出，保留beta65应用镜像；如需回退只回退应用，不覆盖数据库。部署后检查版本、健康、日志、精确文件、原有公开/私有抓取边界，并在百度实际完成验证。

发布后证据：运行目录beta66，镜像 `sha256:d565feb1f812`，stamp `20260924T082528Z-7cd86445b838`；独立verify确认healthy、signin200、运行镜像/源码指纹一致。四库发布前在线备份与完整性检查通过。公网21项抓取边界检查通过；验证文件本地及业务服务器两条网络路径均200且字节精确；近期日志0 traceback、0 ERROR。百度实际文件验证成功；Bing sitemap Success并发现9页；Google sitemap报告仍为无法抓取（实际抓取成功）。百度手动提交等待人机验证，未声称已收录。此次不改业务数据，未重跑付款或聊天；证据在ignored `work/seo/baidu-deploy.log`、`baidu-production-probe.log`。

# 2026-09-24 公开产品页面与搜索收录

状态：LIVE；`v1.8.8-beta63` → `9aa1345` 已 Push 并部署。用户已授权推进公开页面、收录基础、Push 与部署。SEO 在独立工作树实现，不包含主任务未提交的额度改动。基于远端 main `026f3cf`，当前生产 beta62；低风险公开内容及匿名目录开放，无 schema、支付、权益、代理、DNS 或凭据变更。

实现：九个服务器渲染的公开页面；真实套餐价格匿名可看，结算仍需登录，撤销会话继续拦截。固定 canonical、独立标题/描述、OG、WebSite/BreadcrumbList、普通站内链接；robots/sitemap 开放，私有及镜像面继续 noindex。HTML 保持私有不共享缓存，既有静态资源缓存不变。

本地证明：定向69项通过，扩展223通过/1失败；唯一失败为旧 status 样式测试禁止 border-radius，已在未改动 main 的归档副本上复现，现有公告红点与旧直角断言冲突。本轮不改该既有样式。后台有头浏览器九页×三视口与选购登录共28项通过、零 pageerror；桌面和手机截图已人工检查。证据在 ignored `work/seo/`。

发布：从不可变 tag 导出至 `/opt/chat-mirror/releases/v1.8.8-beta63`，沿用 `v188-beta51` 和既有 env/data；部署前四库在线备份与 integrity_check，保留 beta62 镜像及目录；不触碰订单/席位。发布后验证运行身份、源码指纹、健康、日志、公开抓取和选套餐→登录路径。SEO 不需要真实付款或发送聊天。回退应用使用已保留镜像，不恢复覆盖生产数据库。

站长平台：Google 登录待所有者完成，Google/Bing/百度验证与提交尚未完成；不能以技术可抓取声称已索引。维护说明见 [搜索运营](docs/SEARCH_OPERATIONS.md)。最终线上证据如下。

生产证明：镜像 `sha256:1ddb4a15cb2c`，stamp `20260924T065413Z-cb892e9c2738`，运行目录 beta63；独立 verify 确认 healthy、signin200、源码指纹与镜像一致。四库备份位于 `/var/lib/chat-mirror-deploy/backups/v1.8.8-beta63`，发布前后 integrity 全部 ok。公网抓取21项通过（九页200、canonical/schema、robots/sitemap GET/HEAD、五个私有/错误路径 noindex、三档镜像 robots 禁止抓取）。后台有头浏览器28项通过、零 pageerror，含1440/390/320px和选择Pro→登录保留商品。首轮在第21项后遇 ERR_NETWORK_CHANGED，保留失败记录后完整复验通过，未归因于服务器或修改代理。

最终定向104项通过；扩大回归223通过及1项基线已存在的样式断言失败如上。浏览器27页样本TTFB中位434ms、DOM就绪中位455ms，最大2065/2134ms；独立HTTP探针有一次17.5秒慢样本，不能据单次浏览器结果宣称长期性能达标。线上桌面与手机截图已检查。上线后首次日志核对0 traceback、0 ERROR、58条既有WARNING，未宣称告警全清。证据 `work/seo/production-browser.json`、`public-probe.json`、`production-health.json`、`verify.log` 与截图；测试Chrome/helper和本地夹具已退出，保留Google登录交接页。未重跑支付和上游聊天，本次不更改这些业务。Google/Bing/百度提交仍待站长账号；页面技术可抓取不代表已收录。

# 2026-09-24 公告未读红点与时间流

状态：LIVE；`v1.8.8-beta62` → `1df5181` 已Push并部署。用户要求让新公告在导航出现红点、点击公告板自动消除提醒，并取消置顶，统一按发布时间倒序。沿用当前主仓与发布授权；无schema、账号、权益、代理或凭据变更。

实现：服务端按账号读取未读标记；公告板/详情实际可见后，以CSRF保护的POST只确认页面内已发布ID。GET、悬停、未激活预渲染不写已读；并发新公告保持未读。客户端30秒可见轮询、聚焦与同账号跨标签刷新，不改站内快切和公共资源缓存。旧pinned字段兼容保存，但后台不再提供置顶，前台所有列表忽略它。

验证：communications、website navigation、TC014三组共48项通过。有头后台双账号浏览器通过刷新初始红点、列表已读、A/B隔离、缓存切页、无需刷新的新发布提醒、时间排序、手机无溢出、跨标签同步；截图和日志在ignored `work/announcement-badge/`。新公告事件用本地隔离库证明；生产只核对既有A/B和已发布邀请公告，不发虚假测试公告。

发布目标：不可变beta62，既有Compose project v188-beta51；部署前四库备份，不迁移已读数据。部署后独立核对版本／健康／日志，后台取消邀请公告旧pin但保留标题正文和原发布时间，固定A/B验证红点及时间流。回退应用使用保留的beta61镜像，不回滚数据库。

生产证明：镜像 `sha256:26b3ac312c32`，stamp `20260924T053627Z-86edfcf742f4`，运行目录 `/opt/chat-mirror/releases/v1.8.8-beta62`；独立verify通过healthy、signin200和源码／运行镜像一致。备份 `/var/lib/chat-mirror-deploy/backups/v1.8.8-beta62` 四库完整性通过。固定A/B两账号的首页红点、A读后B保持、公告时间流首条为邀请公告、手机布局和缓存切页后的已读保持均通过；后台已取消邀请公告pin且保留全文及原发布时间。只读查询确认published／pinned=0，数据库integrity=ok，正式订单20／权益4／席位4。五分钟运行日志0 traceback、0 ERROR、55条既有WARNING。未重跑镜像聊天／付款，本轮不改相关业务。任务Chrome/helper及本地夹具已关闭；证据 `work/announcement-badge/production-result.json`、screenshots、verify.log、live-data.json。


# 2026-09-24 个人邀请与双码注册

状态：LIVE；`v1.8.8-beta61` → `6d94920` 已Push、部署并完成最终浏览器验收。用户明确授权完整实现、Push、部署与上线测试，沿用本轮授权。不更改代理、DNS、SMTP、凭据或正式席位。新增纯Python依赖qrcode8.2，本地生成私有邀请二维码，无第三方分享服务。

范围：注册好友ref与活动code独立；好友邮箱验证后Plus24小时，首次完整成功聊天后邀请人Plus6小时；规则快照、幂等和新人累计补差；福利中心邀请页签、个人中心和后台配置／审计。迁移新增邀请表及活动来源列，原有奖励记录保持，隐藏邀请容器不开放签到／首购。

证据：全仓 `python -m pytest tests -q -o addopts=''` 5,046项通过；独立11项验收和24项领域边界包含其中，追加邮箱验证／重放的Web6项通过。合成后台有头浏览器覆盖双码注册168小时、开启体验、失败零奖励／完整回复6小时、复制与本地二维码、三种视口、页签重入、A/B记录隔离、后台保存；不把合成聊天页当成上游实测。生产数据库副本迁移47张旧表3,665行原字段数据完全不变，重复初始化一致、integrity_check=ok。

发布：从不可变tag导出到 `/opt/chat-mirror/releases/v1.8.8-beta61`；使用既有Compose project `v188-beta51`，共享env/data。部署前四库在线备份及完整性检查通过，备份位于 `/var/lib/chat-mirror-deploy/backups/v1.8.8-beta61`，保留旧目录和镜像。镜像 `sha256:771c994ed212`，stamp `20260924T044031Z-a46143274f35`；独立verify确认healthy、signin200、指纹与镜像一致。回退不能覆盖上线后的付款／奖励数据，应暂停新邀请后优先向前修复；旧镜像不理解新人补差，未经验证不得直接切旧镜像继续写福利账。

beta55首次生产验证：用户A/B邀请、复制、二维码、移动布局、双码预览通过；48用户页面通过。后台入口测试发现admin_promotions模板区块替换遗漏，admin_referrals也误覆盖content而非admin_body；修复后补入口链接与后台框架断言，27项定向回归通过，完整合成浏览器从活动管理点击入口重验。beta56候选未部署，补齐后台导航保留配置前缀后，以beta57发布。最终版同时让公开预览限流复用已有可信客户端IP解析，避免代理后用户共用限流桶。beta55容器healthy、四库备份和47表原数据迁移已验证；不可变旧tag保留。

beta57已完成：邀请专项4组全部通过，后台入口／框架／配置前缀正确；固定A/B三档19项（6条真实回复、刷新历史、双向隔离、同浏览器换号）全部通过。容器healthy、指纹匹配，未改变普通用户或测试账号历史。

收尾兼容复核发现24小时邀请体验再领12小时活动会出现0小时待开启且签到需多点一次。独立新增4例先2失败／2通过，修复后全通过；补充历史用完、无供给、付费保留和负例。零小时仅保留已合并审计，真正新人开启证明幂等启动活动签到，其他奖励不能启动；兑换反馈不再误报可用0小时。最终相关260项回归、本地9组浏览器流程通过。beta58仅包含这个兼容补丁，不再改schema、后台或镜像转发。

beta58生产邀请专项4组通过，Plus福利真实回复／刷新／签到通过；Pro福利入口两轮进入Work外壳并显示账号加载失败，未判定为LIVE。浏览器端Chat Cookie正常，回源抓取缺少对应选择；beta59补齐回源Chat模式与四小时override，独立回归先失败后通过，相关79项通过。恢复验收脚本保留原活动和奖励、跳过已完成签到并核对「今日已签到」，首次恢复的折叠按钮定位错误已修正；每次回复使用新标记，失败截图／HTTP状态保留。

进一步回源证明：Chat偏好Cookie不能把已进入merged-web灰度的账号切回Classic；同账号 `/gpts/mine`（官方路由配置中的always_classic路径）返回已验证Classic启动数据。beta60仅在该明确merged启动结构下抓取同账号Classic页面，再校验账号／用户／AT期限并转换为Chat首页，不借用其他账号模板；不接受意外的个人页面loader。浏览器局部响应实验已显示Chat输入框；最终仍以生产无拦截验收为准。新增两项回归先RED，修复后101项相关测试与3项结构／流分帧测试通过。beta59常规Plus／Pro双账号回复与隔离通过；Free首条回复空白、等待180秒超时，待定向复验，未据此宣称全三档通过。

beta60生产证据：`work/e2e/benefits-production-beta60/results.json` 18项全通过，含A/B两档4次领取／开启、4条真实回复／刷新、2次签到、后台领取记录和活动暂停。`work/e2e/beta60-benefit-isolation/results.json` 两档真实回复、历史、双向隔离与同浏览器换号全通过；只读查询证实每档2名测试用户共用1个上游账号。数据库完整性ok，正式orders20／entitlements4／seats4；QA-BETA58与QA-BETA60活动均已暂停。日志首轮无traceback／ERROR，但存在69条WARNING，不能宣称零告警。

beta60 Free定向复验A成功回复／刷新，B在/chat/consume报403。请求时间序列证明预渲染与真实点击同时进入/chat/start，后一次nonce Cookie覆盖前一次，两个exchange未消费。beta61移除Dashboard授权入口预渲染，保留公共静态资源缓存／预取与服务器准备；没有放宽nonce校验。后台有头浏览器断言资源预取仍运行、推测导航零登录请求、真实点击仅进入一次，43项入口回归通过。保留beta59首条回复空白与beta60交接403的失败证据，不将前者未经证明地归因于此次竞争。

beta61最终三档矩阵：`work/e2e/beta61/results.json` 的19项全通过，Free与两档实际福利入口各A/B真实回复、刷新历史、双向隔离、同浏览器换号。前次入口403未再出现；之前偶发回复空白只记录本轮复验通过，未声称找到其根因。`work/referrals/verify-beta61.log` 独立核验镜像／源码／健康通过；`data-beta61.json` 完整性ok、正式orders20／entitlements4／seats4，私域测试活动均暂停。

最终邀请专项：`work/referrals/production-beta61/results.json` 四组通过、零pageerror，覆盖A/B登录分享／二维码／手机／页签返回、匿名双码预览与后台24/6默认规则和记录。生产只使用既有A/B与管理员，未创建新用户、未补绑老用户；新注册到实际发奖链路由本地合成端到端与领域回归证明，不冒称生产真人注册已验。当前15分钟日志窗口traceback=0、ERROR=0、WARNING=131；既有扫描／上游受限接口等告警保留。研究、生图、上传、真实付款未在本轮重跑。

收尾：任务Chrome及helper无残留，本地测试夹具已结束；私域测试活动暂停，测试账本与对话保留。应用tag后的提交仅验收记录，不需重复部署；main与origin/main同步情况以Git为准。原始证据位于ignored `work/referrals/`、`work/e2e/`，不提交凭据、真实账号HTML或数据库。

# 2026-09-24 Work 模式误入与旧状态恢复

状态：LIVE；不可变版本 `v1.8.8-beta54` → `e36aed6`。用户报告 Free 镜像进入 ChatGPT Work 后显示账号加载失败，要求紧急修复及检查普遍性。固定测试 A 在现有生产复现：Free 从 Chat 拖到 Work 绕过点击拦截并打开 Work 引导，Plus 同操作进入真实 Work 表面且 cookie=work 后刷新仍进入 Work。未复现该用户同一账号的错误字样，不能据截图推断其凭据失效；本次修复已证实的共用入口漏洞，不改账号、权益、聊天归属或号池。

根因：原保护只识别直接 radio 的事件；从 Chat 开始的拖动及 radio group 容器键盘事件遗漏。既有 localStorage.clear 不处理官方 oai-chat-surface-mode cookie，旧 Work 状态可在启动时直接生效。修正：官方模块初始化前写回 chatgpt、沿用官方四小时显式 Chat override 并清除旧默认页推荐；在开关容器拦住拖动起始和键盘切换，保留点击提示与草稿。

本地证明：新增真实浏览器回归先 RED（三处失败）、修正后 GREEN；原有 62 项定向回归初次61通过，1项浏览器导航ERR_ABORTED，单独重跑通过。新增 `tests/test_work_surface_recovery.py` 1项通过。生产预览采用固定 A／后台有头浏览器、注入候选客户端脚本，三档旧work-cookie恢复、拖动、容器键盘、点击、刷新与草稿检查；上线后使用 `node scripts/e2e/work-mode-recovery.cjs` 无注入复验。

发布沿用现有 v188-beta51 project、共享 env/data，四库在线备份；从不可变 tag 导出独立release，保留beta53回退镜像。不修改主任务正在编辑的PRD／路线图。部署与验收证据位于本任务worktree `work/work-recovery/`，未纳入Git。

最终验收：不注入候选脚本的真实生产浏览器，固定测试A、三档首次入口／刷新共6组全部通过：预置work-cookie恢复chatgpt、中文及composer-ready、拖动仍在Chat、容器键盘与直接点击提示、草稿保留和发送按钮。证据：`/Users/Zhuanz/chat-mirror-work-recovery/work/work-recovery/production/results.json` 与同目录截图。只复现并修复已证实的Work误入路径，没有该截图用户的身份和请求日志，未宣称已确认其具体Work账号加载错误的上游原因。本轮未发送新的聊天消息。

运行身份：`/opt/chat-mirror/releases/v1.8.8-beta54`、project `v188-beta51`、镜像 `sha256:dc4a53ae79b3`、build stamp `20260924T022238Z-b4aab759430f`。独立verify确认healthy、signin200、源码指纹和镜像一致；上线验收后日志无traceback／bootstrap解析失败／frontend unavailable。四库在线备份完整性ok；回退镜像 `chat-mirror:rollback-20260924T022238Z`。任务测试浏览器已全部关闭，主任务PRD／路线图未改动。

# 2026-09-24 中文界面 Work 控件兼容修正

状态：LIVE；版本 `v1.8.8-beta53` → `4a52c04`。beta52 已上线并确认三档共用中文输出；线上 Free 控件实测含隐藏“需要升级”文本，不能按完整可访问名称识别。优先使用官方 `data-tpp-toggle-value` 固定标识，保留旧版本中英文标签识别。21 项定向回归及模拟真实隐藏说明的有头后台鼠标／键盘拦截、草稿保留通过；浏览器验收脚本同步使用稳定标识并保存失败页面。

beta52 部署实际前版为其他 Session 刚上线的 beta51，Compose project 已由该 Session 调整为 `v188-beta51`；本任务核实后沿用该现状。beta52 build stamp `20260924T013409Z-f068a7c8b802`，容器健康、源码指纹匹配。首轮浏览器 Free 输入框等待超时，重跑确认中文正常，但 Work 名称定位及旧文字判断不适配隐藏升级说明，保留失败证据、不宣称全绿。本版继续真实三档验收。

最终生产验收：英文浏览器语言、固定测试 A、后台有头浏览器，Free／Plus／Pro 各首次入口与刷新共 6 组全部通过；官方新聊天等界面中文、bootstrap／HTML lang、输入就绪、中文 Work 拦截、草稿保留及发送按钮均验证。证据 `work/mirror-language/beta53-recheck/results.json`、同目录 6 张截图；首轮启动遇本地 `ERR_NETWORK_CHANGED`，保留失败后重新正常运行通过，不修改生产网络配置。测试 Chrome 全部退出，无任务进程残留。本轮不重复发送消息或全量隔离测试。

生产目录 `/opt/chat-mirror/releases/v1.8.8-beta53`，Compose project `v188-beta51`，build stamp `20260924T014339Z-04d95c7af48c`，镜像 `sha256:7f9dcd8bbcf9`；独立 verify 通过 healthy、signin 200、源码指纹和运行镜像一致性。四库在线备份完整性均 ok；验收后 3 分钟运行日志无 traceback、bootstrap parse failure 或 frontend unavailable。回退镜像 `chat-mirror:rollback-20260924T014339Z`。文档验收提交不改变部署版本。

# 2026-09-24 三档镜像默认中文

状态：DEPLOYMENT_READY；候选版本 `v1.8.8-beta52`。沿用本任务的 Commit、Push、部署授权；本次仅统一 Free／Plus／Pro 的官方前端启动语言与 HTML lang 为 zh-CN，同步支持中文“聊天／工作”切换拦截与升级入口屏蔽。不改数据库、凭据、权益或代理配置。

验证：57 项 bootstrap、UI policy、输入就绪与前端缓存回归通过。固定测试 A、英文浏览器、有头后台浏览器响应替换实验：三档官方中文包加载、刷新和 composer-ready 均通过；中文 Work 鼠标／键盘拦截、草稿保留、升级隐藏通过。未把实验响应替换当成生产验收。新增 `node scripts/e2e/mirror-language.cjs`，发布后直接验证真实入口／刷新、中文、Work 拦截与发送按钮。

发布前核对 main 最新健康检测提交 e234a25；新版本保留该提交，不覆盖其他 Session 工作。发布从不可变 tag 导出到独立目录，沿用 v188-beta42 与共享 env/data，四库在线备份。当前生产为 beta50；回退保留其目录和镜像，发布前再次核对实际版本。无 schema 迁移。

证据：本任务 worktree 的 `work/mirror-language/`（ignored）；生产验收以 results.json 和截图为准。原有英文 SSR／React hydration 的 recoverable #418 和被策略拒绝接口的 403 在基线同样存在，本次不宣称修复这些既有现象。

# 2026-09-24 号池工作台最终验收版

状态：LIVE；不可变版本 `v1.8.8-beta50` → `498c8d0bfe095af2c10d44a781dd7fcef719ba8f` 已Push并部署。沿用本轮用户对完整Commit、Push、部署和部署后E2E的授权；风险和回退条件与下面beta49一致。

beta49的号池功能已在生产通过11项工作台和32项后台页面检查。最终增量仅为换号预览明确展示原权益截止时间，以及浏览器验收等待正式会话地址、固定测试账号健康检测、网络错误观测；没有修改镜像转发或隔离逻辑。139项号池定向回归、12项合成工作台浏览器通过；共享底层仍对应已通过的5000项全仓结果，扩展12项及三种规模证据沿用。

部署到 `/opt/chat-mirror/releases/v1.8.8-beta50`，沿用 `v188-beta42`、共享env/data，在线备份四个SQLite并保留beta49回退镜像。Push使用main与tag原子更新，避免与GitHub自动打tag工作流竞争。不改数据库schema、DNS、代理或真实用户权益。

最终验收通过：新工作台12项、后台32页、A/B用户48页、三档镜像19项（6条真实回复／刷新历史、6项双向隔离、3项同浏览器换号及登录退出）。版本／数据库／日志已核验，测试浏览器及夹具无残留。原始失败与重跑均保留，不把失败轮算作全绿。

### beta50运行身份与验收记录

运行镜像 `sha256:d7adedaf6ef2a12090d3be3d061cf53cfc68bd22112806a4f9bd0d4d15bb12e7`，build stamp `20260923T230259Z-e7c81dffbb7e`；独立verify通过源码指纹、镜像身份、healthy和signin 200。四个SQLite部署前在线备份与部署后完整性均ok，备份目录 `/var/lib/chat-mirror-deploy/backups/v1.8.8-beta50`，回退镜像 `chat-mirror:rollback-20260923T230259Z`。

线上新工作台12项通过（`work/e2e/beta50-pool-final/results.json`），包括固定A的Plus真实检测、同值资料保存回读；管理员16页×2视口共32项通过（`beta50-admin-final`）；固定A/B用户8页×3视口共48项通过（`beta50-users`）。`prepare.py`确认三档同上游，A/B正式订单、权益、席位与发布前备份一致。

首轮工作台脚本同时匹配顶部“检测账号”和详情“重新检测”，改为准确按钮名后通过；两轮后台分别在登录和antiban导航超时，第三轮32项通过且网络失败计数0。脚本修正、网络诊断及证据文档晚于应用tag，不改变线上业务代码，不为验收记录重复部署。

首次beta50镜像验收的Plus A回复显示空白；读取其已归属会话得到200与完整回复，浏览器等待可见文本仍超时，保留原失败，不冒充通过。随后Plus诊断轮使用仅自有测试内容的SSE克隆捕获，9项通过；关闭捕获后的最终正常三档回归19项全部通过（`work/e2e/beta50-mirrors-final/results.json`）。首次空白没有稳定复现，根因未确定，本轮未修改镜像转发或宣称已修复这一偶发现象。既有测试历史、账本保留，不删除失败对话。

最终核对：A/B三档仍同上游，正式记录与发布前一致；后台资料同值写入回读成功，4库完整性ok。最终通过轮次的测试登录已退出；失败的第二轮管理员退出未证实，测试浏览器已关闭，没有继续使用该会话。任务Chrome／helper和夹具进程均无残留，保留原有用户浏览器。

日志边界：23:59 UTC核对容器仍healthy，启动以来0 Traceback、0已记录的HTTP500；存在代理节点不可用／探测ConnectionError、上游ProxyError、experience扫描StoreError及导航取消ClientDisconnect。最近3分钟仍有2条ProxyError级别错误；本轮未修复这些既有运行告警，不宣称日志零错误。日志计数和运行身份见 `work/pool-experience/release/beta50-log-final.json`，后续维护须单独定位。研究、生图、上传、真实付款及生产破坏性批量操作本轮未重跑；后者由隔离库验收证明。

### beta49验收中的测试边界

Pro首次刷新失败时，脚本读取了尚未切换完成的临时地址。数据库保留了正式会话；两份真实SSE原样重放均识别一个正式ID。捕获轮Pro9项检查通过，无捕获后续Plus／Pro也通过。改进测试为核对新会话属于当前用户，并等待页面正式URL一致后刷新；SSE可能长连，不以HTTP EOF作为完成条件。

无捕获后续轮Free A通过，Free B请求遭Chrome `ERR_CERT_VERIFIER_CHANGED`，同时61项资源被取消，含历史列表。该失败保留在 `work/e2e/beta49-canonical/results.json`；需要以新测试浏览器完成最终Free和整轮验收。没有加业务侧自动重试、放宽隔离或绕过TLS校验。

# 2026-09-24 管理员号池可视化工作台

状态：PRODUCTION_DEPLOYED；不可变版本 `v1.8.8-beta49` → `41e35b4ac3d41a4b98fc6182245719f3ed99e18d` 已Push并部署。用户本轮已明确授权完整Commit、Push、部署及部署后验收，不扩大到DNS／代理／账号凭据变更。沿用PUBLIC_PERSONAL风险档位。

- 范围：供给概览、双视图、六维筛选、五页签详情、动态健康证据、持久任务、导入／凭据预览、批量标签／用途、编辑与退出保护。§9旧能力均有等价入口；不增加额度检测、不改变付费／福利／Free授权模型。
- 本地验证：5,000项pytest通过／330.13秒；有头后台浏览器基础11项、扩展12项通过，20／100／500规模通过。500账号快照约0.17秒，浏览器首屏339ms／筛选235ms／详情322ms／批量840ms，均为本地合成条件。多文件自动检测使用合成上游传输；原文与凭据只在隔离库验证。
- 发布：Git tag archive到 `/opt/chat-mirror/releases/v1.8.8-beta49`；沿用 `.env` 与 `data` 软链接、Compose project `v188-beta42` 和上一版compose配置，不将dirty代码同步到生产。不新增数据库schema；新描述性历史／任务使用现有meta，导入沿用既有表。
- 备份：在线SQLite备份及integrity_check、env／compose备份至 `/var/lib/chat-mirror-deploy/backups/v1.8.8-beta49`；保留beta48目录、镜像和数据。发布保留历史rollback镜像，不主动清理。
- 回退：应用镜像回到beta48并按同project重建；不整库恢复覆盖发布后的订单／会话。beta48会忽略新工作台描述性meta；号池用途仍是共享既有事实源。
- 验收：部署脚本源码指纹／镜像／build stamp／healthy，线上signin、SQLite、运行日志；`scripts/e2e/pool.cjs`新管理流程、`admin.cjs`32页面检查、`run.cjs`固定A/B站内48页面与Plus／Pro／Free六条真实回复、刷新历史及双向隔离。预检确认两用户三档同上游、正式席位不变。后台有头测试按顺序，不抢焦点，最终关闭。
- 证据：ignored `work/pool-experience/` 与 `work/e2e/beta49-*`；AC映射见 `docs/ADMIN_POOL_EXPERIENCE.md` §14。线上管理员工作台11项通过，32页矩阵及A/B三档仍在验收，当前不标LIVE。

### beta49 运行身份与首轮线上结果

运行目录 `/opt/chat-mirror/releases/v1.8.8-beta49`，镜像 `sha256:019d50637edcaa141cd6f13d53770f7f724a1780202542b3a965157bd9f22e8d`，build stamp `20260923T222550Z-6e69bcc7faf6`；源码指纹匹配、容器healthy、官网signin 200。四个SQLite部署前备份及部署后完整性检查均为ok。上一镜像保留为 `chat-mirror:rollback-20260923T222550Z`。

新工作台线上11项检查通过：25个在役账号供给、1440／390／320、双视图身份一致、Plus／Pro标题与URL恢复、五页签、资料同值保存回读、固定凭据空值校验、非法文件预览不可提交、导入历史回查。初次脚本把隐藏JSON节点当可见元素等待，第二次把浏览器原生required校验当页面文本校验；均修正测试探针后重跑，无生产业务补丁。失败输出保留，不算产品通过证据。

GitHub原有工作流在Push main后自动创建了同SHA的beta49轻量tag；本地注解tag的Push被拒，核对远端目标完全一致后仅对齐本地ref，未改远端发布tag。历史beta34本地／远端差异未处理。

# 2026-09-24 号池详情固定目标凭据更新入口

状态：LIVE（`v1.8.8-beta48` → `1674a6f0377dae80b71c0c50d0f206ca1d994a03`）；本轮只修正实际生产使用的 `admin_inventory.html` 详情抽屉入口，不修改凭据、订单、席位或数据库结构。

- 变更：账号详情顶部在“检测账号”旁提供固定目标“更新凭据”；提交仍复用 beta47 的单账号 JSON／凭据解析、原位轮换、保留绑定与立即复检流程。维护记录区移除会误开批量导入的旧按钮，批量导入入口保持不变。
- 回归：号池、导入资格、稳定身份、凭据维护、轮换迁移和代理 failover 定向套件通过；新增真实挂载模板回归确认 `/admin/pool` 使用的 `admin_inventory.html` 输出两个固定目标控件，并不含详情内的批量导入触发器。
- 发布与冒烟：从不可变 `v1.8.8-beta48` 构建 `/opt/chat-mirror/releases/v1.8.8-beta48`，build stamp `20260923T193759Z-322ed63b8cc5`，镜像 `sha256:9d76df1409a1f8ef2da37d7518a672093534bd041d68e02947052a0a65466a7f`，保留 beta47 回退目录；运行容器 healthy，`/signin` HTTP 200，4 个 SQLite `integrity_check` 为 `ok`，源码指纹与镜像一致。后台有头后台浏览器在桌面／手机视口打开真实详情，确认两个固定目标控件、更新对话框、空白凭据校验和账号列表未变；无 JS 错误，任务浏览器已关闭。

# 2026-09-24 Pro Lite 号池资格检测修复

状态：LIVE（`v1.8.8-beta46` → `8779de6`）；用户已明确要求 Push、部署并复测此前两个异常账号。本轮修复不修改凭据、订单、席位或数据库结构。

- 根因：导入资格检测只允许 `free`、`plus`、`pro`，漏掉上游真实返回的 `prolite`，因此把合法 Pro Lite 账号误报为 `subscription_unverified`。这不是第五档，而是四档套餐枚举缺口。
- 修复：增加封闭的四档 allowlist（Free / Plus / Pro Lite / Pro），对 `prolite` 及 `pro lite`、`pro-lite`、`pro_lite` 做统一归一；未知或缺失档位仍明确拒绝。后台文案同步包含 Pro Lite。代理路由继续按既有规则把 Pro Lite 放入 Pro family。
- 回归：Pro Lite 完整导入资格、实时订阅一致性、别名归一和未知档位拒绝均有覆盖；导入资格、代理 failover、会话授权、号池档位契约定向测试共 66 项通过。`pytest -q tests` 收集到 100% 后仅出现一条既有 Challenge 恢复测试的顺序相关波动，单独重跑该测试通过；默认 `pytest -q` 还会错误收集历史 `work/*` 证据目录，产生同名模块冲突。
- 发布：源码 `8779de6`、不可变 tag `v1.8.8-beta46`，运行目录 `/opt/chat-mirror/releases/v1.8.8-beta46`，build stamp `20260923T183310Z-ab02ddf3f5c6`，镜像 `sha256:e0eee1d1765448f160f82bd3a2b77bf6e4bbb48353b89840b4c1f3473715f1db`；运行源码指纹与镜像均为 `ab02ddf3f5c6`，容器 healthy，`/signin` HTTP 200，保留 `rollback-20260923T183310Z`。
- 线上复测：后台使用后台有头浏览器完成检测，任务浏览器已关闭且没有留下任务自有进程。`iv***@gmail.com`（Pro Lite）从 `failed / subscription_unverified` 变为 `passed / ok`、号池 `healthy`；此前 Plus `el***@gmail.com` 复测为 `passed / ok`、保持 `healthy`。

# 2026-09-24 福利体验改版与固定双账号验收

状态：LIVE（`v1.8.8-beta45` → `18b0feb61592c757aaef1165b13bd63548b04197`）；用户已批准本轮完整 commit、push、部署及部署后E2E，覆盖必要兼容迁移。继承 beta42 的代理 failover，不覆盖其他 Session 的提交。当前集成与本轮证据位于 `work/benefits-refresh/`。

- 变更：福利导航第二项、首页动作横幅与原位签到、奖励入口前置、手机里程碑、多活动规则快照与资格组、后台后续推广配置。
- 固定测试：生产只用已有 A/B 普通测试账号；后台使用既有管理员。脚本、素材、页面矩阵见 `scripts/e2e/README.md`；凭据留在仓外。
- 配置：无DNS或秘密轮换。沿用服务器env、持久数据及Compose project，从不可变tag归档构建新目录，核对源码指纹与版本。
- 迁移：`promotion_claims` 从用户唯一改成用户＋资格组唯一，旧领取回填newcomer并冻结原规则。生产数据库副本连续迁移两次，全部47张已有表原字段逐行摘要一致，3个旧领取及8笔奖励保留，integrity_check通过（`migration.json`）。生产切换前再做在线SQLite备份。
- 回退边界：保留上一镜像及数据库备份。旧版本不认识多活动账本；迁移后优先向前修复，必要时先停新增福利写入。不能简单整库恢复覆盖部署后的付款、签到或会话，不自动丢弃新账本。
- beta43生产检查：版本254d8ba、源码指纹c8228896698d、健康、旧账及数据库完整性通过；后台16页×2视口通过。用户页320px设备表溢出已通过真实页面复现，给设备表添加独立滚动容器后验证无页面溢出。补丁合并另一Session的beta44 Challenge恢复修复；相关账号／CSRF／号池185项回归通过。最终三档与福利流程在补丁部署后验证。
- beta45生产发布：运行目录 `/opt/chat-mirror/releases/v1.8.8-beta45`，版本 `1.8.8-beta45`，
  build stamp `20260923T180009Z-27cf23c22860`，源码指纹一致，容器 `healthy`，
  `/signin` HTTP 200；四个 SQLite 数据库 `integrity_check` 均为 `ok`，部署后三分钟未见新的
  ERROR／Traceback。`iv***@gmail.com`（prolite）复测为
  `failed / subscription_unverified`，保留停止新增分配，需更新或核实账号 JSON；
  `el***@gmail.com`（Plus）复测为 `passed / ok`，Challenge gate 已自动清除，号池最终
  `healthy` 且 `accepts_new=true`。本轮未修改凭据、订单或席位。
- 发布前验证：全仓4959通过、2项发现福利样式误入无关页面；将内容样式收归首页／福利中心后，受影响页面及导航109项通过（`full-tests.log`、`final-targeted.log`）。最终福利浏览器17项流程检查、27张响应式状态图、断网／慢请求／键盘／200%文字／减少动态效果通过（`local-browser-final/`）；A/B各8页三种宽度，管理员16页两种宽度通过。
- 部署后验收已通过：固定A/B真实口令登录，8用户页×2人×3视口共48页；Plus／Pro／Free共6条真实回复、刷新及历史重开；每档双向列表／搜索／两个API路径／直接URL拒绝，并通过同一浏览器A退出后B登录的三档缓存隔离。证据 `production-final/results.json`。
- 最终后台16页×2视口共32页通过（`production-admin-retry/`）。两档私域活动经真实后台创建发布、A/B领取与主动开启、4条真实回复及刷新、2次签到、后台各2条领取记录通过（`production-benefits-retry/`）。收尾等待活动卡后暂停通过（`production-campaign-cleanup/`）；只读账本核对2个私域活动均paused、每个上限2，4次领取来自2个用户，2次签到，正式席位仍3，integrity ok（`production-ledger.json`）。
- 失败与重跑：beta43生产设备表溢出已修复；最终后台首轮后台窗口创建事件超时，福利首轮管理员登录表单等待超时、未创建活动，分别单独复跑通过。原福利探针用即时count可能跳过暂停检查，已改为等待活动卡、强制确认paused，并提供独立cleanup命令；修正后的生产收尾及SQL核对通过。原始失败日志保留，不视为首次全绿。
- 本轮测试会话均退出，任务Chrome及8877隔离服务已关闭。没有新增真实用户、删除历史、改正式订单／席位，测试账本与对话保留。
- 运行边界：新鲜日志没有ERROR／Traceback；仍有既有proxy ConnectionError／Timeout、experience扫描StoreError和少量健康探测超时。核心三档与福利真实路径本轮通过，这些后台告警未在本轮宣称修复。研究、生图、上传及真实付款未重跑。
- 证据边界：跨日、到期、缺货与支付分支在隔离数据库证明；本轮不重新发起研究、生图、文件上传或真实付款，不把合成测试当上游验收。上线前Free基线首轮入口403、第二轮完整通过，保留两轮证据，不宣称已修复或零失败。

# 2026-09-24 号池代理 failover 与 Challenge 处理

状态：PRODUCTION_DEPLOYED（beta45）。代理 failover 实现提交 `60018b7`，Challenge gate
恢复修复提交 `81c3d26`，已随 `v1.8.8-beta45` 部署；
发布后需核对精确 tag、源码指纹、容器健康、日志、数据库完整性，以及两个既有异常账号的
重新检测结果。此次只调整检测与代理绑定，不修改凭据内容、订单、席位或正式权益。

- 连接失败、超时、DNS 错误和 403 Challenge 会按当前出口优先、健康节点候选的顺序受控复测。
- 成功出口会回写绑定并短暂降级原出口；401、身份不一致和网页凭据重新认证不会被换代理掩盖。
- 403 Challenge 仅在所有候选仍被拦截时保留为管理员可见异常；不会自动重导账号 JSON。
- 回滚使用本次部署脚本保存的上一镜像，不覆盖业务数据库。

# 2026-09-23 邀请码、福利中心与福利号池

状态：LIVE。`v1.8.8-beta41` → `a527f1b124258c63200207bde8e0011bb5e8326e` 已推送并部署，生产验收于2026-09-24完成。用户已通过持续目标授权本轮 commit、push、部署及部署后端到端验收，随后明确将 Plus／Pro 的少量账号划为福利池，其余正式；本轮不重新请求重复批准。

## 变更与发布边界

- 活动码创建／发布／暂停、注册和账户补填；168小时 Plus、累计签到、Pro 奖励、首购赠时。
- 普通试用及活动只走福利池，按活跃用户最少分配，不占正式席位、不借正式池；正式无立即供给仍可付款并待激活。
- 新增独立促销账本、用途表及审计，保留现有订单／席位／会话。无需DNS、环境变量或凭据更新，现有真实支付配置保持。
- 首轮计划 Plus福利1／正式6、Pro福利1／正式1。实际修改通过后台用途接口及占用校验完成，不直接修改正式席位。候选已通过服务器真实健康复检；写入前仍由用途事务重查占用。

本次涉及支付权益和SQLite additive迁移，采用等价隔离验证：同一集成源码、临时数据库、本机HTTPS合成epay渠道、真实验签／回调／receipt、浏览器操作。合成支付不会产生真实扣款，不作为生产资金验证。上线前全仓回归必须通过，随后从不可变tag archive构建。

## 执行与恢复

核对远端仍为beta40及tag未占用；在线备份各SQLite并校验，保留旧镜像。新代码解压到独立release目录，连接原配置及业务数据，构建后切换原Compose项目。核对源码指纹、版本、容器健康、日志和数据库完整性，再执行真实福利Plus／Pro对话及后台数据读写。

回退不得覆盖新业务数据库或删除新表。beta40不认识福利用途：如需紧急回退，先暂停新活动兑换、把福利账号停止新增，再切旧镜像；活动UI和活动访问需待新版本恢复，不能宣称无损回退。正式用户及付款事实保留。回退是独立决策，当前未执行。

## 验证记录

全仓回归4889项通过（371.35秒）；随后手动交付修复的31项定向回归通过，覆盖新增6项及支付／待激活／页面投影。干净集成 `6d1aee7` 的两档完整HTTP合成支付演练通过：伪签名拒绝、真实签名与查询时间、33／99天、回调重放、无供给待激活、补供给手动重试真实激活，receipt与奖励均唯一。

本地浏览器已通过领取／开启／普通与第3、7次签到／Pro奖励／管理员创建发布暂停／占用账号切换拒绝、1440／390／320px与减少动态；生产结果见下节。真实生产验收使用可识别的测试身份，跨日里程碑通过专用测试身份的注入时钟准备，不改服务器时钟或真实用户。验收共享码结束后暂停；不向QQ群发送消息。

## 生产结果（2026-09-24）

- 部署目录 `/opt/chat-mirror/releases/v1.8.8-beta41`；build stamp `20260923T155130Z-59a4edf53ee9`。运行镜像与tag源码指纹一致，容器healthy、登录页200，4个SQLite完整性检查均ok；保留beta40镜像及上线前备份。
- 实际划分 Plus／Pro 各1个健康福利账号，其余保持正式用途；划分前通过真实健康检测和占用检查。发布期间库存继续增加，正式池数量以后台实时数据为准，福利比例未自动扩大。原有2个正式席位保持。
- 公网浏览器完成后台创建／发布共享码、新测试用户兑换／开启／签到、原有测试用户账户补填、第三次签到Pro到账／开启、1440／390／320px及后台领取记录／暂停。Plus与Pro活动入口均真实发送并收到指定回复，刷新恢复同一历史。
- 里程碑使用专用测试身份准备两日历史，未改服务器时钟或真实用户权益。验收活动码已暂停，仅结束该内部活动的3个测试身份奖励，保留账本；不删除数据、不向QQ群发消息。真实普通试用挂载不在清理范围。
- 初次记录页计数在导航完成前执行而误报0，补足页面就绪等待后3条记录通过；一次登录导航ERR_ABORTED复试通过。这两项为浏览器探针问题，没有放宽业务断言。
- 日志存在23组既有`curl_cffi/aio.py socket_function`连接清理回调的`Event loop is closed`／`KeyError`，同类问题在beta31已记录。不是零错误日志。发现告警后再次用真实Plus／Pro聊天验收，两档均于00:19／00:20成功回复；容器未重启。连接池与短生命周期事件循环的维护仍是已知后续事项，本轮未冒充解决。
- 按用户最新要求，测试改为后台有头Chrome，不激活前台。全局启动器以3个隔离窗口导航／输入／点击／截图验证，macOS激活监测未出现Chrome事件；生产最后的后台记录和双档聊天复检也通过。任务浏览器和本地夹具服务已关闭，保留用户原有浏览器。

支付证据范围：最终tag源码的合成HTTPS易支付演练通过两档33／99天、伪签名拒绝、有效回调、重复回调幂等及补供给重试。未擅自进行真实扣款，也不把合成回调当作真实资金验收。

证据与重跑入口：`work/benefits/`；Git编排 `work/project-leader/benefits-pools/run.json`；私密测试登录保存在 `~/.chatshare-ops/benefits/`，不进入Git。

# 2026-09-23 Free 公益入口提升

状态：LIVE；v1.8.8-beta40 → 315ce1c 已 Push 并部署。用户明确要求 Free 与 Plus/Pro 同等视觉优先级并直接部署。仅移动和重绘 Dashboard Free 卡片，复用原入口、缓存及授权；三卡桌面三列、平板两列、手机单列，Free 淡蓝灰底和同级绿色主按钮，移除页面底部重复入口。PRD、README、说明书同步。

35项 Dashboard/导航/Free 回归通过；真实本地浏览器验证双套餐、无套餐、Free未配置三状态与1440/768/390/320px布局，无溢出或JS错误。无schema、DNS、环境变量或权益变更。沿用PUBLIC_PERSONAL发布方式，从不可变beta40 tag构建，备份SQLite、保留beta39镜像后切换；回退不覆盖业务数据。生产核验版本指纹、健康、数据库、Dashboard卡片及实际Free入口。证据 work/free-prominence/。

生产验收：stamp `20260923T134235Z-02a9823e8756`，源码指纹一致、容器healthy、首页200、4个SQLite完整性通过，部署后日志0 ERROR/Traceback/EMFILE。公网浏览器四种宽度验证主卡片位置、单一入口、无横向溢出及Dashboard无JS错误；实际点击「进入 Free」进入Free镜像，输入框显示且composer-ready通过。本轮只验证入口就绪，不重复上游生成测试。测试登录已撤销，本地服务及任务浏览器已关闭。

# 2026-09-23 镜像重载修复、QQ 群客服与薄荷汽水视觉

状态：LIVE；v1.8.8-beta39 → 6019376，已 Push 并统一部署。第一批 a8132d1 已 Push，第二批采用用户选定 A 及其绿色修正；按用户要求两批统一部署一次。发布前线上 beta37；本轮只进行一次生产部署。

帮助页取消独立客服区和后台客服配置，客服统一在 QQ 群内；旧数据和鉴权接口兼容保留。视觉改为绿色主操作、Plus 浅绿、Pro 暖杏，保留圆角与按钮按压感。布局、业务、官方 Chat 主体、静态哈希缓存及局部导航保持。

紧急修复：官方新增 React Query 身份流预加载，包含未投影的用户/workspace，导致与本地 session 冲突并触发反复重载。统一入口移除 user/account-status/account-optimized 三种上游身份预载，改走已有隔离 API；其余预加载和缓存保留。真实 Pro 原版在45秒内多次重载、输入框无法稳定出现；响应替换实验中 Plus/Pro 持续停留和手动刷新均稳定。相关123个用例均有通过证据，其中一次Node启动超时后只定向重跑6项通过。证据 work/reload-fix/。

远端 beta38 已存在并指向第一批 a8132d1，未覆盖该tag；本次统一使用下个版本 beta39。

PUBLIC_PERSONAL；无 schema、DNS、环境变量或正式权益变更。168 项定向回归、本地七用户页和登录/后台浏览器检查通过，1440/390/320px 无溢出、无 JS 错误，局部导航与减少动态验证通过。证据 work/qq-support/、work/visual-style/、work/mint-release/。

从不可变 beta39 tag archive 构建，核对线上 beta37 与实际 Compose project，在线备份 SQLite 并校验，保留 beta37 镜像后切换；回退仅切旧镜像，不覆盖业务库。发布后核对源码指纹、健康、版本、日志、数据库及公网桌面/手机群入口、FAQ、套餐选择、后台读取；撤销临时测试登录。用户已明确授权两批 Push 后统一部署。

生产证据：stamp `20260923T110603Z-96b26de25cb6`，源码指纹一致、容器healthy、首页200、4个SQLite完整性通过。七用户页及登录/后台公网浏览器桌面/390/320验证通过，无JS错误。Plus/Pro真实镜像均完成稳定停留、手动刷新、准备就绪及真实发送/回复，各只产生首次与手动刷新两次根文档请求；不再自动循环重载；两档session及头像身份均为隔离值，上游身份预载已移除。镜像仍记录被产品策略禁止功能的前端异常（每档2次），不影响本次聊天，不宣称镜像零JS错误。

旧容器同期发生EMFILE，静态资源502；部署重建后FD从805下降到210再151（soft limit1024），部署后3分钟日志0 ERROR/Traceback/EMFILE。不能据此声称长期连接泄漏已解决：只读取消实验发现静态请求 CancelledError 缺少discard清理，列入后续连接生命周期维护，未在紧急身份修复中扩展改动。此前替换实验Pro发消息超时及Plus一次刷新失败均保留，最终以发布后两档真实回复为准。证据 `work/reload-fix/online.log`、`work/mint-release/online.log`、`audit.log`、`deploy.log`。

# 2026-09-23 公告与帮助导航增强

状态：LIVE；`v1.8.8-beta37` → `38cdbfa` 已 Push 并部署。用户明确要求改版、Push 并部署。顶部主导航增加公告板和帮助与客服，手机两行显示全部六项；套餐标题右侧 QQ 群框，手机标题下方可见；移除 Dashboard 底部重复入口；公告板直接显示完整正文流；帮助页集中客服、入群与 FAQ 并提供定位链接。

无数据迁移、环境变量、DNS 或权益变更。沿用 beta36 发布方式，从不可变 tag archive 构建 beta37；先核对生产版本、SQLite备份及完整性、保留beta36镜像，再切换。验证五种宽度导航完整可见、选中状态、首屏群框、公告流、客服／群／FAQ定位及手机无横向溢出。证据在 ignored `work/community-navigation/`。回滚使用旧镜像，不覆盖业务库。

本轮验证：83 项定向回归通过；本地和公网浏览器分别验证 320／390／768／1280／1440px 六入口完整显示、选中状态、首屏群框、公告流、客服／入群／FAQ定位、FAQ展开和二维码加载，无横向溢出或JS错误。生产 stamp `20260923T100601Z-8d429f22e826`，源码指纹一致，容器healthy、主站200、4个SQLite完整性通过，部署后抽查日志0 ERROR/Traceback。测试登录已撤销，本地服务和本轮浏览器已关闭；保留beta36镜像与数据库备份。

# 2026-09-23 轻量公告板与 QQ 交流群

状态：LIVE；`v1.8.8-beta36` → `73ae494` 已 Push 并部署。用户已确认公告精简方案，并明确要求实现后 commit、push、部署；补充群号及二维码同批发布。主代理独自实施，无新 schema、环境变量、DNS 或正式用户权益变更。

Dashboard 最近 3 条公告，置顶优先，原位展开全文；`/announcements` 为公告列表，旧消息中心跳转；取消顶部消息、已读、偏好和个人时间线入口，保留历史业务数据与旧接口鉴权。订单、套餐、账户维持必要状态。Dashboard 和公告页链接 `/help#community`，展示群号 1126584370 和用户提供的二维码，支持查看及下载，公开图片使用哈希版本缓存。

本地隔离：最终151项定向回归通过；浏览器桌面／390px 验证最近3条、列表、展开、详情、旧链接、图片下载，以及真实后台预览／保存／发布／撤下，无JS错误；截图与日志在 ignored `work/announcement-board/`。账户设置与完整页面导航兼容性通过。

发布：从不可变 tag archive 到 `/opt/chat-mirror/releases/v1.8.8-beta36`；已核实线上 beta35 healthy，沿用实际 Compose project。备份 SQLite 并校验、保留 beta35 镜像，构建后切换并比对源码指纹。回退保留旧目录／镜像，不覆盖业务数据库。部署后检查版本、健康、日志、公告认证边界、帮助页和图片，真实浏览器验证用户入口及后台读取。

生产验证：运行目录 beta36，stamp `20260923T082241Z-309b9b322378`，源码指纹 `309b9b322378`，容器 healthy、主站 HTTP 200；4 个 SQLite 完整性通过。公网真实浏览器验证 Dashboard 群入口、旧消息跳转、公告列表、二维码精确字节／缓存／下载、桌面／390px 和后台预览，0 JS 错误。公告发布／撤下在本地隔离库验证，生产仅预览，不发布测试公告。临时测试登录撤销，任务浏览器及本地服务关闭。二维码按用户提供原图展示，未代替用户实际加入 QQ 群。生产日志与截图位于上述证据目录。

# 2026-09-22 一小时 Plus 试用发布

状态：发布候选 `v1.8.8-beta35`（beta34 已 push，生产未部署；beta35 补齐持久任务零扣次、跨到期恢复与预加载不起算）。新注册用户首次点击「开始试用」后获得连续 1 小时 Plus 时间窗；时间窗不按消息次数扣减，失败不提前结束，过期后只拒绝新请求。未开始且未购买过的旧 Plus 计次赠额在启动迁移为时间窗，已使用旧赠额保留原计次规则。试用挂载优先选择空闲 Plus 账号，不创建正式席位，也不占独享账号。

本地验证：新增 `tests/test_trial_window.py` 覆盖窗口创建、首次起算且不可延长、过期、时间窗结算不扣旧计次账、旧赠额迁移和空车排序；原试用、聊天入口、研究结算和 Dashboard 定向回归一并通过。全仓初跑 4808 passed、1 个并列排序失败，修复后相关 137 项通过。本地真实浏览器使用合成上游，验证桌面／390px、首次点击起算、连续四条、零计次／零席位、退出通过；不冒称真实上游。部署前备份 SQLite、保留 beta33 镜像；新增 trial_windows 为加表迁移，回退不得用旧整库覆盖交易，也不能用 beta33 忽略新时间窗继续提供试用。部署后需核对版本指纹、数据库完整性、注册→Dashboard→开始试用→连续聊天，以及现有 Pro 五人测试权益仍为 active。

# 2026-09-22 号池概览交互

状态：LIVE；v1.8.8-beta33，用户明确要求 Push 并部署。实际生产仍 beta31，beta32构建前SSH中断未切换。新版库存页面保留原供给数字，Plus/Pro标题链接复用服务端筛选，保留其他条件并重置页码；移除后台原始任务结果，完成后收起任务。无数据迁移或配置变更。108项号池/操作测试通过；本地真实浏览器点击两档、已完成任务恢复、桌面/390px布局及JS无错误通过。沿用tag archive、备份、镜像指纹核验，保留beta31回退。生产tag对应1a9a93a，stamp 20260922T111313Z-0a4634c95f2a；源码指纹一致、容器healthy、主站200。公网后台真实点击Plus/Pro标题，筛选控件和表格档位一致；无原始任务日志、桌面/手机截图及JS无错误通过。首轮浏览器在站内导航数据加载完成前取行导致断言失败，改为等待实际账号行后复跑通过。

# 2026-09-22 Free 公益车队发布

状态：LIVE（基础公益聊天验收范围）。最终 tag `v1.8.8-beta31` → `116b1ab6655d736abb4bfc6b8247a4e463c91840`，已 Push；用户明确授权 Free 功能、8份凭据导入、联合测试和部署，主代理独自执行。

运行目录 `/opt/chat-mirror/releases/v1.8.8-beta31`，Compose project `v188-beta23`。镜像 `sha256:33b38df59a2c697691329c8af48cda856447d226fbe740b4d572b473bb21dd45`，stamp `20260922T054055Z-2b608c9fa805`，源码指纹一致、容器 healthy、主站200。GitHub Docker构建通过。备份 `/var/lib/chat-mirror-deploy/backups/v1.8.8-beta31`，保留beta30及先前镜像；回退不覆盖业务库。

新增 `CHAT_FREE_ORIGIN=https://free.chatshare.tv`、Free与研究connector子域DNS、独立TLS证书和Nginx配置。账号凭据仅存在私密运行数据，不进入Git。8/8 Free账号生产检测通过；原11个其他档位账号保留，正式席位仍1。所有注册用户可从Dashboard下方进入，不限挂载人数、不扣三次试用、不创建付费席位；Free独立账号与用户会话隔离复用已有镜像路径。

## 验证与实际限制

- 本地8个真实账号逐号浏览器聊天、刷新恢复通过；另有连续两轮聊天。合成浏览器覆盖两用户隔离、退出、后台人数及桌面/390px布局，100用户/5账号分配回归通过。
- 公网浏览器完成Dashboard→Free、连续两轮、刷新恢复、本人历史、第二用户空历史和跨用户读取403/404、退出返回Dashboard、手机无横向溢出。最终一次入口就绪11.4秒，不宣称完成性能压测或所有Free高级工具验收。
- 生产4条测试生成均为success，2个测试用户试用各为3/0，未占正式席位。4个SQLite完整性通过。短期测试设备已撤销，临时凭据传输文件已移除，测试Chromium已关闭；用户后来打开课件的Chrome保留，仅关闭本轮Cloudflare标签页。
- 全仓4796 passed，3项15秒子进程超时，原Dashboard文件9项、最终相关63项重跑通过。最后代理/Free/导入165项通过，新增出口分配回归有RED/GREEN证据。GitHub构建通过。
- 浏览器脚本最初等待HTTP连接关闭而挂起，但回复已完成且数据库success；改以回复完成控件、刷新恢复及服务器成功记录交叉验证。未将连接等待超时计为产品成功。
- 日志观察到curl_cffi回调的event-loop-closed/KeyError（6组），集中在短期批量检测任务结束附近；最终8账号检测和聊天完成。另有一次静态资源502、一次服务端sentinel准备ProxyError（准备接口返回200且最终聊天成功），以及上游sentinel 400，不宣称日志零错误；连接池跨短期事件循环生命周期列为后续维护事项。
- 既有依赖审计38条公告（diskcache/pip/python-multipart/starlette）未在本轮升级，需另行兼容性修复。

## 发布中修正

beta29首次部署时Free缺少可分配代理出口；beta30允许空闲桶重新定型，但启动恢复历史绑定后12个出口都已有档位。beta31允许Free新增账号共用有容量的健康代理出口，保留原桶档位、账号隔离、IP信誉、容量和出口粘性，不借用付费账号。2个Free账号在同一出口连续probe_unavailable，使用后台正式分配接口迁至本轮已通过出口；3个瞬时challenge及迁移后1个challenge复检通过。最终8/8健康，未改付费绑定，未伪造检测状态。

证据：ignored `work/free-fleet/` 中 `beta31-targeted.log`、`production-retest-*.log`、`production-browser-final.log`、`production-browser-result.json`、`production-audit.log`、`deploy-beta31.log` 与截图；私密凭据和原始运行日志在仓库外。

# 2026-09-22 号池导入可靠性发布

状态：LIVE；最终 `v1.8.8-beta28` → `3bcf1dc2ad9c07cd3806148a5fb57f7e4149c588`。先发布beta27，再补充无健康出口错误分类。实现 `9c1925c`，基线 main `1880367`。沿用用户对该线上系统修复、凭据使用、push与部署的授权；公开个人服务，主代理独自执行。

生产结果：beta28镜像 `sha256:a293acf650579e00784aa9cb2372dbd05991d0870fdc583d5c5cc2eee5b6b466`，stamp `20260921T183827Z-375fdb943d8c`，源码指纹一致、Docker healthy、站点HTTP200、四个SQLite完整性正常；观察窗口0 ERROR/traceback，既有experience扫描StoreError warning仍存在。公网浏览器原批次10/10、全池11/11完成，9 passed；1网页凭据需重新认证、1凭据维护占用明确失败。后者在租约释放后的定向检查确认其出口没有健康节点；beta28增加proxy_unavailable分类，当前全池复验仍可能先命中维护互斥，不能宣称该账号恢复健康。账号/席位数保持，单号不再404，390px无整页溢出、0 JS错误。主修复4788项全仓通过，出口补丁228项定向回归通过；全仓未在补丁后重复运行。测试Chrome/helper与本地服务已关闭。备份 `/var/lib/chat-mirror-deploy/backups/v1.8.8-beta28`，beta27和beta26镜像保留。

- 自动导入与全池复检实际8路并发；单项55秒、最多3次暂时失败尝试并明确结束。凭据失效立即失败，维护503不误报鉴权失败。失败导入可通过单号完整资格复检自动入池。
- 操作使用稳定账号ID，队列执行时解析最新凭据；回收恢复保留ID和代次并重做准入检查。批次逐项序号/账号、失败CSV和当前列表原因清晰区分。
- 无schema、配置、DNS或密码变化；不删除真实账号、不迁移用户席位。旧悬挂导入会按新规则结束，真实失败保持不可新增分配。
- 本地：原始并发、超时、无限重试、维护错误分类、轮换操作、失败复检及回收身份先RED。最终全仓 `pytest tests` 4788 passed；10项混合批次真实浏览器、刷新恢复、单号/全部复检、轮换、备注/暂停、删除占用保护与回收恢复通过。主题资源修正后完整重跑通过，桌面及390px无页面溢出，0 JS错误。
- 目标 `/opt/chat-mirror/releases/v1.8.8-beta27`。先核对运行Compose标签（当前 `v188-beta23` / beta26），tag archive构建、SQLite在线备份校验、保留beta26镜像，再切换。回滚重指beta26镜像，不覆盖运行中的业务库。
- 上线证据：stamp/源码指纹、Docker健康、日志、SQLite完整性；公网后台检查真实批次终态、全池任务与单号复检，无生产删除。证据目录 `work/pool-import-repair/`；秘密和截图不进Git。

# 2026-09-21 Chat 提前准备发布

状态：LIVE。本轮用户明确批准完整实现、本地实测后push并部署；沿用公开个人服务范围。`v1.8.8-beta26` → `8bce37fd53c96989dbf19a47702fe4cec668cf41` 已从不可变tag发布并完成公网验收。

- 变更：Dashboard准备一个Chat候选、公开资源预取、浏览器原生预渲染、激活实时授权复核、真实models/init提前并一次复用、已有有效Chat会话两跳重入；Sentinel准备令牌一次性消费，避免后续消息复用。
- 边界：后台不生成、Start研究、上传、购买或修改用户资源；不同模式有效cookie不被后台覆盖，私人DOM复核前隐藏。15秒响应期限，失效回正常请求，不支持预渲染也可正常进入。
- 本地隔离：生产副本、本地代理及无正式席位测试授权；四组合冷热计时、连续两轮对话、撤销/业务写零/请求流检查及全仓回归。最终数据见聊天性能计划末节。
- 配置/数据：不增加环境变量、不改schema、Cloudflare、DNS、商品、正式权益或管理员密码。公共资源版本键随导航代码变化。
- 发布路径：从不可变tag archive构建，服务器 `root@198.12.92.210`；目标 `/opt/chat-mirror/releases/v1.8.8-beta26`，沿用beta25的env/data及实际Compose项目。发布前构建、SQLite在线备份并检查完整性，保留beta25镜像。
- 回滚：保留原beta25目录/Compose与镜像，重建旧版本，不用旧整库覆盖新增交易。
- 上线验证：tag SHA/源码指纹/stamp/容器健康、日志和SQLite完整性；同一Mac直连公网，部署前后两档冷热多样本计时、真实连续对话。独享测试若遇正式占用，保留拒绝，不移动正式席位。测试设备完成后撤销，任务Chrome及helper关闭。
- 证据：ignored `work/chat-prewarm/`；临时生产设备只在 `~/.chatshare-ops/release-chat-prewarm/device.json`，不进入Git。


### beta26发布结果

- 容器healthy，源码指纹`af729cc1815b`，stamp `20260921T082042Z-af729cc1815b`，镜像与源码一致；数据库备份、完整性、实际聊天写入及临时设备撤销通过。
- 两档拼车冷热共12次测速通过，中位等待由5.64–13.07秒降到1.78–2.24秒（Dashboard准备约15秒）；两档拼车及Pro独享共6条连续回复通过。Plus独享保留正式席位限制，本地四组合8条通过。浏览器以SlowNetwork取消公网完整预渲染，回退路径正常。
- 站内四页各3次切换通过，无切页整页重载/JS错误；桌面、手机截图及输入框/账号区正常。正式席位、测试订单和试用台账未改变。
- 测试设备撤销、私密设备文件删除、任务Chrome/helper及本地服务关闭。性能及完整边界见[性能报告末节](docs/CHAT_ENTRY_PERFORMANCE_PLAN.md#2026-09-21-生产发布与复测beta26)。
- 非本轮修复范围的观测项：部分代理健康探测失败、历史试用任务扫描告警（任务创建于9月19日）。未改代理或历史数据，不承诺上游风控/网络永不失败。

# 2026-09-21 网站站内导航与预加载发布

状态：LIVE（导航性能验收通过；Pro首次上游403后复验通过，保留异常证据）。用户明确批准五项建议，并要求实现、push、部署。沿用公开个人服务范围；候选 v1.8.8-beta25，基于beta24及远端main已有支付修复。

- 变更：四页共同框架、Dashboard后台双并发预取、会话内存缓存与后台刷新、写后失效、局部加载与恢复。保留Swiss外观与服务端实时交易／聊天授权。
- 等价隔离：11项真实认证回归、9类真实浏览器、交易刷新／下载／草稿／mock支付回跳、桌面与390px截图及全仓检查；最终全仓4730 passed / 270.22秒；9类导航与6项交易补测通过、0 JS错误，语法与diff检查通过。
- 配置／数据：无schema、环境变量、DNS、代理或密码变更，不操作正式用户权益。只使用本轮临时登录设备和既有无席位测试入口；结束撤销设备并核对台账。
- 发布身份：不可变tag archive构建；最终SHA由tag给出。先fetch确认main无并行漂移，再合并集成代码、push main与tag。GitHub仅构建镜像，不自动部署服务器。
- 目标：root@198.12.92.210，/opt/chat-mirror/releases/v1.8.8-beta25；读取运行容器Compose project label（当前v188-beta23），不根据版本目录猜测项目名。env/data沿用原目录。
- 发布前先构建，保留beta24镜像和SQLite在线备份（integrity_check）；再切换容器。回滚可重指beta24镜像并按原Compose重建，不恢复整库覆盖新交易。
- 上线验收：源码指纹、stamp、健康、HTTP、日志、数据库；同一Mac直连公网，每页10次点击到准确标题可见；验证无document重载。Plus／Pro合法测试入口各连续两条消息；Plus独享有正式占用时保持拒绝。
- 边界：缓存命中不代表服务端数据永久不变；远程撤销在下一次鉴权发现。不将SPA中仍指首次文档的NavigationTiming误作每次切页的TTFB或字节数。
- 证据：主仓库ignored work/navigation-release/；私密设备文件仅保存在本机ops目录，不进入Git。

## beta25 生产结果

- tag `v1.8.8-beta25` → `07de6bcfc7ab9e44a2f077ee5a4c81563ebdcadb`，main与标签已push，GitHub镜像构建成功。运行镜像 `sha256:1dfd7448d2de84a0a698e0747eb2d4d9730e17df66ac1ea8c140cc03fd86313a`，stamp `20260921T050852Z-44ed67c7a928`，源码指纹 `44ed67c7a928` 与tag archive构建目录匹配；Docker healthy、官网HTTP 200、四个SQLite完整性正常。
- 备份 `/var/lib/chat-mirror-deploy/backups/v1.8.8-beta25`，旧镜像beta24及rollback-20260921T050852Z保留；沿用真实Compose project `v188-beta23`，无配置或生产数据迁移。
- 同条件各10次点击到准确内容可见：套餐639→68ms、订单398→74ms、使用记录587→74ms、Dashboard437→73ms；40次切页没有document请求、没有JS错误。首个套餐点击预加载未完，仍618ms，不计作瞬时命中；390px无溢出。详见 [网站切页报告](docs/WEBSITE_NAVIGATION_PERFORMANCE.md#生产对照beta24--beta252026-09-21)。
- 本地最终全仓4730 passed / 270.22秒；9类浏览器导航、6项隔离交易检查通过。覆盖草稿、表单method同名控件、CSV、mock支付返回、订单变更、跨标签退出；真实生产不调用支付、不创建订单或占用席位。
- Plus拼车连续两条成功，冷／热准备可发送17.34／6.76秒。Pro首次冷准备9.91秒、第一条成功，第二条收到上游403“Unusual activity”，原始失败保留；间隔后复验连续两条成功，冷／热准备11.66／5.33秒。仅本次冒烟样本，不作为新聊天性能统计；未重跑深度研究／下载四组合矩阵，也不宣称已消除上游风控。
- 发布后0 ERROR、0 traceback；88条warning及观察到的Pro403不因日志level而被抹去。公共缓存767项。正式有效席位仍1，测试用户订单仍2、试用总3已用1；本轮临时设备已撤销，私密凭据文件已移除。任务Chrome/helper为0，本地测试服务已停止。
- 证据：ignored `work/navigation-release/` 下 deploy.log、runtime.json、owner-audit.json、comparison.json、browser-final/results.json、supplement.json、full-suite-green.log、measurements-beta25-chat.json、measurements-beta25-pro-recheck.json。正文不含账号凭据。

# 2026-09-21 网站切页与聊天启动性能发布

状态：LIVE（启动异常后复验通过，保留异常证据及 Plus 独享生产缺口）。用户明确要求两项优化 push 并部署、复测服务器速度；沿用已确认公开个人服务范围。本轮发布 v1.8.8-beta24，兼容远端 beta22 支付返回登录态与 beta23 待开通展示修复。

- 候选：性能分支合并 origin/main aee97e3 后发布；tag 确定最终 SHA，不移动旧 tag。
- 等价隔离验收：本地完整功能、四入口冷热浏览器、研究导出、4713 项全仓通过；合并后全仓 4719 passed / 225.16 秒；git diff --check 通过。
- 配置／数据：沿用 beta23 Compose、env、data；无配置或 schema 迁移，不修改用户套餐、席位和正式订单。公共资源磁盘缓存按代码版本隔离，私人 HTML/API 不缓存。
- 发布：tag archive 上传后构建，先保留 beta23 镜像并 SQLite 在线备份通过 integrity_check，再重建容器。GitHub CI 只构建镜像，不自动部署该服务器。
- 回滚：保留 chat-mirror:v1.8.8-beta23 和旧 Compose，重新标记 local 后重建；不恢复整库以免覆盖上线后交易。
- 生产验收：实际源码指纹／stamp／容器健康／日志；临时测试设备使用既有无席位四入口，前后同网络测速、真实连续两条消息；套餐／订单／用量切页。结束撤销本轮设备并关闭浏览器。
- 性能证据：ignored 主仓库 work/performance-release/，报告同时标明网络路径、样本量、冷浏览器与热浏览器，失败不剔除为成功。

## beta24 生产结果

- tag `v1.8.8-beta24` → `d48dd2587f3afbdc7b4530ac49c0961d6eb41444`，main 和标签已 push，GitHub 镜像构建成功。容器镜像 `sha256:ad259ac27ca00ed7ac2229fe8aa04a09361e06b1cf9da6b84d614a5bce17d493`，stamp `20260921T032555Z-05e483b3399d`，源码指纹 `05e483b3399d` 与 tag archive 匹配。Docker healthy、官网 HTTP 200、四个 SQLite 文件 integrity_check 均正常。
- 备份 `/var/lib/chat-mirror-deploy/backups/v1.8.8-beta24`，旧镜像 `chat-mirror:v1.8.8-beta23`／`chat-mirror:rollback-20260921T032555Z` 保留。第一次切换因误用 Compose 项目名 chat-mirror 而被 Docker 拒绝，旧服务未中断；实际沿用现存项目 **v188-beta23** 后重建成功。后续操作须读容器 Compose project label，不能从版本目录猜项目名。
- 主矩阵 beta23／24 各 24 次尝试，正常三入口冷热各 3 次；Plus 独享因同账号已有正式占用拒绝，两版一致，没有解绑正式席位。稳定阶段 Pro 冷可发送约 32→10 秒、热约 26–33→5–6 秒；Plus 热约 24.5→5.7 秒。套餐切页 1.26→0.65 秒，订单 0.55→0.40 秒，用量 0.59→0.58 秒，不能声称全部页面都明显提速。
- 启动首个 Plus 样本出现代理 ProxyError、网页凭据维护暂不可用，第二条失败且下一次热入口 503；随后维护恢复，Plus 独立复验两条成功（冷 11.08 秒、热 8.34 秒），Pro 拼车／独享两条均成功。初始失败不抹除，不把 Plus 独享本地通过扩大为生产通过；本次未重跑研究／下载全矩阵。
- 日志从启动起 1 条实际 ERROR（上游 ProxyError）、0 traceback；末次最近 2 分钟 0 ERROR／traceback。存在代理探测、被限制的辅助接口和历史后台任务 warning，不能表述为日志完全无异常。公共缓存 766 项、48,173,351 字节，磁盘命中已观测。
- 测试用户无新增订单、正式席位或试用扣减：总有效席位 1，测试用户订单 2、试用总3已用1。临时设备已撤销且凭据文件移除；本轮 Chrome 与 helper 进程 0 残留。桌面和390px套餐页无溢出。
- 详细数字／方法／失败率：[聊天性能报告](docs/CHAT_ENTRY_PERFORMANCE_PLAN.md#2026-09-21-生产发布与同条件复测beta24)、[网站切页报告](docs/WEBSITE_NAVIGATION_PERFORMANCE.md#2026-09-21-生产对照beta23--beta24)。原始证据为 ignored `work/performance-release/`，合并全仓日志在 `work/chat-entry-implementation/work/performance/integration-release.log`。


# 2026-09-20 全池检测与列表删除

状态：LIVE。沿用本轮号池上线授权，不可变 tag `v1.8.8-beta15` 已发布；主 Agent 独自完成。

- 工具栏改为「检测全部账号」，读取未筛选、未分页的在役账号快照；无需勾选，确认时显示总数，执行使用同一份账号 ID，归档账号不参与。
- 列表新增操作列和「删除」，弹窗显示账号邮箱，复用现有删除原因、占用检查和 7 天回收站。取消不删除，有席位／在途试用仍拒绝删除；同身份重复凭据按原逻辑一同移除。
- 仅修改两份模板和操作说明，无后端算法、schema、配置或数据迁移。183 项相关测试通过；隔离库浏览器在筛选只显示 1 行时完成全池 25 个账号检测（超过默认每页 20 条），验证取消删除、占用拒绝、空闲账号删除与回收恢复，桌面／390px 无溢出和 pageerror。
- 发布采用 tag archive，保留 beta14 镜像与 SQLite 备份。线上验证全部检测进度和结果、列表删除入口及确认取消；不删除真实号池账号。聊天路径沿用 beta13 真实验证，不重复发送消息。
- 证据：ignored `work/pool-actions/`，包含 tests.log、browser-results.json 与浏览器截图。

## beta15 生产结果

- tag `v1.8.8-beta15` → `b19c076080a843eef9809ffaa183d37f421a46ac`；源码指纹 `f398a978fb73`，运行镜像 `sha256:cf1e66026901a51ece367038b4ccd9dce4e34ec5aafb4c8c02e769dc27d0adba`。build stamp `20260920T031534Z-f398a978fb73` 与运行源码匹配，Docker healthy、官网 HTTP 200。
- 公网浏览器实际登录，4 行均有删除入口；打开无占用账号的删除确认框显示对应邮箱，取消后原账号保留。没有删除生产账号；实际删除与回收恢复在隔离库验证。
- 在线筛选只显示 1 个账号、未勾选任何项，点击「检测全部账号」预览为全部 4 个，确认后任务完成 4/4。结果为 2 个 passed／ok、1 个 failed／invalid_credential、1 个 inconclusive／upstream_error；任务完成不等于全部账号健康。前端无 pageerror，390px 无横向溢出。
- 15 条原始凭据和 18 项商品保持，SQLite integrity_check 正常；新进程日志 0 ERROR、0 traceback。回滚镜像 `chat-mirror:rollback-20260920T031534Z`；备份 `/var/lib/chat-mirror-deploy/backups/v1.8.8-beta15`。没有生产数据或配置迁移。
- 证据：本地 ignored `work/pool-actions/{tests.log,browser-results.json,live-results.json,runtime.json,deploy.log}`，原始截图和私密日志不进入 Git。

# 2026-09-20 号池健康检测修复

状态：LIVE。沿用用户对本轮号池实现、commit、push 和部署的授权；不可变 tag `v1.8.8-beta14` 已发布。主 Agent 独自完成。

- 根因：手动检测藏在详情底部，输出面板被抽屉遮挡；已有共享配置失败证据仍显示“待检测”。自动导入队列只处理新导入，历史账号不应被界面误写成正在排队。
- 修复：列表与详情顶部直接检测，工具栏检测所选账号；原有 SSE 检测改用顶层对话框，展示进度、中文结果和连接中断。每个凭据代次保存最近结论，刷新可读；旧凭据和旧时间结果不能覆盖新结论。
- 不变：新导入自动资格检测、现有健康／凭据维护、冷却恢复和人工停用边界；检测不发送聊天消息、不换用户账号。健康探测成功不替代导入资格或共享配置检查。无 schema migration；描述性结果存入既有 meta 表，不改变账号身份和分配算法。
- 验证：原始三个回归先失败；修复后账号管理、库存、健康恢复、检测维度和自动导入等 342 项通过。隔离库浏览器验证列表与详情检测、结果置顶及刷新持久、两账号批量检测、桌面与 390px 页面。
- 发布：由 tag archive 构建，保留 beta13 镜像与 SQLite 备份；env/data、商品、管理员密码和 Cloudflare 保持。上线后真实后台点击历史未通过账号，核对 SSE 结果、页面读回、数据库完整性、运行版本和日志。若上游凭据无效，明确记录检测失败，不把恢复账号当成按钮修复的验收条件。
- 证据：ignored `work/pool-health/`；修复后沿用 beta13 真实双档聊天证据，本次不改镜像聊天路径。

## beta14 生产结果

- tag `v1.8.8-beta14` → `f71579f552c9fe24ccd8e311a424bd33b2290c50`；运行镜像 `sha256:6b864cc0d9bbf955217fa0e774913eff676789da6283b742f64d2408c6bbab6f`，源码指纹 `6566b0eb8279`，build stamp `20260920T025358Z-6566b0eb8279`。运行源码匹配、Docker healthy、官网 HTTP 200。
- 真实后台登录后 4 个账号各自都有检测按钮，批量入口可见。实际点击原“待检测”历史账号，SSE 返回 `failed / invalid_credential`，弹窗显示“凭据失效，请更新账号 JSON”；刷新后最近结果仍在，账号显示“检测未通过”。这证明检测已可用，旧凭据没有因此恢复；需以有效 JSON 更新。
- 线上桌面／390px 弹窗可见，无页面错误或横向溢出；本地额外通过详情覆盖层、两账号批量检测、过期结果拒绝写入。342 项定向回归通过（5.46 秒）。
- SQLite 完整性正常，15 条原始凭据、18 项商品保持；新进程日志 0 ERROR、0 traceback。回滚镜像 `chat-mirror:rollback-20260920T025358Z`，备份 `/var/lib/chat-mirror-deploy/backups/v1.8.8-beta14`。描述性检测结果在既有 meta 表，回滚无需恢复旧数据库。
- 证据：`work/pool-health/{red.log,regression.log,browser-results.json,live-results.json,runtime.json,deploy.log}`，均为本地 ignored 文件。原始截图和运行日志不进入 Git。未重跑真实聊天，沿用未修改路径的 beta13 双档两轮证据，不把检测发布称为全部上游故障已修复。

# 2026-09-20 号池管理发布

状态：LIVE（号池线上操作和双档聊天复测通过；首次资源加载失败如实保留）。用户明确批准 PRD §10 并要求实现后 commit、push、部署；主 Agent 独自完成。生产版本 `v1.8.8-beta13`，实现已推送 main。

- 变更：稳定身份归并、统一库存／可售余量、可点击席位与用户反查、停止新增／归档、持久换号预览与逐项确认。订单占位、首次交付和换号共用选号；总览和容量入口采用新口径。原 ST+AT 导入自动检测流程沿用。
- 等价隔离验证：生产 SQLite 在线备份通过 integrity_check；副本保留 15 条原始账号行，展示为 4 个身份。浏览器查看生产副本账号及当前乘客归属通过；合成库验证真实管理操作和批次换号。400 账号／1,200 占位快照本机约 0.21 秒。
- 本地验证：全仓 4,631 项通过（223.04 秒）；其后轮换稳定性、整组软删除及健康说明等最后跨模块定向验证 199 项通过。浏览器覆盖登录、列表分页、双档用户搜索、席位定位、换号预览与执行、暂停恢复、备注、归档恢复、导入更新与重开进度、容量同源及窄屏溢出。
- 发布方式：从不可变 tag git archive 构建，沿用服务的 env/data 和 Compose；先构建再切换，保留旧镜像，创建新数据库备份。没有生产数据清理或迁移；控制状态与换号记录按管理员操作写入已有 meta 表，权益操作沿用原表。
- 风险与回滚：共同选号路径变更已跑交易／席位回归。保留 beta12 镜像，回滚时不以旧整库覆盖新订单；beta12 不认识新增暂停／归档元数据，若上线后已有此类处置，回滚前需核对供给控制，不能盲目恢复旧分配行为。
- 生产冒烟：核对 tag／指纹／运行镜像／健康／错误日志；管理员实际登录，4 账号及归属、容量入口、可逆备注写读恢复、18 商品保持；用隔离试用账号各跑 Plus／Pro 实际回复，测试结束撤销这些账号会话。不上真实支付，不改 SMTP、Cloudflare、DNS 或管理员凭据。
- 证据：本地 ignored `work/pool-implementation/`。历史旧绑定保留，准确计入算法占位并标明未关联身份；旧 Pro 凭据缺少合格证明时仍不可售，不以 UI 去重冒充修复了其上游健康。

## beta13 生产结果

- 不可变 tag `v1.8.8-beta13` → `ebcdc37310d76446c5a5942768e44b43a40a56fb`；源码指纹 `1e119ea136a3`，运行镜像 `sha256:48896150404dec9ca4bf98a414acde2a5e9e8f4ce6f7f19bb74ad6ef314dd526`。build stamp `20260920T021805Z-1e119ea136a3` 与运行源码匹配，Docker healthy、官网 HTTP 200。
- 真实浏览器登录后台，15 条凭据归并为 4 个账号；实际乘客搜索与席位定位、容量同源、备注写入／刷新读回／恢复原值通过，390px 无横向溢出。后台页面无 pageerror。暂停、归档与批次换号在隔离库验证，不为冒烟迁移生产用户。
- 初次聊天冒烟 Plus 等待输入框超时、Pro 等待回复超时；同期日志有两次官方 CDN 静态 JS 经代理下载失败（ProxyError／502）。同版本复测 Plus、Pro 各连续收到两次真实回复，输入框仍可用、账号入口可见、退出回 Dashboard。复测无 502，但不能据此保证首访永不受代理或上游影响。
- 双档聊天复测仍观察到拼车禁用功能的 403／对应客户端异常、预准备 422、onboarding 404、sentinel ping 400，未阻断真实回复；不宣称全部请求零错误。商品 18 项价格逐项显示正确；Plus 3 人车无库存时结算返回 409 并保留 ¥51 价格，未创建真实支付订单。
- 数据库 integrity_check 通过，15 条原始凭据和 18 项上架商品保持。两个临时用户已封禁并撤销会话，记录保留；两档均读回总次数 3、已用 2，未对首次超时补扣或重置额度。新进程日志无应用 traceback，两条 ERROR 对应前述静态资源代理故障。
- 备份 `/var/lib/chat-mirror-deploy/backups/v1.8.8-beta13`；回滚镜像 `chat-mirror:rollback-20260920T021806Z`。无生产数据清理、schema migration、SMTP／Cloudflare／DNS／密码变更。旧版不理解暂停／归档控制，回滚前须核对这些控制状态。
- 证据：本地 ignored `work/pool-implementation/` 下的 `live-admin-results.json`、`online-smoke-results.json`（首次失败）、`online-recheck-results.json`（复测通过）、`runtime.json`、`deploy.log`；另有隔离库浏览器与全仓／定向回归记录。原始截图、日志、数据库和凭据不进入 Git。

# 2026-09-20 发布记录

## v1.8.8-beta12：管理员直接密钥登录

状态：LIVE（本次发布冒烟通过，既有上游限制见下文）。用户明确要求删除管理员 Cloudflare 人机验证，并不使用 IP 白名单。现场白名单已为空，不改密钥、IP 配置或普通用户的 Turnstile。

- 只移除后台登录页小组件、外部脚本和后台提交的 siteverify；保留密钥校验、登录失败锁定、限流、会话 Cookie 和后台写入 CSRF。
- 登录新契约先运行得到 4 个失败；修复后后台登录／总览／前缀 72 项通过，限流／鉴权／用户 CSRF／后台用户与配置 95 项通过。用户普通登录／注册代码未改动。
- 延续 beta11 已通过的 18 项价格、1／3／6 天保留期、Swiss 页面和双档真实聊天结果。新不可变 tag 为 `v1.8.8-beta12`，从验收 main 构建；不重复执行商品替换。
- 生产保留 beta11 回滚镜像及 SQLite 备份。发布后实际填写管理员密钥登录，检查后台首页、商品目录、桌面／手机页面；核对无 Cloudflare 请求、未授权入口仍需登录，服务健康与目录不变。

### beta12 生产结果

- 不可变 tag `v1.8.8-beta12` → `24e10a5e55601c11a2eea5128681e7c766dea680`；源码指纹 `5bee9acb81a1`，运行镜像 `sha256:b2192ec145b8806498f7d7e9e892fb64ccd7257e1fc6d8150a4665f2a6353e7a`。Docker healthy，官网 200，build stamp 与运行源码一致。
- 公网浏览器实际输入现有管理员密钥登录成功；未登录访问仍转登录页，Cloudflare 请求数为 0。后台目录显示 18 项，桌面／390px 手机检查通过，无横向溢出。
- 运行配置确认 `ADMIN_IP_WHITELIST` 为空，普通用户 Turnstile 保持配置。无密钥变更，无数据库／商品二次迁移；读回 18 项价格全部正确，SQLite 完整性通过。新进程日志无 ERROR／traceback。
- beta11 的真实双档两轮聊天证据按未改动模块复用；本次仅后台登录相关改动，167 项定向回归通过。两个专用试用账号已封禁并撤销会话，记录保留。
- 回滚镜像 `chat-mirror:rollback-20260919T163225Z`；备份 `/var/lib/chat-mirror-deploy/backups/v1.8.8-beta12`。后台登录、运行身份和配置证据见 `work/pricing-release/{admin-smoke-results.json,runtime-beta12.json,deploy-beta12.log}`。
- 不将本轮通过外推为所有官网交互或真实资金验收。Plus 历史冷读可能受上游 429 影响；定价与管理员登录发布没有改动这一边界。

## v1.8.8-beta11：Swiss 界面与试运营定价

状态：PRODUCTION_DEPLOYED（用户页面和双档聊天通过；管理员验证码按用户新要求由 beta12 去除）。用户已接受本轮页面与视口修复，明确授权 commit、push、服务器发布及新价表生效；随后确认所有账号为测试账号，旧商品直接删除。本次由主代理独自执行。

- 基线包含 `3afaaf8` 的历史缓存修复和用户并行 main 提交；发布前 fetch 比对，禁止 force push。Swiss 用户／管理员界面、精简文案与原生浏览器视口修复随本次一起上线。
- 目录仅保留 PRICING.md 的 18 项人民币商品（Plus／Pro × 5人／3人／独享 × 7／30／90天），默认 30 天；新保留期 1／3／6 天统一生效。一次显式事务替换，不在每次启动覆盖管理员价格。
- 等价隔离验证：生产 SQLite 在线备份经 integrity_check，下载副本演练替换；18 项准确、幂等、订单行不变。独立本地 mock 环境通过注册、18 项选择、默认 30 天、桌面／手机、购买和续费。真实资金不在本次验收范围。
- tag `v1.8.8-beta11` 从最终验收 main SHA 创建，使用 git archive 构建 `/opt/chat-mirror/releases/v1.8.8-beta11`。复用 env/data，DNS、Nginx、SMTP、Cloudflare 不变。
- 构建期间旧服务继续运行；切换时停止应用写入，生成最新 SQLite 备份，核对目录 fingerprint 后原子删除旧商品／写入新商品，启动新镜像。若目录漂移则停止替换并核实。
- 回滚保留 beta10 镜像与私有备份。目录回滚仅恢复 plan_catalog，不以旧整库覆盖新订单。代码回滚会恢复旧保留期规则，须同时核对。备份位于 `/var/lib/chat-mirror-deploy/backups/v1.8.8-beta11`。
- 生产验证：不可变 tag／源码指纹／运行镜像、Docker 健康、页面与日志；只读逐项校验价格、旧 SKU 不再售卖；用户与管理员浏览器页面、双档真实试用回复与退出。不得触发真实扣款。
- 本地全仓 `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -o addopts= -q tests --tb=short`：4635 passed / 226.37 秒。浏览器额外通过 Pro 周卡购买后改月卡续费，Plus／Pro 两份权益与入口并存。
- 原始证据位于 ignored `work/pricing-release/`。已知 beta10 Plus 历史冷读上游 429 不由此定价／UI 发布解决，不能宣称官网全部交互无误。

# 2026-09-19 发布记录

### beta11 生产证据

- tag `v1.8.8-beta11` → `3f7adeeebed46b3adddc6e8af69a04ee288bc51e`；源码指纹 `ba4dc760ba83`，镜像 `sha256:b3220685b36fc5f26651b3f0d7ee4b597732e3d4c903b77dc75df078ce90280b`。运行 healthy、官网 200、build stamp 与源码匹配。
- 正好 18 项商品，全部价格逐项读回一致；旧 12 项已删除，数据库完整性正常，切换前备份有效。线上浏览器选择 18 项与结算 ¥51 正确。
- Plus／Pro 独立试用各连续收到两次真实回复；回复后输入框在窗口内、账号入口可点、退出回 Dashboard。数据库分别记录总次数 3、已用 2。无应用 traceback；共享功能 403、上游预准备 422／sentinel ping 400 有观察记录，不称所有请求零错误。
- 管理员密码提交被现有 Turnstile 以“请完成人机验证”拒绝，等待验证仍超时；不是密钥失败。用户随后明确要求取消该验证，继续 beta12 发布。

## v1.8.8-beta10：历史读取限流缓解

状态：PRODUCTION_DEPLOYED。镜像侧修复已发布，Plus 冷读仍有上游 429，完整双档历史验收未通过；不标为 LIVE。沿用用户对当前线上故障修复、Push 和部署的授权。

- 证据：Plus 历史接口真实返回 `429 / Too many requests`，官方 Chrome 同账号也复现；Pro 对照可连续读取。Cookie、UA、代理出口的对照没有得到稳定根因，不把这些猜测写成结论。上游未提供 Retry-After。
- 修复：用户/账号/权益代次隔离的已完成历史内存缓存、并发合并、429 后抑制即时旧接口回退；历史读取建立 Chat 类型证明，续聊不重复分类读取。缓存命中仍过归属和权益检查，进行中会话不缓存，写入及流结束失效。未因未证实的 Cookie/请求头假设改变身份转发。
- 定向回归 251 项通过；会话/Work/轮换边界组合 129 项通过、2 项失败。原始 HEAD 的独立归档重放同一组合也是同样两项失败，原因为测试导入顺序使 catch-all 先注册；TC-001 单独运行通过。没有修改受保护验收测试。
- 本地真实 Plus/Pro 已分别通过打开历史、刷新命中缓存并原会话续聊；Plus 另一条首次读取仍有 429。上游限制仍存在，不能将此次更改称为所有历史请求已经零错误。原始证据仅留 ignored `work/history-rate-debug/`，不提交凭据或用户会话截图。
- 最后定向回归 173 项通过。Plus/Pro 原会话续聊成功；Plus 发送后刷新已失效旧缓存，但首次新读仍观察到 429，未使用旧缓存掩盖新消息。
- 从新的不可变 tag 构建，发布目录 `/opt/chat-mirror/releases/v1.8.8-beta10`。复用 env/data，先备份 SQLite 并 integrity_check；无数据库迁移、无 DNS/Nginx 变更。保留 beta9 镜像和数据，回滚不得覆盖新用户数据。
- 发布后核对版本、指纹、健康和日志，逐档检查真实历史、缓存命中及续聊。上游首次读取若仍限流，按实际结果记录，不宣称完整双档验收通过。

### beta10 生产结果

- 不可变 tag `v1.8.8-beta10` → `3afaaf885242886300a038136de6d67fe0907ab4`。源码指纹 `19c927154b25`，运行镜像 `sha256:04ce24261a595b9f6901167e92a14ad040c216d8ea001743eca8a4e8bb598bba`。Docker healthy、官网 HTTP 200、build stamp/镜像源码均匹配。
- 备份通过 SQLite integrity_check；无迁移。回滚镜像 `chat-mirror:rollback-20260919T143435Z`，备份 `/var/lib/chat-mirror-deploy/backups/v1.8.8-beta10`。
- 真实付费用户 Pro：连续切换两条历史 200，刷新 `X-History-Cache: hit`，正文正常。Plus 冷读 429，冷却后的第二次浏览器复查仍为 429。没有换用户绑定账号、清记录或将旧内容伪装成新读取成功。
- 两个独立生产试用账号各完成一条真实回复并退出回 Dashboard，随后封禁并撤销会话；记录保留。试用结果详情由原有 experience_runner 路径处理，刷新为 404；此路径排除在本次付费历史缓存之外，不能把试用刷新计为历史验证成功。
- 本地双档历史刷新命中并续聊成功；发送后 Pro 冷读新回复成功，Plus 冷读被上游限流，证实旧缓存已失效。证据在 ignored `work/history-rate-debug/{online-results.json,online-plus-recheck.json,online-smoke-results.json,local-continuation-results.json,deploy.log}`。
- 未解决：这只 Plus 上游账号的历史读取可用性。官方 Chrome 同账号同样 429，响应无 Retry-After；Cookie、UA、出口改变均未得到稳定改善。不能据此断言具体官方限流维度或恢复时长。不要反复刷新、自动换用户账号或删除历史；后续应在冷却后做低频官方/镜像对照，若持续失败，再由管理员决定处理该上游账号或换号（换号不保证原历史可读）。

## v1.8.8-beta9：发送准备误锁热修复

状态：LIVE（本轮发送准备恢复与真实聊天冒烟通过）。沿用用户修复线上故障和发布的授权；主代理独自执行。公开个人服务的局部浏览器修复，不变更数据库、账号权限、代理、DNS 或套餐。

- 现场发现准备提示一直失败，但主动重查 models/init 均返回 200；Nginx 最近访问中有一次 init 502。另用浏览器稳定复现“调用方读完 JSON 后 abort，异步 clone 被取消”的误锁；没有把事后探测当成原请求完整追踪。
- 初始化响应先完成检查再交回官方客户端，避免取消竞态；仅 models GET／init GET、POST 对网络 TypeError 和 502/503/504 最多重试两次。401 等鉴权失败、消息生成均不重试，保留原请求内容与取消信号。
- RED：abort-after-read 一项失败、transient-init／models 两项失败。修复后相关 UI／Work／车型边界 **127 passed／18.34 秒**。本地 Plus／Pro 各故意注入一次 init 502，恢复后完成连续两条和刷新后的第三条真实回复。预准备 422 和部分历史读取 429 已留证，不能称所有官方请求零错误。
- 从不可变 tag `v1.8.8-beta9` 构建；目录 `/opt/chat-mirror/releases/v1.8.8-beta9`，复用私有 env/data，先做 SQLite backup／integrity_check 并保留 beta8 回滚镜像。本次无需数据库迁移或 Nginx 修改。
- 发布后必须核对镜像／源码指纹、healthy、官网 HTTP 200、线上双档初始化失败恢复及真实续聊；保留用户当前草稿，不替用户发送内容。测试账号收尾封禁并撤销会话。
- 本地证据位于 ignored `work/composer-ready-debug/`，包括 `probe.json`、`local-recovery-results.json`、`targeted-tests.txt` 和截图。

### beta9 上线结果

- 不可变 tag `v1.8.8-beta9` 指向 `b3be53d`；运行源码指纹 `584f1819bff3`，镜像 `sha256:fbab2117026be5e2d2c849ef60705fad71d094db711ad7ec9958dede20dad1b4`。Docker healthy，官网 HTTP 200，运行版本与归档源码一致。
- SQLite 备份 integrity_check 通过；无迁移。回滚镜像 `chat-mirror:rollback-20260919T125354Z`，备份目录 `/var/lib/chat-mirror-deploy/backups/v1.8.8-beta9`。
- 用户原页面已加载新脚本，草稿原样保留。通过在官方处理器之前取消探测事件，验证发送前置检查已放行；没有代用户提交草稿。
- 线上 Plus／Pro 均通过一次人为 init 502 后自动恢复并收到真实回复。Pro 一次完成三次回复、刷新续聊、第四次阻止和退出；Plus 首次刷新续聊等待超时，后台确认未提交且未扣次，随后重新进入同一历史会话、刷新并成功完成第三次，第四次正确阻止，退出正常。不能把第一次超时改写成一次全绿。
- Plus 复测观察到历史详情 429、预准备 422，随后历史详情恢复 200，正式生成 200／终结完整；这些不是已证明全消除的问题。此次没有修改这些端点，也不把它们归因为发送准备检查。
- 两个专用生产测试用户已封禁、会话撤销、记录保留；含会话的本地证据权限 0600。其余用户与正式席位未改动。
- 证据：`work/composer-ready-debug/online-pro-result.json`、`online-plus-resume-result.json`、`user-page-restored.json`、`deploy.log` 和截图。初次 Plus 超时有工具记录及只消耗两次的后台读回；重新验证没有补写测试额度。

## v1.8.8-beta8：静态资源与续聊修复

状态：LIVE（本轮上线冒烟通过；首访速度仍有优化余量）。用户要求修复线上加载、图标缺失和第二条消息失败，并进行完整浏览器验证；沿用本会话的 Push／部署授权。实现提交 `04ff325`、`eb5a74a`，发布版本 `v1.8.8-beta8`。只从此不可变 tag 的 archive 构建。

- 本地全仓 4566 passed / 203.34 秒；Plus/Pro × 拼车/独享各完成 3 条连续消息、刷新后第 4 条；新注册 Plus 试用 3 次成功，第 4 次阻止。
- 缓存公共 CDN 资源，保留 SVG/字体/wasm 原始字节；私人响应仍 no-store。合并并缓存已经核实的 Chat 类型，空预准备不再误报模型缺失。
- 新浏览器输入框 Plus 1.90 秒、Pro 1.79 秒；热加载 0.45/0.51 秒，动态可发送就绪 2.19/2.59 秒。这是本地真实上游测量，不冒充公网速度。证据位于 ignored `work/chat-fidelity-debug/`。
- 发布目录 `/opt/chat-mirror/releases/v1.8.8-beta8`；沿用 `/opt/chat-mirror/.env` 和 data；无数据库迁移。先备份 SQLite 并 integrity_check；保留 beta7 镜像。
- 仅在 ChatShare mirror HTTPS server 引入 `chatshare-static-compression.conf`；压缩 JS/CSS/SVG，不压缩 SSE。先 nginx -t，后 reload。配置备份 `/var/lib/chat-mirror-deploy/backups/v1.8.8-beta8`。
- 上线必须验证版本/镜像指纹、healthy、日志及 Plus/Pro 多轮、刷新续聊、缓存和退出。失败则保留证据，不宣称 LIVE；回滚旧镜像及撤销压缩 include，不覆盖新用户数据。

### beta8 上线结果

- `main`／不可变 tag 指向 `3921946`；运行镜像 `sha256:44d978a8320dba63832fa814f75c27d3cacd15288b600c13c7e1e327d210aa3f`，源码指纹 `275399fe5155`。容器 healthy，带官网 Host 的 `/signin` 返回 200。备份通过 integrity_check，本次无迁移。
- Plus／Pro 各完成三次真实回复，第三次刷新后续聊；第四次试用被阻止。发送图标恢复，桌面／手机截图已留档，退出返回 Dashboard。开启 HTTP/2 后又分别通过一条真实流式回复及退出。
- 镜像 HTTPS server 启用 HTTP/2 和静态 gzip，`nginx -t` 通过，浏览器实际协议为 `h2`。API／私人页面不做共享缓存，SSE 不压缩。应用仍为 beta8；Nginx 配置是本次配套变更。
- 公网浏览器实测：Plus／Pro 首访输入框约 4.8–5.4 秒，热访约 1.1–1.9 秒；完整发送准备首访约 12–13 秒，热访约 5.2–5.5 秒。相比原复现的 9.57 秒输入框／25.7 秒准备已改善，但不能宣称首访秒开。首访指新的浏览器缓存，服务器公共资源缓存已预热。
- 同一 Plus 浏览器冷／热静态传输约 7.09 MB／36 KB，349／353 条资源、零静态失败。临时 Nginx 计时确认热访 `conversation/init` 服务端处理约 4.01 秒；这里包含应用和上游耗时，尚不能归因于官方单一环节。动态初始化不能用旧状态缓存代替。临时计时配置已撤下。
- 证据：ignored `work/chat-fidelity-debug/` 中 `online-*-result.json`、`http2-chat-result.json`、`http2-timing-*.json`、`server-timing.log`、截图和 `full-regression-final.txt`。全仓 4566 项结果对应本次应用源码；之后仅改 Nginx 配置和文档。
- 四个本轮／前轮生产测试用户已封禁并撤销会话，记录保留，未占用正式席位。含浏览器会话的本地文件权限为 0600。
- 回滚镜像 `chat-mirror:rollback-20260919T120538Z`；Nginx 备份与数据库快照位于 `/var/lib/chat-mirror-deploy/backups/v1.8.8-beta8`。回滚不得覆盖上线后的用户数据。

## v1.8.8-beta7：前次发布


状态：LIVE（本次发布冒烟通过）。用户已明确授权 Push、服务器部署、邮箱与 Cloudflare 配置及管理员凭据更新。

候选：main 的 0d8aa45（五个新增提交），发布版本 v1.8.8-beta7。发布仅使用该不可变 tag 的 Git archive，保留线上数据与私有配置，不上传本地测试库。

## 验证与配置

实现证据：全仓 4549 项通过；后续订阅接口 129 项、最终界面 101 项通过。浏览器已验证 Plus/Pro × 拼车/独享的入口、设置、消息及退出。

服务器现有 SMTP TLS 登录已通过（235）；沿用真实 SMTP 与 Turnstile 配置。补齐官网、Plus、Pro origin；轮换 ADMIN_PASSWORD，凭据仅存仓库外私有文档。

## 迁移与回滚

服务器四个 SQLite 库已用 backup API 备份并通过 integrity_check。配置备份位于 /var/lib/chat-mirror-deploy/backups/20260919；数据库快照位于 /opt/chat-mirror/data/release-backup-20260919。离线迁移演练发现旧订单币种缺失、六个账号绑定悬空，需核实修复后复跑。

部署前保留当前镜像 rollback tag。发生故障先停止切流，保留新写入；不直接用旧数据库覆盖新数据。

## 上线验收

核对 tag/SHA、镜像指纹、健康、日志；验证新管理员口令、官网 Dashboard、Plus/Pro HTTPS 入口与真实聊天、退出回官网、Turnstile 与 SMTP。真实支付尚无已核实的渠道，生产环境不得启用 mock 收款。

## 发布结果

- GitHub main 与不可变 tag `v1.8.8-beta7` 已推送，应用 SHA `e43c068`。
- 运行目录 `/opt/chat-mirror/releases/v1.8.8-beta7`，镜像 ID 前缀 `b39c095fa594`，源码指纹 `484683dff376`。回滚镜像 `chat-mirror:rollback-20260919T101107Z`；正式环境与发布源码指纹一致。
- 旧版价格目录明确按元计价，因此补齐 15 笔对应套餐订单的 CNY；六个悬空绑定均为测试用户，只解除不存在账号的引用。没有删除用户、订单或历史。副本两次迁移结果 `ready`、零冲突；切换前再次备份线上库。
- 四个新增 DNS：Plus、Pro 及各自 `connector-openai-deep-research` 子域，均指向业务服务器，采用 DNS-only。每个主机名均有 Let's Encrypt 证书；未用 Cloudflare 一级通配证书冒充二级子域覆盖。续期后自动 reload Nginx。原官网转发层保持不变。
- Turnstile 原组件只配置 localhost、127.0.0.1、旧域名；在所属账户加入 `chatshare.tv`。真实浏览器已自动完成校验并用新口令登录后台；旧口令接口请求为 401。
- SMTP TLS 登录 235，向配置邮箱自身发送的测试邮件被服务端接受。尚未检查收件箱落件。
- 本地健康 Plus、Pro 通过正式预览/提交导入到线上并均检测合格。修复 Plus 的失联旧代理绑定；实测 16 个默认节点，排除六个不可达节点，原配置已保留。
- 官网 HTTP 200、两个研究 connector HTTP 200、Docker healthy。旧健康探针裸 IP `/login` 被新版域名边界拒绝，现改为带官网 Host 的 `/signin`，仓库模板同步修复且已在容器重放通过。
- 新管理员口令及服务器/转发层凭据仅保存在仓库外私有运维文档，权限 0600。

真实支付仍未配置；生产 mock 仍被禁止。后台现有历史测试权益会占用席位，未擅自清空或作废旧订单。

- 最终浏览器验收：Plus、Pro 均通过官网登录 → Dashboard → 试用入口 → 真实上游回复“部署成功” → 退出返回 Dashboard。证据：`work/release-20260919/plus-online-chat.png`、`pro-online-chat.png`、`admin-online.png`（本地保存，不提交含用户信息的截图）。两名本轮测试用户在验收后封禁并撤销会话，不删除记录、不占付费席位。

# v1.8.8-beta17：Chat Antiban

状态：准备发布。beta16 tag 已冻结于 `e25dddb`，未部署；本次纠正发布证据并同步 Compose 默认配置，使用新的不可变 tag `v1.8.8-beta17`。应用实现与已通过全仓测试的 `94ba236` 相同；新增仅为部署模板和文档。

范围：稳定账号身份、同号凭据轮换、固定号池出口、功能级退避与恢复探针、并发与可取消队列、研究 Start 幂等、研究控制与导出归属、管理员访问保护视图和草稿提示。

本地证据：全仓 4,667 passed；专项研究／保护回归 153 passed。隔离浏览器已验证 Plus／Pro 普通 Chat、两档文件读取、生图和研究自动开始→完成；两档 Markdown／Word／PDF 下载通过，Pro 报告复制通过；队列取消不向上游提交并保留草稿。Pro 手动点击 Start 已补齐：倒计时剩 42 秒时点击，控制 HTTP 200、进度、报告和成功结算均通过。Plus 历史冷读在官方对照也出现 429，不能宣称完整四组合刷新矩阵已通过。

部署配置：`ENABLE_ANTIBAN=true`、`STRICT_IP_BINDING=true`、正常间隔 0、每号并发 5、总等待 10 秒；单 Worker。现网 Compose 有显式覆盖，因此必须同时更新运行 Compose 和 env，而不能只写 env。部署前备份 env／Compose／SQLite 并运行 integrity_check，保留 beta15 回滚镜像；不以旧整库覆盖新数据。

冒烟：校验 tag／源码指纹、Docker healthy、官网 HTTP、数据库完整性、管理员访问保护页、Plus／Pro 登录与普通 Chat。研究在隔离环境验证，不在生产重复提交。若核心 Chat 失败，保持 PRODUCTION_DEPLOYED 并记录原因；不把部署命令成功当作 LIVE。

## beta17 生产验证与 beta18 修正

beta17 已部署于 `0d838860a19baf23e72ea34a840bc23fd1ae0aa0`，源码指纹 `3ef38d7ca61b`，保护层实际启用。首次 Plus 两轮通过；Pro 第一轮通过，第二轮试用 attach 被拒（execution_account_unavailable），随后同一用户重新进入完成剩余两次，没有重置次数。首次后台浏览器遇 ERR_NETWORK_CHANGED，另行复验。不能用后续成功抹掉第一次失败。

排查中复现零间隔缺陷：record_request 仍写入带小数秒的当前时间，整数秒试用分配可能认为冷却尚未结束。零间隔现直接跳过成功冷却写入，保留既有异常退避。新增回归先 1 failed / 1 passed，修复后相关 115 passed。此缺陷已确证；由于原 attach 日志没有细分原因，不断言它是线上那次拒绝的唯一根因。

beta18 候选仅包含上述修正和证据文档；沿用保护配置和备份流程，新不可变 tag，不移动 beta17。最终版本、完整回归和生产复测结果将在下文记录。

## v1.8.8-beta18：零间隔修正与最终线上验证

状态：PRODUCTION_DEPLOYED；页面核心流程通过，扣次复核发现缺口，后续由 beta19 修正。发布 tag `v1.8.8-beta18` 固定于 `854323740f72b4d4c4fd12de46707ebc6bebf1c0`，main 与 tag 均已推送。沿用用户本轮明确的完整实现、测试、Push 与部署授权。

- 全仓 `4669 passed / 227.36 秒`。零间隔回归 RED 1 failed / 1 passed，GREEN 定向 115 passed；最终全仓包含该修复。所有测试由主 Agent 完成。
- 运行目录 `/opt/chat-mirror/releases/v1.8.8-beta18`，镜像 `sha256:0bb54ed3f21107bbfcca97e4f706edd98c277bee043904201dc74cfcc0c614d6`，源码指纹 `adce66359a6a`，构建标记 `20260920T074943Z-adce66359a6a`。生产源码与 tag archive 一致。
- 运行配置：保护与严格出口绑定启用；正常成功间隔 0、每号并发 5、总等待 10 秒、单 Worker。env 和 Compose 同时核实，不依赖模板默认值。
- Docker healthy，官网 HTTP 200，SQLite integrity_check 为 ok；正式账号 2、在售商品 18、占用正式席位 0。启动后首轮检查无应用 ERROR／Traceback。
- 备份目录 `/var/lib/chat-mirror-deploy/backups/v1.8.8-beta18` 保存 env／Compose／SQLite；SQLite backup API 快照均通过完整性检查。回滚镜像 `chat-mirror:rollback-20260920T074943Z`（beta17）。无数据库 schema 迁移，不用旧整库覆盖新写入。
- 本地 Plus／Pro × 拼车／独享四组合连续两轮、设置权限与退出通过；两档研究、上传读取、生图和 Markdown／Word／PDF 导出有真实证据。Pro 手动 Start 倒计时 42 秒点击、HTTP 200、进度到完成及成功结算已验证。没有把两档功能证据写成研究／文件完整四组合逐项重跑。
- 已知边界：Plus 历史冷读在同账号官网对照仍可能 429；完整四组合冷读／刷新矩阵未通过。该外部可用性限制保留，Antiban 不绕过上游限制或保证永不封号。beta17 Pro 首次试用挂载失败与其后重入成功的记录保留。
- 本地证据目录：`work/antiban-release/` 的 `regression-beta18.log`、`deploy-beta18.log`、`runtime.json`、`manual-start-browser.json`、`chat-shared-results.json`、`chat-solo-results.json` 及线上测试结果；早期双档研究和文件证据在 `work/antiban-implementation/work/antiban/`。私有日志与凭据不提交 Git。

### beta18 实际复测与结算缺口

线上 Plus／Pro 都完成连续两轮回复，输入框、账号入口、退出 Dashboard 通过；后台保护启用、两个账号可见，390 宽无横向溢出。两名测试用户已封禁、有效会话为 0；Plus 扣 2 次，Pro 扣 1 次。因此没有把页面成功直接当作扣次成功。

Pro 的第二条台账记录 generation_incomplete。新建临时用户捕获两种真实 SSE 格式：一条普通 Chat 已有 visible assistant、finished_successfully、end_turn、[DONE]，但 metadata 只补 search_result_groups/can_save，缺 is_complete；另一条包含 is_complete=true。原逻辑对普通回复也强制要求研究完成标记，因而漏记成功。修正仅为真实普通 Chat 允许缺少研究完成标记，仍要求其余完整交付证据；明确 is_complete=false、内部工具／隐藏／推理帧和未交付保持拒绝。研究以实际任务 kind 判定，仍要求报告证据。没有回补或追扣旧测试记录。

相关回归 RED 3 failed / 5 passed，修复后定向 107 passed；两份真实捕获离线重放均判为成功。beta18 的上游准备阶段另外记录 Sentinel 与 hazelnuts 请求各一次 Timeout，随后消息正常完成；不是零 ERROR。补测用户也已封禁。

## v1.8.8-beta19：普通 Chat 完成识别修正

状态：PRODUCTION_DEPLOYED，核心生产冒烟通过；完整 AB-T7 四组合研究／文件逐项矩阵未全部重跑，不标记完整契约验收通过。本地全仓 4677 passed / 224.38 秒。发布 tag `v1.8.8-beta19` 固定于 `7d7c79bf79446d94fb59a43ea8320b57ea51d3b3`（工作树与隔离实现提交 `e7bec61` 的代码／测试一致）。部署沿用 beta18 配置，不改变数据库 schema；从新的不可变 tag 构建，备份到同版本目录并保留 beta18 回滚镜像。

最终验证包括新测试用户的 Plus／Pro 连续两轮、各扣两次、退出 Dashboard、管理员保护页、封禁测试用户并撤销会话。继续保留完整上游功能矩阵与历史冷读限流的证明边界。

部署身份已核实：运行目录 `/opt/chat-mirror/releases/v1.8.8-beta19`，镜像 `sha256:5cbd5d82f87c3d84e00fdde81d43aa9c45d013306c0c8f3b8f4c35e3b4fa8492`，源码指纹 `d91af40413aa`，构建标记 `20260920T081046Z-d91af40413aa`。Docker healthy、官网 HTTP 200、运行源码与 tag 一致；SQLite 完整，2 账号／18 商品／0 正式席位。备份 `/var/lib/chat-mirror-deploy/backups/v1.8.8-beta19`，回滚镜像 `chat-mirror:rollback-20260920T081046Z`。沿用单 Worker、0 秒正常冷却、并发 5、最多等待 10 秒及固定出口配置。

### beta19 最终生产结果

- Plus／Pro 新测试用户均完成登录 → Dashboard → 试用 → 同一对话连续两轮真实回复 → 退出回 Dashboard。两个输入框与账号菜单均正常；数据库各扣 2 次，与页面结果一致。
- 后台访问保护页确认启用、2 个账号可见，桌面及 390 宽检查通过。已知拼车禁用接口仍返回预期拒绝，不能把这类控制当作功能故障。
- 七名本轮各版本测试用户全部封禁，未撤销前的审计和使用记录保留；有效会话数均为 0，无正式席位占用。没有追扣 beta18 的漏计次数。
- 最终运行健康、数据库完整。beta19 启动至冒烟结束无 Traceback；一次公共静态 JS 请求出现 ProxyError，完整页面及后续聊天流程通过。该错误保留，不宣称网络零失败。
- 原始证据：`work/antiban-release/regression-beta19.log`、`completion-red.log`、`completion-green.log`、`captured-completion-replay.json`、`deploy-beta19.log`、`beta19-online-recheck-results.json`、`smoke-cleanup.json`、`runtime.json` 及对应截图。上线后的这次全仓结果来自源码一致的隔离工作树；后续提交只更新说明文档。
- 剩余证明边界：本地四组合普通聊天／菜单／退出已通过；真实研究／上传／生图／下载为两档代表路径，未把它们扩称每种车型的完整交互矩阵。上游历史冷读 429、代理稳定性及长期承载能力仍需按实际运行观察，当前没有“不封号”或无限使用承诺。

## v1.8.8-beta20：内部无席位测试入口

用户授权为指定注册邮箱开放 Plus／Pro 两档测试入口、不占正式席位。版本 `v1.8.8-beta20` 对应 `2d46950`，本轮代码在隔离工作树实现；全仓 4684 passed / 227.28 秒，定向 101 项通过。本地两档连续两轮、共享设置边界与退出通过，Dashboard 桌面／窄屏通过；目标测试身份订单、席位和试用扣次未增加。一次初始导入锁等待已在 CLI 持锁前初始化旧 Antiban 依赖处解决，独立定向和全仓均无挂起。

无 schema 迁移；授权记录使用现有 meta，按用户 ID／档位／账号与版本校验。不改变其他用户权限、密码或原有订单。部署前 SQLite／env／Compose 备份，保留 beta19 镜像；运行配置保持。部署后才开通指定邮箱的两条授权，签发短期临时设备用于验证，验证后只撤销该设备，保留用户测试权限。最终运行身份与账号台账结果如下更新。


### beta20 生产结果

- 状态：LIVE（本轮无席位测试入口范围）。tag `v1.8.8-beta20` → `2d46950`；运行目录 `/opt/chat-mirror/releases/v1.8.8-beta20`，镜像 `sha256:7fdbb06a761881f0abd5a127fcde493667cb750ef3724ec41332ba988f544fb7`，源码指纹 `32897fcfb201`，build stamp `20260920T090410Z-32897fcfb201`。独立 verify 确认运行镜像和源码匹配、Docker healthy、官网 HTTP 200。
- 指定用户已开通 Plus／Pro 两档测试授权。真实线上 Dashboard 两卡可见，两档各完成同一对话连续两轮、共享设置边界与退出返回；使用记录每档均为 2 次 success。测试设备随后撤销，用户原登录与密码保持，两条授权仍有效。
- 开通前后全池正式席位均为 0，目标账号已有订单保持 2 条，注册试用保持总计 3／已用 1。没有创建付费订单、占用正式席位或扣普通试用次数。闲置测试授权不锁库存；运行中的测试请求按试用优先级参与并发，不代表零上游消耗。
- 备份 `/var/lib/chat-mirror-deploy/backups/v1.8.8-beta20`，SQLite 快照通过完整性检查；配置沿用 beta19。原发布 SSH 输出连接未正常收尾，已在确认远端脚本退出后关闭本地残留连接；通过另一连接重新核实运行版本和健康，不依据旧连接退出码认定部署结果。
- 证据：ignored `work/seatless-test-access/work/seatless-test-access/` 内 `regression.log`、`targeted.log`、`online-chat-shared-results.json`、`owner-audit.json`、`deploy-verify.log`、`runtime.json` 和截图。只验本轮入口、连续普通聊天和权限／台账边界，不扩称完整研究、文件或历史冷读矩阵重新通过。


## v1.8.8-beta21：四种真实套餐权限的内部测试入口

本轮沿用用户对线上测试账号开通与项目发布的授权，主 Agent 独自实现。将 beta20 的双档拼车入口扩展为 Plus／Pro × 拼车／独享四组合；旧拼车授权及历史 ID 保留。独享测试走正式独享同一 UI／后端权限策略，各组合独立授权、历史与撤销；独享测试要求账号无正式占用，每次请求复查，不长期预留库存。无数据库 schema、代理或认证配置变更。

全仓 4,690 项、定向 113 项通过；新回归先观察到 6 项失败，再修复为通过。等价隔离环境使用生产 SQLite backup 副本，验证四卡桌面／窄屏、四组合真实聊天／菜单／Projects 边界与退出。发布从不可变 tag archive 构建，备份 env／Compose／SQLite，保留 beta20 镜像；部署后仅给目标测试用户补开独享权限，使用临时设备核验后撤销设备，保留原登录、密码和四种授权。正式席位、已有订单和试用次数前后应不变。

本地四组合均完成连续两轮真实回复。拼车 Projects 返回 403，独享 Projects 可见，设置菜单按模式变化，退出回 Dashboard；Pro 独享首次额外 Projects 标签页等待 load 超时，单独按 DOM 与可见页面就绪复查 Projects／设置／退出通过，原超时日志保留。未新增研究、生图或文件生成任务，既有功能转发保持原路径，不将本轮权限验证扩称全部上游功能重新通过。


### beta21 运行身份

- tag `v1.8.8-beta21` → `f9d9cb4`，源码指纹 `11fb84aa9428`，镜像 `sha256:14dc1cf65b87f670653daf53ba165ff0028cdef18be27fd6f12b8511c87a0921`，build stamp `20260920T115423Z-11fb84aa9428`。运行目录 `/opt/chat-mirror/releases/v1.8.8-beta21`；部署脚本退出 0，Docker healthy、官网 HTTP 200、镜像源码匹配。
- SQLite 完整性通过；配置保持单 Worker、并发 5、正常间隔 0、最长等待 10 秒。备份 `/var/lib/chat-mirror-deploy/backups/v1.8.8-beta21`，回滚镜像 `chat-mirror:rollback-20260920T115424Z`。无 schema 迁移，回滚不覆盖当前数据；beta20 不识别独享测试 ID，可保留其元数据供再次升级。
- 目标用户已开通四个测试授权。开通前后正式席位仍为 0，已有订单 2 条，注册试用总计 3／已用 1 均保持。上线后浏览器复测与临时设备撤销结果见下文。


### beta21 最终结果

状态：LIVE（本轮四组合测试入口与权限差异范围）。线上 Plus／Pro × 拼车／独享均完成两轮真实回复、菜单差异和退出返回 Dashboard；独享打开设置对话框、Projects 页面标题可见，拼车对应 Projects 请求为 403。Projects 列表数据和新建操作未在本轮继续验证，不把页面标题出现扩称完整个人空间流程通过。桌面和 390px 四卡截图通过。

后台读回每个组合本轮各新增两条 success；拼车历史累计每档 4 条、独享每档 2 条。正式席位仍 0，原订单 2 条、注册试用 3／1 不变；已撤销本次短期验证设备，用户原登录及四种授权保留。2 账号、18 商品、SQLite 完整。日志无 Traceback；9 行 ERROR 均为关闭额外页面时记录的 ClientDisconnect（favicon 和初始化读取端点），不是生成失败；不宣称日志零错误。

原始证据：ignored `work/four-test-modes/work/four-modes/` 的 `regression.log`、`targeted.log`、`browser-shared.log`、`browser-solo.log`、`pro-surfaces-recheck.log`、`online-chat-shared-results.json`、`online-chat-solo-results.json`、`owner-audit.json`、`runtime.json`、`deploy.log` 与截图。临时凭据只保存在仓库外，设备撤销后删除。


## 2026-09-26 福利入口四步提速 / beta78

用户明确授权全部四步实现、Push与部署；沿用既有生产环境。风险为有账号隔离要求的缓存/调度变更，使用隔离SQLite/合成上游回归、候选脚本真实浏览器验证作为发布前隔离验证。源基线main `ff955a2`，运行基线`v1.8.8-beta77`；候选tag `v1.8.8-beta78`，功能提交 `daaa45e`，发布提交由tag冻结。没有配置、DNS、数据库结构、权益或号池分配迁移。

发布从不可变tag的Git archive构建独立release目录，沿用服务器现有私密env/数据卷；先在线备份SQLite并检查完整性，保留beta77镜像。回退仅换应用镜像，不覆盖新增用户数据。部署后核对镜像/source stamp/健康，固定A/B真实Free/Plus/Pro连续对话、刷新历史、跨账号隔离，以及指定ZAQ自有测试账号的福利Plus/付费Pro/Free加载；不登出其既有设备，不改权益，临时诊断cookie收尾删除。证据位于ignored `work/trial-latency/`，性能边界与结果统一记录在`perf/报告.md`。

发布前候选Plus功能7项通过；A侧退出清理超时单列为未通过，之后只清理该轮固定A/B新建测试设备，未影响原有用户会话。生产验收必须重新证明退出行为；不将候选整体标为全绿。


### beta78 最终状态：LIVE

`v1.8.8-beta78` → `1b88c22177263385388cfc5941ae9473de276d25` 已Push并部署；镜像`78270f101596`，源码指纹`253f1702aba5`，数据库备份与完整性通过。生产固定A/B三档19项全部通过，ZAQ真实福利/正式/Free入口均达到发送箭头完整可用且初始化各1次。最终健康、数据计数、运行日志和性能边界见`perf/报告.md`及`perf/bench/preparation-production.json`；回退保留`chat-mirror:rollback-20260926T103640Z`，不恢复旧库覆盖新增写入。

## 2026-09-26 聊天启动关键路径提速 / beta79（准备中）

延续福利入口优化任务；用户要求继续优化至与正式服务相同体验。目标 `v1.8.8-beta79`，生产基线 `v1.8.8-beta78` / 镜像 `78270f101596`。在页面策略中附带精确官方版本发送/停止SVG及本地引用逻辑；并对Classic转换的Chat首页，复用当前manifest提前发现两个路由模块，保持原执行顺序。不改权限、正式账号分配、数据库结构或DNS。未知图标版本仍走原官方路径。追加核实构建的中文包预取、Dashboard完整公共资源准备，以及仅复用现有同设备同权益Cookie的只读预渲染入口；首次/失效点击正常授权，后台绝不创建nonce。追加取消/发送失败连接清理，Compose持久化nofile soft=65536/hard=524288（生产当前临时软上限已上调）。

发布前：真实配对测速、纯本地浏览器图标边界、原准备/菜单/会话回归、固定A/B三档真实候选操作流。发布使用独立不可变tag archive目录，沿用现有env/data，四库在线备份与旧镜像保留。只回退应用镜像，不覆盖生产数据库。发布后核对版本、健康/日志、三档两轮/历史/隔离和真实福利入口速度。尚未完成验证，当前生产仍为beta78。


### 2026-10-20 v3.3.3 自动恢复退避

worker已部署不可变v3.3.3，SHA `299e0416ec40c1d96a74adb7478f1c905ffcdbeb`，
镜像`sha256:8337b0ca1fd8ce60ea9062d0fc9752eb523ab2f25648eac96b4411a0d2444ff0`。
site保持v3.3.0，mirror保持v3.3.2，未重启既有slot runtime。
RED 1failed/1passed；定向58passed；carpool完整1171passed；独立无网络镜像12passed。
生产worker实际revision一致、restart_count=0、数据库quick_check=ok；回退工具已只读预览。
首次部署因在compose.yml查找实际位于compose.cutover.yml的worker字段而断言失败，
失败发生在生产变更前，保留备份并核对现场后修正续行。原始失败证据不删除。
证据：ignored work/public-benefit/recovery-backoff-*。
仍有1Plus/1Pro recovery_failed；只有完整上游验证成功才恢复。此补丁解决重试频率，不证明限流解除。
新增授权503安全诊断、生图归属修复、邮箱预约队列正在集成验收，尚未部署，不称全部LIVE。


### 2026-10-20 v3.4.0 邮箱预约与故障修复生产验收

- 不可变tag v3.4.0，集成SHA `a463656d14a0a3938dc9194bcf87db601306e672`，feature/public-benefit已推。
- site镜像 `sha256:0eb38f8db5e894246f0e494867b0d037366cee847af198a526370090b78357a6`；
  mirror `sha256:bf761472a125f62459250d0a5ff57cff7ac3e1cd85b430f510a4a9020e572a06`；
  worker `sha256:dcf824dd49f89896ac2b889067b98dbeacd2fe1e1f0042d62d83fd8dbffe921f`。
- 先部署独立公网候选，再发布生产。候选及正式站均完成真实邮箱提交、确认、预留通知、领取、
  匿名实际聊天；每封SMTP仅一次尝试。测试收件人仅为SMTP发件邮箱自身，用户确认连通性邮件实际收到。
  验收按钮使用服务端生成的同一capability链接，未声称从收件箱自动读取功能邮件。
- 真实图片：修复前上游生成完成而图片403；候选及正式站均实际生成并渲染蓝圆图，图片自然宽度>200px。
  生成图片只凭已归属会话的结构化成功tool输出认领，跨访客与旧商业内容保护不放宽。
- authorization_unavailable：当前真实入口未复现，补充validate/hydrate阶段、HTTP状态和异常类型诊断；
  不记录账号、凭据、URL或响应正文。不将“未复现”写成已确定原故障根因。
- 账号忙：历史429是本地任务占位；40条旧未知任务经专项批准审计放弃，4条有编号任务由恢复器核实终态。
  新版真实Plus领取、聊天和生图通过；仍需关注异常断流与上游限流，不承诺永不繁忙。
- 测试：镜像完整1263通过（最终大帧补丁后聚焦30通过）；站点完整1184通过（TLS补丁后邮件/队列19通过）。
  大帧观察器不截断正常SSE，LF/CRLF和分块回归先RED后GREEN。浏览器桌面1440与移动390截图通过，未横溢出。
- 性能：OVH本机同环境/capacity，20样本、并发1：旧版p50/p95=10.56/18.77ms，候选15.71/24.66ms；
  DB状态不同，只用于排除明显内部退化，不作为全站或上游生成p95。
- 生产三组件revision均匹配，restart_count=0，schema29，quick_check=ok，foreign_key_check无违规。
  账号绑定摘要、五个runtime unit/config摘要与升级前一致；DNS、证书未改，未再次冻结权益或迁号。
- 新增site专用SMTP文件0600；TLS证书与主机名验证开启。实际Uvicorn CLI只信Docker网关与已验证
  会覆盖XFF的flawless入口地址，避免把全站误算为一个IP或接受任意伪造地址。
- 发布/回退：production/releases/v3.4.0包含在线DB备份、旧compose/env、旧镜像身份。回退工具只读预览通过；
  有有效预约保留位时拒绝回退，保留schema29 worker及新历史，不执行真实回退来制造证据。
- 当前仍在核查Pro/1Plus恢复与新启动日志。发布不代表全部上游账号健康。

证据索引（ignored work/public-benefit）：`final-queue-image-build.txt`、`queue-candidate-deploy.txt`、
`queue-candidate-acceptance.txt`、`queue-production-acceptance.txt`、`queue-smtp-self-test.json`、
`image-auth-candidate.txt`、`image-production-acceptance.txt`、`queue-capacity-performance.json`、
`v3.4.0-production-deploy.txt`、`v3.4.0-production-audit.json`、`v3.4.0-production-health.json`。
截图queue-candidate/production-desktop/mobile.png；聊天截图含上游显示名，不对外直接分享。


### v3.4.1 最终补丁与生产证据

集成SHA `aac5dae931c32ea198b58a35bcfc91737c0a89cb`，独立候选验收后发布。

| 服务 | 实际镜像digest |
|---|---|
| site | sha256:d8eb305442d9b4eba7dd2b384e458b0ac76c07fa9e2b42c37d664c27465c6383 |
| mirror | sha256:52292f81928bb2f15fa5a04ca74e0ffd460e70fb75e8e0f37d3dbd0898b3be25 |
| worker | sha256:65b7924eaa586152d1cb62dab70aa78a711d5ff1f8c18db3b79faf83d45516ee |

- 新版CSS使用内容hash query；生产1440/390 computed border=1px、薄荷背景、无横溢出。
  早先v3.4.0生产旧样式截图保留，不能仅因候选好看就忽略正式缓存。
- 续流根因：成功POST `/backend-api/f/conversation/resume`误入JSON解码，旧版已有线上502。
  精确按SSE处理，跨访客发前拒绝、凭据筛查保留、不额外建任务、不以resume作任务完成oracle。
  最终候选及正式站均真实生成中刷新，同一对话resume SSE200，最终完整回复，无5xx。
- 已完成export只消解开始时间之前的旧坏health观测；同秒、导出中新故障与后续失败仍触发。
  不伪造health=ok。原Pro与1Plus18:53按完整验证恢复，Pro v3.4.0真实回复5.186秒。
  最终Pro再次复验遇真实满员：9lease+1reservation，记录未发起生成；不把该尝试写PASS。
- 最终完整mirror1270passed/83.15s，carpool1193passed/84.45s。
- site/mirror/worker均匹配当前SHA，schema29，DB quick_check=ok、foreign_key_check=0。
  生产回退工具已上传并只读预览，保留队列和历史，不恢复旧DB。
- 既有生态应用图标二进制被TEXT解码仍记decode_failed，列非本次核心backlog；
  ClientDisconnect发生在读取取消请求阶段，不能宣称日志零错误或全站所有路径都验证。
- 所有本任务浏览器关闭，保留用户原浏览器；已清理任务测试profile和列明的私有state/descriptor/history临时文件。

新增证据：`v3.4.1-build.txt`、`v3.4.1-mirror-full.txt`、`v3.4.1-carpool-full.txt`、
`v3.4.1-candidate-resume.txt`、`v3.4.1-production-resume.txt`、`v3.4.1-production-style.txt`、
`v3.4.1-production-audit.json`、`v3.4.1-production-deploy.txt`、`v3.4.1-rollback-preview.txt`。

生产日志收尾（v3.4.1启动后约4分钟）：resume 200×5，upstream404对应404×1，
resume 502与JSONDecodeError均0。残余36次生态应用图片TEXT解码和1次非resume JSON解码失败，
明确保留为旧链路诊断待办，不把残余全部归为图标、不宣称零异常。

最终号池快照：19:12最后一次export done，完整capture→身份/订阅/会话列表/出口验证→apply。
12 active/ready Plus、1 active/ready Pro、1 paused Plus（用户指定plus-10），总席位120/10。
没有手改健康为ok或绕过校验。`final-pool-state.json`记录时间与完成事实。

最终Pro补验：依据用户“测试可额外开位置”的明确授权，在单次受控DB写事务中建立专用测试lease，
仅该执行进程临时按11席计算，不改服务代码/配置、不增加上游任务并发、不占用真实预约。
身份与镜像准入仍走真实签发票据及正常鉴权。最终版本实际回复6.551s，首流字节6.238s
（不冒充首可见字），8个流块，最大间隔129ms；结束后普通release确认成功，临时凭据已删除，
正常每账号10席恢复，真实客户lease和reservation未移除。证据`v3.4.1-pro-extra.txt/json`。

### v3.4.9 — 任务恢复、标签身份保护、同账号ST修复

正式部署SHA `f5621424a3aaff791950fd70954eba292a7743f6`，不可变tag v3.4.9。
site/mirror/worker均已部署；9个宿主Chrome runtime及新槽位controller来源同版本。
自动测试1245+1329通过；用户常用Chrome的候选ST修复+原会话续聊、正式跨档草稿保护/同档双标签/Plus回复及上传读取通过。
验收边界与错误记录见 `carpool/notes/2026-10-21-review-fixes-acceptance.md`。Pro当次满员、Free账户加载失败及Plus刷新历史429不记PASS。
DB schema32/quick_check ok/FK0；worker迁移竞争启动重试一次后正常，后续同步任务与恢复心跳通过。应用及runtime备份/回退预览均保留；没有回退DB，没有更改DNS。

## 2026-10-22 v3.4.16 history cache and shared read admission

Production deployment executed under repository standing release authorization.
Tag `v3.4.16`, SHA `9bfdf6781722d4a0f6e876aef6f97e04942a2b87`.
Mirror image `sha256:816bb1201d86089c06e93b4900193ee07f56924f65eece4cb7783ac7952bbdae`;
site image `sha256:8cf75b2f596e3b9ec7f1c7ef9bc23acf4b84b20dfc58a7d4b542bdd3c9c67693`.
Production identity freshly verified for both containers. Worker, proxies, account
runtime, DNS and schemas unchanged. Prior v3.4.15 images and database/env backups
at `/home/ubuntu/chatshare-public-benefit/production/releases/v3.4.16`.
Promotion/rollback helpers: `carpool/deploy/public-slots/*v3_4_16.py`.

Evidence in ignored `work/429-cause-20261022/`:
- `mirror-tests-release.txt`: 1391 passed, 86.52s.
- `site-tests-final.txt`: 1255 passed, 1 existing warning. Subsequent log-contract
  addition plus log storage focused suite: 12 passed. Mirror focused log/cache
  checks: 51 passed before final new-chat regression; final full mirror run includes it.
- `candidate-deploy-final.txt`, `health-after.jsonl`, `production-deploy.json`:
  exact candidate/production image and SHA identity.
- Existing running Chrome PID 97278 uses `/tmp/chatshare-user-profile` and CDP9224;
  original user tab `9A8A2E852EA9F4CC918011DA288FDBFD` preserved. Default controller
  discovery missed this pre-existing profile; connecting its existing port restored
  control without launching a new browser or changing identity.
- Candidate user-visible generation returned 青山依旧 and 流水长青; refresh recovered
  both. Three first-candidate refresh samples 3.63/3.40/3.19s; these are n=3
  observations, not production p95 or a before/after performance claim.
- Final candidate real history probe: five reads all200/terminal, 562/523/219/222/221ms.
  Persistent cache proof window: nine scoped detail client replies vs two actual
  upstream detail responses; route templates include other requests, so don't use
  aggregate dispatch count as the same-conversation denominator.
- First candidate introduced unsupported history event names; site's strict ingestion
  rejected batches. Fixed before production by reusing upstream.request/health.skip;
  receiver contract regression and actual persistent candidate events verified.
- Side-menu navigation kept old content until reload, reproduced with exact v3.4.15
  baseline in the same candidate environment/account/Chrome. Existing issue remains;
  it is not a successful navigation acceptance or fixed by this release.
- Borrowed idle Free restored to original binding; candidate credentials removed.
- Production Plus returned 春风又绿. First reload FAILED after25s. Direct diagnostic
  confirmed429/history_rate_limited, Retry-After57, trace c8f3f453da0932d1.
  Preserve failure; current status PRODUCTION_DEPLOYED, not unconditional smoke PASS.
- Initial production log window: zero tracebacks; recovery attributed9 successful
  reads/2 upstream404, two local foreground-budget deferrals, one shared-cooldown
  deferral. Five foreground upstream429 observed. No universal429-elimination claim.

Release fixes controlled amplification: messages cache, conversation-scoped write/
generation protection, unified per-account in-flight foreground/recovery admission
and shared cooldown including temporary Gates, durable account attribution.
One concurrent history read/account is not a guessed official requests/min limit;
existing list3/60s and recovery1/90s safeguards remain. Scope and reasoning:
`mirror-mvp/notes/2026-10-22-history-read-budget.md`.

Final production check: one post-cooldown reload also failed after20.04s;
diagnostic trace `604051168fe3a71a` remained429 with Retry-After18.
`production-after-cooldown.json/png` preserves the failure. This is not LIVE /
fully smoke-verified. Fix remains deployed because no regression is established
and observed shared cooldown/recovery deferral works; rollback preview is available
in `rollback-preview.json`. Residual upstream history throttling and baseline SPA
navigation are explicitly unresolved. Do not replace these failed samples with
successful candidate samples or claim a quantified production429 reduction.

## 2026-10-22 v3.4.17：管理员 ST JSON 导入

- 标签 / 源码：`v3.4.17` / `4eb8ba3b7ab04411b9b80c931270cf4002241224`。
- 正式 site：`sha256:216fa2a89f9e03d1db9084e1c9b28d0baefa79f4611cda0f5bc2ef0e876a5cca`；mirror 保持 v3.4.16，worker/runtime 不变，无 schema 变更。
- 根因：诊断 `4bymurnkrsdz` 为本地 session_format。单个 session JSON 被作为裸 ST 校验。修复只提取 sessionToken，拒绝重复键/数组/多账号拼接，不保存其他字段。
- 回归：ST 模块 23 passed；site 全套 1263 passed（1 warning）。候选真实 Chrome 表单提交合成 JSON，核对入队及附加字段不落库，执行前取消并关闭测试管理员。
- 正式 E2E：用户已运行的 Chrome，槽位入口→添加账号→粘贴第一条真实 JSON→验证并导入→已导入。任务 `28ae7249f218c6a09a7d0bcffa69400f` 为 committed；账号 active Plus / vm-plus-pool-4，bundle/verified 临时字段长度均为 0。本批其余三条没有提交。
- 验收截图：`work/st-import-20261022/production-import-success.png`；脱敏数据证据 `production-proof.json`。新版本管理员 5xx 为 0，首页与登录入口正常。
- 备份：服务器 production/releases/v3.4.17；回退只恢复 site 镜像，保留数据库与此次新增账号。工具见 `carpool/deploy/public-slots/*v3_4_17.py`，默认回退预览已执行。
- 范围状态：管理员导入已通过正式验收。同期附件上传成功、读取校验词成功；刷新历史 429 复现且保留，不能据此声称全产品故障已消除。后续附件历史缓存修复独立发布。

## 2026-10-22 附件历史缓存后续发布

- v3.4.18 / c92a2b2ab59ea1af9e430d09f6965de27484fcbe：mirror-only 更新，识别已完成 api_tool 附件读取。1398 单元/集成通过，候选镜像 37 项通过；正式实际 SPA 刷新仍429，未标通过。保存失败截图与结构分析，未隐藏失败。
- 继续定位：真实复数 conversations/messages 含隐藏的已完成 system 文本；POST conversation/init 是只读初始化，却导致全账号缓存 epoch 变化。分别提交 RED 和修复，未知工具、隐藏 assistant/tool、运行任务、真实写入保护不变。
- v3.4.19 / b8272aa2951b99610d3b81265573455fb326ac10：mirror-only，image sha256:2297d7817ca494f6b0df67301e2a1fb01d95cd345544a7aebc1e0fa80f4b9f68。mirror 全套1402通过，site沿用v3.4.17。状态及最终浏览器结果随后补录。
- 两次发布均备份对应 production/releases/v3.4.18、v3.4.19，只改变镜像组件版本；工具默认回退预览，不回退数据库。缓存仍需第一次成功读取，不能保证上游限流期间冷启动成功，也不缓存未知工具/研究任务。
- v3.4.19 正式刷新仍失败，进一步以原 Chrome 文档启动时的只读方法/路径记录确认：风控握手 prepare/finalize 和 ces 遥测回传、延迟 flush 也触发了全账号 epoch。补充精确路径豁免；amphora 设置清理原本403，保留拒绝。未采集请求体或凭据。
- v3.4.20 / f3e3e5a2ec502349d4fa3e3f52ac2c69513d50f9：mirror sha256:4442fb362e2db59b644e7d2cc702f0c9cb6ea4fb1da5f48b551e627ab38a713d；完整1407通过，候选同镜像46项通过。仅mirror发布；site保留v3.4.17。逐次失败与镜像内测试环境纠正均保留在 work/st-import-20261022，不把重试后的成功覆盖失败记录。
- 最终正式 Chrome 验收：原附件测试会话首次冷读仍429，等待后正常重试恢复；之后连续两次页面刷新均显示上传文件及正确校验词，没有错误页/冷却提示。截图 `work/st-import-20261022/production-final-history-reload.png`。失败与恢复均记录，未改换会话来宣称通过。
- 已验证范围：JSON ST真实导入、文本附件上传/实际识别、同会话刷新读回。本次无法将用户截图中所有失败逐一对应到日志（缺会话/时间），未实测其原文件、iOS原设备、批量多文件及所有类型。近期上传500主要堆栈为接收请求体时 ClientDisconnect，另有少量上游网络错误；不将正常文本上传一次成功概括为所有上传问题已消除。
- 最终版本事实：site v3.4.17 + mirror v3.4.20，worker/runtime不变；无DNS/路由/代理改动。服务身份、后台零5xx、入口响应和保留数据库的回退预览重新核实。两项指定路径已完成，未宣称消除真实上游429；冷缓存及未识别工具历史仍有可用性限制。

## 2026-10-22 PowerPoint download patch v3.4.21

User explicitly approved minimal download repair and direct deployment. Mirror-only release; site remains v3.4.17, worker/runtime/schema unchanged. Candidate source `534686059f8106523a3e5e6a5f63ad58c847322a`; image `sha256:12297c4ece91497957060b79558cfe078f3630414e2ea293c75472a94a0b69fd`. Current production mirror v3.4.20 / `f3e3e5a2ec502349d4fa3e3f52ac2c69513d50f9`.

Actual original Chrome reproduction: generated PPTX preview download menu `PowerPoint （PPTX）` disabled by local guard before any request. No reliable file-only DOM marker exists in that menu; approved fallback is centralized exact action labels. Backend ownership/signed URL policies remain unchanged. Local mirror suite:1414 passed; focused suite76 passed and mouse/keyboard DOM regression passed. Candidate deployed to isolated runtime mirror (60421). Exact image tests: first attempt lacked Node (2 failed/7 skipped); temporary test container supplied Node and httpx, rerun76 passed with no skips. Immutable tag pushed; production mirror deployed at2026-10-22 22:53:09 CST. Browser acceptance pending.

Promote via `carpool/deploy/public-slots/promote_v3_4_21.py <exact-sha>` on OVH; validates previous revision/schema, backs up compose/env/database and records old image before changing only mirror. Rollback tool previews by default, restores previous image while preserving new business data; reports running tasks before interruption. Immutable tag v3.4.21 must resolve to the source SHA above. No DNS, credentials, account or entitlement changes.

Evidence and incident: `mirror-mvp/notes/2026-10-22-ppt-download-menu.md`, `work/ppt-download-investigation/`. Upload/history feedback is separately documented in `mirror-mvp/notes/2026-10-22-upload-history-feedback.md`; this release does not claim to resolve unrelated upstream upload/history failures.

Production browser acceptance (2026-10-22 22:56–23:02 CST): user's original active Chrome, same synthetic conversation `6ada207b-54f4-83e8-9d94-f97347867ce8`. PPTX preview menu is enabled; actual download28429 bytes, SHA256 `72351bfd640259657cb491f546ff741ff2ca99ea16bec7fb4ef252977e6cf144`; reopened conversation and downloaded again with identical bytes/hash. DOCX36590 bytes, PDF26339 bytes (1page, pdftotext unique marker), HTML52 bytes also downloaded and independently content-checked by main agent. PPTX/DOCX ZIP integrity, required OOXML and TEST-OK-742 marker verified. Evidence: `work/ppt-download-investigation/main-file-verification.json`, `ppt-production-enabled-menu.png`, `ppt-production-reopened.png`. No injected production guard or API-only substitute.

Production identity/running/schema33/SQLite quick_check verified; homepage200, anonymous mirror/admin401 as expected. Mirror restart_count0. Existing ClientDisconnect exceptions persist in normal request-body reads; this download label patch neither fixes nor claims to fix them. No evidence of a new backend failure attributable to these two action labels. Download repair is LIVE; upstream429/403 and upload-spinning feedback remain separate open diagnostics. Backup and prior mirror image retained at production/releases/v3.4.21.

## 2026-10-23 v3.4.22 upload reliability

Explicit user authorization: repair the investigated upload issues, main-agent testing and direct deployment. Source/tag target `b5bbfa08e264df5dbcda842beae699cfc1c108e8`, mirror image `sha256:45ae1b503ddefe9d106eb157f465480c90306911f4af870ed0a18d2089963fab`. Mirror only; site remains v3.4.17, schema33, worker/runtime/accounts/proxies unchanged. Previous mirror v3.4.21 /534686059f8106523a3e5e6a5f63ad58c847322a retained by promote_v3_4_22.py backup and rollback tool.

Local full mirror suite1424 passed/86.30s; actual image isolated regression35 passed/1.50s. Real socket test confirms upload preparation progresses with all10 core transport handles occupied. Cold/busy transport, shared429 cooldown/replacement/account isolation, queued cancellation and file authorization tests included. Earlier full regression failed because streamed HTTPX test responses had unavailable elapsed metadata; fixed without weakening tests. Public candidate mirror deployed; candidate site has0 configured accounts, so no claim of authenticated staging upload E2E. Existing repo-authorized production-then-original-Chrome acceptance follows; final production behavior still pending.

Reference: mirror-mvp/notes/2026-10-23-upload-reliability.md, work/upload-reliability/. This does not promise removal of external upstream quotas or claim legacy403 root causes without new error codes.


v3.4.22正式验收补录：准确SHA/image上线，production/releases/v3.4.22保留回退资料。原活跃Chrome Plus同时8附件（TXT/DOCX/PDF/PNG）全部上传、读取随机校验码正确，总和3996；Pro两附件上传解析成功，生成被8项既有任务容量拦截，内容读取未通过，不宣称全档位完成。监测12 blob201/12 process200，2上游429及2本地冷却429；没有新的storage403样本。最大图接收12.53秒+存储1.99秒，串行缓冲架构仍保留，无性能百分比结论。详见 mirror-mvp/notes/2026-10-23-upload-reliability.md；运行和失败证据均保留在 work/upload-reliability/。

## 2026-10-23 v3.4.23：每账号5席，既有租约自然收缩

用户明确要求Free/Plus/Pro从10缩为5，超额不强退。统一SEATS_PER_ACCOUNT改为5，原租约优先续用，新准入与预约保留共享上限；不更改任务并发、15分钟空闲规则或凭据。无迁移、无批量回收。

site源码/tag a428e42e728b09d47335b76202de045e8556918f / v3.4.23；镜像 sha256:f81a1990b79a2c00c637f3a562f11d9f36b83404b70e41ad30b98457906fc4fe。只更新site，mirror仍v3.4.22、worker/runtime不变。备份 production/releases/v3.4.23；promote/rollback_v3_4_23.py，回退默认预览并保留所有业务数据。

验证：site完整1268 passed/87.74s（1现有依赖弃用警告）；含Free/Plus/Pro各10席逐一释放至4席才允许新人，以及Plus/Pro预约随自然收缩分配、并发末席防超卖。首轮测试因机械替换误改1000秒断言而失败，已恢复；Free不支持邮箱预约，预约过渡仅测既有支持的Plus/Pro，Free准入过渡独立覆盖，无放宽断言。准确镜像独立容器核实上限5。

正式常用Chrome：页面总容量Free35/Plus100/Pro5，Pro空余0；点击既有“继续使用Plus”成功进入镜像并出现询问输入框。原71个租约核对67仍活跃、4按idle自然到期，无缺失或缩容强退记录。site无重启/traceback、数据库quick_check ok，mirror未重启。只关闭任务自建标签，保留用户Chrome。证据 work/seat-cap-five/。本次席位政策已LIVE；不声称解决上游限流或既有生成任务占位。

### 2026-10-27 长任务流 v3.4.39

状态 LIVE。本仓库持续发布授权下，精确提交 f330d46e100599d29859315b5e2affd759e9b2c9，镜像 sha256:29a494e08dfca90f61308b621ade389891626bb89f2e509650ceae4cfc85a1fe，先部署隔离runtime60421，再生产60431。env、端口、状态挂载保持，旧容器 chatshare-public-production-mirror-1-before-v3-4-39 保留；回退使用当前状态，不恢复旧数据库。

常用Chrome新建8附件PPT任务，注入一次网络TypeError后原生resume成功，生成POST1/resume1，约75秒返回完整工具过程与结果。重开会话、预览与下载正常，PPTX42773字节/9页，全部8个LT标记及总额3996由ZIP/XML独立核对。文件SHA256 ffc6cafd6143acccf4eaf84a0809f74901b203e89fefe0ba3f0d58b6435603c8。无凭据与用户原文进入Git。

镜像1459测试通过；CSV精确下载标签另76项回归通过。旧业务发布探针3个fake-DONE负例因新断流异常穿透ASGI测试传输而失败，测试专用提交a6783a8f使其按外部HTTP观察，保留send incomplete与跨席位拒绝断言，业务全套1308 passed。运行源码与v3.4.39相同，不为测试专用提交重启生产。商业同类流修复也已上线。上游429仍按冷却处理；不声称消除上游配额。生产容器running/restart0，观察窗口无Traceback。

后续测试专用提交a6783a8f的CI40496278012全部success；运行镜像源码与v3.4.39一致，发布说明已公开。

## 2026-10-27 静默任务恢复 v3.4.40

生产镜像发布805d1dc55e2c0f30c64bbbd8faa2e991f48cb535，tag v3.4.40，digest sha256:9d6631fc3061012f8e0a166da6a11fa5b45f805ef84dbd69a9870d416d764b7b，旧容器chatshare-public-production-mirror-1-before-v3-4-40可回退。env/ports/state保留，无DB/schema/号池调整。
本地1461通过，CI40518969454通过。独立公益pb-chat:18443真实日常Chrome：Python→tool→final，338350及txt结果完整；下一轮7.7秒注入断流，9.3秒原生resume，1send+1resume，50行立方数/125000/CSV结果完整，全程0额外横幅。staging测试席位已由首页正常释放，借号恢复由主Agent负责。生产冒烟进行中。

生产Chrome已通过：思考9s→Python tool→final，2870与txt文件卡片可见，单次生成、0额外镜像提示；测试席位已正常释放。近5分钟0Traceback、1条真实429；本次UI发布LIVE，不代表上游无限额。

## 2026-10-31 公益服务器管理器 v3.4.41-ops.2

这是运维工具版本，应用生产运行版本保持 site v3.4.41 / f636a353c1dad75ef1603a6b9d6259a5dd94284d、mirror v3.4.40 / 805d1dc55e2c0f30c64bbbd8faa2e991f48cb535、worker v3.4.9。工具提供中文菜单和 install/check/update/start/stop/restart/backup/rollback/login；复用既有排空和保留当前数据库的回滚路径。首页 f8f87cd 预览改版未随工具发布部署。

最终本地完整 carpool 1353、mirror 1461 项通过；包含中断重建/旧发布回滚拒绝/生产镜像竞态用例，相关 41 项通过。隔离 Docker 空库实测安装、启停、重启、备份、site 精确镜像更新、回滚与新增数据保留全部通过，测试实例已清理。演练的 CI 来源明确为 fixture，不能作为生产 CI 证据；实际源版本 CI 由发布工作流独立校验。

管理器 v3.4.41-ops.2 已安装于 OVH 的 `/opt/chatshare-manager/v3.4.41-ops.2`，命令 `/usr/local/bin/chatshare-update`；精确源码 `67fa01110703acc573c1ac6b0610ade37c39c4de` 的 CI 41183088841 两套完整测试及依赖审计全部通过。服务器没有私有 GitHub 仓库认证，在线检查/下载需一次 `chatshare-update login`；不导出本机 GitHub 令牌或发布签名私钥。原离线签名仍有效，新在线路径直接核验固定仓库的完整 CI。

首个不可变工具候选 v3.4.41-ops.1 / 14d0ad65 已通过 CI 41182752890，但生产只读 status 发现 Compose 同时返回保留旧容器，导致多容器拒绝，未执行任何应用写操作。ops.2 按 project/service 标准当前容器名筛选，并继续验证 Compose 身份；增加保留旧容器不被启动的回归，相关 42 项通过。ops.1 不作为完成发布交付，不移动其 tag。

最终交付验证：服务器真实 SSH 交互菜单和菜单“查看状态”成功，site/mirror/worker 均为 running。安装前后容器 ID、镜像 ID、启动时间和 .env/Compose 哈希完全一致；源码安装清单逐文件 SHA256 一致。只读 check 在未登录时明确拒绝，未绕过 CI。最后一次隔离完整生命周期演练通过且自身测试容器/空数据已清理。受控非秘密收据：`/tmp/chatshare-manager-stage-20261031/installed-verification.json`；生产不因工具更新重启。

[GitHub Release v3.4.41-ops.2](https://github.com/hotsu32/chat-mirror/releases/tag/v3.4.41-ops.2) 已发布为独立运维预发布包，不替换应用正式版标记。tar.gz、SHA256SUMS、SOURCE.json 三个附件均 uploaded，包 SHA256 `8336c62389b44c4fdfa46440df40f4212b9cd60d26493983e678da93b5463485` 与本地和服务器一致。工具 tag/source 不变；本段为后续证据补录，不代表新的应用部署。

## 2026-11-07 公益共享提示关闭叉

用户反馈共享说明固定浮层遮挡文件操作。代码 `fe31170d48c40fdde3eb9b6c9a579a1af479355f` 仅增加44px、可键盘访问的关闭按钮；点击移除当前页面提示，原说明、账号权限、下载链路不变。基于当前正式镜像源码03fc3c7c，不回退实时通道保活。

本地mirror全套1540通过；精确SHA的GitHub Actions [42357331116](https://github.com/hotsu32/chat-mirror/actions/runs/42357331116) 完成mirror1540、carpool1423与依赖审计。验收mirror已替换为 `chatshare-public-mirror:notice-close-fe31170d48c40fdde3eb9b6c9a579a1af479355f`，image `sha256:5d5ca3ffbf1c702712226fb45fa2223238d5410f1b905f1d56c20308c9678e63`；保留 `chatshare-public-benefit-mirror-1-before-notice-close-fe31170d`。

Chrome真实公网验收使用18443脚本中的提示挂载段与合成下载入口，覆盖1440桌面、390窄屏、真实点击关闭后原位置链接可触发、Tab/Enter关闭；窄屏无横向溢出。合成夹具隔离了依赖真实lease的传输轮询，没有借用客户内容或将此称为官方文件下载成功。截图在本机work/public-account-shared/notice-close-acceptance-desktop.png与notice-close-acceptance-mobile.png。

生产入口已核实chat.chatshare.tv及子域经宿主nginx代理60431，对应chatshare-public-production-mirror-1。08:46:46Z开始排空时9条running自然降至1；到15分钟仍有一个实际执行owner未释放，09:01:48Z已恢复新请求，未重启生产或伪造终态。随后旧长任务由既有恢复器标记 `cancelled/unproven`，短窗口两次因新聊天竞态安全拒绝。最终等待脚本在入口开放时观察15分钟仍无稳定空窗，已停止脚本；确认gate为null、running仍由用户请求产生，未残留部署进程。原镜像仍 `sha256:1e3172e3854782c1e8b88ccbd74df5b7160b379a5590b8cb1e104a4a1d56f1ca`，生产容器未重启。该候选为 `DEPLOYMENT_READY`、不是 `LIVE`；需要在低流量且能保持running为0的维护窗口执行最终短排空，再切换并做正式Chrome验收。单exclusive mirror协议不允许随意双实例切换。

## 2026-11-07 共享说明移至公益入口

此方案替代上面的关闭叉候选：移除聊天页右上角 `cs-shared-account` 浮层，保留返回主页和席位/传输检查；将公益首页原有完整共享说明移动到 Free、Plus、Pro 入口按钮组之后，不重复新增说明。精确源码 `838065c15a3521107222f1d30fb72e279cb44a9b`。生产 site 的原源码19039241是本分支祖先，site新增只有配套WS日志事件名与本次模板位置调整，不回退原功能。

本地mirror1540与carpool1423通过；[CI42378952734](https://github.com/hotsu32/chat-mirror/actions/runs/42378952734) 两套测试和依赖审计全部成功。验收mirror/site均已部署不可变 `notice-entry-838065c15a3521107222f1d30fb72e279cb44a9b`：mirror image `sha256:c2351b1ca78651693d3071de2a49a33539d826a9dcf5d3e8795a92f769d5299f`，site image `sha256:0e1fd55a2cb9ba274771ebe4a43f48394acbd57fcb15e2042f80c408789f5fc5`。对应旧容器以 `-before-notice-entry-838065c1` 保留。

真实Chrome公网验收覆盖1440×900、390×844：首页完整说明恰好一份、位于入口组之后且无横向溢出；对公网真实脚本挂载段的合成操作区验证确认不再插入右上角提示、主页按钮保留、原位置按钮能实际点击。未借用客户会话或凭据；验收环境无账号资源，不能把合成按钮点击说成真实上游文件下载。截图在本机work/public-account-shared/notice-entry-{desktop,mobile}.png和notice-removed-{desktop,mobile}.png。

正式上线准备：只在自然排空至0后封闸替换mirror与site；精确旧镜像、挂载、环境和Compose均核验并保留，异常逆序回滚，finally恢复入口。首个90秒窗口到期仍2条任务，已安全恢复开放且未替换生产；随后经主Agent协调执行唯一最多10分钟自然排空窗口，任务4→2但没有清零。只读观察确认执行观察器持续更新，最终2条已进入既有recovery、reason=progress，未证明上游终态，不能人为删行或改为完成。14:10:48UTC现场核验gate=null、running=2、服务器无部署脚本进程，入口已恢复。

最终为 `DEPLOYMENT_READY`，不是 `LIVE`。生产mirror仍源码 `03fc3c7cfc72252998836d5372ea949d2ce02d20`、image `sha256:1e3172e3854782c1e8b88ccbd74df5b7160b379a5590b8cb1e104a4a1d56f1ca`、StartedAt `2026-11-06T12:45:28.039907381Z`；site仍源码 `19039241d7a1e83ec8f498f37f3816141698bf34`、image `sha256:d6e2c433383cbabde4e1afd9e6e8aa54c4c2b68df707c7b74871065609ea5fd9`、StartedAt `2026-11-06T08:27:34.963568885Z`，两者restart0。本次未重启生产、未杀任务或恢复旧数据库；后续需真实空窗或专门解决未确证终态任务的恢复问题，不能靠延长维护、伪造完成来宣称上线。

### 同日最终上线（替代上述未上线状态）

之后一次有限只读观察保持入口开放，约10分钟未见自然空窗。用户随后明确授权取消公益当前任务并强制更新，不再等排空；只读观察立即终止，未建立自动化。该新授权只适用于公益站，已记录于本仓库AGENTS.md，其他项目不外推。

正式发布先关闭新任务入口，对当时9条running任务调用现有 `finish_task_on(...,'cancelled')`，逐条记录 `public.task.cancel` / `admin-authorized-release` 审计，明确管理员更新中断和上游终态未知；涉及席位设置既有 `admin_maintenance` 控制信号，恢复记录标为已释放。等待既有取消watcher后替换mirror实际关闭旧本地资源owner，再替换site；不伪造completed、不裸删任务、不恢复旧库。新镜像均为上文精确838065c1，env/Compose版本已更新且finally恢复入口。回滚保留 `chatshare-public-production-{mirror,site}-1-before-notice-entry-838065c1`，配置快照 `/home/ubuntu/chatshare-public-benefit/production/releases/notice-entry-838065c1`；回滚也不得恢复旧数据库或复活已取消任务。

14:29UTC生产检查两容器精确SHA/image一致、running/restart0、gate=null。真实Chrome正式公益入口桌面1440与窄屏390确认共享说明一份且在入口组之后、无横向溢出。正式镜像公网脚本挂载段＋合成按钮测试确认浮层消失、主页保留、原位按钮可点击，主页链接真实导航回 `https://public.chatshare.tv/`。这不是完整聊天或真实上游文件下载E2E，不读取客户会话验收。生产截图为本机work/public-account-shared/notice-entry-production-{desktop,mobile}.png、notice-removed-production-{desktop,mobile}.png。本次UI发布为 `LIVE`，旧已打开聊天页需刷新才能取得新脚本。

发布后复核9条审计对应任务全部仍为cancelled、重新running为0；执行观察器8秒前更新，两服务近3分钟日志均0 Traceback。只终止本任务只读观察脚本，未动商业站或其他服务。

## 2026-11-09 公益账号认证失效恢复（LIVE）

确认缺口：`auth/logout` 文档导航被镜像策略403拒绝；CARPOOL_BREAKER_MODE=off同时关闭健康隔离，且旧api_mismatch/401未被排除，历史亲和可能重新选回异常账号。

变更：公益GET/HEAD auth/login与auth/logout均本地恢复、不触发上游注销；说明先释放席位再进入。健康隔离独立于被动熔断，排除session_dead/anonymous_credential及历史api_mismatch/401；公益专属探测401归入session_dead，403不按该规则误判。未知复探保留隔离，五分钟重查，验证正常才恢复。正常历史亲和不变，不自动切换进行中的任务或删除历史。

回滚：只回滚应用镜像，继续使用当前业务数据库；无schema变更。旧off仅关闭被动信号的新语义为本次用户明确要求；回滚应用会恢复旧行为，须同时知晓异常账号可能再被选中。商业服务、账号凭据与代理不变。

本地：公益1437 passed；镜像1542 passed，追加HEAD/商业边界定向13 passed。精确提交 `d8ae454c35aac65e019597b0a021a7139c8994ce` 的完整 CI 42636726918 success。

- 公益 site / mirror 均部署该提交；不可变镜像 tag `auth-d8ae454c35aac65e019597b0a021a7139c8994ce`。site digest `sha256:1f9ca09f99e70e99d576251c84e729303ecbed873a77f060fc4458e399ad33a4`；mirror digest `sha256:8180bb631a9053bce7fc8a1a16592ae1a6e79233adbd47d3401d590d94a3a65e`。
- 公网验收环境：实际浏览器进入席位→logout恢复页→释放→重新分配；仅隔离测试库模拟认证失效，确认不重新分配坏账号。测试快照时间使用夹具更新，不能当成真实槽位运行探测；原账号暂停状态、健康记录、快照已恢复，本轮测试租约0残留。
- 正式公益 `https://public.chatshare.tv` → `https://chat.chatshare.tv`：真实浏览器席位进入、logout恢复、返回公益首页、释放、再次进入、login恢复全通过。未在生产注入失败、未发送模型消息；不宣称已恢复坏账号的凭据。桌面1440/手机390无横向溢出，恢复页文字与按钮经截图检查。
- 发现并修正运行配置遗留：`MIRROR_CARPOOL_PUBLIC` 原值 `https://chatshare.tv` 已是商业首页；改为 `https://public.chatshare.tv`，仅公益mirror返回入口改变，并同步生产compose.yml避免重建丢失。商业容器与内部carpool origin不变。首次生产URL断言失败后查明此真实缺口，修正后完整重测通过。
- 本机常用Chrome MCP连接失败，本轮使用隔离profile的后台有界面Chrome for Testing补位，未修改日常浏览器设置；本轮浏览器结束时关闭并定向回收。不能写成日常Chrome验收通过。
- 应用发布中断4个任务、返回入口配置更新中断2个任务，合计6个，均由既有finish_task_on记为cancelled并逐任务审计，不伪装完成。未等待自然排空。
- 生产两个容器运行SHA准确、restart0、观察窗无Traceback；SQLite quick_check ok、FK错误0；健康隔离集合与新分配集合交集0。持久化保留已有历史，正常账号历史亲和回归测试通过。
- 受限主机回滚/备份目录 `/opt/chatshare-auth-recovery/releases/production-auth-d8ae454c` 与 `production-auth-door-d8ae454c`；保留原容器及配置、SQLite在线备份。应用回滚保留当前DB；回滚镜像时仍应保留修正后的公益返回地址，不能盲目恢复旧商业首页地址。
- 本地证据 `/Users/Zhuanz/chatgpt-mirror/work/public-auth-expiry-20261109/`。本次只解决恢复入口与分配隔离，不将匿名截图对应到特定账号，也不宣称账号凭据故障全部修复。

## 2026-11-10 公益首页元衡API推广（LIVE）

- 用户批准静态推广卡片置于首页正文下方、页脚之前；标明推广、按量计费，链接 https://nan.meta-api.vip/ ，新标签打开且noopener/noreferrer/sponsored。不悬浮、不弹窗、不改变公益席位功能。
- 提交38f67f7a75122c24dd11d787c5b1cf804ef0e433，site镜像chatshare-public-site:promo-38f67f7a75122c24dd11d787c5b1cf804ef0e433，digest sha256:4fe10c222c2400a3bc62617d2905494363b25562408126599b0585db2ab3f21a。生产compose固定该镜像；mirror保持d8ae454c，无聊天任务取消。
- 本地carpool1437 passed。CI42762140488首轮日志锁测试1秒超时；未修改断言，相关11项本地复测通过，同SHA重跑完整业务套件通过，镜像测试与依赖审计通过。失败记录保留。
- 先部署隔离公益，再生产。日常Chrome在两环境1440/390验证：推广仅一份、静态布局、footer之前、无横向溢出；测试站键盘Enter与生产实际点击均新开正确目标站，任务标签全部关闭。截图已检查。无模型调用或价格/可靠性验证承诺。
- 生产site精确SHA、running、restart0，mirror版本保持；3分钟日志无Traceback。受限备份/旧配置位于/opt/chatshare-api-promo/releases/production-38f67f7a，旧site容器后缀-before-promo-38f67f7a，回滚使用当前数据库。
- 反馈FB-A444BA0016CC6510按用户接受的推广替代方案resolved，审计375d65e833764f50b1cb83c372f62428；不表示公益站开放免费API。
- 本地证据 /Users/Zhuanz/chatgpt-mirror/work/public-api-promo-20261110/。

## 2026-11-12 公益生成文件访问链路修复

运行代码：f026cfa336ea6e12f29f1fe4717b0f078e16c0c3（含78815dd1）。
仅更新公益 mirror；site/worker 不变。测试、生产镜像均为
`chatshare-public-mirror:file-f026cfa336ea6e12f29f1fe4717b0f078e16c0c3`，
image ID `sha256:d2c1c40a8980960008a583b0adfafb23cd32444d6aa6b97defe7f85ad83b0281`。

- 可信生成文件描述支持单文件 library download_redirect；实测原投诉关联上游为302→官方estuary，精确允许该链路，不整体开放文件库。
- 原始字节传输、受限重定向、新文件资源分类；公益文件来源证据跨释放和重启保留，商业隔离语义回归不变。
- 原生文件访问可携带绑定账号/页面/路径/参数/有效期的文件专用期望值，仍须有效Cookie和来源证据；不转发该值给上游。公网测试暴露的TLS终止地址校验已修。
- 日志增加脱敏请求指纹、文件传输字节数/流完成标记和重定向分类；不保存签名URL、文件内容或凭据。
- 最终CI 43159966701：mirror1553、carpool1437、依赖审计全部通过。初版CI43159458050通过；公网发现的初版409不隐去。
- 隔离后台有界面Chrome实测：真实生成HTML动画、原页面下载按钮落盘744字节、TXT24字节准确、红球运动、刷新下载字节一致。生产第一轮同流程通过（HTML615字节、TXT24字节）；首轮发送曾遇账号切换提示，页面重试并等待身份加载后成功，不称首次发送无故障。
- 日常Chrome扩展可以检查UI和接口，但下载事件不可依赖；最终原生落盘用独立后台可见Chrome完成，没有把API200当下载完成。
- 公益生产按用户既有强制更新授权审计取消9个运行任务，未伪标完成。回滚容器：`chatshare-public-production-mirror-1-before-file-f026cfa3`；部署记录在服务器`/opt/chatshare-file-chain/releases/production-file-f026cfa3/`，不可用旧数据库覆盖新增数据。
- 借用资源仅在服务器内部复制，完整当前Cookie checkpoint与初次导入凭据不同；只复制导入记录所得刷新401不能证明生产账号失效。验收后归还账号，恢复测试资源/checkpoint，未将测试会话覆盖回生产。
- 本机证据：`/Users/Zhuanz/chatgpt-mirror/work/file-preview-20261111/`。不上传客户截图/原会话/签名地址。新library链路有真实协议证据及集成回归；真实浏览器生成样本此次使用estuary路径，不宣称所有协议分支均由真实生成触发。
- 最终生产追加验收：HTML730字节，预览红球实际移动；TXT24字节；刷新及释放重进后下载字节一致；390px移动预览实际可见。测试Chrome进程已退出。生产第二轮日志见本机production-e2e.jsonl。借用账号已active、隔离资源已恢复且0占用。

## 2026-11-12 上传冷却隔离（LIVE）

将上传预约与文件创建的429冷却按账号＋端点隔离，保留Retry-After、缺失时30秒、等待连接后的二次检查和同账号Gate替换持久性。两端点均被官方拒绝时各自冷却，不自动切换或重放上传。没有已验证的官方账号级错误协议，不按429或自由文本猜测全局额度耗尽；错误枚举目前只用于诊断，不扩大冷却范围。
日志区分upstream_cooldown/local_cooldown，记录固定端点、有效秒数、Retry-After是否存在、白名单错误码；最多读取4KiB/1秒，不记录原文/凭据/签名。旧测试先复现交叉误拦截，再验证修复。
公益及商业将各自基于当前运行源码构建最小修复，不将公益专属历史开放语义带入商业；先隔离环境，再生产。回滚仅应用镜像，保留当前数据与原配置。

发布结果：公益运行5a4bf9f68e653e03bbdeaeb594eeb6f45eeae4d1，商业独立最小补丁运行33fc0ccccabf645f8cb8bc93e29a5a5a0987d539。公益1560/商业1642本地镜像测试通过，CI43190693447/43190622381 success；两环境实际镜像独立容器上传专项各16 passed。镜像测试容器首轮缺httpx失败，补齐测试依赖后重跑通过，未改生产依赖。商业首轮误在app移植前启动全套测试，失败记录保留，最终完整重跑1642 passed。
先部署隔离mirror再生产；公益公网测试首页正常但无可分配测试账号，未称测试站真实上传通过。生产后台有界面独立Chrome：正常进入Plus，合成文本上传创建200/存储201/处理200，附件实际可见，等待15秒没有重复上传；释放席位成功并关闭浏览器。日常Chrome仅有扩展连接页，采用独立Chrome补位。商业实际镜像故障回归通过，但本轮没有商业登录态浏览器上传验收，不能称两站完整浏览器E2E通过。
公益中断7条在途任务，均持久cancelled并审计；商业关新任务入口后running=0切换，未取消任务。两站running/restarts0/新增Traceback0；业务站和控制服务未更新。公网仍有文件库403隔离决策，此次未扩大文件库权限；不声称根治上游429。
公益镜像ID sha256:1a8d4ab2b80484432d07cb6c9fb517717205222ea3ab491d63d7ef93c2916ab5；商业sha256:475d2e6fedc936503c1207eb9af52da37bbb357c7f7d4de279ba7a2bfb541e31。不可变tag分别upload-加完整SHA。公益两套compose镜像固定更新；回滚原容器后缀-before-upload-5a4bf9f6 / -before-upload-33fc0ccc，备份与原配置位于/opt/chatshare-upload-cooldown/releases/，回滚不得恢复旧业务数据库。
本机证据work/upload-limit-20261112/，含所有失败与最终测试记录。本次未借改账号凭据，未修改订单权益。

## 2026-11-12 公益账号目录（LIVE）

公益站从按档位自动分配改为按永久编号＋花名自选，展示每账号实际占用与可用状态，不公开真实邮箱或内部账号标识。满员不排队，收藏链接只定位，不占席；同档切换仍须先释放。聊天侧栏的名称、复制和目录链接位于正常文档流，避开上游导航功能白名单，不改变上游权限。历史仍在原账号内；首页不再列出对话或写标题索引，旧入口返回目录。迁移提示只对保有原匿名 Cookie 的旧访客展示一次，不继续做历史亲和。商业站未部署。

- 应用提交 `a5603cf12a6fef5d6519dc02b9609da44a5dfa95`（目录主提交 `f6fd11bc`）。GitHub Actions 43360609072 的业务、镜像、依赖审计通过；本机业务 1444、镜像 1562 通过。另有迁移、同账号精确进入、最后一席并发、满员及异常账号、授权和商业标题同步回归。
- 两站点环境的公益 site/mirror 以同 SHA 不可变 `directory-<完整 SHA>` 发布。site image ID `sha256:288e85a5b1f87228b447129a3f079fb215585b40e8f23ee0b9e9de0c7799251b`，mirror `sha256:50b8c2d8148d5ac372858bfd798d769f94747cf197e02a5ef05b994d0e733f47`。Schema 39 加表并取消旧有效预约，保留邮箱档案及现有租约、任务、对话归属；没有删除历史。生产 quick_check=ok、FK 0、预约占位 0、发布门已撤销，两容器无重启。
- 测试站首发完整性检查发现 18 条旧测试数据的外键残留，自动应用回滚；在线备份证明升级前后为同一组，无新增。重新部署和生产继续使用当前数据库，不从旧备份覆盖数据。测试站浏览器发现新按钮被旧导航白名单误拦，修正后再跑 CI 与端到端。
- 先测试站再生产，真实浏览器验证指定账号进入、收到合成测试回复、释放后从账号书签重进并在侧栏打开该对话、刷新、清 Cookie 后重新进入同名账号并读到对话。两环境桌面与 390px 手机无横向溢出。日常 Chrome 验证旧访客迁移提示只出现一次、生产目录搜索与复制入口；核心聊天链路使用后台有界面 Chrome。附加的测试站文件上传探针未看到附件，不计为本次通过项；未修改上传协议。
- 生产首轮聊天侧栏复制未收到鼠标事件；诊断中原生控件也出现点击未送达，不据此改动生产布局。独立后台有界面 Chrome 复测捕获可信 pointerdown/click，显示「已复制」，并从剪贴板读回与目录完全一致的账号名（`production-clipboard-r3.jsonl`）。旧测试尝试保留；测试租约已释放、任务浏览器及日常 Chrome 测试标签已关闭。
- 生产切换按用户授权取消 9 个在途公益任务并逐条审计，未标记完成。测试席位已释放，借用的两组测试资源与隔离 Cookie checkpoint 均恢复，未将隔离环境凭据覆盖到生产。发布检查和浏览器证据保存在本机 `work/public-directory-20261112/`。
- 回滚：生产旧 site/mirror 容器后缀 `-before-directory-r2-a5603cf1`，发布原配置及 SQLite 在线备份在 `/opt/chatshare-account-directory/releases/production-directory-r2-a5603cf1/`。回滚只切回应用及镜像配置，保留当前数据库和任务取消审计；不会重新激活已取消的排队预约。生产 Compose 已固定新版镜像。

### 公益目录隐藏不可分配账号（LIVE）

- 公益目录、搜索、一次性迁移提示和收藏入口复用当前账号准入规则：退役、暂停和健康不达标的账号不公开，健康满员账号仍显示占用数。旧收藏统一返回目录，不暴露后台状态；隐藏账号的当前持有人仍可通过不显示账号身份的入口释放席位。没有修改账号状态、删除档案、重新编号或迁移历史。
- 提交 `592fcc3dea7b3c9bb8862728f8a77529225ba60a`。本地业务 1445 通过；GitHub Actions 43363958876 首轮未改动的镜像历史等待测试失败，单文件 9 项通过，原提交复跑镜像后所有 CI jobs 通过，保留首轮失败记录。
- 先隔离站再生产，只切换公益 site 为 `chatshare-public-site:visibility-592fcc3dea7b3c9bb8862728f8a77529225ba60a`，image `sha256:ec9a8730421cf21b446e5b7bcf66bf62e0ee3b5def045e96c6f69646213b1a01`；两个 Compose 均固定新版。公益聊天镜像与商业站未重启，未主动取消任务。生产 site restart=0，观察窗 Traceback/未捕获异常 0，SQLite quick_check=ok、FK=0，测试站已知 18 条旧外键残留不变。
- 常用 Chrome 真实公网验收：隔离站隐藏退役账号和空状态；生产桌面 1440 / 手机 390 无横向溢出，页面 14 个账号与后台准入名单一致，后台保留 33 个编号，其中退役 15、其他暂不准入 4。旧收藏回目录、健康收藏定位、按花名搜索、健康账号选号进入真实聊天页并回目录释放通过；未额外发送模型消息。测试标签已关闭。证据目录 `work/public-directory-visibility-20261112/`。
- 回滚仅切回旧 site 和 Compose，保留当前数据库：旧容器后缀 `-before-visibility-592fcc3d`，私有配置及在线备份在 `/opt/chatshare-directory-visibility/releases/production-592fcc3d/`。

## 2026-11-16 图片预览授权修复

- 公益代码 `ff2962f21fe526c3a1a28bc2c944de1a9b5ff31e`：精确放行 POST 单文件 image_safety_preview；识别成功 Python execution_output 的 server/image 归属，保留文件和账号边界。原POST回归4失败、Python归属回归2失败均已复现并转绿。完整镜像1577通过，CI43808537478业务/镜像/依赖审计通过。
- 安全审计发现旧依赖 opentelemetry-api 1.45.1，升级1.45.2及锁定哈希；首轮失败保留，未降低断言。
- 已先隔离后生产更新mirror为 `chatshare-public-mirror:preview-ff2962f21fe526c3a1a28bc2c944de1a9b5ff31e`，image ID `sha256:cd239323ca89addfb1981ecc60f1843274724d337fea47ef3b8c0263002b91ae`。site/worker未更新。生产中断6个在途任务并记录cancelled审计；无schema或账号健康修改。
- 常用Chrome隔离站真实生成Python折线图，初版复现图像不可用；最终版本同会话刷新后下载403→200。常用Chrome隐藏状态无法完成懒加载解码，后台有界面浏览器实际显示689×390图片并刷新成功，截图检查通过。生产浏览器验收结果续记于本节；不能将接口200当完整验收。
- 回退容器后缀 `-before-preview-ff2962f2`，私有配置/在线备份 `/opt/chatshare-image-preview/releases/production-preview-ff2962f2/`，回退保留当前数据库。测试资源已恢复；本机详细证据 `work/image-preview-20261115/FINDINGS.md`。
- 最终生产后台有界面Chrome：同一合成折线图实际解码689×390、刷新后仍正常；截图核对通过，测试席位释放，任务浏览器关闭。首轮测试沿用隔离编号未找到目标入口，纠正生产编号后通过，失败保留。两份借用资源均恢复并释放，常用Chrome本任务标签关闭。运行镜像restart0、观察窗Traceback0，两套Compose已固定镜像。此次LIVE限定为已复现的图片归属/预览误拦，不声称能恢复上游过期文件。

## 2026-11-22 公益目录行分母修复（LIVE）

- 应用提交 `7758249204d7d00e266ed0c2235cc360d55171c7`；仅更新公益 site，mirror/worker/runtime 未重启，无 schema 或数据变更。镜像 `chatshare-public-site:rowlend-77582492`，image ID `sha256:be1fa13119c4324e9efbd93fb3cfc370558f0322e3433dea3be817a5389460bc`，revision label 为完整提交。
- 行分母改为 `capacity − commercial_occupied`（该号实际可借给公益的席位），分子仍为 `public_occupied`；行文案改为「公益占用 N / 可借 M」，`可进入` / `已满` 与只列 `public_occupied > 0 or can_enter` 的过滤不变。档位标题仍为「已用 X / 共 Y 席」，当该档 `reserve > 0` 时同行追加「（另有 N 席保留给商业客户）」。
- 行分母之和与标题的算术关系是 `sum(rows) − reserve = quota`，不是加 reserve；现场 Plus 6 席配额 + 1 保留 = 行分母 7。此前 0/5、3/5 与 3/6 的 5+5=10 无法对账，现为各行可借分母与保留说明。
- 本地 carpool 全套 1502 passed（无 skip/删除）；新增用例覆盖 capacity 5/commercial 3 → 0/2、capacity 5/commercial 0 → 3/5、保留说明仅在 reserve>0 出现、以及行分母与标题对账。
- 生产前文本：Plus「已用 3 / 共 6 席」，行「占用 0 / 5」「占用 3 / 5」。部署后（租约已漂移）：Plus「已用 5 / 共 6 席（另有 1 席保留给商业客户）」，行「公益占用 2 / 2」「公益占用 3 / 5」；Pro「已用 2 / 共 2 席（另有 1 席保留给商业客户）」，行「公益占用 2 / 3」。site restart=0，观察窗 Traceback 0，SQLite quick_check=ok。
- 回滚标签 `chatshare-public-site:lentonly-e8ff4830`（旧容器 revision `e8ff4830`）；`compose.yml` 备份 `production/compose.yml.bak-rowlend-20261122T073749Z`，构建目录 `builds/rowlend-77582492`。回滚只切回 site 镜像，保留当前数据库。

## 2026-11-22 公益席位行分数对账与商业站入口（LIVE）

- 保留每行分数：行分子为该号 `public_occupied`，行分母为该号在档位配额中的份额，按稳定武侠编号做确定性瀑布，每行取 `min(可借席位 capacity−commercial_occupied, 剩余配额)`。`allocate_row_shares` 是唯一分配函数，标题的授予总额与所有行分母都来自它；标题 X 为档位 `public_occupied`。既不会给某号超过自身可借席位，也保证行分子之和等于 X、行分母之和等于标题 Y。父级括号「另有 N 席保留给商业客户」全部移除。
- 商业入口：席位列表下方、使用说明上方新增「公益席位是大家共用的，满员时需要等待。需要随时可用的独享席位，可以看看商业站。」与「了解商业站 →」；href 使用 `CARPOOL_COMMERCIAL_SIGNIN_ORIGIN`（生产为 `https://chatshare.tv`），不硬编码。空状态渲染同一文案的主块；某档有行且全部 `已满` 时在该档下显示「本档已满，独享席位见商业站 →」。纯服务端渲染，无新增客户端请求。
- 应用提交 `7d60fa7c9f27109c9df4172ab05e476a7c4fa581`；本地 carpool 全套 1506 passed（本机以隔离 `websockets==17.3` 对齐 `requirements.in`，未改项目依赖），无 skip/删除。新增用例覆盖行分数对账、保留削减、配置 origin 的商业块、满档提示、空状态主块。
- 仅更新公益 site：镜像 `chatshare-public-site:seatshare-7d60fa7c`，image ID `sha256:1748006d0c9e1acf888d83d84abcebf7541d25b451610db636dd3c77b21bdceb`，revision label 为完整提交。mirror/worker 未重启。
- 部署前：Plus「已用 6 / 共 6 席（另有 1 席保留给商业客户）」，行 `2 / 2`、`4 / 5`；Pro「已用 1 / 共 2 席（另有 1 席保留给商业客户）」，行 `1 / 3`。部署后：Plus「已用 6 / 共 6 席」，行 `2 / 2`、`4 / 4`，并显示本档已满提示；Pro「已用 1 / 共 2 席」，行 `1 / 2`；页底商业块 href `https://chatshare.tv`；无「保留给商业客户」。site restart=0，观察窗 Traceback 0。
- 回滚：`compose.yml` 备份 `production/compose.yml.bak-seatshare-20261122T075631Z`；旧镜像 `chatshare-public-site:rowlend-77582492`（image ID `sha256:be1fa13119c4324e9efbd93fb3cfc370558f0322e3433dea3be817a5389460bc`）保留。回滚只切回 site 镜像，保留当前数据库。

## 2026-11-22 商业站 Work 工作台文案（LIVE）

- 商业与公益镜像已刻意分流：商业频道启用 ChatGPT Work，公益频道不启用。商业席位的卖点因此必须写进公益漏斗。
- 文案：常驻块与空状态主块改为「公益席位只开放聊天，大家共用，满员时需要等待。商业站开放 Work 工作台，还有随时可用的独享席位。」，按钮仍为「了解商业站 →」；某档有行且全部 `已满` 时，档下提示改为「本档已满；商业站开放 Work 工作台，也有独享席位 →」。href 继续使用 `CARPOOL_COMMERCIAL_SIGNIN_ORIGIN`（生产 `https://chatshare.tv`），未硬编码；纯服务端渲染，无新增客户端请求；席位、租约、额度与过滤逻辑未改。
- 应用提交 `8efd1d69bf4db8e9817a2e78ed211cf963544230`；本地 carpool 全套 1506 passed、0 skipped，未删除或跳过任何测试。新增断言覆盖漏斗块同时含「Work」「独享席位」、空状态同一文案、满档提示含「Work」、未配置商业 origin 时不渲染文案。
- 仅更新公益 site：镜像 `chatshare-public-site:workfunnel-8efd1d69`，image ID `sha256:c99d9ab54c29b01e45fd100b8a52f3b1319a5315682c19b6368891bbeb4ed45a`，revision label 为完整提交。mirror/worker 未重启。
- 生产渲染核验（`curl -s -H "Host: public.chatshare.tv" http://127.0.0.1:60432/`）：常驻块文本含「Work」「独享席位」，href `https://chatshare.tv`；满档提示文本含「Work」，href `https://chatshare.tv`。HTTP 200，site restart=0，观察窗 Traceback 0，SQLite `quick_check=ok`、`foreign_key_check` 空。
- 回滚：`compose.yml` 备份 `production/compose.yml.bak-workfunnel-20261122T092222Z`；旧镜像 `chatshare-public-site:seatshare-7d60fa7c`（image ID `sha256:1748006d0c9e1acf888d83d84abcebf7541d25b451610db636dd3c77b21bdceb`，旧容器 `93bbaebc5deb576abe198d3d82ed4fa8b7c255b4c2d8a4df33be87a490e1c52c`）保留。回滚只切回 site 镜像，保留当前数据库：`sudo bash -c 'cd /home/ubuntu/chatshare-public-benefit/production && cp compose.yml.bak-workfunnel-20261122T092222Z compose.yml && docker compose up -d --no-deps --no-build site'`。
### 2026-10-27 commercial business frontend staging only

User explicitly requested approved A design implementation and existing test-domain public checks. Deployed `v4.0.0-acceptance.20261027.6` / `e032f2c9` to `commercial-acceptance-site` at site.acceptance.chat.chatshare.tv. Scope is frontend plus local-read homepage/announcement routes; no schema, DNS, account or mirror changes. Image `sha256:cc9b09db1a3736ec6153728c8e57de89f60b1569078d3c5974a5f6085ec3b3ee`; previous site retained as `commercial-acceptance-site-before-v4.0.0-acceptance.20261027.6`. Rollback: stop/remove only new site container, rename retained container back and start it; original state mount and env preserved. Fresh 35 site tests +7 real integration tests and daily Chrome WY navigation/Plus-Pro entry passed, details in docs/commercial/PUBLIC_ACCEPTANCE.md. Status STAGED / ready for user visual review, not production LIVE.

### 2026-10-27 commercial production migration — in progress

User explicitly authorized migration and root cutover. Final override excludes the three gifted Pro grants; keep their source audit. Exactly five historical Plus accounts enter the commercial pool, all other inventory stays public. Backup `/opt/chatshare-migration/20261027-061721` on origin; both SQLite integrity and restore-to-memory checks passed. Isolated rehearsal imports 5 users,13 orders,6 positive payments totaling16700 cents,4 activePlus grants,39 verified writable histories;1 old readonly history is not promoted. Retry adds0 users. Source private records remain server-side.

Candidate immutable tag `v4.0.0-production.20261027.3` / `78ab7796`. Independent `/opt/chatshare-commercial-production` env/state; acceptance untouched. Site image9d7ea2dd…,control a988f6a2…,mirror d9ab302c…. Origin loopback60561/60562/60563,edge mTLS19448. Public alias works; root not cut yet. Five source accounts are closed to new public allocation, existing leases/tasks continue. No actual payment charge. Do not mark LIVE before production identity/ledger/slot separation and dailyChrome critical flow checks. Routing backup plan: `/root/chatshare-cutover-20261027/chatshare-edge.before` on edge, remove only new root vhost and reload after nginx-t; never overwrite new payment data with old backups.

### 2026-10-27 production cutover smoke

Root/www now serve the approved commercial homepage; public.chatshare.tv serves
public-benefit entry, chat.chatshare.tv remains its mirror, mirror.chatshare.tv
serves commercial accounts. User authorized idle public lease release with no
running tasks: final2 leases released after guard; all5 source accounts off/off.
Only these5 historicalPlus moved; public retains6Free/19Plus/1Pro active accounts.

Site/mirror remain immutable v4.0.0-production.20261027.3 (78ab7796).
Control/observer deploy v4.0.0-production.20261027.4 (14b7408ac09f057eeb9eb6beef39487bb003a0ec),
image sha256:929b775be68c0880de01d98da714be7f1be16f5d8654ab099c9d9a9bcb82853f.
Prior control/observer containers retained with suffix -before-20261027-4.
The sequence UPSERT initializes beyond imported snapshot generations;37 targeted
tests pass. Observer joins commercial-production and existing chatshare management
network, retains allowlist3 and no lifecycle/export runner.

Database-only credential handoff initially returned anonymous for4 accounts.
Exact current-version source runtime checkpoints restored all5 identities/Plus;
previous target checkpoints retained privately under the migration backup.
Latest persisted health5ok,3fresh running/schedulable/Chrome-ready snapshots.
No overlap in public leases. SQLite quick_check3ok, target FK violations0.
All4 containers running,restart0,no traceback in fresh5-minute logs.

Legacy5 identities/password hashes match source;13orders,6positive payments16700
cents;4activePlus expiries unchanged;0Pro grants. Expired rights not revived.
No blanket outage compensation applied: a stopped legacy container alone does not
prove per-user unavailable duration or absence of prior manual compensation.
39verified writable histories imported;1old readonly remains in source audit.
Public root/mobile, dailyChrome WY email login, originalPlus two replies, composer,
reload/history restoration and returnDashboard pass. Callback old/new aliases
accept a signed duplicate of an existing historic payment with unchanged ledger
counts. No real payment charge, no newPro or exclusive inventory validation.
Order list/details passed; scoped migration status LIVE. Evidence is recorded in PUBLIC_ACCEPTANCE.md.

Rollback routing: restore /root/chatshare-cutover-20261027/chatshare-edge.before
on edge, remove only new root vhost, nginx -t then reload. Account handoff must
remain single-owner: never enable those5 public accounts while commercial serves.
New registrations are already occurring; preserve all new data/payment facts.
Do not restore old database snapshots over live writes. Application rollback can
restore retained control/observer containers on the same state; retain runtime
checkpoint handoff. A routed rollback is not an automatic data rollback.

### 2026-10-27 商业站 AWS 验证码邮件（配置发布 v4.0.0-production.20261027.5）

状态 LIVE。用户授权将商业站 163 SMTP 替换为 AWS；已使用用户提供的 Mail Manager 认证入口，SES 区域 us-west-2，发件人 `ChatShare <no-reply@notify.chatshare.tv>`。端口 587 强制 STARTTLS，CSV 原始用户名/密码仅进入服务器 root/0600 的 `site.env`。独立发信子域 DKIM、SPF、自定义 MAIL FROM 与 DMARC 已生效，规则集为 `send-to-internet`。

业务站仍运行不可变 `v4.0.0-production.20261027.3` / `78ab7796`，镜像 `sha256:9d7ea2dd5b89475cf64157dbe86a1f4ff59667a2dcb8b37c0153ae2952d855b9`；本次不构建新应用镜像。六项 SMTP 环境变量变化已逐项比对，其余环境、HostConfig、网络及状态挂载不变。切换耗时约 1.6 秒；新容器 running/restart0，healthz200，无新 SMTP 异常/traceback，SQLite quick_check=ok。

相关测试：`site/tests` 与 `tests/commercial_acceptance/test_site_http.py` 共 43 项通过（本机 Python 3.11，现有 anyio 弃用警告 1 条）。先从生产服务器向用户指定 Gmail 试发，随后桌面 Chrome 在 `https://chatshare.tv/login` 申请真实登录验证码，两封均进入收件箱且 SPF/DKIM/DMARC 全部通过；验证码实际登录 Dashboard 成功。真实验证码、收件人资料和 SMTP 凭据不进入发布记录。只凭 SMTP 接受不算验收完成。

回滚目录 `/opt/chatshare-commercial-production/releases/smtp-ses-20261027T090159Z`，旧容器 `commercial-production-site-before-ses-20261027T090159Z`。恢复旧 env/旧容器时复用当前业务状态，禁止覆盖新写入的数据库。未故意回滚生产；公益站、验收站和镜像组件保持原配置。详细步骤见 `deploy/commercial-production/README.md`，选型说明见 `.agents/notes/implemented/process/2026-10-27-aws-verification-mail.md`。

### 2026-10-27 验证码页面反馈 v4.0.0-production.20261027.6

实现与本地验证完成，部署状态由后续验收记录确认。注册页常驻说明已注册邮箱不再发送注册验证码，并提供验证码登录/找回密码入口；登录与找回页显示各自资格说明。请求中、受理、失败及限流状态显示在验证码输入框下方，不再依赖短暂的页面底部通知。成功反馈不宣称邮件已投递，API 泛化响应与发送资格、次数限制、CSRF 和一次性消费保持。

业务站与商业验收 72 passed / 1 skipped（既有可选独立有头浏览器开关未开启），新增 7 项防信息泄露、发信失败和页面可访问性检查。桌面 Chrome 本地真实请求验证 37 秒状态持久、错误/429 按钮恢复、换邮箱清旧反馈、注册转验证码登录；amd64 Docker 构建及镜像内 health/三页/JS/CSS 通过。公网和运行 digest 在部署后补录，不用本地检查代替。

只发布业务站资源，不改变数据库、SMTP 或其他组件。生产候选从准确提交的干净 site 源码和上一业务站不可变镜像构建，保留其运行依赖；保留原容器、env 和当前业务状态。回退使用旧容器挂载当前数据库，禁止覆盖新业务写入。

#### 同日生产部署与公网复验

状态 LIVE。业务站部署 `v4.0.0-production.20261027.6` / `4238142dafd7ddac916f45c8cef96b80e07b9fc1`，镜像 `sha256:4d4f35fb2bab4f56a984ecb7521d8c21844815e9d4e6b21e342d82fcd2bef5d9`。构建复用 `.3` 的已验证镜像作为基底，只复制准确提交的 site 源码；实际镜像内三页/静态资源、验证码请求、429 和 CSRF 拒绝检查通过。对应 CI `40483998096` 的镜像/控制测试和依赖审计全部 success。

配置、HostConfig、网络均与切换前一致，保留当前 AWS 发信配置。切换约 1.6 秒，running/restart0，无新 traceback/SMTP 异常，数据库 quick_check=ok。回滚材料在 `/opt/chatshare-commercial-production/releases/v4.0.0-production.20261027.6`，旧容器 `commercial-production-site-before-auth-feedback-20261027-6`；回退继续使用当前数据库，不回写切换前快照。

桌面 Chrome 公网复现已有邮箱的注册申请：说明及入口可见，受理状态在 39 秒后仍显示；直接链接打开验证码登录模式。注册与登录请求到状态显示的自动化交互耗时分别约 3.14/3.18 秒（含浏览器控制开销，非服务器耗时或 LCP 指标）。新登录验证码进入授权 Gmail 收件箱，SPF/DKIM/DMARC 均 pass，使用最新验证码成功进入 Dashboard；邮件会话中的旧验证码被正确拒绝。没有进行移动端实机或生产故障注入；失败/429 的页面交互在本地真实 HTTP 服务验证。

### 2026-10-27 易支付回调金额兼容 v4.0.0-production.20261027.7

状态 LOCAL_VERIFIED，构建/部署/原生通知恢复待后续记录。渠道将 `31.00` 签名编码为 `31`，业务金额解析错误拒绝整数，导致已收款订单仍待付款。修复只涉及业务适配层：原文验签后以整数精确换算分，接受整数与一/两位小数；拒绝指数、符号、空白、Unicode 数字及过多小数，保留金额快照、商户/渠道/状态与重复交易限制。

先复现新增测试 11 失败，再验证 site 与商业集成 97 passed / 1 skipped（既有可选独立浏览器），控制端库存 4 passed。无 schema 或配置变化；发布只更新 site，保持 mirror/control/observer。保留上一业务镜像、容器、env 和当前数据库回滚路径，禁止以旧快照覆盖后续支付事实。

#### 同轮部署、原生通知恢复与公网验收

状态 LIVE。site 不可变 tag `v4.0.0-production.20261027.7`，源码 `de512d19335e7079939f692c2f451c5927d044ad`，运行镜像 `sha256:0988888b33583a1f9032e51c2ce27cf07f6a9353b8543b0c05720f374fd88cdc`。从 tag archive 的干净 site 源码构建，复用 `.6` 已验证依赖；候选容器验证三种金额格式、真实应用回调/开通/唯一性与坏签名拒绝，最终镜像再次核对原文签名及源码摘要。首轮最终构建 SSH 连接中断，提前发起的镜像检查因镜像尚不存在失败；确认未运行构建进程后重新构建并复验成功，失败期间未切换生产。

源码 CI `40488982353` 的 business、mirror、mirror/control 和 dependency-audit 全部 success；笔记 CI `40488982379` success。切换约 1.28 秒，env、HostConfig、网络、state 挂载逐项一致，运行 restart0、新日志 traceback0/ERROR0，SQLite quick_check=ok。mirror/control/observer 未更新。

用户本机已登录 Chrome 在易支付后台仅选择已核实付款的订单，执行服务器端原生通知重试，页面显示成功；第二次原生重试也成功。业务订单 active，payment event=1，entitlement=1；镜像 grant 与业务到期一致，完整服务时长 2592000 秒（30 天），重复通知后 grant/到期/收款数量不变。另一笔渠道未付订单仍 pending_payment、无收款/权益。没有手工写订单成功或新增扣款。

公网已登录业务订单页真实加载、本人未付款订单展示正常，导航与状态读取约 2.283 秒（含自动化开销，非服务器性能或 LCP）。普通用户访问后台被正确拒绝；没有代客户登录或新发上游聊天，客户权益由业务账本和客户端认证的镜像 grant 双重核对。本轮仅完成支付恢复范围的验收。

回滚材料 `/opt/chatshare-commercial-production/releases/v4.0.0-production.20261027.7`，前一容器 `commercial-production-site-before-epay-20261027-7`，原镜像 `.6` / `sha256:4d4f35fb2bab4f56a984ecb7521d8c21844815e9d4e6b21e342d82fcd2bef5d9` 保留。停止/移除新 site 容器后可将前一容器改回原名并启动，继续挂载当前业务库；禁止覆盖本轮已落地的支付与权益事实。未故意执行生产回滚。受限服务器保存部署 manifest/回滚快照，脱敏 UI 证据在 `work/payment-callback-20261027/provider-notify-success.png`。

### 2026-10-27 长任务流修复（发布准备）

按本仓库持续发布授权执行镜像组件更新。商业候选 `v4.0.0-acceptance.20261027.9` / `8bf5af35b784450b8a36298aa6a53ca22adeb979`，准备推广为 `v4.0.0-production.20261027.8`；公益 `v3.4.39` / `f330d46e100599d29859315b5e2affd759e9b2c9`。商业已合入最新 `c867a0cd`，不重新部署业务站、控制服务或支付改动。

商业完整镜像 1558 passed、业务/契约 97 passed/1 skipped，公益完整 1459 passed；之后 CSV 精确菜单修复两版各 76 项权限/下载回归通过。真实 70 秒静默测试于 15/30/45/60 秒保活，结果完整，不刷新业务进展时钟。商业独立公网常用 Chrome：8 附件 PPTX、Python 中间过程、42961 字节文件与 8 标记/总额3996验证；网络断流后1次生成+1次resume，最终结果338350。最终候选补测CSV菜单/落盘。

只替换 mirror 容器，原 env、HostConfig、网络别名及挂载保持；不改 DNS、账号池、凭据和数据库。旧容器按 `-before-<tag>` 保留，元数据服务器 root/0600 保管；失败自动恢复旧容器，回退复用当前状态，不恢复旧数据库覆盖新写入。生产 smoke 仍须真实 Chrome 生成/下载、流事件、权限及日志/容器状态，尚未据此标 LIVE。历史读取遇真实上游429，遵循共享冷却，不以重发生成规避。

商业生产 mirror 已部署 `.8`，digest `sha256:d7e99b6c9468c694695da216f844733d0f2fe30b553fc75dcd165bbb0cc324f7`；公益独立 runtime60421 与生产60431已部署 `v3.4.39`，digest `sha256:29a494e08dfca90f61308b621ade389891626bb89f2e509650ceae4cfc85a1fe`。两版 env/ports 比较一致，旧容器保留，生产真实 Chrome 复验进行中。公益候选首轮因错误 Host 被识别为 sandbox 而探针403，已自动回退；改用 runtime 实际Host `pb-chat.chatshare.tv:18443` 后成功，不修改业务路由或弱化探针。Docker Engine 最低 API1.44，部署工具按该版本调用。

#### 生产复验完成

两版本次长任务修复状态 LIVE。商业 WY 生产8附件任务：工具/思考摘要/最终正文均到达，PPTX原生下载37852字节、9页、8个marker和3996总额均验证；重开原对话后下载仍可用。公益生产8附件任务主动注入一次网络断流，生成POST1、resume POST1，约75秒完成，Python中间事件与最终结果完整，重开后原生下载42773字节、9页、8个marker及3996验证，SHA256 `ffc6cafd6143acccf4eaf84a0809f74901b203e89fefe0ba3f0d58b6435603c8`。截图与解析结果在本地 `work/long-task-diagnosis/`，不提交会话内容或凭据。

两个容器running/restart0，观察窗口无Traceback；正常用户流持续完成。上游历史读取429及个别其他用户上游错误仍存在，不宣称根治外部限制。错误资源清理由确定性断流/取消/close失败测试验证，未做生产压力轰炸。商业CI40495453325 success。公益镜像CI通过，旧业务探针3项因ASGI直接冒泡新的IncompleteStream而失败，测试专用修正a6783a8f保留所有负例/隔离断言，完整业务1308 passed；此提交不改变生产运行代码，不重启服务，最新CI单独核实。

最终CI：公益测试专用提交a6783a8f的40496278012全部success；商业40495453325全部success。两版中文GitHub Release已发布，测试标签与MCP桥已关闭，保留用户既有Chrome。

## 2026-10-27 当前轮恢复静默体验

用户批准默认静默、失败局部提示，并要求独立公网测试后两版发布。
商业代码候选 `6ee2103ce26b4594c55f28f0095bff7d1f9017ed`，候选tag `v4.0.0-acceptance.20261027.13`；独立staging镜像 `sha256:28fdeb93f9361aa27a16b4fa51d294bbfcfd3e97fe32f448f6c3d736c3c3b393`。

验证：本地镜像1560通过；最后audit收紧27项定向通过，CI 40518967751/40518967606 success。真实日常Chrome WY Plus候选：Python生成CSV并显示原生工具/文件，60帧、1生成、0镜像提示；7.6秒注入一次连接故障，9.3秒原生resume，1send+1resume、原结果完整、0提示。合成30秒故障夹具（明确非自然故障）验证局部位置、原生反馈去重、主页清理；按钮真实只读GET成功保留草稿，注入429只读失败仍保留输入框/草稿、显示“暂时无法加载，请稍后再试”，没有生成重放。

已发布中间生产tag `v4.0.0-production.20261027.9`，SHA `3c9113ce945dee01e5ea023db75cd003fd3619c8`，镜像 `sha256:38282e2a593b58c2f66e978a512b4b0a3941d51f2c400c7f68fcdbf6378921e3`，rollback容器 `commercial-production-mirror-before-v4-0-0-production-20261027-9`，env/挂载/ports保持。生产WY原生Python→tool→final、338350及txt卡片可见，0镜像附加提示。第一轮上游只承诺执行便结束，历史确认 final/end_turn=true/finished_successfully，非镜像截断；未把该轮算工具通过。

公益候选 `805d1dc55e2c0f30c64bbbd8faa2e991f48cb535`/`v3.4.40-rc.4`。完整镜像1461通过。公益独立站当前0/0席位，真实任务验收待主Agent补隔离资源，不允许跳过该门直接生产。

截图黄色“部分任务连接已中断…”来自第二套cs-task-recovery，按lease聚合历史恢复记录，没有当前对话约束。本次去除该全局渲染，后台任务核验/TTL/预算不变。只读抽样公益185条abandoned_unknown、110条checking历史记录，实际running恢复2条；日志仍有真实401/429，不据截图断言全部是假故障。证据仅保存聚合元数据，无客户内容/凭据。

商业最终生产 `v4.0.0-production.20261027.10` = `6ee2103ce26b4594c55f28f0095bff7d1f9017ed`，复用已验收候选digest `sha256:28fdeb93f9361aa27a16b4fa51d294bbfcfd3e97fe32f448f6c3d736c3c3b393`；旧容器 `commercial-production-mirror-before-v4-0-0-production-20261027-10` 可回退，env/ports/state不变。
公益独立staging资源由主Agent临时补齐后，真实Chrome Python→tool→final已通过，结果338350及quiet_recovery.txt文件卡片，单次生成、0额外提示。进一步一次断流复验进行中。

公益生产冒烟通过：真实日常Chrome Plus新对话显示“思考了9s”→“已分析”→2870及txt文件卡片，1send、tool帧及DONE可见、0额外提示。首页正常释放测试席位；生产日志近5分钟0 Traceback，公益仍有1条真实429，未伪称上游无配额错误。两版运行tag/SHA/digest复核且0重启。该静默UI发布达到LIVE，不覆盖其他历史验收缺口。

## 2026-10-27 动态共享库存与独享停售生产发布

候选 `v4.0.0-acceptance.20261027.15`，生产 `v4.0.0-production.20261027.11`，源码 `170e971bfbb20bfc4a6e5ba37abf166e15a400ba`。本次更新 control、observer、site；商业镜像保持已验收 `.10`，公益镜像保持 `v3.4.40`。

- control/observer digest `sha256:78226b8b4f4d482362948b20f88fec84c4788e4e7add95dbb7438c9452cc4687`。
- site digest `sha256:50549048580b9887fb316c40988b9228d8786aeeac2ef12f7c7d8d5d8c54293d`。
- 备份 `/opt/chatshare-commercial-production/releases/v4.0.0-production.20261027.11/attempt-2`；各旧容器以 `-before-v4-0-0-production-20261027-11` 保留。env、ports、网络和挂载保持。

首次切换遇 Docker stop 对已停止容器返回304，被脚本错误当失败；自动执行数据兼容回退并启动原服务，6份授权不变。部署工具修正仅对 start/stop 接受304后重试，迁移ID `dynamic-shared-20261027-retry-1` 成功。原尝试保留 rolled_back 审计。回滚必须先执行库存兼容迁移，保留新订单/授权，不恢复旧数据库覆盖新付款。

迁移保留5个已有五人车型账号和6份授权，4个空账号回未分配；0独享订单/权益需要处置，0混型阻塞。商业Plus9，公益Free6/Plus15/Pro1；启用池交集0、两库外键错误0、完整性ok。control/site/observer running、restart0，新日志Traceback0；观察器正常完成采样。

控制237项、业务/跨服务110项通过（1项既有可选独立浏览器skip），镜像1560项通过。精确源码CI `40523668952` success，含依赖审计；笔记CI `40523668837` success。staging日常Chrome真实购买三人日付、签名回调重复、续费、Dashboard、进入镜像聊天通过；仅测试站合成支付，生产新增合成收款0。staging原WY权益已恢复，临时测试授权撤销，订单审计保留。

容量接口Plus三人场景12席、五人场景39可用/45总席，二者共享4个未分配账号，不能相加。测试观察器缺失导致观测过期被正确挡售，已加独立只读观察器；没有伪造健康新鲜度。

生产WY实际登录Dashboard显示原有效Plus五人车；独享API新单返回409 product_unavailable。通过正常入口进入正式镜像并收到“商业新版测试成功。”，输入框保留、0额外任务横幅。第一次等待使用上游已不存在的data-message-author-role选择器超时，随后按实际main内容核验成功，属于测试定位器问题。截图及聚合审计保存在工作目录 `work/pool-release/`，不提交会话原文/凭据。

最终状态 LIVE（本轮范围）：WY正式站两轮真实聊天均收到预期回复，输入框持续可见、额外横幅0。生产站点/控制/观察与镜像发布身份均已核对；完整付款测试仍只在独立测试站使用签名回调，不做真实扣款。

## 2026-11-06 支付通知遗漏主动对账

状态 LOCAL_VERIFIED / 发布准备。基于实际线上 site 源码 b30949e9，分支 feature/shenlin-polish2-commercial；运行文件已逐一核对与该源码一致。新增受控商户查单、持久化退避/租约、本人和管理员核对入口，与签名回调共用收款事务及原幂等开通。仅 site 更新；镜像与控制服务不改。自动窗口七天、每批十笔/并发二、本人查询三十秒冷却，日志只记固定分类，外部邮件/聊天告警未接入。

本地 Python 3.12 锁定依赖：业务和商业集成 181 passed / 1 skipped（原可选独立浏览器未启用），control 259 passed；JS语法、工作流和diff检查通过。初用旧 Python 3.11 环境缺少 Playwright 导致两项控制测试失败；改用文档要求的 3.12 与完整锁定依赖后全部通过，未修改或降低测试。真实本机 Chrome 合成站点验证未付款提示、冷却、查单确认、自动刷新开通；这些合成结果不冒充真实渠道收款。

已恢复的事故订单保持原收款/权益，不重复补时。数据库仅新增 payment_checks 表，旧代码兼容当前库；应用回退保留当前业务事实，不用旧快照覆盖后续付款。

中间版本 `.20261106.1` / `429a829aa7ca1e64673fe2dfda46c9f0e9beb312`：CI 42225127132 全部通过（业务含运维测试188 passed/1 skipped，control259 passed，mirror1589 passed/1 skipped，依赖审计通过），笔记CI42225034439通过。候选镜像与干净源码71文件一致，镜像内合成查单→开通→迟到回调/坏签名验证通过；真实渠道只读查询分别得到已付、未付和订单不存在，不写生产收款。独立staging已更新，公网真实Chrome验证登录保护及页面；该站当前库存为0，未伪造库存或宣称完整购买通过。

`.1` 生产切换约3秒，env/挂载/网络不变，自动查单已运行；事故订单active、收款1/权益1、完整30天，paid_pending积压0。真实Chrome发现旧版script URL导致浏览器缓存旧交互，查询请求完成但结果提示缺失，因此不把`.1`算完整UI验收。后续版本更新脚本缓存标识并重新验收；原版本tag保持不变。最初尝试只读挂载实时WAL库查询失败，改为服务器受控在线备份与内存恢复校验后读取一致快照；没有关闭WAL或放宽权限。

## 2026-10-28 用户提供升级Pro账号的商业入池

用户明确授权读取新会话文件、按上游身份核对原公益Free并移至商业池。本次是生产账号配置迁移，不修改代码或重启镜像。精确身份匹配一条原公益Free；迁移前0有效租约、0运行及待恢复任务。保留源历史与审计，原账号status/purpose均off，商业新增同一账号为pro/paid/active，注册commerce_inventory但不写车型策略。

原Free出口TCP无法连接，严格验证停在session请求超时；不归咎ST。改为同地区已运行的托管槽位/出口，仅对目标商业账号重新绑定并递增binding_revision；原公益其他账号不变。清空旧槽位的导出profile定位，避免后续导出错误身份；继续以用户给定ST的已验证会话服务，不宣称已在新runtime浏览器登录。目标复制只读Chrome健康路由、槽位和出口，商业observer已有公共Docker网络接入。

真实onboarding验证：session、me、account plan、conversations schema、egress trace五个接口200，身份一致、plan=pro。敏感proof只在服务器root权限目录；不记录原文、ST或客户对话。生产镜像探测signed_in=true/challenge=false；托管观察刷新成功，新销售eligible=true、unassigned=true。正式站 `/api/capacity?tier=pro&pool_policy=shared_3` 返回3席，shared_5返回5席，均unassigned_accounts=1；两个场景容量不得相加。

最终公益Free5/Plus15/Pro1，商业Plus9/Pro1；启用池交集0、目标FK0。迁移前在线完整备份和内存副本演练通过，目标完整性ok。备份及受限迁移材料 `/opt/chatshare-migration/pro-upgrade-20261028/`；不以回滚快照覆盖后续收款。探针首轮误用公益内部认证header收到403，改为商业现有x-mirror-internal-key后正常；没有弱化认证。未新建付费权益、未扣款、未改套餐价格。
## 2026-11-06 生成文件下载上下文修复：商业生产 LIVE

本次仅更新商业 mirror。不可变tag `v4.0.0-download-context.20261106.4`，运行源码 `a342856e9b6fa51f65315e92924d02bbd000b807`，镜像 `sha256:fc17d0ec27fc049caac4e3b6e2d79fce4b839fe8d7860a12b62bd3e4b360994a`。文档后续提交不改变运行版本。GitHub Release已发布，CI `42169310002` success。

根因：同一原文件以最终回答message_id请求返回404 Library file not found，以实际生成工具message_id请求200。原文件并未丢失。本次仅在精确错误、当前归属和本轮完整文件路径证据成立时修正一次；支持实测Python/container.exec，不开放文件库或跨会话扫描，不重新生成。页面已有历史读回用于短期索引，避免重复读历史；429仍遵守共用冷却。

验收：24项新增回归、完整镜像1629 passed / 98.12秒。测试站真实Chrome点击下载合成ZIP，文件实际落盘、CRC通过、README标记精确；SHA256 `d336f5e37105dfe0c8afcaf41b2040265d127054d67902d87e22a9447b4559e3`。商业生产测试账号真实生成并原生下载ZIP，CRC/README通过，SHA256 `7003ce754215247849d6829ecf5bc5ec516d2cb127443768cc54388b959b2c24`。生产模块使用原账号、原出口及归属验证投诉原文件：原404→恢复200→内容200，16898字节、16项、CRC通过，SHA256 `ba28760ac8bcff3a9e6d1969ad4a48767785db724077ad11ac7a2c53c020614a`与修复前直接工具消息取回的原件一致。这不是客户本人浏览器操作证明。

保留失败及边界：Chrome扩展的download事件等待超时，后以真实Downloads文件校验确认实际下载；首次普通定位器等待稳定性超时，按已观察精确元素点击后落盘。生产刷新后的第二次点击未捕获新请求/新文件，不计重复下载验收。原文件整站支持脚本误用lease ID作入场ticket得到401；未绕过、未伪造/保存客户凭据，改用已部署模块与原账号只读验证，故不宣称客户会话端到端已实测。测试站真实历史429按冷却等待，不清除冷却。另一次非本次客户的context_unresolved真实404按原样保留；不宣称所有文件404或上游过期/认证/配额问题已解决。

发布过程：停新生成、确认running任务0后替换mirror，env、HostConfig、网络和原挂载不变；放开后deployment gate open。旧容器 `commercial-production-mirror-before-downloada342856e` 保留回退，旧镜像 `chatshare-mirror:v4.0.0-stream-recovery.50344ed5`；回退复用当前state，不覆盖新业务数据。site/control镜像未变，公益未动，客户账号/权益/凭据未变。测试站临时验收权益已按精确备份恢复，绑定不变、清理时运行任务0。生产容器running/restart0，近期Traceback0；容器未配置Docker HEALTHCHECK，不以其running状态代替上述功能证据。

受控证据：本地ignored `work/pro-stream-20261105/`（实际位于共享工作仓库chatgpt-mirror）；原文件仅内存CRC/哈希检查，不保存内容、签名URL或凭据。服务器发布源 `/opt/chatshare-commercial-production/releases/download-context-a342856e/source`。已提交的报告只记聚合结果。

## 2026-11-07 文件预览参数修复：商业生产 LIVE（限定范围）

运行源码 `2054b0164d880a780f686b9371e5911ab100d583`，不可变tag `v4.0.0-download-preview.20261107.1`，镜像 `sha256:091788fb7ff88d2354f29348ad346db66aca6c9d05ee4f02fb3fd0631ec3031f`。仅更新商业验收/生产mirror。旧生产容器 `commercial-production-mirror-before-preview2054b016` 保留；原镜像 `v4.0.0-download-context.20261106.4`，env/state/网络不变，回退不覆盖数据库。排空时有1条真实生成，等待自然结束及新鲜observer后替换，gate重新开放。

根因与边界：原生预览传download_intent=false，旧恢复只接受true。真实可用文件在最终消息+false下404、成功工具消息+false下200，字节哈希相同。现保留false并允许同一套受限恢复。投诉旧路径在原最终和同轮/后续工具消息均404，不能认定是本地隔离问题或保证恢复；用户已在同一对话生成的不同路径副本可用，不自动替换原附件或重新生成。

验证：回归先4 failed/26 passed，修复后下载隔离55 passed、完整镜像1635 passed/99.87s。CI42344364645全部成功（Python3.12三组件及依赖审计），notes42344275738成功，Release已发布。常用Chrome测试站原生预览确实发送false；修复后合成ZIP最终消息+false描述符及内容200/172字节。原生链接Enter下载落盘，CRC及唯一TXT精确标记通过，SHA256 `6b914020c1e39744db5fb2fd87e20c17c14e0c808b773b4879712d4371a08700`。首次定位器遗漏aria-label前缀超时，DOM click无下载，均未算通过。

生产Chrome通过正常entry与原有客户绑定，只读验证同会话可用副本：最终消息+false描述符200、内容200/22547字节，SHA256 `bdfe1a77090ce6c8dd62c5b4f33b139008a5d15f2b97118c488df0bc2acd096c`，与此前服务器20项/CRC通过的副本完全一致。这是浏览器真实认证HTTP链验证，非客户本人原卡片点击。生产不新发生成。测试站额外TXT在正确工具消息下仍404，属未解决上游资源不可取，保留失败，不宣称全部下载场景修复。

临时验收权益已恢复原截止/状态，清理时0运行任务；只关闭任务创建标签，不改客户权益、绑定或凭据。证据在 `/Users/Zhuanz/chatgpt-mirror/work/download-incident-20261107/FINDINGS.md`；客户文件只在内存做字节/哈希验证，日志与Git不存正文或签名URL。
# 2026-11-13 商业旧席位续费：LIVE（本轮范围）

运行源码 `69f4ee779cb88a32adb8d3d3d8086b805e6911c9`，分支 `codex/commercial-renewal-capacity`。site/control 从当前线上各自基线核对后构建，未用较旧上传修复工作树覆盖统一后台。原席位释放后，原账号仍可服务且有空位允许原商品续费；原账号已满则下单前阻止付款，清晰说明并引导同档新订阅，不自动升级或换号。

预占复用现有900秒commerce_reservations，0006映射绑定原grant，取消和过期释放；原有效授权与续费预占不双计容量。迟到付款失去容量沿用refund_pending，不抢其他用户席位。预占竞态失败取消未支付订单，未知状态不显示付款按钮。

验证：业务/商业HTTP198 passed、1个既有可选浏览器skip；后续新增权限、竞态和回滚用例定向13 passed。控制266 passed。精确代码CI `43358746555` success，含业务、control、mirror和依赖检查；notes CI `43358425267` success。本机workflow verify通过。初轮环境缺pytest/curl_cffi、迁移编号冲突、测试幂等键复用和HTML转义断言均记录并修正，不作产品成功证据。

先部署独立验收site/control，再使用本机日常Chrome：专用合成过期身份→原账号续费页→原商品下单→独立测试站签名合成支付→原grant恢复→页面“服务已开通”；重复回调只有一笔payment event且不重复加时。1440桌面、390手机截图检查无横向溢出。验收环境没有自然满员账号，该分支先由真实site/control HTTP合成用例验证，生产再用自然满员账号验证。

生产日常Chrome：合成过期身份绑定真实健康空位账号，月卡原价31元创建续费预占，再通过页面取消；另一测试过期身份关联自然满员账号，页面显示旧席位释放及满员提示、原续费API409明确错误、按钮跳到Plus同档套餐，再实际创建同档新订单。生产2笔测试订单最终均cancelled、payment events为0。没有生产扣款或合成生产支付，没有修改客户权益、账号凭据或原客户历史。测试身份专用于本轮，清理后0有效测试授权、0测试预占、0测试会话，密码随机作废；订单和审计保留。

浏览器首次公告遮挡点击、未填写字段导致等待失败、取消确认框未被工具捕获均记录，随后按真实UI继续验证；不以这些失败计通过。新增同档订单取消最终由精确测试清理及数据库回查确认，不冒称该次浏览器确认完整通过。仅关闭本任务两个标签；临时loopback测试凭据传递服务已停止，凭据未进入报告或仓库。

两环境site镜像 `sha256:803a3aa6ab49048df43ff61462256de1953289de230c1dc4612188b5ec6e9d4c`；control镜像 `sha256:2d81bc70e7e71e680794e0132e557406f8033a61fb2e70f1ab80095b9d0d122f`，tag均为renewal-加完整SHA。商业mirror保持upload-33fc0ccc版本，公益和worker/observer未重启。最终各容器running/restarts0、10分钟日志Traceback0；四份业务/控制数据库quick_check=ok、foreign_key_check=0。

部署材料 `/opt/chatshare-renewal/releases/69f4ee77/`，acceptance和production各有原容器配置、在线备份和结果，权限0700/0600。旧容器后缀 `-before-renewal-69f4ee77` 保留；env/mounts/HostConfig/网络比对不变。回滚优先恢复旧site并保留新control处理已产生的新续费预占；全部新映射订单处理完前不可回退control，否则旧控制不能正确消费续费预占。任何回滚均用当前DB，不用快照覆盖新付款事实。截图在本机 `/tmp/renewal-acceptance-{desktop,mobile}.png`、`/tmp/renewal-production-full-{desktop,mobile}.png`；无客户数据。

## 2026-11-13 QQ 运维日报：后台与发送端已上线，待首次 QQ 定时投递

运行源码 `d43867174a9ed54dd7cfddf3f2ef9cd2279d7de2`；本地 211 passed / 1 skipped；workflow verify 与精确 SHA 的 CI `43367688643` 四项通过。验收与生产 site 使用同一镜像 `sha256:ca89d99000956558bcd18ac92ccf153274441e30af4c74f7229d065defc8e90b`，只新增快照目录只读挂载和对应设置，旧 env、业务状态、网络、镜像侧服务与告警保留。

日常 Chrome 验证匿名跳转与原日期保留；验收使用专用临时身份、有界面后台 Chromium 完成普通用户拒读、管理员登录回到指定日期、折叠展开、1440/390 宽度、工作台往返，临时身份和会话已清理。旧验收身份两次 401 不计入成功。生产用已有管理员真实登录，验证未投递预览、桌面和移动详情及工作台往返。不截图生产证据；验收合成截图为 `/tmp/chatshare-ops-digest-{desktop,mobile}.png`。

验收用生产同一发送接口捕获合成消息，验证先落盘、日期链接、同日去重和群消息不带详情。生产采集预览及不发送 dry-run 通过，`notify.py` 未变，未手工向生产群发消息；首次正式定时为 2026-11-13 08:00 美东。QQ 实际投递与群内链接表现未核实。

回退材料保存在 `/opt/chatshare-ops-digest/d43867174a9ed54dd7cfddf3f2ef9cd2279d7de2/`。先从该版本 `source/tools/ops_bot/release_report.py rollback` 恢复旧入口，再用 `source/tools/ops_bot/release_site.py rollback production <完整 SHA>` 恢复原 site。回退不删除快照、不回灌数据库，不改变控制/镜像服务。


## 2026-11-16 ST 路由冲突修复

源码 `3bbc24c2b410d14a323247b48a1084cc031b9ba8`，Release `v4.0.0-st-route.20261116.1`。商业验收/生产 browser-worker、observer 已发布精确SHA增量镜像；基底分别沿用manage-f8de6ce、acceptance.20261027.14和production.20261027.11，只替换已核对原哈希的相关模块，不回退其他组件。

导入在读取凭据前核对时区和运行时要求的proxy_id，托管槽位健康使用相同核对；明确错误码保留到任务。现场对单槽位只修正已验证的proxy_id元数据并审计，不改真实出口、账号状态或绑定。无凭据临时Chrome启动通过并清理，生产observer完成且目标ready/无error。两笔历史失败任务未重试；不声称ST有效或账号修复成功。

控制272通过；商业集成46通过、1项浏览器测试跳过；最小相关64通过；工作流格式失败已修正，本地和精确SHA Notes CI成功。当前Chrome公网管理入口正常呈现登录页，但无管理员登录态，认证后UI和真实ST导入未验收。验收环境既有出口漂移保留，不将其标为全部健康。

回滚保留before-st-route-3bbc24c2 / before-st-observer-3bbc24c2旧容器；配置修正独立CAS回退，不恢复整库。受限服务器证据：`/opt/chatshare-st-route/releases`；本地脱敏工作记录：`work/st-repair-route-20261116/FINDINGS.md`（workspace层，不包含凭据）。
# 2026-11-17 商业首页视频替换

状态：LIVE（商业首页视频路径）。源码 `08622226c7ad7ec07678e0c1793434b501903d35`，不可变镜像 `chatshare-site:home-video-08622226c7ad7ec07678e0c1793434b501903d35`，digest `sha256:4c6ab4b476e1752ec1a08dbe5774d16f641e9d6bf0139250bcc0f2936126de60`。

- 首页轮播替换为58秒本地视频与真实画面封面；无新增署名、小字、自动播放或循环。点击后加载视频并启用原生控制，桌面左右布局、手机纵向布局。
- 仅在当前运行site镜像上覆盖首页与静态资源，不重建旧后端、不修改数据库、env、挂载或网络；先验收站后生产站，保留旧容器。镜像/control/worker未重启。
- 本地业务与商业集成203 passed、1 skipped；JS语法、diff与17篇笔记校验通过。准确SHA的CI业务、mirror、control测试通过，但依赖审计失败：既有opentelemetry-api 1.45.1存在CVE-2026-126360，修复版本1.45.2。运行site同样包含此依赖，本轮未新增或升级依赖，不能宣称CI全绿或安全审计通过；依赖修复留待单独验证发布。CI：https://github.com/hotsu32/chat-mirror/actions/runs/44026734120。
- 本机真实Chrome在测试公网与生产分别验收1440×1000及390×844：点击前MP4请求0、无横向溢出；点击/键盘Enter播放、暂停、seek到40秒通过，duration=58.073129、media error=null，生产pageerror=[]。另验证播放到结尾停止且不循环；测试公网Range请求206、video/mp4、总字节4409977。浏览器按需发出的两次分段请求不是重复上传。
- 首次公网播放测试被既有公告弹窗挡住，超时；改为通过现有关闭按钮正常关闭公告后通过，未绕过遮挡或修改公告行为。截图在本地ignored任务证据目录之外的/tmp/chatshare-production-video-{1440,390}.png；任务标签和本地测试服务已关闭。
- 两site部署后running、restart=0。回退容器为 `commercial-{acceptance,production}-site-before-home-video-08622226`；受限配置快照及结果 `/opt/chatshare-home-video/releases/{acceptance,production}/`。回退仅停止新版、恢复旧容器名称并启动，复用当前数据库，不回灌数据。

## 2026-11-17 已有服务的购买与续费入口

状态：LIVE（商业网页及现有APK购买/续费入口）；红米解锁后本轮点击复验通过，真实付款和支付回流尚未验收。源码 `32f1f3c088281f0dd90bbfeb26a5114c8cd025ed`。已有有效服务时套餐入口显式续费，旧购买链接先说明现有服务，不静默换车或新增同档服务。过期标签页POST继续409且不创建订单，前端提供重新核对；真实续费核对显示绑定账号、增加时长、价格和预计截止。Web及WebView APK共用，不需原生购买分支或重新安装。

本地业务/商业HTTP213 passed、1 skipped；单独显式有界面后台Chrome通过6段流程（含独立合成支付激活、旧链接、过期页真实API拒绝及手机宽度），JS语法、diff和19篇笔记校验通过。精确SHA的CI `44089095022` business/mirror/control测试成功，Notes `44089012243`成功；依赖审计仍因既有opentelemetry-api 1.45.1 / CVE-2026-126360失败，修复版本1.45.2，本轮未改变依赖，不宣称CI全绿。

先验收站后生产，仅在已核对原哈希的现行site基底替换5个文件，镜像 `chatshare-site:renewal-entry-32f1f3c088281f0dd90bbfeb26a5114c8cd025ed` / `sha256:aede7ec86a02ad032293eb4ec12a080aa265042dd8f4a84ad5d4a0dacc8ca6c7`；两site running/restart0，原env/state/HostConfig/网络比对不变，镜像/control/公益不重启。原容器后缀`-before-renewal-entry-32f1f3c0`保留，私有配置与结果 `/opt/chatshare-renewal-entry/releases/32f1f3c088281f0dd90bbfeb26a5114c8cd025ed/{acceptance,production}/`；回退恢复原容器并使用当前数据库，不回灌数据。

本机日常Chrome：验收站复用专用合成身份，临时改变其业务库过期时间以呈现有效服务，控制端授权不改；1440/390宽度验证套餐→明确续费、原购买链接恢复、不同共享人数提示及无横向溢出。该fixture不是真实付款开通，结束CAS恢复原权益并删除临时会话，订单数不变。生产使用用户明确允许的WY测试身份10分钟临时会话，1440/390验证上述路径及返回Dashboard，原账号续费核对和金额正常，pageerror=[]；结束删除会话并回查订单及权益均原样，不影响原手机登录态。没有生产下单、付款、迁移账号或客户权益/密码变更。截图 `/tmp/chatshare-renewal-{acceptance,production}-{1440,390}.png`，均为测试身份。

失败边界：首次本地定位器漏箭头导致超时后纠正；MCP执行环境不支持require/dynamic import，改用一次性本机broker传递测试会话，未输出凭据，broker与临时会话已清理。生产重启窗口首次页面502，容器就绪后重载和后续流程通过；不算首次访问成功。首次红米0.1.3-test系统窗口为NotificationShade，WebView不可见，调试读取超时；用户解锁后继续，临时开启USB保持亮屏防止再次自动息屏，结束恢复原值0。未绕过锁屏或小米限制。

红米实机：仅连接当前App可见WebView，WY原登录保持。真实页面选择Plus/24小时→续费此服务→确认续费，显示¥3.90、原账号、当前及预计截止、绑定原grant，按钮为“创建续费订单并支付”，确认框未勾选；CSS384×801无横向溢出。返回套餐正常；直接打开旧五人共享新购链接显示“已有Plus服务”、无下单表单且恢复链接进入续费；旧三人共享链接解释不自动换车、无下单表单，返回Dashboard正常。前后本人订单ID/状态/金额投影完全一致。系统截图 `work/android-client-20261117/renewal-apk-system.png`（workspace层ignored证据，非仓库文件），已查看实际渲染。仅本次续费页导航DOMContentLoaded单样本443ms，不推断整体性能改善。临时转发和调试socket清理、App及原登录保留；实际支付、外跳和回流仍未验收，不能冒称整包已正式交付。

用户随后明确要求mock支付，不实际付款。未新增部署：独立本机真实site/control及临时SQLite复用商业HTTPfixture，仅支付通知/库存身份/时间合成；在原APK可见WebView临时Fetch中继页面/API到本机，不转发生产Cookie、不回写Cookie、拒绝外部origin，不修改域名准入或TLS。不在生产发合成收款或直接改权益。App实际创建隔离续费订单，pending_payment时加时0；签名成功通知通过真实验签/reconcile/control事务后active，原grant/account保留、权益仍1份，site/control截止均从1793086400到1793172800（精确+24小时）。APK刷新显示已开通及新截止，点击进入我的服务后Dashboard/再次刷新一致，系统截图已视觉检查。

重复成功通知2次，仅1份payment event、总计仍加24小时。测试pytest1 passed，1个既有依赖弃用警告。初次测试控制POST缺CSRF被403拒绝，权益未变；补齐合成身份CSRF/Origin后复用同笔隔离订单通过，不削弱生产规则。结束关闭Fetch/socket/转发及两个loopback服务，恢复正式站/app，正式本人权益ID/截止投影一致、原登录保留、设备亮屏原设置0。ignored证据为workspace层`work/android-client-20261117/mock-payment-result.json`与`mock-payment-{pending,success,dashboard}-system.png`；虚拟fixture日期非真实服务期限。本轮证明通知之后的开通/加时和App展示，不证明第三方扣款、收银台外跳或真实回流，也不代表正式签名APK已交付。

## 2026-11-17 Android 1.0.0 正式签名交付

后续1.0.1图标更新（美东2026-11-18）：源码`b99449528b8d7972442e3bc3a3a3962e392769ca`，tag `android-v1.0.1`，包名保持，versionCode8。用户确认松绿底/米白图形，独立名称ChatShare；原图92px，512px资源为配色缩放预览来源，不宣称矢量高清重绘或原创商标。沿用1.0.0正式证书，非测试证书，无业务Java/JS变化。APK `ChatShare-1.0.1.apk` SHA256 `ad2b75f4508a024ae59a9a6299c23e15a5d1639a64dfd43e1f0669eb159681f3`。

检查：Java URL22/名称4/HTTPS14、JS blob10、workflow verify通过；v3签名通过，清单只有INTERNET且禁调试/备份/明文。aapt优化PNG后像素比较AE0。当前ADB设备为空，未验证新图标真机桌面/正式覆盖安装/风险提示，不能声称提示减少；未关闭安全检测、伪造来源或加壳。已核对小米官方风险应用审查标准，未知来源提示与风险判定需凭原文区分；商店审核/误报复核及标志使用许可仍需后续处理。本次不改服务器或生产数据。交付入口为[1.0.1 Release](https://github.com/hotsu32/chat-mirror/releases/tag/android-v1.0.1)。

状态：APK交付就绪，非服务器新增部署。源码`e406e8a40630ee3bfcd0184684177004a23e53b1`，不可变标签`android-v1.0.0`；包`tv.chatshare.android`，versionCode6/min29/target35。产物`android/build/release/ChatShare-1.0.0.apk`，SHA256 `c94c65070b6bc3e193f7144e648bd97bb6a3c457f6a62b203855466adf35cd3e`，独立RSA3072证书SHA256 `2684f28b66a6aa02d857f54d2af599c722bdc61567094a0325889588c8c3bb9a`。v3签名验证通过，清单debuggable/allowBackup/usesCleartextTraffic均false，只有INTERNET；WebView调试编译常量为false。签名材料仅本机受限目录，不进Git或交付附件，后续升级须沿用并由所有者加密备份。

收尾新增普通HTTPS下载边界：不使用自动重定向携Cookie的DownloadManager，逐跳核对同origin，写MediaStore，32MiB上限/超时/长度检查，失败清除本次未完成条目。Java URL22、文件名4、HTTPS14场景及Node blob10场景通过，workflow verify通过。源码SHA对应GitHub Android边界CI44101099330和笔记CI44101099134均success；Android CI不代表真机验收。JDK8 target及旧Android API编译警告保留，非构建失败。

交付：[中文GitHub Release](https://github.com/hotsu32/chat-mirror/releases/tag/android-v1.0.0)已发布，附件仅APK和SHA256SUMS，GitHub资产digest与本机APK一致。不包括签名私钥或测试账号。仓库为私有库，外部用户不能据此无登录下载；本机产物仍可直接交付。正式签名包尚未在手机安装，不标手机已切正式版。

Redmi已安装等价0.1.4-test/versionCode5，未卸载/清数据，原登录保留。新HTTPS链路保存131500字节公开PNG，源与设备SHA256均`0fc39996cff609eb2ba7dc8193706e9ffe1323def52c39b7953960db2b5417ba`；实际镜像页blob保存合成文本且内容正确。首次把blob探针放业务页，被connect-src CSP拒绝；改在真实镜像页通过，不放宽CSP。手机恢复正式/app；调试socket及tcp19222已关闭，USB亮屏设置恢复0。旧聊天、上传/预览/HTML下载、后台/强制停止及模拟支付证据见前节和ignored FINDINGS。

未验证：真实第三方付款/外跳回流（用户选择模拟）、原生Back手势（ADB INJECT_EVENTS被拒）、正式签名包安装。开发与正式证书不同，不能覆盖安装；保留现有测试版，切换正式版需用户决定是否卸载，不能擅自清除数据。语音未支持、后台无限连接不保证、跨站或超过32MiB下载不支持。服务器仍运行前节续费入口版本，本APK不要求重启或变更生产账本；既有依赖审计失败不因Android通过而消失。



## 2026-11-17 首购邀请与Plus月价

业务站生产及验收运行 `v4.0.0-campaign.20261117.1` / `5eaf27ba28955cbdbb229dd400060da739d2f683`，镜像 `sha256:1bd45a1bb2ac50bedd165e7ea6f64812603076beba9428d40a159d1627587155`。旧生产容器 `commercial-production-site-before-campaign-5eaf27ba28` 停止保留；原配置/状态/网络完整保留，一致性SQLite备份在原state目录，受限容器快照在 `/opt/chatshare-campaign/releases/<sha>/production`。回退仅恢复旧容器及当前数据；活动开放有承诺后必须保留奖励结算能力，禁止旧数据库覆盖。

Plus五人/三人30天价格3800/6800分已生产展示。首购、邀请中心、统一后台活动页及奖励执行已部署，**生产活动关闭**、零活动订单；缺真实订阅到期/续费覆盖记录，不能伪造采购日期开启首批10单。公益推广入口延后至活动开放，不改变公益服务。

本地229项业务/商业契约通过，1项原独立浏览器用例跳过；另有真实Chrome公网验证。GitHub run 44103891592：mirror/control、mirror、business与dependency-audit全部通过；锁文件opentelemetry-api更新1.45.2解决CVE-2026-126360。notes校验通过。

测试公网：两个独立身份通过页面登录、普通月卡、复制邀请链接、新人显式接受、首购周卡确认、重复合成签名通知→真实镜像9天授权，时间加速后邀请人原权益增加86400秒，业务/镜像一致；最终候选日卡页面与真实镜像2天授权通过。支付为验收环境合成渠道，不是真实扣款；7天为加速，不是真实运营观察。测试权益撤销、会话清理，留合成账务审计。桌面1280与手机360/390检查无横向溢出；订单摘要已把购买、赠送和总时长放到按钮前。

生产Chrome：套餐月价、未登录奖励入口跳转、已有管理员的统一后台活动入口及关闭状态、邀请页正常；未创建生产测试订单、未伪造生产付款。临时管理员会话仅30分钟并主动撤销，恢复浏览器原cookie。测试邮箱WY排除首购与邀请资格。

## 2026-11-18 入口证书恢复、商业站产品馆与 Android 1.0.2

- 生产故障：入口到 OVH 的 mTLS 两张叶证书于 07:00:24 美东到期。商业站、镜像入口、公益站和验收站受影响；OVH 本机三套入口返回 200，容器未重启，黑白改版当时未部署。旧 CA 私钥未找到，轮换 CA 与两张叶证书，两端原私钥不迁移，证书/信任备份留在各自受限目录。两端 nginx -t 与平滑重载通过，约 08:44 美东复测恢复。19447/19448 双向认证均 HTTP 200、校验结果 0，无客户端证书均拒绝。公网商业/公益 200，商业聊天匿名 401。新叶证书到期 2027-05-17 13:42:48 UTC；应在到期前轮换，本次未创建自动续期。
- 商业站先验收后生产。黑白首版 ff0b2251 保留生产已上线的首购与邀请奖励；带官网安卓下载及站内公告的最终版 2c78f5ef25ec6ed5f72daac32dfd0eb89d105551，tag v4.0.0-gallery.20261118.1。两站准确镜像 sha256:620c575461dbc394a9f388cf5d9b1eb8eb43b63a7e1d9b31b34f90d346b9a41e，restart=0。只更换商业 site，不改镜像、控制、数据库和 env。
- 本地业务与跨服务 230 项通过（含后台有界面浏览器三种屏宽、合成支付和续费、已登录 Dashboard 下载链接）。准确 SHA CI 44319483875 四项通过。公网浏览器验证首页、套餐、活动规则、公告和登录门禁；新版最终发布后的生产视频鼠标自动点击超时，验收站实播通过。当前浏览器未登录，未做正式 Dashboard 交互。没有真实支付。
- 正式 APK 1.0.2/versionCode9，沿用 1.0.1 签名与包名。红米 ADB 覆盖安装成功；设备之后锁屏，未把安装算作新版登录后真机验收。官网下载 /static/downloads/ChatShare-1.0.2.apk 实收 139801 字节，SHA-256 为 54d4e0a543030044f1927cf9ed490a0fb9b23321346d732f392ef2b0f897695a，重新验证正式证书。首页及公告公网可见，Dashboard 本地登录验明。
- 回退：保留 commercial-{acceptance,production}-site-before-gallery-2c78f5ef，恢复该容器仍使用当前业务状态；如需回到改版前，前一层容器后缀为 before-gallery-ff0b2251。只回退业务站镜像，不回灌数据库，也不回退新 mTLS 证书。私有部署记录在 /opt/chatshare-gallery/2c78f5ef25ec6ed5f72daac32dfd0eb89d105551/ 的两个环境目录。

## 2026-11-25 在役号池巡检与管理详情

- 三小时报由 `v4.0.0-live-pool-patrol.20261125.1` / `784d9ddc` 执行。在役绑定动态发现账号、出口、Chrome 槽位；先实测链路，再验证账号身份和套餐。QQ 手工实查仅投递一次，已核对客户端实收。定时规则、日报、周报保持不变。
- 独立验收站验证合成详情和匿名登录保护。生产等待原任务进入终态及在途任务排空后切换，保留当前 state。第一次因探针跟随重定向后得到正常的未登录 401 而误判，按原流程回滚；复核 `/admin` 匿名 401 后重新部署通过。
- 商业后台详情通过只读挂载与 `CHATSHARE_OPS_REPORT_DIR=/ops-report-data` 提供。生产现场验证管理员能查到原报告、匿名跳转登录，管理 API 分开返回 8 个在役和 24 个归档号。异常群报启用详情链接，不补发旧报。既有槽位的修改与退役仍未授权给运行执行器。
- 业务站配置发布保留 `commercial-production-site-before-patrol-config-31ea749b`，配置证据在 `/opt/chatshare-ops-releases/patrol-settings-31ea749b/`。回退详情前先撤掉三小时服务的 `85-patrol-detail-links.conf` 并重载 systemd。控制面有并行后续版本，不按旧发布记录覆盖当前实例。

## 2026-11-26 管理 Skill 跨站调查

- 商业业务站 `c0fa3af3`、公益业务站 `f88a7956`，分别合入商业和公益维护分支。生产管理员逐项读取了四个工作区 40 项资源，公益 15 项不再返回连接器 403；管理员按真实业务邮箱、故障编号分别查到已有链路证据，匿名请求拒绝，公网内部连接器仍返回 404。
- 查案 socket 由独立的 `chatshare-admin-case.service` 提供，正式查案不绕过站点管理员和 CSRF，公益读权限不用于写或探测。保留当前镜像、工作容器、原数据库挂载和既有健康探测授权。不把放开既有槽位写操作算作本次完成。
- 发布与回退使用 `deploy/logging-v2/release_admin_investigation.py`，受限结果位于 `/opt/chatshare-investigation/investigation-c0fa3af3/`。回退保留现行账本。后续重建站点须保留成对的私有读取配置和商业站只读 socket 挂载；不得用旧 Compose 配置覆盖现行容器。
