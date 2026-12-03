# 管理 API 与动作契约

所有请求走统一业务站 `/api/manage`，不使用内部连接器key。登录：GET `/api/session` 获取CSRF，POST `/api/auth/login`（email/password），检查管理员，重新取得CSRF。写请求发送会话Cookie、Origin和x-csrf-token。退出 POST `/api/auth/logout`。CLI自动完成这些步骤。

| 来源 | 资源 |
|---|---|
| public-business | feedback, leases, queue, tasks, logs, audit, legacy-audit |
| public-pool | accounts, health, slots, proxies, imports, operations, audit, legacy-audit |
| commercial-business | customers, orders, entitlements, products, payments, adjustments, migration, audit, business-audit |
| commercial-pool | live-pool（仅在役）, accounts, archived-accounts, inventory, health, slots, proxies, leases, access, tasks, imports, operations, logs, audit, legacy-audit |

查询：GET `/api/manage/{source}/data/{resource}?q=&page=1`。`q`是固定可读字段上的模糊搜索，不是SQL。`_id`为目标ID，`_version`用于并发检查。完整详情使用CLI `get`。返回 `actions/create_actions` 决定当前可用动作；连接/worker未就绪会关闭部分动作。

跨站调查：`support-case <邮箱或编号> --hours 72` 走管理员和 CSRF 保护的固定查询入口。支持订单、支付、席位授权、请求/trace、反馈、会话和号池账号 ID。逐个读 `sources` 的 `status`、`truncated` 和日志留存范围：缺关联、源不可用、超时与查无匹配不能混为一谈。邮箱查询不能把同车其他用户的事件算给投诉人；账号级 Work 快照不能证明谁消耗了额度。此命令不重试写操作、不变更用户状态或权益，服务端只记调查审计，不记原始检索值。

变更：POST `/api/manage/{source}/operations`，包含operation_id、resource、target、action、reason、version、values。CLI `prepare` 自动生成编号并读取版本，`apply`发送。新增target和version为空。理由应写业务原因，不写秘密。

| 资源 / 动作 | values | 含义和限制 |
|---|---|---|
| accounts / note | note:string | 备注最多500字符 |
| accounts / state | state:active/paused/off | 禁用运行中账号会拒绝；启用需槽位就绪 |
| accounts / import | slot_id,tier:plus/pro/free；ST文件 | 新增，身份须由原worker验证；返回job_id，查询imports最终committed |
| accounts / repair | ST文件 | 指定原账号ID，在原槽位验证新凭据 |
| accounts / detach | {} | 移出已暂停账号，保留账号；占用/任务/导入检查 |
| slots / create | name,tiers:string[],exclusive:bool；proxy_url文件或proxy_ref | 新增，仅在服务端开放时 |
| slots / settings | name,tiers:string[],exclusive:bool | 配置变更由原控制器处理 |
| slots / proxy | proxy_ref或proxy_url文件 | 更换代理会暂停槽位，先核对任务 |
| slots / pause,resume,probe,retry,delete | {} | 生命周期；删除只允许已暂停空槽位，需明确授权 |
| proxies / create | label；proxy_url文件 | 新增代理，不导出已有代理秘密 |
| tasks / abandon | {} | 只放弃失联任务本地跟踪，不代表停止上游生成 |
| feedback / status | status:new/working/resolved,is_test:bool | 处理状态和测试标记 |
| queue / cancel | {} | 取消候补 |
| inventory / policy | pool_policy:unassigned/shared_3/shared_5 | 保留占用与保留期约束 |
| access / create | subject_ref,tier,minutes:int | 独立授权，1至43200分钟；会占用可用资源 |
| access / revoke | {} | 撤销本地管理员授权 |
| customers / kick | {} | 撤销该客户所有登录会话，不能退出自己 |
| orders / reconcile | {} | 仅paid_pending且已验付款订单，重新进入开通队列 |
| orders / refund-record | cents:int | 只记录实际已退金额，不退款、不撤销权益；不得超过已付 |
| entitlements / compensate | seconds:int | 1至2592000秒；CLI补充expected_expires_at；同步镜像授权和业务权益 |
| products / toggle | enabled:bool | 上下架，不修改价格 |
| migration / review | state:pending/verified/exception | 核对状态 |

上表描述后台能力。新版 `catalog` 返回当前身份获准的 `skill_actions`，提交走 `/api/manage/skill/{source}/operations`。支持商业迁移核对、账号备注、已核实付款的补开通，以及商业号池的新号导入、新建空槽、空闲账号修复/迁槽/归档和未使用代理归档。新槽只引用库存代理 ID。账号修复和迁槽由控制面在排队和提交时重新核对，要求未标记服役且无席位、预占、任务或其他导入。旧版继续支持原有低影响动作。公益写入仍需独立的写能力。仅调查时使用读入口。

操作查询：`status <操作ID>`查询商业业务统一审计（包括远端操作），并显示本地返回的job_id/target。审计中的queued不证明worker完成。查询imports/operations/订单最终记录，失败保留原因；最长观察由当前任务决定，不无限轮询。

新版 catalog 声明 `exact_operation_status` 时，`status` 按环境、原管理员、数据来源和操作编号回查原操作。商业号池同时回查实际作业状态，补开通回查订单和权益账本。封号、资金、权限和在役资源仍需要使用后台及对应授权。

写入超时时 CLI 保留原编号，`status` 查询业务和所有者的证据。新版服务端暂停未知操作的再次提交，以免重复处理。记录版本变化时服务端返回 409。先看最新对象及原操作结果，再决定下一步。

反馈：`feedback TICKET`查询详情；`feedback-image IMAGE_ID --output /private/image.png`保存截图，不访问任意URL。独立授权进入：`access-entry GRANT_ID --output /private/entry.json`产生单次短期票据，仅在用户要求进入该授权时调用，结果只保存到本机600文件，不在聊天输出。

错误：401重新登录；403管理员/CSRF失败，不绕权；409并发变化或领域条件不满足；422参数错误；503连接器/网络不可用。工具不打印原始响应、异常URL或请求体。未授权/业务限制不能靠重试解决。

## 主动健康检测

`health-check <commercial-pool|public-pool> <完整账号ID>` 需要管理服务和账号所有者均部署新接口。它等待本次探测，不把旧健康值冒充新结果。仅 `probe_status=observed` 且 `state=ok` 确认本次正常；`inconclusive` 为无法确认，`not_run` 表示未发起。失败不自动换代理、迁槽或启用账号。同号有冷却，超时不自动重试。
