# v3.3.0 槽位管理升级与应用回退

这是已核对 OVH 部署布局的版本专用脚本，不是通用安装器。输入身份来自
`/home/ubuntu/chatshare-public-benefit/slots-sha`，只接受本次不可变 tag 对应 SHA。
执行前核对 `git rev-parse v3.3.0^{}`、三个镜像 revision/schema label、无活动导入，
确认已有授权与备份空间。运行身份为 OVH root（`sudo -n python3`），不输出配置秘密。

`promote_v3_3_0.py` 保存在线数据库/配置/旧镜像，先停止唯一旧worker，向旧mirror发送
SIGTERM并等待最多60秒，再以10秒stop超时处理残留连接；不强行把任务记录改为完成。随后新增私有
controller/relay并晋级验收过的site/mirror/worker。五个旧runtime配置和进程不改。
首次执行后不可盲目重跑；部分失败先检查release目录和容器状态。记录退出码和中断影响；不能启动第二mirror或同时运行两个恢复器。

`rollback_v3_3_0.py` 默认只预览；`--apply` 回退site/mirror到备份镜像，保留新数据、
schema28、worker/controller。它拒绝进行中的任务/管理操作/导入。回退期间新版槽位UI
不可用；这不是数据库或整套runtime降级。新建槽位/新增业务数据不可用旧DB覆盖。

发布/回退后都必须实际验证后台登录、槽位页、关键读写、Plus/Pro回复、生成文件下载，
检查镜像SHA、日志、数据库完整性、账号绑定及五个旧unit/config摘要。备份位置：
`/home/ubuntu/chatshare-public-benefit/production/releases/v3.3.0/`。
详细证据与已知限制见 `docs/public-benefit/IMPLEMENTATION_PLAN.md`。

长操作SSH使用独立连接与ServerAliveInterval/ServerAliveCountMax，避免失联通道无界等待。
若通道断开，先核对容器/服务/备份真实状态，再从明确的已完成阶段续行；不要盲重跑升级脚本。

## v3.3.1 mirror日志性能补丁

源码57c449844016ba1e7302a75c86ca8f153bfa1555；只升级mirror，site/worker保持v3.3.0。
`promote_v3_3_1.py`核对旧源码身份，备份业务DB、日志队列和配置，切换独立
`PUBLIC_MIRROR_REVISION`至不可变tag。首次预检失败可在核对旧镜像与备份配置仍一致后
用`--resume`续行；不允许把已经变动的现场当成未部署状态。
`rollback_v3_3_1.py`默认预览，`--apply`仅回退mirror；保留队列、业务DB和原runtime。
两版回退工具有未完成任务时均要求额外`--allow-interruption`，明确接受连接中断，
不会将任务改成完成。回退旧日志实现会恢复已实证的事件循环阻塞风险，须结合现场判断。


## v3.3.2同轮任务恢复与一次性旧占位处理

源码c705c62e8412444bf6e0934943a38ecfd234eb2b，仅mirror升级；
`promote_v3_3_2.py`/`rollback_v3_3_2.py`沿用相同备份、精确旧身份与数据保留边界。
用户批准的一次性旧占位工具为`abandon_unknown_tasks.py`，默认只读预览；执行必须提供
`--apply --expected-boot <preview boot> --expected-count <preview count>`。
仅处理启动前、running且无conversation/message/tool/file引用的记录；保留为cancelled，
逐条审计明确上游状态UNKNOWN，并在线备份，不等同上游已取消或成功。当前镜像仍在运行的
任务不能用该工具释放，不新增自动超时回收。执行前须已有针对这种放弃跟踪的用户授权。

## v3.3.3 自动恢复失败退避

源码299e0416ec40c1d96a74adb7478f1c905ffcdbeb，仅更新唯一worker。失败export也计入
30分钟恢复间隔，避免每轮重试触发上游限流；不会将recovery_failed直接改为ready。
`promote_v3_3_3.py`备份数据库、compose及原镜像，修改compose.cutover.yml的worker独立版本。
首次执行曾在错误的compose文件查找镜像而提前失败；经确认未变更现场后修正续行。
`rollback_v3_3_3.py`默认预览，--apply只回退worker，拒绝进行中的管理操作/导入，保留数据和runtime。
旧worker会重新出现失败重试风暴，回退需评估此风险。发布后核对revision、重启次数、
数据库quick_check和完整capture/validate恢复结果；仅worker running不代表账号已恢复。

## v3.4.0 邮箱预约与故障修复

`promote_v3_4_0.py <已验收完整SHA>`仅接受既定旧服务身份，备份业务DB和compose，
将旧商业SMTP的六个键安全映射到site专用0600文件，窄信任实际Docker网关。
停止唯一worker后升级site/mirror至schema29，再启动支持29的worker。既有槽位runtime不重启。
先在独立公网验收邮箱确认→通知→领取→真实聊天，以及生图渲染和跨访客拒绝。
`rollback_v3_4_0.py`默认只预览；不恢复旧DB，保留schema29 worker与所有聊天历史。
尚有有效预约保留位时拒绝回退，避免旧site忽略保留位；停止site后再次核对，消除竞态。
等待预约需要`--allow-queue-pause`、运行任务需要`--allow-interruption`，不静默中断承诺。

## v3.4.1 发布后修正

`promote_v3_4_1.py <完整SHA>`从已核验v3.4.0组合升级三组件：带内容哈希的公益CSS、
精确resume SSE codec、成功export对旧health观测的消解。无新schema和账号迁移。
`rollback_v3_4_1.py`默认预览，只切回schema29兼容镜像，不替换DB；保留预约与历史。
回退会恢复旧resume解码错误和旧健康重复触发，运行任务需要显式接受中断。
验收必须包含公网生成中刷新续流、正式CSS computed style、两档实际回复和账号恢复事实。

## v3.4.2 Work switcher patch

Mirror-only immutable release; site/worker remain v3.4.1. Run the version-specific
`promote_v3_4_2.py` only against the recorded prior revision. Production backups
and image identity are in `production/releases/v3.4.2`.
`rollback_v3_4_2.py` previews the prior image and unfinished tasks by default;
`--apply` changes only the mirror image and preserves all business/log data.
Fresh document load is required for the new guard scope.

## Public email archive (schema 30)

`pb_email_archive` is the canonical durable archive in the existing protected
SQLite database and its normal backups. It is not subject to queue TTL cleanup.
One row per normalized email/tier records first/last accepted submission,
confirmation, last queue cancellation and the notice version. Existing retained
queue rows are backfilled as `queue_only`; new accepted submissions record
`queue_and_service_v1`. Unconfirmed addresses are retained but are not verified
contacts. Queue cancellation is not blanket permission for other messages.
No bulk sender or public archive/list endpoint is introduced by this change.

Read-only count/integrity check (no mailbox output):
`python3 email_archive_report.py /path/to/public.sqlite3`.
Previously purged addresses cannot be reconstructed from current queue data.
Archive data is preserved by application rollback, but an old site binary does
not archive new submissions: do not keep a pre-schema-30 site running as a
steady-state rollback. Restrict DB/backup access and do not export addresses into
logs or Git. Contact deletion requests require an explicit scoped operator action.

## v3.4.4 Free admission

`promote_v3_4_4.py` updates site only and migrates leases to schema31. Preserve
mirror v3.4.2 and worker v3.4.1. `rollback_v3_4_4.py` previews by default;
`--apply --acknowledge-free-unavailable` restores the prior site image without
restoring the database. Free entry is unavailable on the old site, while Free
history and leases remain stored. See `carpool/PUBLIC_FREE.md` for invariants.

## Pro source-credential revalidation (2026-10-21 incident)

`revalidate_credentials.py` is an operator recovery tool, not an automatic retry.
Use it only after proving that the live mirror checkpoint is signed out while the
stored source can still refresh. The cause of checkpoint degradation remains
unproven; this tool does not claim to repair cookie rotation itself.

With both service dependencies installed and `PYTHONPATH=carpool:mirror-mvp`:

```sh
python carpool/deploy/public-slots/revalidate_credentials.py /private/public.sqlite3 ACCOUNT_ID
python carpool/deploy/public-slots/revalidate_credentials.py /private/public.sqlite3 ACCOUNT_ID \
  --apply --expected-version VERSION_FROM_PREVIEW --expected-binding BINDING_FROM_PREVIEW \
  --backup /private/new-recovery-before.sqlite3
```

Default preview opens the DB read-only and performs the existing import validator's
real session, identity, Pro plan, conversations and same-proxy exit checks. It does
not read mirror checkpoints or change browser profiles. Apply validates again,
creates an exclusive mode-0600 SQLite backup, then fences the entire account,
source credential version and egress rows inside `BEGIN IMMEDIATE`. Concurrent
export/import/slot management causes refusal. Only a new credential version plus
an audit event is written; prior credentials, binding, slot, profile, account status,
history and leases remain unchanged. Re-running with old version arguments fails.
The mirror should pick up the new credential version through its normal cache
refresh; validate real Pro rendering and replies afterwards. A running connection
may still be using the old Gate: do not interpret version publication as live proof.
Do not restore the whole DB for rollback; preserve any newer business activity.
All exceptions from upstream are reduced to `revalidation_failed`, not printed.

## 持久化回滚（B3，2026-10-23）

persistent_rollback.apply(root, release, service, expected_current)核对prior-services.json中的镜像ID及源码标签，在release锁内原子更新.env对应版本，之后使用正常Compose重建；中断后保留目标版本，可幂等重试。只改变选中服务，绝不恢复数据库。v3.4.25的rollback入口已接入。需先排空、核对目标版本schema兼容，并在恢复后做业务smoke。镜像缺失、版本竞态或别名冲突会拒绝；不使用临时Compose覆盖来伪装持久回退。

OVH隔离项目chatshare-rollback-drill（无网络、无生产卷）实际验证：新镜像→回退旧镜像→普通Compose force-recreate，最终仍旧镜像；3项局部回归通过。演练容器及两个合成镜像已清理，不回滚线上服务来测试。

## 发布排空（B4）

`python3 drain.py begin --database <production/site-state/public.sqlite3> --owner <tag>`在同一SQLite写锁内持久关门。新席位、新聊天、新上传申请拒绝503；已有席位、读取、任务终态仍正常。已归属的文件字节传输/处理允许在draining阶段继续。`status`检查running_tasks；只有归零后`seal`才能封闭后续准入并发布。计数含状态未知任务，不能为发版伪造终态；默认最多15分钟，可显式--timeout 1800将窗口延长至30分钟；仍不为空则resume并停止本次发布。

sealed阶段迟到的新上传步骤也会收到503，已有在途步骤不会被杀。不是零停机/多副本热切换。失败保留门，不自动到点开门；核对部署或回退后由同一owner执行resume。首次安装需要先只替换site以提供准入门，mirror随后排空更新；不重复启动镜像/调度器。首次site安装时旧mirror尚不会识别maintenance错误，此为一次性引导边界。

回滚只切镜像，保留数据库与门；回退至不识别门的site前须先停止新增入口，不能宣称旧版本遵守新门。

## 邮件耗尽恢复（B6）

确认/通知邮件5次失败后停止自动重试；后台显示待重试数。用户重复提交同邮箱/档位，仅在失败耗尽且发送锁已过期时重置投递计数，保留预约ID和排队时间，并消耗原有每日邮箱/全局额度。正常重复提交或在途邮件不重置。投递日志明确exhausted，不把永不再发的状态写成已安排重试。无schema迁移；回退site会恢复旧的失败行为，但不删预约与邮箱存档。

## 邮件保留窗口（B7）

未发送的ready通知仅占最多10个待投递预留，保留到原7天预约期限；SMTP成功接受后才开始600秒领取期。5次失败回waiting并释放账号容量、保留confirmed_at与ID，需B6的受限重试；取消/领取后迟到的发送回执不能复活预约。发送锁和固定Message-ID仍在。无法证明到达收件箱时间，因此不承诺从用户收到邮件时起算。测试注入700秒发送延迟，无真实sleep。已发送过期语义保持，未发送过期测试按此修复明确更正。

回退至B6前需核对是否存在未发送reserved：旧版本不会修正其7天expiry，不能直接回退而让长预留继续；应先暂停通知派发并以单独有审计的修复恢复waiting，再切镜像。无schema变化，不删除队列或邮箱存档。

## 匿名身份预算（B8）

只在缺少有效身份Cookie时进入新建预算：每来源每小时120、全站每小时600，数据库原子计数，重启不清零；IPv6按/64聚合，使用ASGI已验证peer，忽略未信任XFF。已有用户即使来源额度耗尽仍正常访问。上限只限制身份创建，不是聊天日额度。运行观察若正常新访客触顶应依据日志调整代码与测试，而不是让调用方自行传额度。

每次获准新建时最多清理100条超过365天且没有owners、leases、feedback关联的空身份；Cookie有效期同为365天。历史/反馈/邮箱存档不删。不增加schema；回退旧site恢复无新增身份限流，已保留业务数据不变。

## 准确SHA测试发布门（B9）

public-benefit-tests.yml在feature/public-benefit跑carpool与mirror-mvp完整套件并把绑定SHA的JUnit压缩保存到CI日志和摘要（不依赖已满的artifact配额）。原legacy镜像工作流不能代表V3测试通过。release_evidence.py通过gh读取GitHub实际run、workflow path、head_sha、两个job和测试step结论；只有全通过才用本机私钥签发tests.json/tests.sig。生产只保存公钥，promote_guarded在任何备份/关门/重建前验证签名与SHA。缺失、被修改、错误SHA、失败/skip或旧工作流均拒绝。私钥不进Git/源站/命令值。

本机调用：`python3 carpool/deploy/release_evidence.py --run-id ID --sha SHA --signing-key /安全目录/release-evidence.key --destination work/本次证据`；把两收据文件复制到production/test-evidence/SHA，生产验证公钥/etc/chatshare-release/test-evidence.pub。公网浏览器验收仍单独记录，CI不代替。root管理员可以手动绕过任何脚本，门约束正式发布路径，不声称阻止宿主root。旧版本发布脚本仅历史恢复参考，后续正式更新统一走promote_guarded。

## 锁定依赖与漏洞扫描（B10）

site/mirror/worker基础镜像固定python:3.12-slim的实测digest；requirements.in用于维护直接需求，requirements.txt固定完整传递版本及wheel/sdist哈希，Docker使用pip --require-hashes安装。pytest/playwright移到requirements-dev.txt，运行镜像不再安装测试工具。worker合并两套runtime锁，不更改其运行职责；本轮不因锁文件直接重启管理worker。

更新命令：`uv pip compile <component>/requirements.in --python-version 3.12 --python-platform x86_64-unknown-linux-gnu --generate-hashes --output-file <component>/requirements.txt`；测试依赖同法requirements-dev.in。每次升级需全套测试、Linux准确镜像及常用Chrome，不能只更新哈希。CI额外执行pip-audit 2.10.1，已知漏洞使整轮失败。第一次扫描Pillow12.3.0返回35条公告，均建议13.0.0；候选升级13后第二次无已知漏洞。无已知不等于不存在漏洞，镜像OS包与浏览器/VM2API不在pip扫描范围。基础镜像不自动浮动更新。
# 服务器统一管理入口

日常运维使用 [`chatshare-update`](../manager/README.md) 中文菜单。它复用本目录排空、受保护发布和持久回滚模块，按实际 Compose project 与选定组件操作。2026-10-31 新增安装器与生命周期命令；原脚本仍兼容默认生产路径。

在线管理路径直接向固定私有仓库 GitHub HTTPS API 校验 tag/SHA、完整两套 CI 与依赖审计，保存 `github-live-https` 来源收据。原 `promote_guarded.py` 默认离线签名验证保留；在线路径不生成或伪造签名，网络/权限/CI 失败即拒绝更新。该取舍和边界见 [管理命令决定](../../../.agents/notes/implemented/process/2026-10-31-server-management-command.md)。
