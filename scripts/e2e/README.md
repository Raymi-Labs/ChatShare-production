# 发布验收执行器

**统一入口：** [发布运行器与资源说明](release/README.md)。`python3 scripts/e2e/release/run.py --run <发布标识>` 执行核心矩阵；`--mode full` 增加专项。本页后文记录旧脚本，不能单独代表完整验收。

权威范围与通过标准见 [发布验收规格](../../docs/TEST_PLAN.md)。本文记录已有脚本能力，不代表新规格已全部自动化。现有默认 run.cjs 仍只接受 A/B 和 test/promotion；真实试用、正式拼车、独享不能用特殊测试授权顶替。用户已授权按需增加角色和真实业务权益，容量尽量小；新增准备流程在执行前完成，不提前消耗限时权益。下文“两账号”指旧脚本的实际限制，不是整个产品验收的限制。

# 固定双账号验收

当前账号、生产来源、断言和素材由本目录统一维护。真实浏览器验收只使用既有 A/B 两个专属账号，不创建随机线上用户；跨日/过期/付款等状态用隔离服务复现，不改变服务器时钟或正式用户。

## 资源

- 登录输入：`~/.chatshare-ops/session-isolation/accounts.json`，恰好两项 `{label,email,password}`，label 为 A/B。也可用 `CHATSHARE_E2E_ACCOUNTS` 指定私密文件；禁止把它复制到 Git、截图或日志。
- Plus/Pro：两个账号各自已有 `test:plus`、`test:pro` 测试授权，不占正式席位；验收前核对是同一上游账号，才能充分证明共享账号隔离。Free使用相同两个用户的正常Free入口。
- 标准矩阵：`fixtures/cases.json`。消息、上传、研究文本分别在同目录，内容固定；每次运行只改变run标记，以区分新旧记录。不会为了使断言通过清空历史。
- 上游凭据保持在号池中，不复制进测试素材。
- 管理页使用既有管理员身份（权限不应授予普通测试用户），凭据单独从私密运营文件读取。

## 重跑

```sh
node scripts/e2e/run.cjs
# 仅站内页面，或针对失败档位重跑：
CHATSHARE_E2E_SUITES=pages node scripts/e2e/run.cjs
CHATSHARE_E2E_SUITES=mirrors CHATSHARE_E2E_TIERS=plus node scripts/e2e/run.cjs
```

福利账号隔离验收可设置 `CHATSHARE_E2E_ENTRY_KIND=promotion`，并用 `CHATSHARE_E2E_TIERS=plus,pro`。需要先由福利生命周期套件给固定 A/B 领取并开启有效奖励；该模式不新建奖励、不重置历史。默认 `test` 仍走固定测试授权。

默认生产 `https://chatshare.tv`，可配置 `CHATSHARE_E2E_SITE` 与 `CHATSHARE_E2E_PLUS_ORIGIN`/`PRO_ORIGIN`/`FREE_ORIGIN`。`CHATSHARE_E2E_RUN` 指定字母数字短横线标记；证据在ignored `work/e2e/<run>/`，含浏览器截图和results.json。截图仅供私密验收，不公开包含邮箱的截图。

macOS默认用 `~/.codex/skills/playwright-skill/lib/background-browser.cjs` 有头后台启动；可设置 `CHATSHARE_BACKGROUND_LAUNCHER` 指向同等不抢焦点实现。不得调用bringToFront或以headless冒充。finally登出本次浏览器会话并关闭任务浏览器；若进程被外部杀死，核对独立profile对应的残留进程，保留用户原浏览器。

`pages`覆盖八个用户页面、1440/390/320宽、无溢出与JS异常。`mirrors`覆盖两账号三档真实回复、刷新、点击自己的历史、对方列表/搜索不可见、API拒绝、对方URL不可读、同一浏览器退出A后登录B的缓存隔离。既有历史允许存在，不再假设测试账号历史为空。上传/研究素材统一保存但基础套件不自动消耗研究任务；相关改动或专项验收再按素材执行，报告必须区分已跑与未跑。

生产保留专属账号与可识别测试对话，临时活动结束后仅暂停新兑换，不删除历史或清空领取账。合成浏览器状态仅在本机临时数据库准备；离线单元测试仍使用隔离合成身份。

## 福利状态与管理员页面

```sh
# 本地隔离状态服务（与真实服务器完全独立，使用同一A/B登录输入）
PYTHON_DOTENV_DISABLED=1 /absolute/repo/.venv/bin/python scripts/e2e/benefits_server.py
# 另一终端
CHATSHARE_E2E_SITE=http://127.0.0.1:8877 node scripts/e2e/benefits.cjs
# 生产预检；--prepare-free仅允许首次建立同号Free绑定，不覆盖旧绑定
python3 scripts/e2e/prepare.py
# 管理员读取矩阵
node scripts/e2e/admin.cjs
```

后台使用私密 `~/.chatshare-ops/session-isolation/environment.json`（字段site、admin_root、credentials_file），或用`CHATSHARE_E2E_ADMIN_CONFIG`指定路径。现有管理员身份用于管理侧验收，普通A/B仍不具管理员权限。后台脚本真实口令登录、16页面桌面/手机检查、退出；支付配置等敏感页面不截图。

本地福利夹具每种场景使用新临时数据库、固定A/B身份，涵盖未领/已领未开/普通签到/第3和7次/付费保留/结束/过期/空档/后续活动/自定义奖励/无供给。不会重置生产账号状态，不改系统时钟。`CHATSHARE_E2E_SOURCE`可选择受测源码；服务仅绑定loopback，夹具端点不安装进生产应用。

## 生产福利发布验收

```sh
CHATSHARE_E2E_RUN=beta43 node scripts/e2e/benefits-production.cjs
```

每次发布给一个新的短标记。脚本通过真实管理员页面创建两档私域活动（独立资格组、各限两次领取、每份1小时），仅固定A/B领取、主动开启、真实对话、刷新恢复和签到；检查后台两条领取记录。结束暂停新兑换、退出用户和管理员，保留账本及历史，不删除测试奖励。中途失败也暂停活动并保存失败页面及HTTP错误。先检查证据；继续同一轮时使用下方恢复模式，不重复创建活动或重置已领取奖励。旧证据保留，不能把失败抹掉。普通三档入口与隔离另用 `run.cjs` 验证。

本地福利脚本在激活返回的 `/chat/enter/promotion-*` 边界使用合成页面；不声称本地假账号完成真实上游登录。真实四跳、镜像和回复由生产两套脚本证明。跨日、过期、付款和无供给分支在隔离数据库验收，不改生产时钟或付款记录。

若发布验收中途退出，可单独核对并暂停该轮活动，无需再领一次：

```sh
CHATSHARE_E2E_CLEANUP_ONLY=1 CHATSHARE_E2E_RUN=beta45 node scripts/e2e/benefits-production.cjs
```

确认活动和剩余奖励仍有效后，可复用同一run恢复；输出必须指向新目录以保留首次失败证据。恢复模式只重新发布该轮私域活动，已开启奖励直接进入、未领取账号照常领取，已签到账号必须显示「今日已签到」。每次聊天用新标记确认新的回复，结束仍自动暂停活动。

```sh
CHATSHARE_E2E_RESUME=1 CHATSHARE_E2E_RUN=beta58 \
CHATSHARE_E2E_OUTPUT=work/e2e/benefits-production-beta58-resume \
node scripts/e2e/benefits-production.cjs
```

暂停检查会等待对应活动卡出现并确认「已暂停」；找不到卡片不能视为成功。macOS浏览器套件按顺序执行，避免同时创建后台窗口造成启动事件超时。失败证据保留，重跑输出放不同目录。发布后的验收脚本／证据文档更新可晚于应用tag；生产身份始终按不可变应用tag及源码指纹核对。

## 可视化号池发布验收

`node scripts/e2e/pool.cjs` 使用同一私密管理员配置，验证线上供给、双视图、Plus／Pro联动、URL恢复、1440／390／320、五页签、固定A的Plus真实健康检测、资料同值写入回读、凭据空输入保护、非法文件预览和导入批次回查。不会修改号池分配或真实凭据；截图遮盖账号名称和备注。可用 `CHATSHARE_E2E_OUTPUT` 指定本轮证据目录。

破坏性或复杂边界在隔离库验证：启动 `PYTHON_DOTENV_DISABLED=1 .venv/bin/python tests/pool_workspace_server.py`，顺序运行 `node tests/pool_workspace_browser.cjs`、`node tests/pool_workspace_extended.cjs`（分别使用全新夹具进程），规模验证 `node tests/pool_workspace_scale.cjs` 自行创建20／100／500账号夹具并清理。夹具上游传输为合成数据，不能当作真实账号资格证明。生产真实用户回复／隔离仍由 `run.cjs` 单独验证。

镜像刷新验收先核对新会话已进入本用户历史，并等待浏览器切换到同一正式会话地址。Pro可能先显示回复再替换临时地址；不能只凭停止按钮消失就刷新临时URL。SSE可能继续保持连接，不用HTTP连接关闭作为页面完成条件。失败请求会记录脱敏域名、端点类别和浏览器错误码；`ERR_CERT_VERIFIER_CHANGED`要与服务端业务错误分开排查。

定向排查自有A/B对话可设 `CHATSHARE_E2E_CAPTURE_STREAMS=1`，通过只读克隆响应把SSE写入该轮ignored目录，文件权限0600；捕获包含测试内容，仅用于本地诊断，不能提交或公开。正常验收关闭此选项。


## 个人邀请与双码

本地使用完全隔离的合成账号，不能重置线上 A/B 的注册历史：

```sh
.venv/bin/python tests/referral_browser_server.py
node scripts/e2e/referrals.cjs
# 部署后，仅已有 A/B 和既有管理员
node scripts/e2e/referrals-production.cjs
```

本地覆盖双码注册、168小时补差、主动开启、失败回复零奖励／完整回复6小时、复制／本地二维码、移动端、局部导航、记录隔离与后台保存。测试聊天页的上游为合成回复，但发奖走真实 generation/usage 完成路径；真实镜像另跑 `run.cjs`。生产脚本不创建新用户、不改变活动规则、不补绑老账号，验证共享入口、默认24/6规则与双码显示。截图和结果仅保存ignored work。


## 功能额度上线验证

`node scripts/e2e/feature-quotas.cjs` 用既有管理员登录，分别同步健康Plus/Pro账号的真实额度，并读取后台车位明细；只做测量，不发送研究、不修改套餐或席位。固定A/B的座位外测试入口不受正式N份限制，正式车位的并发、耗尽、停止扣次和隔离由 `tests/acceptance/chatshare/test_tc_014_paid_research_usage.py` 的真实HTTP/SQLite合成上游证明。`tests/test_feature_quotas.py` 覆盖余数、周期、外部差额、换号、凭据轮换及死进程恢复。真实研究开始/完成/停止扣次取证见功能额度方案第11节。

## 功能额度验收

`node scripts/e2e/feature-quotas.cjs` 使用既有管理员，在Plus／Pro号池详情读取并同步真实额度。默认优先选有正式车位的账号；如需复验固定A的上游，可用私密JSON `{"plus":"后台账号分组ID","pro":"后台账号分组ID"}` 配置 `CHATSHARE_E2E_QUOTA_SELECTION`。该文件放在ignored工作目录，不入Git。测试不创建正式席位；没有正式车位的测试上游显示0个车位是正常结果。

普通镜像验收的历史读取有30秒超时。异常时保存当前测试对话的DOM和历史响应以区分返回流／渲染问题；这些文件含测试历史，仅留在私密ignored目录。`CHATSHARE_E2E_CAPTURE_STREAMS=1` 可额外保存固定测试对话的原始流，正常验收默认关闭。退出支持公开首页落点，并通过重新访问受保护Dashboard验证会话失效，不能只靠跳转URL判断。
## 代理工作台发布验收

`node scripts/e2e/proxies.cjs` 使用已有私密管理员配置，在生产读取节点、检查脱敏与身份聚合、筛选/双视图/详情，对一个当前健康节点真实探测并刷新回查任务，验证1440/390布局。不会导入、迁移或删除真实代理。输出默认 `work/proxy-workspace/live/`。

本地边界：`PYTHON_DOTENV_DISABLED=1 .venv/bin/python tests/proxy_workspace_server.py` 启动8846隔离夹具，随后 `node tests/proxy_workspace_browser.cjs`；每轮需全新夹具。`node tests/proxy_workspace_scale.cjs` 自行启动/关闭20、100、500节点夹具。所有浏览器有头后台运行并在finally关闭；合成探测不代表真实节点健康。
