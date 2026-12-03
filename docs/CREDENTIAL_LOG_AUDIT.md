# 日志凭据泄漏审计

> 一次全仓扫描的方法、结论与待办。配套的代码修复在提交 `54c06ec`（本地 `main`）。
> 本文只记录**扫描结果**，不含任何真实凭据值 —— 一律用文件:行号与变量名指代。

## 0. 一句话结论

扫了 188 个 `.py`、530 处 `logger.*` / `print` 调用。**发现并修掉 26 处日志语句**（2 处真实凭据写日志、24 处异常原文携带代理凭据或上游响应体），涉及 7 个源文件 + 1 个共享 helper。

**没有发现正在生产上持续泄漏的日志。**

剩余 89 处标记的归属：**79 处已实测/已逐点核对确认不是凭据泄漏**（第 5 节 A 类，**不要当待办**）、**3 处是真未修且建议修**（第 5 节 B 类，上游响应体 dump）、**7 处在死代码里**（第 6 节，建议删目录而不是修）。禁改的 5 个文件单独列在 5.C —— **净结论是那 5 个文件里没有遗留真实泄漏**。

---

## 1. 为什么这件事重要

日志在本项目里有四个去处，每一个都是"出去了就收不回"：

| 去处 | 载体 | 脱敏 |
|---|---|---|
| stdout / 容器日志 | `logging` root handler | 无 |
| **管理后台运行日志面板** | `utils/log_buffer.py` 环形缓冲 | **无** |
| **面板「下载」按钮** | `log_buffer.render_plaintext()` 整份导出 | **无** |
| 截图 / 工单 / 对话记录 | 人工传递 | 无 |

`utils/log_buffer.py` 逐字确认过：`emit()` 只做 ANSI 转义码清理与首尾空白裁剪，**文件里唯一的正则就是剥 ANSI 的那个（`_ANSI_RE`），没有任何脱敏正则**。它挂在 root logger 上（`utils/Logger.py:10`），所以**每一条日志都会同时进这块缓冲**，而 `gateway/admin.py:687` 的 `scope=all` 分支会调 `snapshot_all()` + `render_plaintext()`，把它整份导出成 `chat2api-<ts>-all.log` 下载下来。

这意味着"改日志语句"是唯一的防线。不要指望下游兜底 —— 没有下游。

本项目此前发生过一次真实泄漏（一条用户入口令牌进了对话记录），这就是本项存在的直接原因。

---

## 2. 扫描方法（可复现）

两手并用，缺一不可：

**（1）键名筛（正则）** —— 抓肉眼可见的

```bash
grep -rniE "(logger\.|logging\.|print\().*(token|secret|password|passwd|authorization|auth|cookie|proxy|seed|key|bearer|credential|session|jwt)" \
  --include="*.py" gateway/ utils/ chatgpt/ api/ app.py
```

**（2）模式筛（AST）** —— 抓键名筛看不见的

键名筛看不见两类真实泄漏：变量名被混淆过的（例如 `r2esp`）、以及**异常原文**（键名里根本没有"token"这个词）。因此用 AST 遍历每一个 `logger.<level>(...)` / `print(...)` 调用，检查两类形态：

- **凭据名变量被直接插值**：`{req_token}` / `{proxy_url}` / `{access_token}` / `{refresh_token}` / `{session_token}` / `{seed}`
- **异常绑定被裸插值**：`{e}` / `{e!r}` / `{str(e)}` / `{str(e)[:400]}` —— 除非外面套了允许的脱敏调用

`type(e).__name__` 刻意不算违规：类名是本进程写的，message 不是。

这条 AST 筛法是本项目已有的结构化守卫（见第 8 节），本项只是把它当**全仓扫描器**跑了一遍。

规模：**188 个 `.py` / 530 处调用被扫**，命中 89 处。

---

## 3. 判定依据：curl 会回显代理凭据（本机实测）

整个 P1 类的成立依据是这一条，本机实测（不是推测）：

```
Client(proxy="http://proxy-user-7d3:proxy-pass-9f1@127.0.0.1:99999")
-> ProxyError("Failed to perform, curl: (5) Unsupported proxy syntax in
   'http://proxy-user-7d3:proxy-pass-9f1@127.0.0.1:99999': Port number was not
   a decimal number between 0 and 65535.")
```

代理串本身就是凭据（`user:pass@host`），而 `utils/Client` 基于 curl_cffi。**代理配置写错是一个普通运维笔误**，不是攻击 —— 也就是说这条泄漏会由一次手滑触发。

因此判定规则：**凡是"经由带 `proxy=` 的 `Client` 发出的调用"的异常被裸插值，即 P1**。

同一实验也给出了反面证据（第 5 节 A 类要用）：

- `urllib.request.urlopen()` 的异常**不回显 URL**（DNS 失败 / 连接拒绝 / 未知 scheme 四种形态全测过，URL 与 query string 都不出现）。所以 `utils/antiban/iprep.py` 即使把 `IPQS_API_KEY` 拼在 query string 里也不经此泄漏。
- curl_cffi 的 POST **异常不回显 request body**：`data={"secret": ...}` 在连接失败时只报 URL 与协议。所以 `utils/turnstile.py` 的 siteverify 密钥不经此泄漏。

---

## 4. 已修（提交 `54c06ec`）

修复手段是**一个共享 helper**，未新造脱敏机制：

**`utils/antiban/guard.py` 的 `redacted_error_label(exc)`** —— 紧邻既有的 `redact_proxy()` / `anon_id()`，同属该模块的"可记录形式"一族。保留异常类名与 `HTTPException` 的状态码（区分上游 401 / 500 的唯一定位信息），丢弃 message 与 detail。

> 该文件当时正在被另一个 worker 重构（加拒绝原因分类），所以这里**按名字而不是行号**引用 —— 行号会漂移。本文其余行号以提交 `a37b2d3` 为准；`utils/antiban/guard.py`、`gateway/frontend_sync.py` 等并发编辑中的文件，行号请以函数名反查。

刻意**不复用** `gateway/backend.py:89 safe_exception_label`：它保留 `HTTPException.detail`，因为**它那条路径上 detail 是本地字面量词表**（`"Failed to solve proof of work"`），且有测试钉住该行为。`share.py` / `file_mixin.py` 的 detail 是**上游响应体**（`detail=r.text`），必须丢。判据只有一条 —— **detail 是本地造的还是别人给的**。两者已互相在 docstring 里交叉引用。

| 文件 | 行 | 类别 | 处理 |
|---|---|---|---|
| `chatgpt/ChatService.py` | 255 | P1 异常原文 | turnstile solver 调用（经 `self.s`，带代理）→ label |
| `chatgpt/ChatService.py` | 273-278 | **P0 真实凭据** | `ark0se_token: {r2esp}` 记整个响应体；`r2esp['token']` 即 `self.ark0se_token`，随后发往上游 → 只记 `solved=` / `token=present\|absent` |
| `chatgpt/ChatService.py` | 326 | P1 响应 detail | transport 捕获把 curl message 放进 HTTP 500 detail 回给调用方 → label |
| `chatgpt/ChatService.py` | 332 | P1 异常原文 | 消息组装失败 → label |
| `chatgpt/ChatService.py` | 526 | P1 响应 detail | 同上（`send_conversation` 的 transport 捕获） |
| `chatgpt/services/file_mixin.py` | 34, 48, 62, 86, 109, 121 | P1 异常原文 | 6 处全部经 `self.s`（带代理）；且 `detail=r.text` 使上游响应体二次入日志 |
| `chatgpt/services/file_mixin.py` | 81 | **P0 真实凭据** | `upload_url` 是预签名 URL，query string 内嵌 SAS 签名 = 一次性上传凭据 → 改为 `present\|absent` |
| `gateway/share.py` | 256 | P1 上游响应体 | `chatgpt_account_check` 的 `detail=r.text` → label |
| `gateway/share.py` | 286 | P1 上游响应体 | `chatgpt_refresh`：既可能是 curl 代理异常，也可能是 Auth0 响应体 → label |
| `gateway/share.py` | 322 | 疑点（见第 7 节） | 安全调研点名的 `access_token: {e}` → label |
| `chatgpt/proofofWork.py` | 444 | P1 异常原文 | `get_dpl` 经 `service.s`（带代理）→ label |
| `chatgpt/proofofWork.py` | 599, 641 | P1 异常原文 | 进程池 / 子进程兜底（非代理路径，同属 `{e}` 形态，一并收口） |
| `api/chat2api.py` | 489, 507, 568, 573, 596, 620, 641 | P1 异常原文 | 7 处 catch-all `Server error, {str(e)}` 包住整条请求管线（含代理调用）→ label |
| `chatgpt/turnstile.py` | 33 | stdout 泄漏面 | `print` 到 stdout 的异常原文 → 类名（`caplog` 看不到 stdout，只能用 `capsys` 验） |

`gateway/backend.py` 只加了 4 行 docstring 交叉引用，无逻辑改动 —— 该文件的既有 Finding A 已由前一波修好。

**验证方式**：见第 8 节与第 9 节。每个修复点都被逐个还原成修复前写法，对应测试全部变红。

---

## 5. 剩余 89 处的分类

### A. 已实测 / 已逐点核对确认**不是**凭据泄漏 —— 不要当待办（79 处）

| 位置 | 处数 | 为什么不是 |
|---|---|---|
| `utils/store.py` L209-L1922（42 处） | 42 | sqlite3 异常 message **不含绑定参数的值**。实测四种形态（`no such table` / `no such column` / 语法错 / NOT NULL 违约）message 里都只有 SQL 片段与表列名，绑定的凭据值一律不出现 |
| `utils/antiban/geo.py` L99/L101/L133 | 3 | L99/L101 是 `urllib.request.urlopen` 异常，实测四种失败形态都不回显 URL；L133 是 json 落盘错误 |
| `utils/antiban/iprep.py` L74/L76/L109 | 3 | 同上。**注意**：IPQS key 确实拼在 query string 里，所以这一处专门测过 —— urllib 不回显 URL，不泄漏 |
| `chatgpt/authorization.py` L344 | 2 | `account=` 用的是 `hashlib.sha256(req_token)[:8]`（不可逆摘要），`reason=` 是 `FrontendSessionError` —— 该异常**全部 22 个 raise 点都是本地字面量**，已逐个核对。见下方"守卫已知误报" |
| `gateway/reverseProxy.py` L574 | 2 | 同 authorization.py（该文件在禁改名单内且本身已正确） |
| `gateway/f_conversation_gateway.py` L110 | 1 | `account={_anon(req_token)}` + `FrontendSessionError` |
| `utils/turnstile.py` L57 | 1 | fail-open 告警。`TURNSTILE_SECRET_KEY` 在 POST body 里，实测 curl_cffi 连接失败只报 URL/协议，不回显 body |
| `chatgpt/session_sticky.py` L84-L145、`utils/audit.py` L125/L140、`utils/antiban/guard.py`（`bulk_assign` / `version_check` 调度失败，行号见注）、`utils/antiban/bucket.py` L178、`utils/antiban/fingerprint.py` L529、`gateway/admin.py` L327/L366/L500、`gateway/account.py` L62/L68、`gateway/user.py` L608/L622、`gateway/saas.py` L891、`utils/tiers.py` L103/L226、`utils/mailer.py` L60、`api/image_generations.py` L73、`gateway/chatgpt.py` L100/L155 | 25 | 全部是 sqlite / json / 文件 / SMTP / 字典键 的本地错误，与上表同源 |

> **守卫已知误报（不是泄漏）**：`authorization.py` / `reverseProxy.py` 那两处各被记了 **2 次**，其中一次是守卫把 `hashlib.sha256(req_token)[:8]` 里的 `req_token` 认成了裸凭据 —— 因为守卫的 `_REDACTORS` 只匹配**裸名调用**（`_anon(...)`），不匹配 `hashlib.sha256(...)` 这种**属性调用**。摘要本身是合法脱敏，所以那一次是误报。若将来要消除它，把 `hashlib.sha256` 加进 `_REDACTORS` 的识别范围即可；本次未动，只在此记录。

**这一类的建议是：不要改。** 把 `no such table: accounts` 改成 `OperationalError` 只丢诊断价值、不增加安全性 —— 与本项目 `safe_exception_label` 保留本地 detail 的既有判断一致（"detail 是本地造的还是别人给的"）。**统一收口只是审美，不是安全收益。**

一个次要但真实的观察：这一类里有若干处把**用户邮箱**写进日志（`gateway/admin.py:848`、`gateway/admin.py:1040`、`gateway/saas.py:468`、`gateway/saas.py:891`、`gateway/user.py:608/622`、`utils/mailer.py:60`）。邮箱是 PII 不是凭据，**不在本项范围**，但如果将来要做日志留存期/访问控制，这是需要一起考虑的清单。

### B. 真未修，且**建议修**（3 处，全在 `chatgpt/chatFormat.py`）

| 行 | 类别 | 说明 |
|---|---|---|
| L41 | P2 响应体 dump | SSE 解析循环的 `except` 里 `logger.error(f"Error: {chunk}, error: {str(e)}")`。此处 `chunk` 是 **json 解析失败的原始上游 SSE 行** |
| L378 | P2 响应体 dump | 同 `except` 结构，`logger.error(f"Error: {chunk}, details: {str(e)}")`，`chunk` 同样是原始上游行 |
| L109 | P1 异常原文 | WebSocket 分支的 `except Exception as e: logger.error(f"Error: {str(e)}")` |

这一处与键名筛能抓到的凭据泄漏不是同一类，但同属"第三方文本不入日志"的纪律：**响应体 dump 属简报点名的第三种模式**（完整请求体/头 dump），而 L109 是裸异常原文。

**建议修法**（与项目已有的 `body_len=` 惯例一致）：

```python
logger.error(f"Error: chunk_len={len(chunk)}, error={redacted_error_label(e)}")
```

本次**未**动手，原因：它不在"A 类凭据泄漏"的判定内，且位于流式热路径上，改动面应单独评审。留给 Leader 排期。

> 顺带记录一处**不改也对**的相邻写法：`chatFormat.py:375` 的 `logger.error(f"Error: {chunk_data.get('error')}")` 记录的是上游自己给的 error 字段（意图内的诊断，且是有界字段），不是凭据。不要顺手把它也"脱敏"掉。

### C. 禁改文件的待查清单（5 个文件，共 46 处）

本项简报划定的禁改文件（其他 worker 并发修改中）—— **只列不改**：

| 文件 | 处数 | 结论 |
|---|---|---|
| `utils/store.py` | 42 | **已实测为 A 类，不是泄漏。** 无待办 |
| `gateway/reverseProxy.py` | 2 | **已核对为 A 类**（`hashlib.sha256[:8]` + 本地字面量）。无待办 |
| `gateway/chatgpt.py` | 2 | A 类（json 解析 / entitlement 检查的本地错误）。无待办 |
| `chatgpt/refreshToken.py` | 0 | 扫描干净 —— 前一波已把 `_anon()` / `type(e).__name__` / `body_len=` 全部落实 |
| `gateway/frontend_sync.py` | 0 | 扫描干净；其 19 个 `FrontendSessionError` raise 点（全仓共 22 个：本文件 19 + `gateway/chatgpt.py` 2 + `gateway/backend.py` 1）已逐个核对为本地字面量 |

**净结论：禁改名单里没有遗留的真实泄漏。** 下一个动这些文件的人不需要为日志凭据问题额外分心。

---

## 6. 死代码（7 处）：建议**删掉**，不要修

死代码上的合规加固是纯消耗 —— 没人运行它，却要维护它的测试与评审。本节两处都属此类。

### 6.1 `harvester/`（5 处）

`harvester/README.md` 开头即声明：

> **DEPRECATED（已废弃，保留供参考）** …… 本目录代码仅作为历史参考保留。**无需运行本目录任何命令**。确认新方案无问题后可以直接 `rm -rf harvester/` 整个目录。

也就是说这是一个**已被管理后台内置「浏览器登录」取代**的 Playwright CLI，不在任何运行路径上。

它有一处值得单独点名 —— `harvester/src/models.py:34`：

```python
@property
def rt_prefix(self) -> str:
    return self.refresh_token[:8] if self.refresh_token else ""
```

并在 `harvester/src/oauth_flow.py:136` 被写进日志。**`refresh_token[:8]` 正是本项目已经明确否决的写法**：`chatgpt/refreshToken.py` 的注释与 `tests/test_credential_log_hardening.py` 都把"前缀不算脱敏"写成了纪律（前缀短且稳定，可跨账号关联）。

### 6.2 `chatgpt/chatFormat_v1.py`（2 处，L39/L118）

`grep -rn "chatFormat_v1" --include="*.py"` **在整个仓库里没有任何引用点** —— 它是 `chatFormat.py` 的 v1 遗留副本，同样是死代码。它与 `chatFormat.py` 的 L41/L378 是同一个 SSE 解析循环的旧拷贝，所以属性完全相同（P2 响应体 dump）。

### 6.3 顺带记录：同一纪律下的"前缀"写法

除 harvester 外，还有两处属于**同一条纪律但判断不同**的写法：

- `utils/harvester_meta.py:181` —— `last_rt_prefix` 截 12 字符（供后台看板显示；harvester 已废弃，随 6.1 一起消失）
- `gateway/admin.py:1040` —— `access_token[:16]` 回给后台 UI 作为"换出成功"的证据

`access_token[:16]` 实际无害（OpenAI access token 是 JWT，前 16 字符是固定 header），但**形式上违反同一条成文纪律**。属判断问题，不是泄漏问题 —— 记录在此，不作为待办。

**建议**：删掉 `harvester/` 目录与 `chatFormat_v1.py`。不要为死代码补测试、不要修它们的日志。真未修项只剩下第 5 节 B 类的 3 处活代码。

---

## 7. 疑点更正：`gateway/share.py:321` 的 `f"access_token: {e}"`

**安全调研点名的这处，经实测不是活动泄漏。** 原因与版本行为有关：

本机 PyJWT `2.13.0` 的 `DecodeError` message **不含 token**。实测五种畸形输入：

| 输入形态 | 异常 | message |
|---|---|---|
| 坏 base64 | `DecodeError` | `Invalid header padding` |
| 段数不足 | `DecodeError` | `Not enough segments` |
| header 非 JSON | `DecodeError` | `Invalid header string: Expecting value: line 1 column 1 (char 0)` |
| payload 非 UTF-8 | `DecodeError` | `Invalid payload string: 'utf-8' codec can't decode byte 0xc4 in position 2` |
| 正常形状 | 无异常 | —— |

五种形态的 message 里都没有 token 值（`UnicodeDecodeError` 的 message 也只报字节值与偏移，不 dump 输入）。

**但仍已修掉**，理由是防御性的而非救火的：

1. 该 message 是第三方库拼装的文本，本进程不拥有 —— 与第 3 节 curl 同类风险，只是 PyJWT 恰好没踩；
2. 语句标签 `access_token:` 会诱导读者以为后面跟的是值；
3. 修改成本为零，且同文件另两处（L256/L286）**确实是真泄漏**（`detail=r.text` 是上游响应体），一并收口最省事。

**给下一个人的提醒**：不要因为调研点名了就假定它是活动泄漏 —— 先复现，再定级。本项的另一半结论正好相反：调研**没**点名的 curl 代理回显才是真问题（第 3 节）。

---

## 8. 结构化守卫：是什么、什么时候会变红

**位置**：`tests/test_credential_log_hardening.py`

**测试名**：`test_logger_never_interpolates_a_raw_credential_or_exception_message`

它按 `_GUARDED_SOURCES` 参数化，**当前覆盖 7 个文件**（本项从 2 个扩到 7 个）：

```
gateway/backend.py
chatgpt/refreshToken.py
gateway/share.py              <- 本项新增
chatgpt/ChatService.py        <- 本项新增
chatgpt/services/file_mixin.py <- 本项新增
chatgpt/proofofWork.py        <- 本项新增
api/chat2api.py               <- 本项新增
```

**怎么工作**：AST 解析被守卫文件的源码，遍历每个 `logger.<level>(...)` 调用，命中以下任一条即失败：

1. 参数是裸的凭据名变量 —— `req_token` / `proxy_url` / `access_token` / `refresh_token` / `session_token` / `seed`（f-string 槽位同样算，`{req_token}` 会中）
2. f-string 槽位里裸插值了异常绑定 —— `e` / `exc` / `err` / `error` / `exception`，覆盖 `{e}` / `{e!r}` / `{str(e)}` / `{str(e)[:400]}` 四种形态
3. 参数本身就是裸的凭据名变量（非 f-string 直接传名）

**例外（不报）**：槽位外面套了允许的脱敏调用 —— `_anon()` / `redact_proxy()` / `anon_id()` / `redacted_error_label()`；`type(e).__name__` 因为只取类名，刻意放行；三元表达式只检查两个分支（`{'yes' if proxy_url else 'no'}` 是有界枚举，判为合法诊断）。

**什么时候会变红**（下一个人的操作指南）：

- 在以上 7 个文件里写 `logger.error(f"... {e}")` → **红**
- 在以上 7 个文件里写 `logger.info(f"... {req_token}")` → **红**
- 写 `logger.error(f"... {redacted_error_label(e)}")` → **绿**
- 写 `logger.info(f"... body_len={len(raw_text)}")` → **绿**
- **在以上 7 个文件之外**新增同样的泄漏 → **不会红**。守卫是白名单式的，这是已知边界：要覆盖新文件，把路径加进 `_GUARDED_SOURCES` 即可（加之前先跑一遍，确认该文件当下干净）。

另外 `_GUARD_CASES` 是一组"守卫自身能不能开火"的元测试，把历史上真实出现过的形态（以及它们的正确写法）逐个喂给检测器，断言开火/不开火符合预期 —— **一个不会开火的守卫不算守卫**。

**运行**：

```bash
PYTHONPATH=/Users/Zhuanz/chat-mirror \
  /Users/Zhuanz/chatgpt-mirror/chat2api/.venv/bin/python \
  -m pytest tests/test_credential_log_hardening.py -o addopts="" -q
```

---

## 9. 复现命令

```bash
# 全量测试（本项交付时：1530 passed）
cd /Users/Zhuanz/chat-mirror && \
PYTHONPATH=/Users/Zhuanz/chat-mirror \
  /Users/Zhuanz/chatgpt-mirror/chat2api/.venv/bin/python \
  -m pytest tests/ -o addopts="" -q

# 只看守卫 + 凭据日志契约（53 个）
PYTHONPATH=/Users/Zhuanz/chat-mirror \
  /Users/Zhuanz/chatgpt-mirror/chat2api/.venv/bin/python \
  -m pytest tests/test_credential_log_hardening.py -o addopts="" -q

# 键名筛（快，但抓不到异常原文与混淆变量名）
grep -rnE "(logger\.|print\()" --include="*.py" gateway/ utils/ chatgpt/ api/ app.py \
  | grep -iE "token|secret|password|authorization|cookie|proxy|seed|bearer|credential"
```

**关于测试基线**：本项进场时实测基线是 **1484 passed**（简报写的 1456 已过时，测试套件在此期间增长）。当前 **1530 passed**。若将来的结果低于当时实测基线，先怀疑回归，不要先怀疑基线数字。

**每个修复点的还原验证**已做：把 26 处修复点逐个改回修复前写法（例如 `{redacted_error_label(e)}` → `{e}`、`detail=redacted_error_label(e)` → `detail=str(e)`、`{'present' if upload_url else 'absent'}` → `{upload_url}`），对应测试全部变红；`file_mixin.py` 还原后结构化守卫也变红（报 `[(86, 'raw-exception:e'), ...]`）。**没有空洞断言。**

---

## 10. 给下一个人的三句话

1. **先看第 5 节 A 类**，那 79 处不要动 —— 改了只是把有用的诊断信息换成 `OperationalError`。
2. **唯一建议修的剩余项是第 5 节 B 类**（`chatgpt/chatFormat.py` 的 3 处：上游响应体 dump + 裸异常原文）；第 6 节的 7 处在死代码里，**删目录**比修划算。
3. **新增上游调用路径时**，异常一律走 `redacted_error_label(exc)`；只有在 detail 确定是自己写的字面量时，才用 `gateway.backend.safe_exception_label(exc)`。
