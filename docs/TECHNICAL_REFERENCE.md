# 技术与历史兼容参考

本页承接原 README 的开发、部署、环境变量及 API 兼容资料。面向开发者和运维人员；产品规则以 [PRD](PRD.md) 为准，当前进度以 [实施路线图](IMPLEMENTATION_ROADMAP.md) 为准。

旧 API、LibreChat 与多实例方案并不是 Chat-Share 用户的购买和聊天流程。命令不代表当前版本已经上线；开始本地验收先看 [人工验收入口](MANUAL_ACCEPTANCE.md)，正式发布另按 [支付上线手册](PAYMENT_GO_LIVE_RUNBOOK.md) 核对。

## 三条与常规 Web 应用不同的性质

其中资源数量、体积和性能数字来自旧版本实测，不能当作当前官方前端恒定值。以下本地命令均从仓库根目录执行。

1. **只能单进程。** 风控状态（并发租约、账号冷却、熔断标记）都是进程内的；声明多
   worker 时启动期会直接拒绝，而不是按「worker 数 × 上限」静默放行。扩容靠多机分号池。
2. **每个用户冷加载要搬约 20 MB。** 官方前端是 242 个资源文件、实测 19.49 MB，镜像
   要代理并改写这些字节（约 0.021 CPU秒/MB）。CPU 不是瓶颈。
3. **所有上游流量都走住宅代理** —— 页面、资源、聊天、健康探针，无一例外。代理带宽
   通常比服务器本身贵得多，**选型前先算代理预算**，见
   [`docs/SERVER_SIZING.md`](SERVER_SIZING.md)。

## 快速开始

```bash
# 一键部署（Docker）
curl -fsSL https://raw.githubusercontent.com/hotsu32/chat-mirror/main/deploy/install.sh | bash
```

脚本会装 Docker → 下拉编排模板 → 生成强随机凭据写入 `.env`（chmod 600）→ 启动 →
安装宿主管理命令。完成后打印访问地址与凭据。

本地开发：

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt        # 运行时依赖
.venv/bin/pip install -r requirements-dev.txt    # 测试依赖（跑测试才需要）
ENABLE_GATEWAY=true .venv/bin/python -m uvicorn app:app --host 127.0.0.1 --port 5005
```

测试：

```bash
.venv/bin/python -m pytest tests -o addopts='' -q
```

当前 ChatShare 完整本地验收入口与命令见 [人工验收](MANUAL_ACCEPTANCE.md)；已完成证据和剩余项见 [当前路线图](IMPLEMENTATION_ROADMAP.md)。上面的单域开发启动不等于双域 HTTPS/真实上游验收。

## 部署前必读

- **必须 HTTPS + 域名**：官方前端多处硬编码 `https://`，纯 http 下部分功能直接加载失败。
- **深度研究需要一个 connector 子域**：`connector-openai-deep-research.<域名>`（**连字符**）
  要解析到本机。它是官方前端按 widget 描述符里的 `connectors://connector_openai_deep_research`
  推导出来的主机名，用来加载生态 widget 的沙箱文档；本机收到该 Host 后转发到
  `https://web-sandbox.oaiusercontent.com`（与 `/sandbox/` 路由同一个上游）即可，网关已内置该路由。
  机制与实测证据见 [`docs/DEEP_RESEARCH.md`](DEEP_RESEARCH.md)。
- 配置全貌见 [环境变量参考](#环境变量参考)，部署细节见 [部署方式](#部署方式)。

---

## 本仓库新增能力

> 相对上游，本仓库做了大量工程化增强，**面向生产部署**。完整说明见 [`docs/FEATURES.md`](FEATURES.md)。

| 能力 | 说明 | 文档 |
|---|---|---|
| Antiban 风控层 | IP-账号粘性桶 / 账号冷却 / 地域一致性 / 熔断自愈 | [FEATURES#1](FEATURES.md#1-antiban-风控规避层) |
| 账号采集 | 管理后台粘贴 chatgpt.com session cookie，自动验证并导入 | [COOKIE_HARVEST](COOKIE_HARVEST.md) |
| 文件上传导入 | `.txt` / `.json` 自动解析，预览后确认导入 | [FEATURES#3](FEATURES.md#3-管理后台增强) |
| 系统日志 UI | 实时轮询 / 级别筛选 / 关键字搜索 / 一键下载 | [FEATURES#4](FEATURES.md#4-系统日志-ui) |
| 安全加固 | IP 白名单 / 人机校验 / HttpOnly / CSRF / 密码隔离 / CF 指引 | [SECURITY](SECURITY.md) |
| 上线加固清单 | 后台口令轮换 / 白名单 / Turnstile 的可执行 checklist | [ADMIN_HARDENING](ADMIN_HARDENING.md) |
| 代理热加载 | 添加、删除代理即时生效，不需重启 | [FEATURES#3](FEATURES.md#3-管理后台增强) |
| 新版 Token 识别 | 支持 `rt_*` 新格式与 `sess-*` SessionToken | [FEATURES#6](FEATURES.md#6-新版-token-支持) |
| 多实例编排 | 一容器一账号，N 个账号 = N 个隔离容器 | [部署：多实例](#多实例一容器一账号) |
| LibreChat 会话续接 | 请求体带 `librechat_conversation_id` 即可让同一窗口在 ChatGPT 端续会话（省 token，且用上账号原生记忆） | [LibreChat 集成](#librechat--new-api-集成) |

### 关于内部标识

产品界面使用 `Chat-Share`，仓库名沿用 `chat-mirror`，但**代码与部署脚本里的内部标识仍沿用 `chat2api`**：
CLI 命令名、安装目录 `~/chat2api`、数据库文件 `data/chat2api.db`、环境变量前缀 `CHAT2API_*`。

这些是已部署实例的兼容面 —— 改掉会打断现有安装的升级路径与数据位置，所以只在文档层改名。
如果你是从零开始、希望彻底改名，可以在部署前统一替换这四处。

---

## LibreChat / New-API 集成

以下为旧 API 兼容模式，不能用于推导 Chat-Share 的产品承诺。Chat-Share 供给账号必须关闭记忆，不能按本节启用账号记忆。

> 适用场景：`LibreChat → New-API → chat2api → ChatGPT` 链路下，希望**同一对话窗口在 ChatGPT 服务端续会话**（账号原生 Memory 自动累积，每次只发最新一条 user message 节省 token）。

### 工作原理

```
[LibreChat 窗口 X]                            [chat2api]
  messages = [system, u1, a1, u2, a2, u3]      ① 看到 librechat_conversation_id
  body 含 librechat_conversation_id            ② 查 sqlite 映射 → ChatGPT conv_id
        ↓                                      ③ 命中：注入 conversation_id +
[New-API Channel Affinity]                       parent_message_id，messages 截短
  按 lc_conv_id 路由到固定渠道                 ④ 转发 ChatGPT
        ↓                                     ⑤ 嗅探响应里的 conv_id 回写映射
[chat2api 实例 K]
        ↓
[ChatGPT 服务端] 续接 conv，自动用上账号原生记忆
```

### 三段配置（chat2api 已默认开启）

#### 1. LibreChat（`librechat.yaml`，零代码）

```yaml
endpoints:
  custom:
    - name: "chat2api"
      apiKey: "${NEWAPI_KEY}"
      baseURL: "https://your-newapi/v1"
      addParams:
        librechat_conversation_id: "{{LIBRECHAT_BODY_CONVERSATIONID}}"
        librechat_user_id: "{{LIBRECHAT_USER_ID}}"
      models:
        default: ["gpt-5-5", "gpt-5", "gpt-4o", "gpt-4o-mini", "o1-preview", "o3-mini"]
```

#### 2. New-API Channel Affinity（后台 UI 配置）

```json
{
  "enabled": true,
  "rules": [{
    "name": "librechat_conv_sticky",
    "model_regex": ["gpt.*", "o1.*", "o3.*"],
    "key_sources": [{"type": "gjson", "path": "librechat_conversation_id"}],
    "ttl_seconds": 86400,
    "switch_on_success": true,
    "skip_retry_on_failure": false
  }]
}
```

#### 3. chat2api（默认开启，对裸 OpenAI 客户端无影响）

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `ENABLE_SESSION_STICKY` | `true` | 总开关 |
| `SESSION_TTL_DAYS` | `30` | 多少天未活跃自动清理映射 |
| `SESSION_LC_FIELD` | `librechat_conversation_id` | request body 中携带 LibreChat conversationId 的字段名 |
| `SESSION_TRIM_TO_LAST_USER` | `true` | 命中映射时是否把 messages[] 截到只含最后一条 user（依赖 ChatGPT 服务端续历史） |

数据存储：`/app/data/sessions.db`（SQLite，跟随实例数据卷）。
映射失效（ChatGPT 端 conv 被删）→ 自动清理 + `async_retry` 重新建对话。

### 验证

```bash
# 在某 chat2api 实例容器内
docker exec -it c2a-<slug> sqlite3 /app/data/sessions.db \
  "SELECT * FROM lc_session_map LIMIT 5;"

# 查看命中日志
docker logs c2a-<slug> | grep session_sticky
# 应有:  [session_sticky] hit lc=lc-uuid... → cv=cv-XXX...
```

---

## 多实例（一容器一账号）

> 适用场景：N 个 ChatGPT 账号 + 多用户并发；通过 `deploy/multi/` 把每个账号编排到独立容器（独立代理 / 独立指纹 / 独立 cookie 卷），单账号被风控时其他账号不连坐。

### 一句话部署

```bash
curl -fsSL https://raw.githubusercontent.com/hotsu32/chat-mirror/main/deploy/install.sh | bash
```

初始化完成后，脚本会直接输出编排面板入口和密码，然后打开：

```text
http://<vps>:60403/orchestrator/
```

如果你已经用一键脚本装了单实例，请走迁移流程，避免 60403 端口冲突：

```bash
chat2api migrate prep
chat2api migrate apply
```

进入面板后点「新增账号」，填写 `slug`、代理和备注即可；不需要手动编辑 `accounts.csv`。

`accounts.csv` 仍然保留给批量导入/脚本化部署使用。

### 统一调用入口

多实例会额外暴露一个统一 OpenAI 兼容入口，由 Orchestrator 自动均衡到各个账号容器：

```text
Base URL: http://<vps>:60403/v1
API Key:  编排面板右上角「统一 API」查看
```

路由策略：

- 无会话键：轮询分配到不同容器
- 有 `librechat_conversation_id` / `conversation_id` / `X-Chat2API-Affinity`：固定到同一容器
- Orchestrator 会把统一 Key 转成目标容器自己的 `AUTHORIZATION`

### 已默认应用的工程加固（`deploy/multi/generate.py`）

| 类别 | 项 | 默认 |
|---|---|---|
| 风控 | `ENABLE_ANTIBAN` | `true` |
| 风控 | `STRICT_IP_BINDING` | `true` |
| 风控 | `BUCKET_MAX_ACCOUNTS_PER_IP` | `1` |
| 风控 | 账号级冷却 (`ACCOUNT_MIN_INTERVAL_SECONDS`) | `0`（一容器一账号无需自限速） |
| 风控 | 429/403 熔断退避 | 1800/3600s |
| 安全 | `cap_drop: [ALL]` + `no-new-privileges` | 已启用 |
| 资源 | `mem_limit / cpus / pids_limit` | 512m / 0.5 / 200 |
| 续会话 | `ENABLE_SESSION_STICKY` | `true` |

### 从单实例迁移到多实例

```bash
chat2api migrate prep                 # 备份 + 生成 accounts.csv 模板（安全）
chat2api migrate apply                # 停单 + 启多（需输 yes 确认）
# 不满意可回滚：
chat2api migrate rollback ~/chat2api.backup-YYYYMMDD-HHMMSS
```

迁移完成后打开 orchestrator 面板管理账号；如需批量预置账号，再编辑 `~/chat2api/deploy/multi/accounts.csv`。

---

## 功能总览

### OpenAI 兼容接口

- 流式 / 非流式响应
- 模型支持：免登录 `GPT-3.5`、`GPT-4 / 4o / 4o-mini`、`GPT-5 / 5-mini / 5-thinking / 5-pro / 5-5`、`o1 / o1-mini / o1-preview / o1-pro`、`o3-mini / o3-mini-high`
- GPTs（`gpt-4-gizmo-g-*`）/ Team / Plus 账号 / 文件 / 图片 / 联网 / 画图
- AccessToken / RefreshToken / SessionToken（`rt_*` 新格式）多 Tokens 轮询 + 失败自动重试
- O3 / O1 系列推理过程输出
- conversation_id / parent_message_id 续接（用于 [LibreChat 集成](#librechat--new-api-集成)）

### 官网镜像（Gateway 模式）

`ENABLE_GATEWAY=true` 后启用：

- `/login` 登录页 + 后台账号池随机抽取（`Seed` 设置随机账号）
- `/?token=xxx` 直接登录（值为 SeedToken，或 `AUTHORIZATION` 的值以抽取号池账号）
- 不同 SeedToken 会话隔离
- 支持 GPTs 商店、DeepResearch、Canvas
- 多语言切换、敏感接口禁用

#### 账号对应的官网启动状态

镜像入口根据 Seed 绑定账号读取该账号的官网登录态 HTML，校验
`/api/auth/session`、HTML 内 session 和 Access Token 的账号 ID 一致。
静态资源可共享，动态启动配置按绑定凭据及账号隔离，不按套餐档次共用模板。

号池中保存 `sess-...` 时直接使用该会话；仅保存 Access/Refresh Token 的账号，
需要把该账号完整的官网会话 JSON 放在 `data/private/account-sessions/*.json`，
其中 `account.id` 用于匹配，`sessionToken` 用于官网认证。保留其他字段供维护使用。
该目录应为 `0700`，JSON 文件为 `0600`；`data/` 已被 Git 忽略，不要将内容加入日志或工单。
既有 `data/session_cookie.txt` 仅在验证确属所选账号后使用，不能作为其他账号的替代模板。

动态配置缓存最长 60 秒；到期重新验证账号并取得最新构建和权限配置。
镜像 `/api/auth/session?refresh=true` 会绕过热缓存，使用绑定账号的 ST 向官网发起实际续期；
同账号并发续期合并，普通读取等待正在进行的续期。缓存 AT 过期时也主动续期。
只有官网会话与 HTML 身份校验通过才发布新状态；鉴权失败不再包装成成功响应。
认证响应与 HTML 内的 AT 都必须具有有效、未过期的数值 `exp`；身份匹配但 AT 过期也不会发布。
`/api/auth/session` 即使冷缓存也先验证该账号官网会话，不再由 AT 合成成功响应；
缺少官网会话返回 `503`，未认证返回 `401`。此要求仅针对镜像会话接口。
这不保证所有 ST 都能续期，仍需以真实返回及业务接口验证为准。
凭据、账号或代理上下文不变时延续该账号经验证的官网 Cookie，避免每次刷新产生新设备实验分配。
上下文改变则重新认证；会话缺失、账号不匹配或上游暂不可用时返回 `503` 和 `no-store`，
不会使用其他账号的页面。返回浏览器的 session 移除 Session/Refresh Token，
公开静态请求不携带账号认证。当前多凭据导入与维护见 [账号导入](ACCOUNT_IMPORT.md) 和 [凭据维护](CREDENTIAL_MAINTENANCE.md)；旧任务 6 仅保留历史参考。

`/backend-api/me` 保留真实用户业务元数据（例如决定升级入口的 `email_domain_type`），
姓名、邮箱及组织名称/描述仍匿名化。旧 `/backend-api/subscriptions` 不再固定返回 Free；
读取成功时仅返回订阅状态字段，上游错误保留为错误，不伪造套餐或有效期。
镜像订阅查询的 `account_id` 由服务端绑定账号提供，忽略浏览器指定的其他账号。
入口 `503` 也可能由上游浏览器验证挑战引起，不等同于账号或 Session Token 失效。
诊断时可检查上游响应的 `cf-mitigated: challenge`，只记录状态，不记录 Cookie 或认证头。
会话接口的 HTTP `200` 不代表续期成功：若 session 包含 `error`（例如
`RefreshAccessTokenError`），即使仍携带账号和未过期的 Access Token，也拒绝发布该启动状态。
这类情况需要核验该账号的官网登录和续期状态，不能只以模型接口成功判断会话健康。

核验时请使用同一账号、工作区、设备尺寸和语言对比官网与镜像；模型、工具入口及订阅状态
才是对应性依据，设备实验和推荐项目的排序可能不同。运行相关回归：

```bash
.venv/bin/python -m pytest tests/test_frontend_sync.py tests/test_identity.py tests/test_config_log_privacy.py -q
```

### 工程化能力

完整能力清单见上文 [本仓库新增能力](#本仓库新增能力) 表格。

---

## API 使用

### 调用示例

```bash
curl --location 'http://127.0.0.1:5005/${API_PREFIX}/v1/chat/completions' \
  --header 'Content-Type: application/json' \
  --header 'Authorization: Bearer {{Token}}' \
  --data '{
    "model": "gpt-5-5",
    "messages": [{"role": "user", "content": "Say this is a test!"}],
    "stream": true
  }'
```

`{{Token}}` 可以是：

- 你设置的 `AUTHORIZATION` 环境变量值 —— 后台 Tokens 轮询（推荐）
- 一个已注册且已授权的 SeedToken —— 走它绑定的账号
- LibreChat → New-API 流转下来的 New-API key —— 见 [LibreChat 集成](#librechat--new-api-集成)

**不再接受调用方自带的上游凭据**（自己的 `AccessToken` / `RefreshToken`）。此前这类值会被原样当作上游凭据使用，等于让任何持有一份 ChatGPT 凭据的人白用本服务及其出口，且不受档位限制。要导入账号请走管理后台的 Tokens 管理 / Harvester（见下文 [Tokens 管理](#tokens-管理)），导入后按 `AUTHORIZATION` 取用。

### Team 账号

传 `ChatGPT-Account-ID` header，或将其拼接在 Authorization：

```
Authorization: Bearer <Token>,<ChatGPT-Account-ID>
```

### 深度研究（Deep Research）

API 端兼容 ChatGPT 的深度研究功能，支持**两种触发方式**（任选其一）：

**方式 A：模型名后缀**（OpenAI 兼容客户端首选）

```bash
curl -N 'http://127.0.0.1:5005/${API_PREFIX}/v1/chat/completions' \
  -H 'Content-Type: application/json' \
  -H 'Authorization: Bearer {{Token}}' \
  -d '{
    "model": "o4-mini-deep-research",
    "stream": true,
    "messages": [{"role":"user","content":"2026 年量子计算的主要突破有哪些？请给出引用"}]
  }'
```

可用别名：`o3-deep-research` / `o4-mini-deep-research` / `gpt-4o-deep-research` / `deep-research`

**方式 B：`system_hints` 透传**（高级用法）

```bash
curl -N 'http://127.0.0.1:5005/${API_PREFIX}/v1/chat/completions' \
  -H 'Content-Type: application/json' \
  -H 'Authorization: Bearer {{Token}}' \
  -d '{
    "model": "gpt-5-5",
    "system_hints": ["research"],
    "stream": true,
    "messages": [{"role":"user","content":"对比主流 LLM 推理引擎的吞吐量与成本"}]
  }'
```

也可使用快捷开关 `"deep_research": true`。

**注意事项：**

- 账号需具备深度研究权限（Plus / Pro / Team），且本月额度未耗尽
- 单次任务耗时通常 5~15 分钟，反向代理需调高读取超时：`nginx proxy_read_timeout ≥ 1800s`、`cloudflare` 建议改用 WebSocket / 直连
- 流式响应包含：搜索查询提示 → 引用清单 → 中间思考 → 最终研究报告
- 不支持与 Gizmo（GPTs）同时使用，触发时会自动降级为 `primary_assistant` 模式

### Tokens 来源

- **AccessToken**：登录 chatgpt.com 后访问 [`https://chatgpt.com/api/auth/session`](https://chatgpt.com/api/auth/session) 取 `accessToken`
- **RefreshToken / SessionToken**：浏览器登录后 F12 抓 cookie，**强烈建议走 Harvester UI**（[`docs/COOKIE_HARVEST.md`](COOKIE_HARVEST.md)）
- **免登录 GPT-3.5**：无需 Token

### Tokens 管理

1. 设置 `AUTHORIZATION` 环境变量作为授权码
2. 访问管理后台（`/{api_prefix}/admin/login`）→ Tokens 管理 / Harvester
3. 请求时把 `AUTHORIZATION` 当成 `APIKEY` 传入即可使用轮询

---

## 环境变量参考

> 表格仅列**最常用**变量；未列出的请勿设置或使用默认值。完整参考可在容器启动日志的 `Environment variables:` 区域查看。

| 分类 | 变量 | 默认值 | 说明 |
|---|---|---|---|
| 安全 | `API_PREFIX` | `None` | API 路径前缀（推荐设置，避免被扫描） |
| 安全 | `AUTHORIZATION` | `[]` | 授权码（多个用英文逗号分隔），用于 Tokens 轮询 |
| 安全 | `ADMIN_PASSWORD` | `None` | 管理后台登录密码 |
| 安全 | `ADMIN_IP_WHITELIST` | (空) | 管理后台 IP 白名单（CIDR 支持），强烈建议配置 |
| 请求 | `CHATGPT_BASE_URL` | `https://chatgpt.com` | 上游网关，多个用逗号分隔 |
| 请求 | `PROXY_URL` | `[]` | 全局代理 URL，多个用逗号分隔（也可 UI 配置） |
| 功能 | `HISTORY_DISABLED` | `true` | 不保存聊天记录到 ChatGPT 服务端 |
| 功能 | `ENABLE_LIMIT` | `true` | 不突破官方次数限制（防封号） |
| 功能 | `SCHEDULED_REFRESH` | `false` | 定时刷新 AccessToken |
| 功能 | `RANDOM_TOKEN` | `true` | 随机选取后台 Token（关闭则顺序轮询） |
| 网关 | `ENABLE_GATEWAY` | `false` | 启用官网镜像；开启后默认无认证，需配 `AUTH_KEY` 或 IP 白名单 |
| 网关 | `AUTO_SEED` | `true` | 启用随机账号模式（`seed` 参数自动匹配账号） |
| Antiban | `ENABLE_ANTIBAN` | `false`（multi 默认 `true`） | 风控规避层：IP 粘性桶 / 地域一致性 / 熔断自愈。状态是进程内的，因此只支持单 Worker：声明多 Worker（`WEB_CONCURRENCY`/`UVICORN_WORKERS`/`GUNICORN_WORKERS`/`WORKERS` > 1）且无共享协调层时启动会直接失败，不会按「worker 数 × 上限」静默放行 |
| Antiban | `STRICT_IP_BINDING` | `true` | 无匹配代理时拒绝（不退化到母机直连） |
| Antiban | `BUCKET_MAX_ACCOUNTS_PER_IP` | `5`（multi 默认 `1`） | 每 IP 桶容纳的账号数 |
| Antiban | `CIRCUIT_429_COOLDOWN` | `900` | 429 触发后账号冷却秒数（梯度 900→1800→3600，`level 2` 封顶） |
| Antiban | `CIRCUIT_403_COOLDOWN` | `1800` | CF/CDN 挑战（`cf_chl_opt`）触发的 IP 桶降级时长，桶内账号一并冷却 |
| Antiban | `CIRCUIT_CHALLENGE_COOLDOWN_S` | `3600` | Arkose/Turnstile/PoW 出现的账号退服时长。针对**账号**，与上一行的**出口**路径不是同一个信号，两值不可合并 |
| Session | `ENABLE_SESSION_STICKY` | `false`（一键部署默认 `true`） | LibreChat 窗口级会话续接总开关 |
| Session | `SESSION_LC_FIELD` | `librechat_conversation_id` | LibreChat conversationId 在 request body 的字段名 |
| Session | `SESSION_TTL_DAYS` | `30` | 多少天未活跃自动清理映射 |
| Session | `SESSION_TRIM_TO_LAST_USER` | `true` | 命中映射时把 messages 截到最后一条 user |

详细文档：

- Antiban 工作原理：[`docs/FEATURES.md#1-antiban-风控规避层`](FEATURES.md#1-antiban-风控规避层)
- 安全加固：[`docs/SECURITY.md`](SECURITY.md)
- 管理后台上线加固清单：[`docs/ADMIN_HARDENING.md`](ADMIN_HARDENING.md)
- Cookie 采集：[`docs/COOKIE_HARVEST.md`](COOKIE_HARVEST.md)
- 会话续接（本仓库新增）：[LibreChat 集成](#librechat--new-api-集成)

---

## 部署方式

### 一键部署（推荐）

零交互，默认安装多实例编排面板：

```bash
curl -fsSL https://raw.githubusercontent.com/hotsu32/chat-mirror/main/deploy/install.sh | bash
```

如需旧的单实例模式：

```bash
CHAT2API_MODE=single bash <(curl -fsSL https://raw.githubusercontent.com/hotsu32/chat-mirror/main/deploy/install.sh)
```

可选环境变量：

| 变量 | 用途 |
|---|---|
| `INSTALL_DIR` | 自定义安装目录（默认 `~/chat2api`） |
| `CHAT2API_PORT` | 监听端口（默认 `60403`） |
| `CHAT2API_MODE` | `multi`（默认）或 `single` |
| `INTERACTIVE=1` | 交互式询问密码 / API 前缀 |

### 直接源码部署

```bash
git clone https://github.com/hotsu32/chat-mirror
cd chat-mirror
pip install -r requirements.txt
python app.py
```

### Docker

```bash
docker run -d --name chat2api \
  -p 5005:5005 \
  -v $(pwd)/data:/app/data \
  -e AUTHORIZATION=sk-your-key \
  ghcr.io/hotsu32/chat-mirror:latest
```

### Docker Compose（自定义部署）

```bash
mkdir chat2api && cd chat2api
curl -fsSL https://raw.githubusercontent.com/hotsu32/chat-mirror/main/deploy/docker-compose.template.yml -o docker-compose.yml
# 创建 .env 写入 ADMIN_PASSWORD / AUTHORIZATION / API_PREFIX
docker compose up -d
```

### chat2api CLI 命令

部署完成后全局命令自动可用，单/多实例自动适配：

```bash
# 通用
chat2api status                  # 容器状态（多实例下含出口 IP 抽样）
chat2api update                  # 拉镜像并重建
chat2api logs [slug]             # 实时日志
chat2api restart / stop / start
chat2api uninstall               # 卸载：停止服务并删除安装目录
chat2api uninstall --keep-data   # 只停止服务，保留安装目录和数据
chat2api path                    # 打印安装目录

# 单实例专属
chat2api sync-template           # 检测并合并上游 docker-compose 模板的新 ENV
chat2api migrate prep            # 准备从单实例迁到多实例（仅备份+生成 csv）
chat2api migrate apply           # 切换到多实例（destructive，需输 yes 确认）
chat2api migrate rollback <dir>  # 从备份回滚到单实例

# 多实例专属
chat2api verify                  # 校验每实例的 admin / tokens 路由
chat2api secrets                 # 打印每实例 AUTH/ADMIN 凭据 + orchestrator 入口
chat2api shell <slug>            # 进入指定实例容器 shell
chat2api admin                   # 打印管理后台访问 URL
```

老机器升级最简方式：

```bash
# 拉新版 chat2api.sh 脚本
sudo curl -fsSL https://raw.githubusercontent.com/hotsu32/chat-mirror/main/deploy/chat2api.sh \
  -o /usr/local/bin/chat2api && sudo chmod +x /usr/local/bin/chat2api
chat2api update           # 拉镜像
chat2api sync-template    # 单实例：拉新 ENV
```

---

## 常见问题

### 错误码

| 状态码 | 原因 | 处理 |
|---|---|---|
| `401` | 当前 IP 不支持免登录 / 鉴权失败 | 换 IP / 配代理 / 检查 `AUTHORIZATION` |
| `403` | 风控触发（cf_chl_opt / 区域限制） | 看日志，配住宅代理；antiban 会自动冷却 IP 桶 |
| `429` | 1 小时内请求超限 | 等待或换 IP；antiban 会自动账号冷却 |
| `500` | 服务器内部错误 | 看 chat2api 日志 |
| `502` | 上游网关错误 | 换网络环境 / 检查代理 |

### 已知情况

- **日本 IP** 很多不支持免登录 GPT-3.5，建议美国 IP
- **GPT-4o 免费** 99% 账号支持，但按 IP 区域开启（日本/新加坡 IP 概率较高）
- **机房 IP**（DigitalOcean / WARP / Vultr 等）几乎已被风控；优先用住宅或移动蜂窝代理

### 提问前请准备

1. 启动日志截图（敏感信息打码，环境变量 + 版本号必备）
2. 报错日志（含 chat2api / nginx / 上游）
3. 接口返回的状态码和响应体

---


## 支付渠道

配置入口为后台「支付设置」。已接入的渠道与回调说明见 [支付配置](payments.md)；真实收款和退款须另做渠道验收，不能用本地 mock 结果替代。


## 自有页面主题

当前方向见 `UI_DIRECTION.md`。共享 Jinja 主题无需构建；绑定工具与遗留 token 页使用本地预编译 CSS，浏览器不访问 Tailwind CDN。只有修改这些工具的 utility 类或配色时才需重建：

```sh
npx --yes tailwindcss@3.4.17 -c scripts/legacy-theme.config.cjs -i scripts/legacy-theme.css -o templates/_legacy_utilities.css --minify
```

`_legacy_utilities.css` 是需随代码发布的确定版本静态资源，不是运行缓存。Tailwind CSS 3.4.17 使用 MIT 许可证（https://github.com/tailwindlabs/tailwindcss/blob/v3.4.17/LICENSE）；构建不引入运行时 JS 或 React。不要重新加运行时 CDN；原生请求量条形图使用 `<progress>`。

Tailwind 3.4.17 的原始 MIT 许可随生成样式保存于 `scripts/TAILWIND_LICENSE`。

## 聊天并发（beta83 起）

取消所有档位和权益来源的本站账号并发限制。旧 `ACCOUNT_MAX_CONCURRENCY` / `FREE_ACCOUNT_MAX_CONCURRENCY` 不再影响准入；在途请求与后台研究仅作观察，不导致排队、503 account_busy 或健康页 busy。保留请求租约的幂等计数和代理维护使用的活跃判断。`ACCOUNT_CONCURRENCY_WAIT_SECONDS` 目前仍供独立的上游冷却等待使用，不是并发排队。官方限额、真实上游429/故障、会话权限与隔离仍正常处理。
