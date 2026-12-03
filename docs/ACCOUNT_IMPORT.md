> **2026-09-24 策略更新（用户已批准）**：号池健康只检查凭据、账号身份、订阅与聊天服务。共享/Memory 设置核实暂停：不再执行导入、手动、启动或周期设置读写，不作为健康、正式/试用/Free 分配和已有访问的门槛。下文旧版 Memory-off 准入/周期维护要求由本条替代；历史证据保留，不能当作当前验收要求。会话历史隔离、Work 限制、账号身份与凭据边界继续生效。

# 账号凭据导入

管理员现有导入页继续使用“预览 → 提交”接口；JSON 上传和文本粘贴共用解析逻辑。支持单条对象、数组、JSONL、拼接 JSON，以及既有纯文本与 CSV。新增凭据集合保留属于一个账号的多个凭据，路由主凭据按 **ST → RT → AT** 选择，不取决于 JSON 字段顺序。

## 默认导入格式：ST＋AT

2026-09-20 用户确认：后续号池供给统一使用带 `sessionToken`（ST）和 `accessToken`（AT）的网页会话 JSON，保留原始 `user`、`account`、`expires` 等字段，直接上传文件或完整粘贴；批量导入可使用这类对象的数组。无需手工裁剪或补 RT。此约定不移除已有 RT 格式解析与维护能力，但 RT＋AT、没有 ST 的记录不作为当前网页镜像的供给标准。

格式符合不代表凭据有效；提交后仍自动检测网页会话、身份、订阅与 Memory，合格后才投入使用。

默认结构示例仅含占位值：

```json
{
  "accessToken": "<access-token>",
  "sessionToken": "<session-cookie>",
  "expires": "<session-expiry>",
  "user": {"id": "<upstream-user-id>", "email": "owner@example.test"},
  "account": {"id": "<upstream-workspace-id>", "planType": "plus"}
}
```

若原文件额外带有 `refresh_token`、`id_token`、`client_id` 或 `expires_at`，仍可完整保留，不能把这些可选字段误当成默认格式的必填项。

凭据字段也可放在本条记录的 `tokens` 对象内。camelCase 与 snake_case 名称归一为 `access_token`、`session_token`、`refresh_token`、`id_token`、`client_id`、`expires_at`。明确的 Session 字段若没有 `sess-` 前缀，导入时补齐。多个别名或 root/tokens 对同一凭据给出不同值时，该条失败；不任取一个值。不会递归扫描任意 metadata、user 或 account 内的 token 来发现额外账号。

凭据集合只写入私有 `accounts.refresh_info.credential_set`。预览、提交结果、失败报告和审计不返回该集合；既有 `refresh_info.token`、`timestamp` 等刷新缓存字段继续保留。成功提交后也同步当前进程的 `globals.refresh_map`，避免紧接着的正常持久化丢失新导入字段。

重导按字段合并，缺少 RT 或其他字段不表示删除已保存凭据。预览保留独立的显式输入；提交在写事务内重新读取当前集合，只合并显式输入，不把预览时的数据库快照当作输入覆盖新凭据。目标通过稳定本地账号 ID 追踪；预览后被删除的目标或已发生冲突的显式凭据更新会失败，需重新预览。主凭据优先级按已保存集合与本次输入合并后决定，单独补 AT 不会把仍保留 ST 的账号降为 AT 路由。当前账号行的主 token 优先于历史集合中同种凭据的旧值，避免上游轮换后又恢复旧 ST。

上游 workspace 已知时，不用同一 user ID 或邮箱把不同 workspace 合并。明确的账号/member 冲突不合并；同一个主 token 携带冲突 workspace 时该条失败。不能唯一确定目标的多账号匹配也失败。正常主 token 更新继续沿用已安装的稳定账号 ID 与凭据版本触发器。

## 验证

从仓库根目录运行隔离测试：

```sh
env PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -o addopts= -q \
  tests/acceptance/chatshare/test_tc_003_credentials.py \
  tests/test_credential_bundle.py tests/test_admin_pool_ops.py tests/test_admin_pool.py
```

测试使用虚构凭据和临时数据库。实际操作仍从现有管理员账号导入页粘贴 JSON 或上传 `.json`，先检查预览的新增/更新/失败数量，再提交；生产凭据不能用于测试命令。

## 自动检测与进度

提交后创建持久批次，新增账号先保持不可分配；管理员不需要二次确认上架。后台每 15 秒处理一批，逐项核实网页 session 的 user/workspace、`/backend-api/me` 身份、`accounts/check` 中同 workspace 的实时订阅与 Session 档位一致、已观测的 `conversation/init` 服务响应，并关闭 Memory 后读回确认。全部合格才在同一事务发布健康状态、Memory 证据和批次结果。检测不发送聊天生成请求。JSON 与 JWT 自报身份仅作为比对条件，不能充当上游验证。

在号池页面点击“导入进度”，可查看最近 20 个批次及逐条状态；提交后会直接打开当前批次。页面关闭、预览过期或服务重启都不丢失进度。原 CSV 失败清单继续可用；`GET /admin/api/pool/accounts/import/report?preview_id=<批次ID>&format=json` 返回脱敏状态，省略 `preview_id` 返回最近批次列表，均要求管理员登录。敏感凭据不进入报告。

资格检测与 ST/RT 维护共用稳定账号 ID 的持久 lease，提交证明前核对当前凭据版本。重导只合并明确输入，凭据变化递增版本，旧任务不能覆盖新导入；正常现有席位和历史绑定不迁移。进程中断后过期任务可重新认领；如果凭据刷新已提交而资格结果尚未提交，会重新检测当前版本，不沿用旧证明。单条网络失败延后 60 秒重试，不阻塞其他账号。每次扫描最多 20 条、60 秒预算，单条有 55 秒超时。

仅 RT/AT 的记录仍可保存和参与相应凭据维护，但没有网页 ST 时报告 `web_session_missing`，不会据此声称可提供 Chat 网页服务。普通健康扫描不能绕过尚未完成的导入资格检测。身份冲突或无法核实订阅会拒绝自动入池；临时网络、挑战页及无法识别的服务响应等待重试。

资格链回归命令：

```sh
env PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -o addopts= -q \
  tests/acceptance/chatshare/test_tc_003_qualification.py tests/test_import_qualification.py
```

`persist_refresh_map()` 已在写事务内保留数据库中的凭据集合，忽略普通运行缓存携带的旧集合。显式兼容调用可传入 `credential_updates={account_token: {field: value}}`，只合并指定字段；坏存量不会被空数据覆盖，未知账号不会被创建。自动 ST/RT 维护使用 `credential_maintenance` 的 lease/CAS 发布流程。导入提交请求本身不会发送上游验证请求，网络检测由后台持久任务执行。

## Codex RT 文件的实际边界（2026-09-19）

本次真实 Pro 样例包含 AT、RT、ID Token，没有 ST 和显式 `client_id`。本次实验在导入内容中补充了与 token 声明、CLIProxyAPI Codex 实现一致的客户端 ID，原文件未修改。后续导入已支持识别 `type: codex`、带 RT、AT 的 issuer 为 `https://auth.openai.com` 且声明已知 Codex client 的记录，自动补齐该客户端 ID；显式客户端冲突则拒绝该条，未知来源不猜测。JWT 声明仅用于选择已知 OAuth 客户端，不作为身份、订阅或网页能力的证明。通过管理员页面预览／提交后，现有维护链成功刷新并保存轮换 RT。后续使用数据库中的最新 RT，不要重复导入源文件中的旧 RT。

RT 刷新成功不等于建立官网浏览器会话。本次新 AT 可以访问 Chat 的身份、模型、会话初始化与订阅接口，但 `/api/auth/session` 不返回网页登录凭据。另在独立浏览器上下文中仅对 `chatgpt.com` 请求附加该 AT，官网仍显示登录按钮，session 没有用户／AT，未签发 session cookie。当前入池资格检测和官网前端上下文依赖 ST，因此该记录仍显示 `web_session_missing`。这描述的是当前实现与实测范围，不宣称所有 RT 都无法用于 Chat；仅 RT 的完整前端适配仍需单独验证，不能手动改成健康状态绕过检测。

凭据轮换在同一事务中搬移导入身份索引和标签，后续重导仍定位原稳定账号。旧版本轮换后若索引缺失，导入匹配可从该账号当前凭据集合的 AT 读取身份提示，仍执行 workspace/member 冲突校验与正常资格检测，不增加一份重复库存。

## 详情页更新凭据

如果号池详情显示“网页凭据已失效，请更新账号 JSON”，管理员可以直接在该账号详情顶部点击“更新凭据”。输入区只接受一条账号 JSON 或一条凭据文本；提交时系统把当前稳定账号 ID 作为固定目标，重新执行与批量导入相同的身份冲突校验，避免把新凭据误并入其他账号。

更新事务会保留正式席位、用户绑定、订单占位、会话历史、标签和本地账号身份；旧凭据版本的健康探针、资格批次、维护失败状态和账号级熔断证据会失效，账号先回到待检测状态。保存完成后页面通过流式状态显示重新资格检测结果，检测通过才恢复健康和可分配状态。提交、响应、审计和 URL 均不回显凭据；维护 lease 正在占用账号时会拒绝本次更新，管理员稍后重试即可。

详情页功能与批量导入共用解析器，支持 ST / RT / AT 及带 `tokens` 的 JSON；一次只能更新一个账号，内容上限 4 MiB。更新失败不会改动原凭据或席位。

本次样例的订阅还存在独立差异：原文件 AT 声明 Pro，但真实 RT 刷新后的 AT 和官方 accounts/check 均为 Free，账号与用户身份没有变化。因此文件名、旧 JWT 的 plan 字段不能作为售卖档位证明；此样例只证明 RT 维护成功，不证明 Pro 可交付。

遇到 `subscription_mismatch` 时，后台提示“网页会话与实时订阅档位不一致”，账号不作为可售供给。应核实官网当前订阅并取得一致的会话后重新导入。其他 workspace 的付费订阅不能代替当前账号；订阅接口网络失败、挑战页或缺少目标 workspace 保留重试，不伪造通过。


## 单号检测任务（2026-09-24）

账号行“检测”提交 `POST /admin/api/pool/accounts/test/start`（配置前缀同样支持），需管理员登录与 CSRF。响应返回 `task_id`，通过现有 `GET /admin/tasks/{task_id}` 读取结果。页面使用任务中心展示；关闭弹窗或刷新不取消任务，服务重启则明确显示中断，可重新检测。旧 `/test` SSE 接口保留兼容，当前管理页面不再依赖持续连接。

检测只调用身份、订阅和聊天服务探针，不发送聊天消息，不核实或更改官方共享设置。每个出口最多18秒，单次人工检测包含排队最多75秒；切换出口只针对连接、验证挑战和临时上游故障。网络失败、官方验证、凭据失效、执行异常分别展示；轮询断线不等于账号不健康。
