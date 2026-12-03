# Agent 可调用资源与权限

更新于 2026-10-19。目标是在已授权任务内直接使用现成资源，减少找人要登录态、密钥和重复许可的中断。资源描述与凭据分离：本文件只存路径、用途、角色、状态和安全消费方式，不存秘密。

当前资源使用以 V3 为准：用户确认线上运行 V3，后续活跃改动均面向 V3。旧 V2 A/B 材料保留为历史可复用候选，不视为 V3 测试账号已就绪；当前版本身份仍须任务实际核验。

## 使用规则

1. 主 Agent 在已批准的任务与白名单内，直接使用现有授权入口，不为同一把密钥再次请求许可。资源预授权不等于自动获得新任务或无限生产权限。
2. 子 Agent 只用已明确派任的任务资源；默认本地合成数据、独立 worktree、临时数据库和端口。需要登服务器的已派任 Agent 可使用下列既有 SSH 入口，不必重新索要材料；登录能力不等于部署或任意生产写入权限。push、部署和集成仍归主 Agent，其他生产写入按任务授权。当前密钥未实现角色级技术隔离，不能把文档约定说成服务器已强制限制。
3. 凭据交给可信本地程序从受限文件/凭据存储消费，不把原文回传给模型、加入命令参数、日志、聊天、任务提示词或 Git。2026-10-19 用户明确授权导出 Cloudflare 登录态；仅该服务 Cookie 保存到下列 Git 外受限文件，不复制整个 Chrome profile，不导出其他网站会话。DNS/证书优先 API token；网页操作使用既有会话或按下文恢复。
4. 先做最小预检：工具是否暴露、路径是否存在、目标环境是否匹配，再做脱敏的身份或状态验证。“文件存在”“曾通过”“本轮已验证”“尚需配置”必须分开报告。
5. 失败先排查过期、环境不符、权限或调用方式，再尝试已有且获准的替代路径；不能为通过而放宽验证或权限。确需外部帮助时一次说清缺项、影响与最小解决办法，不让人重复提供已经保存的资源。
6. 新付费服务、机器或明显额外支出须人批准。测试临时访问按场景回收；既有部署密钥和系统证书凭据不在测试清理中误删。宿主拒绝或权限边界不能靠改文档绕过。

## 清单

| 资源 / 用途 | 入口或安全消费方式 | 主 Agent | 子 Agent | 最近核验与限制 |
|---|---|---|---|---|
| 项目代码与文档 | 当前仓库根目录；任务先核对真实路径与 Git 状态 | 调查、修改、集成 | 仅指定独立 worktree | 2026-10-19 本文档工作在 /Users/Zhuanz/chat-mirror；/Users/Zhuanz/chatgpt-mirror 是另一个工作目录，不能混为 Git 根目录 |
| 本地 Python 测试环境 | 仓库 .venv/bin/python、mirror-mvp/.venv/bin/python、carpool/.venv/bin/python | 选择对应套件 | 指定快反馈/模块回归 | 2026-10-19 只确认路径存在；未在本轮运行套件或验证依赖健康。新 worktree 不假定自动带 venv |
| 后台有头浏览器 | /Users/Zhuanz/.codex/skills/playwright-skill/lib/background-browser.cjs | 用户路径验收 | 仅任务需要的隔离本地浏览器 | 2026-10-19 文件存在；未启动浏览器。不激活窗口，清理仅限本任务进程，不关闭人的既有浏览器 |
| OVH 应用服务器 | ubuntu@15.204.47.100:22；SSH 从 /Users/Zhuanz/.ssh/id_ed25519 消费密钥；完整命令见下文 | 正确目标上的任务内运维 | 已派任且需登机时可登录；不代替主 Agent 部署 | 2026-10-19 密钥存在、0600；旧文档记录登录及 sudo 成功，本轮未重登 |
| flawless 跳板 | root@155.103.118.155:22；SSH 从 /Users/Zhuanz/Library/Containers/com.tencent.qq/Data/Downloads/flawless_la_01.pem 消费密钥 | 任务内入口/TLS 运维 | 已派任且需登机时可登录；写入限任务授权 | 2026-10-19 密钥存在、0600；本轮未登录，root 能力不等于任意破坏性操作授权 |
| Cloudflare DNS-01 | 本地 /Users/Zhuanz/.chatshare-ops/cloudflare-research.token；OVH /etc/letsencrypt/cf-dns.token；由受信请求程序或证书工具消费 | 本项目域名的已授权 DNS/证书任务 | 默认无权限 | 旧文档记录 2026-10-18 token verify 成功、权限为所有区域 DNS Edit；本轮未验证。任务范围仍只限本项目；权限收窄需另行落实，不在此声称已完成 |
| Cloudflare 网页登录态 | 现有 Chrome 的 dash.cloudflare.com；Git 外导出 /Users/Zhuanz/.chatshare-ops/cloudflare/browser-session.json，详见下文 | 本项目范围内网页运维 | 仅明确分配的 CF 任务；与主 Agent 串行使用共享 Chrome | 2026-10-19 当前 DNS 页面可见、无密码表单；24 项 Cloudflare 域 Cookie 已导出，文件 0600、目录 0700。独立浏览器恢复未验证，登录态会过期 |
| AIHubMix API | https://aihubmix.com/v1；既有 /Users/Zhuanz/Documents/question-tagging-api/.env 中 AIHUBMIX_API_KEY，由本地程序按键读取 | 已授权任务内使用 | 仅派任所需模型和预算 | 2026-10-19 文件 0600、非空 key 字段存在；未调用 API，模型权限、余额、额度和当前连通性未验证。来源跨项目，不搬移或整份加载其他配置 |
| 既有 E2E 身份与管理员入口 | ~/.chatshare-ops/session-isolation/accounts.json、environment.json；~/.chatshare-ops/release-acceptance/actors.json；由对应执行器读取 | 核验实际角色与环境后使用 | 按任务使用测试身份；管理员权限不随账号下放 | 2026-10-19 核验文件、0600 和登录字段完整；未登录、未核验业务权益；V2/V3 区别见下文 |
| 原生 Agent / 模型调用 | 当前宿主暴露的工具及模型能力，不新建 CLI 调度层 | 人逐项授权后调度，默认 3、上限 4 | 不递归派任 | 能力以当前会话实际工具为准；本旁支不启动或联系子 Agent，未验证任务启动 |
| 私密证据与实验产物 | 现有 ignored work/ 下的任务目录，按内容限制权限并脱敏 | 管理和汇总 | 仅自己的任务输出 | 新建前核对 ignore 与归属；不假定 work/ 内容都可以提交或公开 |

## Cloudflare：给接手 Agent 的使用说明

**先选入口。** DNS 记录、证书验证用 API token；需要查看/操作网页设置时用浏览器。API token 不等于网页登录态，Cloudflare 账户 Cookie 也不等于上游 ChatGPT 的挑战 Cookie。

**优先复用现有 Chrome。** 当前机器已安装 `browser-use`；本轮桌面浏览器接口没有暴露 Chrome，但既有 browser-use 默认 daemon 能访问已登录的 CF 标签。不要因此认定 Chrome 没登录，也不要另启 daemon 弹出授权窗口。先加载 browser-use skill，通过 `list_tabs()` 在内存筛选主机为 `dash.cloudflare.com` 的标签，用 `switch_tab(targetId)` 连接，不用 `activate_tab()`。本轮核验的是本项目 DNS 页面，不代表所有 CF 功能均有权限。

共享 Chrome 是一条串行操作通道。主/子 Agent 不得同时切标签、点击或改配置；任务结束不登出 CF、不关用户已有标签，不清 Chrome 全局 Cookie。若主线程正在用该通道，先等待空闲，不抢占。

**确需加载导出时：** 只允许装入事先准备并明确绑定的本机隔离测试浏览器，不能给未知远端浏览器、其他人的 profile 或默认共享 Chrome 注入。私密文件格式是 `cdp-cookies-v1`，不是 Playwright `storageState`，不能直接把它当作 `storageState=` 参数。文件包含 `exported_at`、`origin` 和 `cookies`；本机恢复程序读取，不由 Agent 打印或手抄值。

下面是已连接隔离浏览器后的恢复步骤；`CF_TASK_DAEMON` 必须来自任务实际提供的独立连接名，不能临时杜撰，也不能指向用户默认 daemon。此片段尚未做独立浏览器恢复实测：

```sh
BU_NAME="${CF_TASK_DAEMON:?必须指定已连接的隔离浏览器}" \
BH_REQUIRE_EXISTING_DAEMON=1 BH_TAB_MARKER=0 browser-use <<'PY'
import json
from pathlib import Path
p = Path('/Users/Zhuanz/.chatshare-ops/cloudflare/browser-session.json')
assert p.stat().st_mode & 0o077 == 0, '会话文件权限不安全'
data = json.loads(p.read_text())
assert data['format'] == 'cdp-cookies-v1'
assert data['cookies']
assert all(c['domain'].lstrip('.') == 'cloudflare.com' or
           c['domain'].lstrip('.').endswith('.cloudflare.com')
           for c in data['cookies'])
cdp('Network.setCookies', cookies=data['cookies'])
new_tab('https://dash.cloudflare.com/')
wait_for_load()
print('登录态已加载；仍须核验实际页面，不能据此报告登录成功')
PY
```

恢复后核对：不是登录/挑战页；能进入 `chatshare.tv` 对应设置页；任务所需动作确实可用。只报告布尔检查与脱敏结果，不输出账户邮箱、Cookie、账号 ID 或带凭据请求。写操作前核对项目、目标记录和现值，变更后读回；不能用“页面打开”证明变更成功。

登录态可能过期、被撤销或绑定浏览器环境；Cookie 不保证单独包含全部认证状态。失效时先复查原 Chrome，原会话仍有效才按同样的限定域安全导出流程更新原文件。原会话也失效且要求 MFA/验证码时如实报告，不能靠重放绕过。此文件授权范围是本项目任务，不是整个 CF 账户。文件丢失/泄漏时按服务能力撤销会话；不自动登出用户来清理测试。

## 两个固定测试账号：权限与环境

账号身份和密码只在 `/Users/Zhuanz/.chatshare-ops/session-isolation/accounts.json`，结构为两个 `{label,email,password}`，标签 A/B。2026-10-19 本机确认两项登录字段完整、文件 0600；没有登录或查询生产权益，所以以下是**旧执行器的预期权限，不是当前线上授权证明**。

| 能力 | A | B | 限制 / 核验方式 |
|---|---|---|---|
| 普通用户登录、自有概览与聊天 | 应具备 | 应具备 | 实际 session 有效才算可用；仅账号文件存在不够 |
| Free 镜像 | 正常 Free 入口 | 正常 Free 入口 | 隔离证明要确认同一上游且历史相互不可读，不覆盖已有绑定 |
| Plus / Pro 测试入口 | 预期有 test:plus、test:pro | 同左 | 旧脚本要求各档同一上游，非正式付费权益，不证明正式配额/席位正确 |
| 本人上传、下载、研究 | 受对应上游能力与额度约束 | 同左 | 不能因“测试账号”跳过权限、计费或安全校验；研究按需运行 |
| 他人会话、文件、搜索结果 | 必须无权 | 必须无权 | A→B 与 B→A 双向验证 API、页面、退出后的缓存 |
| 管理后台、客户权益、号池运维 | 不授予 | 不授予 | 管理员单独取用，不能把普通账号升权替代权限测试 |
| 正式订单/席位、首次试用 | 不能由上述测试授权证明 | 同左 | 按场景准备专用角色，不重置 A/B 历史或资格 |

管理员配置 `/Users/Zhuanz/.chatshare-ops/session-isolation/environment.json` 指向独立私密凭据文件；本轮只确认引用文件存在，不打印或继承管理员口令。额外 C/D/E/T/U 角色在 `/Users/Zhuanz/.chatshare-ops/release-acceptance/actors.json`，文件 0600、当前 27 条历史身份；不能把这些历史身份都认成活跃或直接全量开权益。

**V2/V3 必须分开。** 上述 A/B 和 `scripts/e2e/release/` 是旧 V2 体系；`prepare.py`、`release/resources.py` 与 `release/run.py` 仍默认旧主机 `198.12.92.210`、旧容器 `chat-mirror`。当前目标只有 OVH 和 flawless 跳板；禁止照默认值运行，不能只换 IP 就假定兼容 V3。V3 的 `carpool/tools/run_e2e.py`、`carpool.carpool.walk_sessions` 使用另一套会话/环境绑定；容器内 `/state/walks` 是导出位置，本地旧 `/tmp/walks` 不是权威。V3 自动铺场会拒绝 prod/production 环境描述。具体账号角色、环境与票据需执行阶段核验，不能在本轮文档整理中生产造数。

旧 `walk_sessions` 源码将导出文件设为 0644，与受限会话要求不符；不要将该目录当公开资源，后续安全导出需解决权限并验证，不在本轮改代码。旧 C 常驻席位也仍待治理。WY 是个人手工核验账号，不能改变既有权益。

## 两台服务器：可直接找到的登录材料

本机已确认下列两把私钥文件均存在、权限 0600；本轮未重做 SSH。材料是当前电脑上的本地路径，新机器需要安全配置，不能靠 Wiki 自动获得私钥。

```sh
# OVH 正式应用机：不要误连旧 V2 主机
ssh -o BatchMode=yes -o IdentitiesOnly=yes -o ConnectTimeout=15 \
  -i /Users/Zhuanz/.ssh/id_ed25519 -p 22 ubuntu@15.204.47.100
# flawless 跳板：入口/TLS/转发，和应用机不是同一台
ssh -o BatchMode=yes -o IdentitiesOnly=yes -o ConnectTimeout=15 \
  -i /Users/Zhuanz/Library/Containers/com.tencent.qq/Data/Downloads/flawless_la_01.pem \
  -p 22 root@155.103.118.155
```

保留 SSH 主机密钥校验，指纹变化先核实，不加 `StrictHostKeyChecking=no`。应用机已知部署路径是 `/opt/chat-mirror-mvp`、`/opt/carpool`，容器 `mirror-mvp`、`carpool`；来源为现有部署文档，执行前仍须读回运行身份。详细配置见 [镜像部署](../mirror-mvp/DEPLOY.md)、[业务站部署](../carpool/DEPLOY.md) 和 [跳板说明](../docs/JUMPBOX.md)，其中旧命令/历史回退主机不能直接照抄。不复制密钥到 worktree、远端跳板或子 Agent 提示词，不为交接另存密码。

## AIHubMix：消费与费用边界

入口是 `AIHUBMIX_API_KEY`，只按该字段从已有受限配置取值并在程序内送到已确认的 AIHubMix HTTPS endpoint；不 `source` 整个跨项目 `.env`，不输出值，也不把值拼入命令行。endpoint、模型 ID、模型能力、调用预算必须与任务一起给到执行者；`/v1/models` 只证明可见性，短请求成功不代表长任务一定完成。

本轮只核对字段非空，未发起收费请求。沿用已批准资源/预算；不得因拿到 key 无界调用、自动开充值或把项目私密资料发给未获准的模型服务。当前未建立独立团队专用 key、模型白名单或金额上限；不能宣称已完成技术限额。

## 补齐的其他资源入口

以下覆盖本次仓库能确认的资源类别；“有文档入口”与“已配置可用”分开。遇到新增资源按本页同一格式维护，不新建第二份清单。

| 资源 | 已有入口 / 用途 | 当前状态与边界 |
|---|---|---|
| GitHub、PR、Actions | origin 为 `https://github.com/hotsu32/chat-mirror.git`；`.github/workflows/` | 本轮确认配置，未验证 gh/远端写权限；push、合并归主 Agent |
| 构建与镜像仓库 | 现有 main/dev 工作流引用 GHCR `ghcr.io/hotsu32/chat-mirror`、Docker Hub `hotsu32/chat-mirror` | 工作流的 GitHub/DockerHub Secrets 由 CI 消费，不导出；不证明 V3 镜像或本机 registry 登录已可用 |
| 域名、TLS、运行身份 | `chatshare.tv` 业务入口、`chat.chatshare.tv` 镜像；配置见上述部署文档 | 子域/代理/DNS 以实际任务验证，不把旧解析/证书剩余天数写成永久事实 |
| 数据、备份与恢复 | OVH `/opt/carpool/state/`、镜像 state/creds；carpool 文档的 `/backups`、`carpool-backup.timer` | 生产数据不复制给一般任务；本轮未证明备份新鲜或可恢复，恢复是独立授权动作 |
| 日志、诊断与监控 | 对应容器日志、`docs/DEEP_RESEARCH.md`、`docs/RUNTIME_DEPENDENCIES.md`、部署文档 | 先限任务时间和测试身份；只交付脱敏结果，不整段转储客户内容/环境变量 |
| 上游账号与出网代理 | mirror-mvp 的受限 creds/state、carpool 号池与健康管理；`docs/ACCOUNT_IMPORT.md` | 真正回复依赖实际活跃账号和出口，不以数据库 healthy 字段替代验证；不导出上游会话或代理口令 |
| 服务间认证 | OVH `/opt/carpool/secrets.env` 的 `CARPOOL_ENTRY_KEY` 与镜像 `secrets.env` 的 `MIRROR_CARPOOL_KEY` | 部署文档要求一致；由服务消费，本轮未读、未核验或轮换 |
| 邮件、Turnstile、支付 | carpool 的受限 `secrets.env`；操作说明见业务站部署文档 | SMTP、Turnstile 私钥、支付 KEY 不入 Wiki；区分站点公钥与秘密。测试优先隔离夹具，不发真实款/客户邮件 |
| 本地依赖、测试与素材 | 三套 Python venv、Node、后台有头启动器；`scripts/e2e/fixtures/`、`docs/E2E.md` | 路径存在不等于依赖健康；旧文档含 headless 路径，不能替代当前要求的后台有头公网验收 |
| 隔离环境与并发锁 | 独立 worktree、临时数据库/端口、每账号/席位锁；`carpool/tools/run_e2e.py` | worktree 不隔离远端账号、浏览器和数据；环境描述必须匹配目标，不能复用生产身份铺场 |
| 验收材料与账号回收 | `work/e2e/`、私密角色台账与清理回执 | 先核对 Git ignore 与文件权限，测试标记/run 可追溯，清理仅针对本轮测试授权并读回 |

## 本轮核验记录（2026-10-19）

- 本机密钥、CF token、A/B 与角色 JSON 的存在/权限已核对；AIHubMix 只核验配置文件权限和指定字段非空。未输出密码、key 或 Cookie 原文。
- Cloudflare 原 Chrome DNS 页面核验通过；限定 CF 域的 24 项 Cookie 已安全导出。未变更 CF 配置，未在独立浏览器恢复，也不保证明天或换机器仍有效。
- 未 SSH、未运行旧资源脚本、未新建测试权益、未调用收费模型、未测试数据库恢复。A/B 当前业务权限与 V3 身份仍待实际验证。

## 后续资源预置的完成标准

主 Agent 在执行阶段维护一条资源状态：资源 ID、所有者、允许动作/环境、消费入口、凭据作用域与到期、最近最小验证时间/脱敏结果、失败替代入口、撤销/清理方法。秘密原文不属于状态记录。

只有授权明确、消费路径实际成功、任务环境匹配、临时资源回收经过验证，才能标记该项 READY。未验证不冒充 READY。当前清单是文档基线，不是所有资源已预置完成的交付证明。

实施预置时先复用现有路径，不为了清单整齐搬密钥或复制会话。避免主 Agent 每次问人要资源，也避免把主 Agent 的整套生产权限下放给所有执行者。
