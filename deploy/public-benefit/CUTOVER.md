# 正式切换操作单（2026-10-20已执行，首次生产验收完成）

用户已亲自验收并明确批准正式切换、全量账号接管及附件5个旧Free升级验证。
本文件记录操作路径；新增导入修复须先完成相关检查和隔离验证，再用于正式切换。当前源码、镜像和验收状态以 IMPLEMENTATION_PLAN.md 第10节为准。

## 批准对象与 T0

正式批准须绑定最终完整 SHA、不可变版本 tag、site/mirror/worker 三个 image ID、
商业站点与镜像的目标 origin、实际调度清单及本次冻结批次。切换前重新核对运行身份，
不能沿用历史容器名/启动时间判断。先在镜像中验证 migration schema 上下限。

T0 是商业新准入与结算停止后记录的 UTC Unix 秒，不用用户电脑时间。以 OVH
`date -u +%s` 取得一次，保存到受限批次操作记录；后续命令仅复用这个值，失败重试
不得重新计算。若任务未排空，留在维护入口继续等待；不得为了赶时间把任务改completed。

## 批准前只读预检

- 比对生产与候选 image ID、revision label、state/env挂载、网络和端口；只输出白名单字段。
- 记录商业carpool/mirror容器、真实slot worker父/子进程、Chrome运行时、外部同步服务。
  已观察到 `chatshare-onboarding-sync.timer/service`，它也属于账号状态写入链路。
- 查所有排队与running账号任务、镜像在途生成/上传/研究；数据库计数不能替代进程检查。
- 确认备份最新且可用：SQLite backup API一致性副本、integrity_check/foreign_key_check、
  权益计数/剩余时长摘要；镜像归属状态与版本化凭据备份必须在同一受信主机，0600/0700。
- 确认旧商业镜像可直接启动，原env/state、入口配置、有效证书均可恢复；记录摘要，不复制秘密到Git。
- 确认公益候选不启真实worker、public marker/库路径正确、管理权限独立、/internal公网拒绝。
- staging属于其他任务，不能用它做本次回退目标。backup与edge-maintenance不能顺带停掉。

## 批准后的顺序与停止条件

1. 固定批准tag/镜像，保存原商业入口配置及只读身份摘要。准备**独立**正式公益状态目录；
   不能把验收访客和测试历史直接作为正式初始数据。
2. 将商业新交易、登录后新聊天准入切到维护入口；保留正在执行的任务必要通道直到排空。
   正式入口改动本身属于本次最终批准，须在批准窗口执行（本次已获批准并执行）。
3. 停商业结算/后台写入与全部账号调度，包括已核对的外部timer；核实旧任务和子进程排空。
   `stop网站`不是`stop调度`。任何残留写入或不明任务都中止移交，保持维护。
4. 记录T0，源库停止写入后运行 `public_freeze_cli preview`、`snapshot-freeze`。
   快照包含冻结账本，原商业源库保持封存停机。核对数量、总剩余秒数、摘要和数据库完整性；
   不能恢复旧商业服务却仍宣称权益冻结。
5. 用 `public_environment` 初始化新公益库，然后运行 `public_pool_transfer`。它保留账号
   profile/出口/凭据身份，移除副本商业客户关联，不复制客户历史、订单或任务队列。
6. 在独立正式公益库创建管理员：核对site容器的 `CARPOOL_DB` 指向该库后，
   运行 `docker exec -it <公益site容器> python -m carpool.grant_admin --username <管理员名>`，
   密码仅在getpass提示输入，不写命令参数或Git。验证 `/admin/login` 登录与CSRF；测试环境
   的临时管理员已禁用，不作为正式登录资源，不从商业库复制管理员或其会话。
   为公益worker准备受限配置，既有profile/Chrome运行时继续复用。所有新旧实际worker
   挂同一宿主POOL_AUTHORITY_DIR，由public_pool_guard持锁。旧未包装worker须已完全退出。
   外部onboarding同步只能切向公益库或保持停止，不能与新worker重复写同账号。
7. 启动公益site/mirror；先在隔离入口核验数据库和容量，再启动唯一公益调度，核对锁归属、
   观察时间与账号实际回复。失败保持维护，不跳到商业域名。
8. 将批准的商业域名入口指向公益进程，使用正式origin/runner/sandbox配置，校验证书与nginx配置，
   再开放。保留回退入口和原服务配置；禁止down -v、覆盖旧库、删除旧镜像。

## 切换后才可证明的生产 smoke

- 正式域名TLS链、Secure/HttpOnly/SameSite Cookie与作用域，跨域303进入；旧商业Cookie不能
  取得匿名历史。缓存/CSP/WebSocket须使用正式域和端口，不允许残留pb-*或18443。
- Plus、Pro各一次实际短回复；原对话刷新/续聊、两匿名隔离；上传小图片实际识别与最终签名下载隔离。
- runner与动态研究沙箱origin校验、研究已有结果读取；研究新任务只做有界一个样本。
- 公益后台登录/CSRF/维护revision、商业路由404、外部internal拒绝；无凭据下发。
- 源商业权益/订单/历史摘要不变；冻结摘要等于T0；无双调度、无生产旧恢复任务复活。
- 观察请求错误、任务状态/outbox积压、容量与slot新鲜度、CPU/RSS/磁盘和日志写入。
  原始采样、时窗与异常记录到批次；不能仅凭health200宣布LIVE。

## 回退触发与路径

出现跨访客读取、凭据暴露、双调度、冻结摘要不一致、错误目标库、核心入口失败或任务
无法保护/恢复等情况，停止开放新准入，保留证据并执行批准范围内回退。性能偏差需与
已批准基线比较；没有批准数值门槛时不能事后编造SLA。

1. 先维护新入口；排空公益在途任务，停止公益worker及其子进程、所有公益外部写任务。
   无法排空时继续维护，不强杀后立即重开商业调度。
2. 保留完整公益状态/归属/outbox与日志。运行 `public_pool_return` 在新目录生成商业回退副本，
   将公益期间最新有效凭据/profile/出口带回，保留原客户关联；不把公益匿名内容混入商业库。
   账号清单变化或新任务存在则拒绝自动生成，需明确处理，不能覆盖绕过。
3. 选择两种明确结果：保持商业维护和权益冻结；或经批准在明确恢复时刻恢复商业权益。
   后者用 `restore_on` 的已演练幂等规则在新副本恢复，核对剩余时长/订单/归属后才开放，
   不可直接开原T0绝对到期时间已过的商业库。本任务不擅自决定恢复日。
4. 用兼容该副本schema的批准商业镜像与原配置启动；取得同一pool锁后再交还唯一调度。
   恢复入口配置并执行实际商业登录/权益/原历史/续聊smoke。公益新内容仍留原库待后续决定。
5. 记录回退原因、镜像/数据库摘要、任务与锁状态、生产smoke。保留现场，不删失败候选。

## 实际生产执行与回退定位

正式切换及首次smoke已完成，结果与异常统一见 IMPLEMENTATION_PLAN.md 末节。
运行tag v3.2.0，源码 e0e3d95a50a6b77648261d1209054cbfc7f1c2a0，T0=1792467106。
正式状态位于 `/home/ubuntu/chatshare-public-benefit/production`：
- site-state/public.sqlite3、mirror-state/：公益实际数据，回退不得覆盖或删除。
- frozen/snapshot.sqlite3：T0冻结账本；sealed-source/carpool.db：一致性源副本。
- preflight-backup/：原nginx三配置、容器inspect、商业数据库及镜像state归属备份，均受限权限。
- compose.yml + compose.cutover.yml：正式origin、60432/60431、v3.2.0及唯一worker。
- private/须完整挂入worker，包括pool-metadata/；只挂worker.json会丢失同步元数据。
- pool-authority/scheduler.lock：公益唯一调度锁。旧商业sync.timer现disabled，原状态enabled；
  回退时只在公益worker完全退出并核验无双写后，才可恢复timer的enable/start。

原商业carpool/mirror-mvp保持停止，旧镜像、env/state未删除；重叠staging worker保持停止且
restart=no，其他staging网站和镜像保留。nginx原配置在preflight-backup中；现配置只替换
upstream至60432/60431并拒绝公网internal，DNS/证书未改。

回退必须按前节排空、生成新商业副本、明确权益恢复时刻与smoke步骤执行，不能直接启动
原库让T0绝对到期时间继续流逝，也不能将公益匿名历史混入商业库。生产真实回退未执行；
隔离Docker合成演练已经验证停止商业、T0冻结、公益接入、nginx504故障、回退副本启动及
权益恢复不变量。入口rehearse.py，证据work/public-benefit/rehearse-operator.txt。


## 后台增量 v3.2.2（2026-10-20）

当前生产tag v3.2.2，源码09dd124af30801d69a6741235463ab0f1e18d224。三容器和四Plus
runtime使用同一源码；不重新执行T0冻结或账号移交。后台入口 /admin/login。
备份在production/releases/v3.2.1及v3.2.2：受限env/compose、prior-images.json、
public-before.sqlite3、各slot先前override；旧镜像和runtime目录保留。

0027只新增profile登记和请求幂等表，但旧镜像schema_max=26，**不能盲切旧镜像并声称
schema27兼容**。本轮未在生产实退；旧schema镜像回退需先在最新数据库副本验证兼容或
构建经过同样验收的兼容修复版。禁止用旧备份覆盖上线后公益聊天与账号登记。
Runtime故障可恢复备份的对应实例override及原目录，再daemon-reload并逐实例确认
active/ready及日志；slot1原closeout含--safe-diagnostics，不能直接退到不支持该参数的
v3.2.1 runtime。slot2也有单独fixed-four override，不能统一假定模板目录。

回退触发：管理员鉴权/凭据泄露、误覆盖账号或容量重复增加、核心聊天不可用。
先保存脱敏证据并限制受影响导入入口，按兼容性已验证的修复/回退路径处理；不恢复商业
调度或更改冻结权益。完整生产证据及已知偶发注入失败见IMPLEMENTATION_PLAN.md末尾。
