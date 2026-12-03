# 统一管理工作台

入口：商业业务服务的 `/manage`。使用该服务已有管理员登录，不新建第二套管理员角色。UI 全新编写；没有 iframe 或复用旧后台模板。Agent 不在本轮实现范围。

## 数据归属

| 页面空间 | 物理所有者 | 数据与操作 |
| --- | --- | --- |
| 公益站 · 业务 | 公益服务 carpool | 反馈及截图、席位、候补、任务、诊断、审计 |
| 公益站 · 号池 | 同一公益服务 carpool | 公益账号、ST 验证导入、账号健康、槽位、代理、作业 |
| 商业站 · 业务 | chatshare_site | 客户、订单、权益、商品、支付事实、退款记账、迁移核对 |
| 商业站 · 号池 | mirror_control | 商业账号、ST 验证导入、商业库存类型、健康、槽位、代理、席位与任务 |

四个逻辑空间不代表四个数据库。公益业务与公益号池目前共用一个所有者；页面分别展示，不能遗漏公益号池。商业业务不挂载、直写另外两站的数据库。

## 管理 API

单账号主动体检使用 `POST /api/manage/{commercial-pool|public-pool}/accounts/{account_id}/health-probe`，JSON 为空对象。需要管理员和 CSRF，后端按固定来源转发。共享池账号始终使用商业号池入口；独立公益账号走公益号池。结果区分 `observed`（本次已观测）、`inconclusive`（无法确认）和 `not_run`（未发起）。重复请求有限频，未部署对应所有者时不回退成查询旧健康。

- `GET /api/manage/catalog`：四空间及配置状态。
- `GET /api/manage/{source}/data/{resource}?q=&page=1`：每页 50 条，固定字段投影，检索参数绑定；返回 `_id` 和 `_version`。
- `POST /api/manage/{source}/operations`：`operation_id/resource/target/action/reason/version/values`。先展示变更确认，目标服务再次检查版本。新增与凭据操作不会回传秘密。
- `GET /api/manage/public-business/feedback/{ticket}` 与 `feedback-images/{id}`：管理员专用反馈截图。
- `POST /api/manage/support-case`：管理员及 CSRF 校验，通过独立 Unix socket 执行固定的邮箱或编号查案。服务端记录调查审计，不记原始检索值。此 socket 不支持 SQL、表目录或写操作。
- 所有接口均复用业务站管理员检查和写请求 CSRF。连接器在服务内验证专用 key、管理员 ID 和预期 owner，避免配置地址串站。

来源 ID：`public-business`、`public-pool`、`commercial-business`、`commercial-pool`。即使 URL 指定了一个资源，也必须属于该来源目录；任意 URL 转发、任意 SQL、凭据表导出不提供。

## 现有能力覆盖

| 原入口/操作 | 新位置 | 状态 |
| --- | --- | --- |
| 两站账号列表、暂停/启用/停用、ST 导入/修复 | 号池 → 账号 | 已实现；仍走原 ST worker 身份验证 |
| 两站槽位新增、配置、代理、暂停/恢复/重试/删除空槽位、移出账号 | 号池 → 槽位 / 账号 | 已实现；保留任务与导入占用检查 |
| 商业 `/admin/commerce` | 商业号池 → 商业库存 | 已实现；固定三人/五人/未分配，保留占用与保留期约束 |
| 原任务失联清单与放弃跟踪 | 对应站 → 任务 | 支持任务列表及原领域放弃操作；不冒充停止上游 |
| 公益 `/admin/feedback` | 公益业务 → 用户反馈 | 状态、测试标记、截图 |
| 商业客户/订单/商品/待开通/迁移页 | 商业业务对应页 | 查询、上下架、开通入队、核对状态 |
| 封禁 ChatShare 用户 | 商业业务 → 客户 → 封禁用户并释放席位 | 需要理由；禁止继续登录，永久停止该账号的公益资格，释放商业与公益席位。操作未完全确认时后台沿同一编号补齐，管理员也可手动重试；不自动退款 |
| CLI 补时、退款记账 | 商业业务 → 权益 / 订单 | 原补时事务/幂等流程；退款只记录已退事实 |
| 管理日志 | 对应站 → 诊断日志 / 审计 | 固定诊断字段；不返回原始请求、cookie 或 token |
| 商业 `/admin/access` 独立临时授权 | 商业号池 → 独立授权 | 创建、撤销、单次票据进入；不把票据写入管理审计 |
| 账号永久删除、通用数据库编辑 | 尚未提供 | 停用/移出不是永久删除；不得将字段列表冒称任意编辑器 |

## 连接配置

业务站读取 `CHATSHARE_MANAGEMENT_PUBLIC_URL/KEY` 和 `CHATSHARE_MANAGEMENT_COMMERCIAL_URL/KEY`。两个所有者分别读取 `CHATSHARE_MANAGEMENT_KEY`；每个环境/所有者使用独立随机值，至少 32 字符。只在服务器受限 env 中配置，不提交或输出值。

管理连接器位于 `/internal/manage/v1/`，必须保持公网 `/internal/` 拒绝规则。业务站用私有 Docker 网络访问，禁止通过公网暴露连接器。缺配置默认拒绝，页面显示未接通，不显示假数据。

`CHATSHARE_MANAGEMENT_RUNTIME_ACTIONS` 只有确认 worker 已连接对应数据库后才能设置：`browser` 开放 ST 验证导入，`slots` 开放生命周期操作，可以逗号组合。默认均关闭，页面隐藏不可执行动作，服务端同时拒绝请求。2026-11-08 实查：商业只有 observer，没有常驻 import/slot worker；公益有 worker。不能把公益 worker 自动当作商业库的消费者，不能给两边同一物理槽位各配一个生命周期写者。

商业数据库新增 `admin_operations`；商业控制迁移 `0005_management.sql`；公益迁移 `0038_management.sql`。均为新增表。旧应用不会依赖这些表，可应用镜像回退；已有新订单不能被旧库覆盖。

## 审计与未知结果

所有者事务中写入操作 ID、管理员、目标、动作、原因、参数摘要和安全结果；同 ID 不同管理员/参数拒绝。代理和 ST 只在原领域流程处理，管理日志不存请求正文。业务协调端在外部动作前记 pending，成功后 applied/queued；断网后 unknown，不宣称失败或成功。页面保留原操作编号，可用同编号恢复，不自动创建新编号重复执行。

`queued` 只是已入队，必须在导入/槽位作业或订单页核实最终结果。退款记账不发起支付渠道退款；失联任务放弃不保证上游停止。

## 验收与旧入口退役

本地测试使用合成临时 SQLite 和合成身份，不操作真实用户、支付或凭据。部署前还需检查当前生产版本差异、隔离公网验收和回退镜像。商业业务旧模板已移到 `templates/archive/admin`，本地旧 HTML 路由转向新入口，原 API 兼容保留；两套号池旧入口尚未停用，必须待运行能力接通与公网验收后再退役。

## 初始本地证据

- Python 3.12，锁定依赖；商业控制 264 passed；业务与商业契约 146 passed / 1 skipped（原有独立浏览器环境条件跳过）。
- 公益全套最初 1426 passed / 1 failed：新增迁移后 worker 的 schema_max 仍为 37。修正 site/worker/mirror 声明为 38，管理/队列/导入/槽位相关 70 passed。
- Chrome 桌面 1440×1000 与移动 390×844：四空间切换、备注修改、确认、审计回查、反馈状态处理；移动文档无横向溢出。37 个资源目录读取成功，但不把读取 200 作为全部写操作验证。
- Chrome 旧后台标签在服务器重启后曾出现自动点击/按键无响应；新建后台测试标签后，最终版本原生点击修改与审计回查成功。没有用脚本派发事件冒充最终交互。
- `node --check` 和工作流笔记检查通过。测试时原 `.venv` 的 Python 标准库路径失效，使用独立 work 目录环境，不修改用户原环境。
- 所有证据为本地合成数据，生产仅只读核对运行身份与 worker 清单；无生产发布、账号导入、付款或权限变更。

旧号池入口仍保留；最新发布状态见下节。

## 发布集成进展

2026-11-08：合并实际线上业务版本 `3b9afc00`，保留深林用户页面、支付主动查单和回调诊断。商业业务及契约 187 passed / 1 skipped，控制 265 passed。新增仅消费 `chrome.*` 作业的 browser_loop，拒绝携带 slot_controller 配置，商业 VM 生命周期仍由原所有者负责。公网测试与上线结果待实测补充。

## 2026-11-08 上线与公网验收

统一入口：https://chatshare.tv/manage 。测试入口：https://site.acceptance.chat.chatshare.tv/manage 。

- 商业 site/control：`08034db7e21da40f89a12bdc5b51642d60a84b73`；公益 site：`a5fc9e9fd9a3cfc72c9f356c942030ccf77749a0`。
- 商业新增 browser-worker：`f8de6ce0122e7481d88f56e298397504fce15d7b`，仅 Chrome 作业，未配置 slot_controller。公益原 worker 与两个 mirror 未替换。
- 两端 CI：42561412037 / 42561415110 均成功。此前本地公益 1428 passed；新增有界日志回归两端通过。业务 187 passed / 1 条既有条件 skip；控制 265 passed；最终 CI 覆盖最新提交。
- 本机 Chrome 测试站及正式站四空间切换；正式站 37 类数据全部读取成功；移动 390×844 无页面横向溢出；测试站备注修改→确认→持久化核对→恢复通过。
- 用户授权同号重新导入：测试站 import `121daccdbce32d9c5d18e2469683a904` committed，凭据 v1→v2；正式站 import `cbcdcebf55afe4c7f8534acf95d98b2f` committed，v2→v3；账号、Plus 档位、原槽位保持不变。不保存秘密到此报告。
- 测试站旧槽位元数据造成 409 与 import_open_failed；对齐指定槽位当前真实路由、代理标识，重新实测出口并验证后成功。失败记录保留，不将失败伪装成功。
- 正式站日志库约 29 GB，全库 COUNT 引发超时；诊断列表改为明确标注最近 10000 条的有界窗口，正式站浏览器读取 50 条约 446 ms。该数字只代表这次日志读取，不是全站性能承诺。
- 正式站两个公网 `/internal/manage/v1/catalog` 均为 404；新部署服务运行中且重启计数为 0；原公益 worker 历史 restart=1，未在本次重启。

### 运行与回退

宿主受限目录 `/opt/chatshare-unified-admin/`：`releases/production-manage-08034db7` 保存一致性业务库备份、原容器完整受限配置和结果。上一版容器保留为 `<name>-before-manage-08034db7`；首次上线前容器为 `<name>-before-manage-f8de6ce0`。仅回退应用/私网连接配置，继续挂载当前数据库，不用旧库覆盖新订单和凭据。

`production-current-containers.private.json` / `acceptance-current-containers.private.json` 是本次精确重建配置，包含秘密，只允许宿主管理员读取，禁止输出、下载交接或提交。新增管理专用网络、keys 和服务环境必须随容器保留；商业 site.env 已持久化连接配置。不要用旧 compose/env 覆盖这些容器。发布脚本及凭据测试临时文件位于受限工作目录，测试会话收尾撤销。

### 仍未完成的边界

生产业务库原本没有管理员，正在等待用户指定已注册邮箱作为正式管理员；验收专用管理员会撤权，不能作为日常入口。旧两套号池页面尚未退役，商业槽位生命周期仍由公益原控制者负责，因此新商业工作区不开放无人执行的槽位写操作。任意 SQL、永久账号删除未提供。不能把这次已上线的管理版本表述为上述后续项也已完成。
# 操作结果回查

商业管理 catalog 宣告 `exact_operation_status` 后，原操作者可以通过
`GET /api/manage/{source}/operations/{operation_id}` 查看限定字段的操作状态。
其他管理员身份或不同来源不能使用该路径读取别人的处理记录。
`queued` 仅代表入队；以作业号查实际执行结果。未找到或 `unknown` 不授权重发。
该接口不是审批，不扩展任何写权限。

### 调查链路的部署检查

- 公益连接启用 `CHATSHARE_MANAGEMENT_READ_KEY` 时，商业站通过独立的 `CHATSHARE_MANAGEMENT_PUBLIC_READ_KEY` 在 GET 请求使用同一个值。只读 key 无法执行写操作或主动探测。不要用验收 key 替换生产设置，发布必须保留现存探针 key 与私网连接。
- 查案读取器复用 `tools/ops_bot/database_reader.py --admin-case-only`。宿主监听 `/opt/chatshare-admin-case/reader.sock`，仅挂载此目录到商业站 `/run/chatshare-admin-case:ro`，不挂生产数据库或 QQ 通用查询 socket。验收站不挂生产查案 socket。

## Skill 与 Bot 分权

- 独立 Skill 站内用户须为管理员，并在本环境设置 `CHATSHARE_MANAGEMENT_SKILL_OPERATOR_IDS`（逗号分隔的站内 ID）。该身份不能使用原人工后台、旧写入接口或直发入口票据。没有允许的身份时该模式拒绝写入。新的处置清单由 catalog 返回，资源是否就绪仍由所属工作区返回。
- 为 Bot 单独生成 32 字节随机令牌（URL-safe 无填充编码）。服务端只配置 `CHATSHARE_MANAGEMENT_BOT_TOKEN_SHA256`；Bot 的独立只读挂载中放 `reader.token`，权限 600。商业站核对目录及各工作区只读投影后切到新客户端；该挂载不再含管理员密码。用 `CHATSHARE_MANAGEMENT_DISABLED_IDENTITY_IDS` 禁用以前混用的身份，撤除原会话访问，切换前务必验证独立人工后台和 Skill 身份。回滚配置不得恢复 Bot 中的管理员凭据；宁可暂时停止 Bot 查询。
- 公益读、体检、Skill 写使用不同配置。新增 `CHATSHARE_MANAGEMENT_PUBLIC_WRITE_KEY` 应与公益所有者的 `CHATSHARE_MANAGEMENT_SKILL_WRITE_KEY` 一致，只接受备注及反馈状态，不通用到其他写入。Skill 写入无写配置则关闭；旧后台、主动探测和封禁链路保持原配置。
- 控制面提供按操作者和操作 ID 的作业回查。涉及导入、修复、迁槽时，商业浏览器 worker 必须与控制面一起更新，否则旧 worker 不会执行新的提交前约束。新槽复用单次部署执行器；需要继续核对实际槽位进入 ready。对账入队不扣款，须等订单与权益读回。
- 商业 QA broker `deploy/commercial-staging/qa_runner.py` 只运行于所有者主机。配置 `/opt/chatshare-qa-runner/config.json`（root/600），字段为 `control_container`、`acceptance_container`（运行容器的完整 Docker ID）、`control_db`（所属容器内固定数据库路径）、`operators`（`admin:<站内ID>` 列表）。该目录由 root 持有、组 10001、权限 0750。安装同目录中的 `chatshare-qa-runner.service`，仅挂目录到商业 site 的 `/run/chatshare-qa-runner:ro`，不挂 Docker socket。验收站和控制面装有同版 QA 程序后，才配置 `CHATSHARE_MANAGEMENT_QA_ENABLED=1`。换容器后按已验证的 ID 更新 broker 配置，否则保持关闭。恢复应用不归还租约；按原运行号核实，最长 10 分钟自动失效。
