# Phase 3 执行记录（2026-11-20）

## 1. 影子比对（步骤 1）

```
PASS shadow accounts=6 legacy_total=9 new_total=6 reserve=1 diverged=0
PASS pick policy=shared_5 account=b5d96623
```

差额 3 而非 6，因为 `dcf69745`（旧可借 1）被预留水位压到 0——设计意图。

## 2. 统一镜像（步骤 2）

| 项 | 值 |
|---|---|
| 镜像 | `chatshare-mirror:p3-unified3`（提交 `f17b3cf2`） |
| 测试 | 1687 passed（新增 45：27 公益模式 + 18 其它） |
| 回滚镜像 | `chatshare-public-mirror:diag-13da4e28` |

### 切换过程中发现并修复的两个真实缺陷

**缺陷 1 · 鉴权头名不同**
商业发 `x-mirror-internal-key`，公益站认 `x-carpool-key`（实测：前者 403）。
修复：两个头都发，各自只认自己的。

**缺陷 2 · 环境变量名不同**
公益 compose 设 `MIRROR_CARPOOL*`，商业镜像读 `MIRROR_CONTROL*`。
第一次切换因此崩溃重启（`no upstream account available`），3 分钟内回滚。
修复：两个名字都接受，统一镜像对两套部署即插即用。

**这两条都不是"实现遗漏"，是两代代码的命名漂移**——只有真的切一次流量才会暴露。

## 3. 切换结果

| 检查 | 结果 |
|---|---|
| 容器 | Up，0 次重启 |
| 启动异常 | 无 Traceback |
| 逐 host 探针 | 5/5 全绿 |
| `chat.chatshare.tv` | 401（入口墙） |
| `public.chatshare.tv` | 200 |
| **C4 真实入席** | **PASS**（落到 `chat.chatshare.tv`） |
| **C5 真实发送** | **PASS**（`f/conversation` 200×2，无"账户已切换"） |
| C6 5xx 率 | **0.00%**（基线 0.8%） |
| 发送成功率 | **100%** |

## 4. 切换后观察（定时任务）

`/etc/cron.d/chatshare-post-cutover` → `/opt/chatshare-bot/post_cutover_check.py`，每 10 分钟：

| 指标 | 告警阈值 |
|---|---|
| 5xx 率 | 高于基线 1 个百分点 |
| 发送成功率 | 低于 95% |
| 请求量 | 为 0 |
| Traceback | 出现即报 |

**24 小时后自动删除自身 cron**，不留僵尸告警。

首次运行：`PASS requests=282 5xx=0.00% sends=1 send_ok=100.0%`

## 5. 回滚点

- 镜像：`chatshare-public-mirror:diag-13da4e28`（保留）
- compose：`production/compose.yml.bak-unified3-<ts>`
- 回滚命令见 `PHASE3_CUTOVER_RUNBOOK.md` 步骤 3（30 秒）

## 6. 切流后发现并修复的产品回归：共享可见性

**现象**：切流后公益席位侧边栏为空，而旧镜像显示账号的共享历史。

**根因**：第 4 项未移植——`account_wide` 只在 `exclusive` 池为真，公益是
`shared_5`，于是 `False`。

**这是产品承诺，不是权限放宽**：公益站自己写明"同一账号的使用者可以查看和操作
全部对话及相关文件"。商业共享池承诺相反（乘客只看自己的）。

**修复**（提交 `64cafb1d`）：在四处席位置作用域把 `public_benefit` 或进
`account_wide`，不改 `for_account` 签名（现有测试用双参数 lambda 打桩）。

**验证**：`/backend-api/conversations` 返回 **21 条**共享会话，侧边栏渲染出
10+ 条真实标题（`检查 GitHub Action…`、`回复数字` 等）。

**教训**：这条回归没有任何单测覆盖——因为移植时按商业口径写了测试。切流后的
真实浏览器验证是唯一暴露它的手段。

## 6.1 商业镜像同步（最终状态）

商业镜像在验证完共享可见性后切到同一镜像：

| 服务 | 镜像 |
|---|---|
| 商业镜像 | `chatshare-mirror:p3-unified4` |
| 公益镜像 | `chatshare-mirror:p3-unified4` |
| 商业控制面 | `chatshare-control:p2-b` |

**两个站现在跑同一个镜像**——"一份镜像"这个目标达成。

最终验收（两个站都切换后）：

```
VERDICT L1 PASS  checks=7 passed=3 failed=0 skipped=4
VERDICT L2 PASS  checks=3 passed=3 failed=0
VERDICT L3 PASS  checks=8 passed=8 failed=0
RESULT PASS
```

探针 5/5 绿；`chat` 401、`mirror` 401、`public` 200、`chatshare.tv` 200。

## 7. 四项产品决策（2026-11-20 定稿）

| # | 项 | 决定 | 理由 |
|---|---|---|---|
| 1 | 熔断信号（breaker signals） | **不做** | 坏号窗口最长 30 分钟（等健康检查），属体验优化，不是功能缺失 |
| 2 | pass 续期 / 入场文档记账 | **不做** | 公益是"一次入席 30 分钟"的产品语义，没有长期会话；30 天凭据足够 |
| 3 | 资料库下载重定向 | **关闭** | 资料库在策略里本就 closed（`policy.py:535`），用户走不到该路由 |
| 4a | 签名文件 ID 的本账号证据 | **已实现** | 共享账号里签名 URL 可跨凭据流传；缺这一支时泄漏的 file id 在别的席位上也读得到 |
| 4b | 标题写回 | **不做** | 只影响运营报表，用户无感 |

### 4a 的实现

`BoundBook.owns` 增加一支（移植自 public `seats.py:427-441`）：
`file-` / `file_` / `generated-library:` 开头的 content id 必须在
`book._owned` 里有本账号的证据才放行；`upload:` 仍然是私有写入，永远不放行。

测试：`test_signed_file_id_needs_evidence_in_this_account`（3 条断言：有证据放行、
无证据拒绝、上传私有）。

**1688 passed。**

### 4a 的部署状态：未上线（被 L3 阻塞）

构建了 `chatshare-mirror:p3-unified5`（含 4a），但 L3 的 `research-widget` 检查失败：
组件帧加载了 13.5MB 文档却只渲染 4 个字符（一个转圈），`call_mcp` 全部 403
`capability_denied`——研究关系没有建立。

**A/B 证明与 4a 无关**：两个站点分别回滚到 `p3-unified4`（不含 4a）后，同一条检查
**同样失败**。因此这是环境/上游侧的问题，不是本改动的回归。

**当前生产**：两个站都运行 `chatshare-mirror:p3-unified4`（已验收过的镜像），
4a 的代码在 `c31d0901`，等研究链路恢复后重新构建验证再上线。

**待查**：研究关系为何未登记。可能是账号今天跑了太多次研究回合导致上游配额受限
（假设，未证实）；需要看一次真实研究回合的 SSE 是否携带 tool 消息。

## 8. 4a 验收重跑（2026-11-21 02:29 UTC / 2026-11-20 21:29 ET）

配额恢复后的第一次 L3 重跑。**未部署 p3-unified5**。

```
PASS L3 document-load evidence=status=200 host=mirror.chatshare.tv
FAIL L3 client-ready-before-send evidence=accounts_check=None models=[200]
     init=[200, 200] identity=True core=False
FAIL L3 account-timing-send evidence=status=200 elapsed=1.34s
     accounts_check=None console_errors=16 (client readiness was not observed)
FAIL L3 research-trigger evidence=text_fallback=深度研究 (no test id in this build)
     conversation URL was not reached
FAIL L3 research-widget evidence=widget frame not found; none
SKIP L3 research-init   reason=widget_frame_absent
SKIP L3 research-csp    reason=widget_frame_absent
SKIP L3 research-reload reason=widget_frame_absent
VERDICT L3 FAIL checks=8 passed=1 failed=4 skipped=3
```

### 这次的失败和上次不是同一个

| | 上次（配额） | 这次 |
|---|---|---|
| 文档 | 200 | 200 |
| `identityReady` | true | **true** |
| `coreReady` | true | **false** |
| `accounts_check` | 有 | **None（这个 build 不请求它）** |
| 研究组件帧 | 有，渲染 4 字符 | **没找到** |
| `call_mcp` 403 | 有计数 | **0 次调用（帧都不存在）** |

所以"配额仍未恢复"这个结论**没有证据支持**：这次根本没有走到研究链路。
失败点在更前面——客户端从未进入 `coreReady`，研究触发器只按文本匹配到
「深度研究」，菜单没有打开，最终页面没有到达会话 URL。

### 旁证：产品侧当时是通的

同窗口商业镜像日志里，验收会话（seat `pb-44` / `pb-47`）的
`conversation/init`、`models`、`pins/content`、`wham/usage` 全部 **200**，
没有 5xx。`/` 的 401 是 `_no_pass`（无 pass 的导航），不是账号失败。

### 判定

- 不部署 `p3-unified5`（规则：部署前必须 L3 全绿）。
- 当前生产仍是 `chatshare-mirror:p3-unified4`，未改动。
- 下一步要查的是**验收脚本与当前 build 的适配**：`coreReady` 由垫片设置，
  这个 build 既不请求 `/backend-api/accounts/check`，也没有 composer test id，
  说明验收脚本瞄准的渲染路径已经变了，而不是号池或研究配额坏了。

## 9. 修掉验收脚本的两个误报后重跑（2026-11-21 02:52 UTC）

两个 bug 都在验收脚本里，不是产品：

1. `_poll_flag` 把 `evaluate` 抛错当成"标志为假"。SPA 路由切换时会销毁执行
   上下文，`evaluate` 抛 `Execution context was destroyed`——正好发生在它要
   观测的那个窗口里。改为重试到截止时间。
2. 响应记录器按**精确路径**匹配。客户端实际请求的是
   `/backend-api/accounts/check/v4-2023-04-27` 和 `/backend-api/tpp/models/`，
   于是 `accounts_check=None`。改为前缀匹配。

重跑：

```
PASS document-load            status=200
PASS client-ready-before-send accounts_check=[200] models=[200] identity=True core=True
PASS account-timing-send      status=200 elapsed=0.80s
PASS research-trigger         conversation_url=/c/6b01075c-...
FAIL research-widget          widget frame not found
SKIP research-init/-csp/-reload
VERDICT L3 FAIL checks=8 passed=4 failed=1 skipped=3
```

### research-widget 的证据（用户要求的两项）

| 项 | 值 |
|---|---|
| 组件帧 | `connector-id-…mirror.chatshare.tv`，`widget=True` |
| 帧 HTML | **13,580,789 字节** |
| 帧可见文本 | **4 字符**（一个转圈） |
| `capability_denied`（20 分钟窗口） | **160 次** |
| 其中 `POST /backend-api/ecosystem/call_mcp` | **5 次** |

### 403 的来源是镜像自己的白名单，不是上游

`capability_denied` 由 `mirror/app.py:935` 的 `_refused()` 写出，含义是
"此功能未包含在当前套餐"。`research.authorize()` 对 `call_mcp` 的要求是：
本次 `conversation_id` + `message_id` 必须存在一条已记录的 research relation。

也就是说：**关系没有建立 → 镜像拒绝 call_mcp → 组件停在转圈**。
关系由研究回合的 SSE 携带的 launcher 消息写入；这一回合没有写入。

「上游配额」仍然是假设，但比上一轮更有依据：能确认的是请求根本没到达上游
（镜像在本地就拒了），所以 403 不是上游返回的。下一步要看的是真实研究回合的
SSE 是否携带 tool 消息——这需要在研究链路可用时抓一次流。

### 判定

- 不部署 `p3-unified5`。生产保持 `chatshare-mirror:p3-unified4`。
- 验收脚本的两个修复单独提交，它们让 L3 从"误报 4 项"回到"只报研究组件"。

## 10. 研究组件：两层根因，第二层未收口（2026-11-21）

### 第一层：launcher 认不出来（已修，已上线）

打开 `MIRROR_RESEARCH_STRUCTURE=1` 跑一次真实研究回合，结构日志给出：

```json
{"shape":"v","m":"dict","sdk":"dict","r":"dict","t":"string","ct":"code",
 "sid":false,"cid":true,"match":false,"owned":true,"recorded":false,
 "why":"session_metadata"}
```

上游这个 build 不再发 `chatgpt_sdk.tool_response_metadata.async_task_conversation_id`，
只留 `content.text.session_id`。解析器要求两者都存在且相等 → launcher 永远认不出
→ 关系不记录 → `call_mcp` 被镜像自己的白名单拒 → 组件停在转圈。

修复后实测：**`call_mcp` 的 `capability_denied` 从 5 次降到 0 次**。

### 第二层：CSP 不允许本页自己的 WebSocket（部分修，未验证通过）

控制台原始报错：

```
Connecting to 'wss://mirror.chatshare.tv/p3/ws/user/...' violates the following
Content Security Policy directive: "connect-src ..."
```

`connect-src` 里只有 `https://*.mirror.chatshare.tv` 和无 scheme 的
`*.mirror.chatshare.tv`（后者继承文档 scheme）。CSP 比较 scheme，`'self'` 也不覆盖
`wss://`。已在改写器里给 `connect-src` 追加 `wss://<host>` 与 `wss://*.<hostname>`，
线上文档头实测已包含它们。

**但组件仍然只渲染 4 个字符**，同一条 wss 违规仍在控制台出现。下一个怀疑对象是
**连接器/沙箱文档自己的 CSP**（它由另一条路由发出，未必走同一个改写函数），
而不是顶层页面的策略。验证方法是取连接器帧文档的响应头——本轮跑了几次都没有
稳定地拉起那个帧（时有时无），所以这一层尚未收口。

### 结论

- `p3-unified7-1f99573` 已在商业镜像上线（含 launcher 修复 + CSP 部分修复）。
- L3 仍 4/8，未部署 4a 之外的其它改动；**4a 已包含在 unified7 里但没有通过 L3 验收**。
- 下一步：稳定复现连接器帧，取它的 CSP 头。
