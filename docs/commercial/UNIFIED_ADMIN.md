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

- `GET /api/manage/catalog`：四空间及配置状态。
- `GET /api/manage/{source}/data/{resource}?q=&page=1`：每页 50 条，固定字段投影，检索参数绑定；返回 `_id` 和 `_version`。
- `POST /api/manage/{source}/operations`：`operation_id/resource/target/action/reason/version/values`。先展示变更确认，目标服务再次检查版本。新增与凭据操作不会回传秘密。
- `GET /api/manage/public-business/feedback/{ticket}` 与 `feedback-images/{id}`：管理员专用反馈截图。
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
