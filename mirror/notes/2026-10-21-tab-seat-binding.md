# 多标签切档保护

每份公益镜像 HTML 在上游脚本之前注入不可授权的 HMAC 席位摘要，绑定 account、seat 和 binding（不含每次进入重新签发的 grant），不包含 Cookie 或原始身份。fetch/XHR 仅同源请求附带摘要。服务端在上游 worker 初始化、任务登记和读取缓存之前核对；不匹配返回带可识别标头的 409。公益写请求、浏览器 fetch 读取及状态探针缺少摘要也拒绝。身份认证、资源归属和 CSRF 的既有规则不变；摘要不能代替凭据。此标头加入 REQUEST_DROP，不转发上游。

新标签通知其他标签做服务端核验；focus、pageshow、可见标签每 15 秒也核验。失配后横幅解释恢复方式，阻止后续 fetch/XHR、submit 和交互按钮；不自动刷新、不重放、不释放原席位、不取消已发送请求。草稿 DOM 留在原页，用户应先复制草稿，再回公益首页选原档重新进入。任务已经在服务器启动时继续运行，切档后的新轮询停止，终态由服务器跟踪/恢复；重新进入原档可继续查看。

原生图片与文件读取仍依赖原有资源归属检查，不把任何绑定附到外域或 sandbox。用户主动整页刷新会重新以当前 Cookie 加载，是明确重新进入当前席位，不提供每标签独立账户路由。新标签页面尚未加载时，旧页仍由服务器摘要校验拦住新请求。部署前已经加载且没有注入脚本的旧文档，其写请求会 409；旧脚本无法被后台即时替换，必须刷新一次才显示新横幅。

## 验证

- RED：`python -m pytest tests/test_tab_binding.py -q`，新模块不存在导致 2 failed。
- GREEN：公益相关与新服务端测试 70 passed；新增探针、缺认证、HTML顺序和标头剥离测试 4 passed。
- Node browser API doubles：验证 Request/body/自定义标头保留、外域不附标头、XHR、409横幅与阻止后续请求、已发送请求不取消。不是浏览器最终验收。
- 既有三个公益测试文件仅为真实写请求新增显式摘要，未删断言。

## 主线程最终 Chrome 验收

1. 用户常用 Chrome 同一现有身份：标签 A 进入 Plus，留下可辨认草稿，并开始真实回复。
2. 标签 B 经公益首页进入 Pro；A 应显示切档横幅，已开始流不被此脚本取消；尝试 A 新发/上传应被阻止，日志不产生新上游任务。
3. B 真实回复和文件上传正常；A 草稿保留，可复制后重新从首页选择 Plus，新页面恢复 Plus 历史。
4. 验证 Free/Plus 同样切换，两个同档标签不误阻止；刷新、后退缓存恢复及网络暂断不自动清草稿、不重发。
5. 以现有故障身份测试，保留用户原始 Chrome 和已有标签。不要以新匿名浏览器替代。

WebSocket 同源新连接以本地查询字段携带摘要，服务器握手前校验并剥离该字段后连接上游；既有连接不受切档影响。

全镜像suite尝试：运行到 `test_final_responses.py::test_declared_object_sse_delivers_before_completion` 时 CPU 忙循环、超过两分钟未进展，SIGINT使该测试失败后继续，随后终止整个进程，确认无残留。未记全suite PASS；该测试没有开启公益模式，需要主线程在统一测试环境核查原有ASGI receive循环兼容性。局部相关173项通过，新增WebSocket负例单独5项通过。

候选 Chrome 发现同档同席位重复进入时 grant 会变化，原摘要误将它视为切档。修复为仅绑定稳定 account/seat/binding；Cookie grant 仍由原授权链路实时校验。新增同席位不同 grant 摘要相等、不同账号/席位/绑定/owner 不等回归，RED 1 failed / 4 passed 后修复。

## 2026-10-21 用户截图中的 `seat_changed` 排查补丁

已用真实 ASGI 路由 + 合成上游复现：部署前旧文档缺少 `x-chatshare-binding`，写请求及 fetch 读取会被误分类为 `seat_changed`。这只能证明分类缺陷，不能仅凭截图证明该用户确实属于缺标头分支。原日志把这两种情况写成同一 reason，无法追溯区分。

- 缺摘要继续 fail closed，409 `document_upgrade_required`，明确先复制草稿再刷新当前页、不要重发任务；日志 `document_binding_missing`。不附 `x-chatshare-seat-changed`。
- 真正摘要失配保持 409 `seat_changed` / `document_binding_changed`，在 hydrate、上游调用及任务登记前拒绝。
- 前端仅根据受控响应标记判断原因；授权 401 `x-chatshare-denied` 提示授权失效，不谎报跨页切档或上游登出。503/无标记401不锁页。
- 同席位 grant 重签后仍可用原文档摘要核验。无过期计时参与摘要；签名密钥来自持久 carpool_key。未更改密钥、席位有效期或任务恢复逻辑。线上是否密钥变更需另以配置身份核验，不能由本地测试推定。
- 旧文档未曾注入适配脚本时无法由服务端补装横幅：会在上游原错误面板看到明确升级提示，用户保留草稿后刷新一次。不能通过放行缺摘要写请求来消除错误，否则破坏跨标签身份隔离。

验证：`PYTHONPATH=. /Users/Zhuanz/chat-mirror/mirror-mvp/.venv/bin/python -m pytest -q tests/test_tab_binding.py tests/test_tab_binding_script.py tests/test_public_benefit_mode.py tests/test_public_recovery_throttle.py tests/test_public_research_cancel.py tests/test_public_upload_recovery.py`，45 passed。升级分类先 RED 1 failed/6 passed，修复 GREEN。初始新测试漏初始化 lease ledger，单独修正fixture后再记录 RED；不属于产品失败。Node API doubles 只验证适配逻辑，不替代用户常用 Chrome 的最终验收。该补丁不取消已有流、不删历史、不释放任务、不重放请求；未覆盖真实43分钟上游任务，需主 Agent 验收现有任务轮询/恢复。
