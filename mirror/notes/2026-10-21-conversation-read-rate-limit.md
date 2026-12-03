# 单对话读取429

主 Agent 在用户常用 Chrome 现场复现：已归属对话 `GET /backend-api/conversations/{id}` 返回429、Retry-After 14秒，席位探针204，重试按钮本身可点击；并非切档或按钮禁用。原先只有侧栏列表缓存，单对话重复请求仍直打上游。

修复仅覆盖 GET `backend-api/conversation/{id}` 与复数别名：
- 原身份、binding、资源归属校验后按pool/host/account/seat-binding/path/query加锁；等待后重新核验binding与归属。
- 仅显式终态的普通文本对话保留已屏蔽凭据、完成归属处理的真实200字节。15秒新鲜、429时最长60秒原龄副本；未知结构、tool/研究、非文本、非终态均不缓存，同账号活动本地生成流期间不使用或写入该副本。
- 429按账号保留Retry-After（含HTTP-date解析），冷却期间不再次访问上游。没有合格副本仍返回429，不制造空历史或成功。单对话受控429加 `x-chatshare-history-cooldown: 1`，前端可据此提示倒计时；不反射原上游错误正文。
- 任何通过授权的写请求使账号读取epoch递增；旧副本及在途旧读取不能成为写后可用缓存。不更改历史数据库、任务终态或归属规则。
- 共用现有64MiB/128项缓存预算；撤销身份永远不能从缓存获取历史。

验证 cwd `mirror-mvp`，解释器 `/Users/Zhuanz/chat-mirror/mirror-mvp/.venv/bin/python`：
- RED新增3测试：2 failed / 1 passed（重复加载与429未合并）。
- `PYTHONPATH=. python -m pytest -q tests/test_conversation_read_cache.py tests/test_history*.py tests/test_tab_binding.py tests/test_public_history_task_release.py`：91 passed /14.81s。
- 随后补活动流与终态判别负例，新文件10 passed；覆盖跨seat、binding撤销、复数路径、最后成功副本超龄、写后失效、冷429保持状态、14秒Retry-After标记。

边界：不绕过上游限流；冷对话需等待真实恢复。未将完整研究/工具响应缓存。多进程实例不会共享内存锁或冷却，本部署单镜像进程；若扩副本需重新评估共享协调。真实用户Chrome重试与历史读取由主Agent验收，本地合成上游不替代该证据。

命中率边界：所有已授权写请求（包括无关POST）都使该账号epoch失效，较保守；不同账号正在生成不阻止当前账号缓存。v3.4.11的恢复器有独立节流；v3.4.12起已共用前台账号冷却，见下文。首次429之前已在途的不同对话请求不会被取消。

整合全测发现19个已有literal路由回归：单层regex把 `conversation/init` 和 `conversation/id` 当内容，锁后重复归属检查错误403。修复为必须通过现有 `policy.seat_rule` / `seat_content_id` 语义解析，缓存层不得另造资源语义。原 `tests/test_seats.py` 断言全部保留；新增4个literal不入缓存回归。`tests/test_conversation_read_cache.py tests/test_seats.py` 共395 passed /8.46s。此类错误应先查policy已有literal契约，再加跨切面优化。

主线程整合：页面429提示读取受控header，显示Retry-After倒计时；不锁聊天、不自动重放、不自动刷新。成功读取后提示消除。Node行为回归RED1fail/2pass→3pass。
全镜像初轮19fail/1341pass发现缓存宽正则误将init/id字面路径当内容，复用policy.seat_content_id修正，原测试不删不改。最终1364passed/86.50s。
候选SHA b4699ad46921b589a38b70334fa21a0942b26e82，镜像sha256:9e74190453c32ce73e8f7bd3427adc660bc9878f52fe379a0bbc656e047f0ebe。常用Chrome候选真实短回复、刷新保留对话通过；借用账号已恢复原绑定，候选凭据移除。
## v3.4.11之后仍429：统一账号历史读取冷却

主Agent再次实测：遵循倒计时后上游仍429，列表与单对话、恢复器各自节流不能保护共同上游桶。新增 `history_cooldown.py`，在同账号正常Gate生命周期内保存唯一单调时钟截止；前台列表/单对话及conversation恢复读取的真实429均写入该截止。进入任何历史读取和即将真正发请求时重核共享截止；列表排队等待期间也重核。身份/归属检查仍在前，缓存合格副本不打上游则可读取。文件恢复、上传、生成不进入这个冷却。只共享时间元数据，不共享历史内容，不对item调用列表过滤器。

Retry-After delta/HTTP-date沿用原语义，无效时60秒；较短新429不能缩短已知更长截止，读取不延长截止。正常Gate可带私有截止属性，不额外持有敏感对象引用。凭据重建Gate、maintenance独立Gate、多进程不共享此状态，仍属明确边界。已经发出的请求不能撤回。

新增list429→item与恢复器、item429→list、恢复器429→前台、files不受影响：RED3failed。旧时间旅行测试同时推进新共享截止，保留原Retry-After与上游次数断言；旧人工删除cooldown测试同时清新截止，未放宽期望。

## 原Chrome恢复与侧栏重试补丁

v3.4.12完整镜像1368 passed /86.96s。独立候选真实历史读取通过，借用账号恢复绑定、候选凭据清除。生产镜像SHA9af77647b6434a9c0d04d826769bbcce7eff4239，镜像sha256:bf5896bd15504d58c3cb6fe6536547b97e6798111cb8c2dc6823101e480e8ad1。用户原Chrome、原身份、原对话已恢复真实附件答案及后续回复，再刷新仍存在；没有新建对话替代验收。`work/history-429-20261021/original-chrome-result.json`及截图记录。

截图复核发现侧栏仍报Unable to load history且Retry不可点。实测computed pointer-events:none/opacity:.45，DOM status.textContent是`Unable to load historyRetry`，已有精确豁免仅覆盖英文有空格情形（中文两种均覆盖）。补丁只加英文无空格精确匹配，仍要求nav内、单button、status、aria-busy=false，不全局放开Retry，更不开放Work。现有真实guard JS回归新增无空格fixture：RED1failed → 52 focused passed。v3.4.13仅此行为差异；最终生产结果见下文。

明确边界：上游429仍可能出现，本修复不突破限制。此证据证明原对话恢复与刷新，不证明先前附件回复的首次实时显示异常已经解决。

## v3.4.13生产结论与未完成项

- 已推送tag `v3.4.13`，SHA `ab7f3cc2bde1db859368c2aab61eb514d4f3d181`，运行镜像 `sha256:aefdd77dcfe033b9680ad05cdb9dbae68bc335b0a83aa7094feea482515fd6f9`。完整测试1368 passed /86.38s。候选真实HTTPS返回脚本与构建一致；无账号Chrome隔离fixture鼠标点Retry成功，Projects保持禁用；fixture标签已关闭。
- 正式服务原Chrome原对话：薄荷山川、实时续聊通过仍显示，刷新与重新导航都保留。侧栏Retry computed pointer-events=auto、opacity=1；已验证真实trusted点击，未被preventDefault。登录态probe仅输出布尔：user/id存在、未过期。没有清Cookie、换身份或删除历史。
- **仍未完成：侧栏列表依然Unable to load history。** 清空resource timing观测缓存后，真实Retry点击不发列表网络请求；React onClick存在但内部前置条件/查询状态未定位。不是已证明的服务器429，不得再仅归咎上游限流或声称整页全部正常。后续应定位上游前端重试handler门槛，不放宽身份隔离，不用直接API成功替代真实点击验收。
- 生产mirror running/restarts0；site/worker未替换，数据库quick_check ok/FK0。回退preview指向v3.4.12并保留现有21条运行任务，未执行回退。没有新建或释放用户席位。
- 证据：ignored `work/history-429-20261021/`中的mirror-retry-final.log、build-retry-final.log、production-retry-deploy.log、production-retry-health.log、rollback-retry-preview.log、original-chrome-final.json、original-final.png。原截图含侧栏失败，保留，不标全页面PASS。

## 最后复验：恢复不稳定，不能标整项通过

继续诊断时观察到`InvalidStateError`且顶部席位失效提示；此时fetch被tab-binding正确阻止，先前“点击无请求”不能直接归为上游React问题。通过真实首页重新进入原Pro（同浏览器身份，原对话URL）恢复授权；没有清Cookie或改变历史归属。随后原对话再次真实429；Try again产生新的网络请求，返回429并更新约45秒倒计时，遵循下一窗口再试仍429。

最终结论：v3.4.13已部署、保护与按钮补丁已验证，但原Pro历史读取恢复**不稳定，整项未通过**。先前成功与刷新截图只是当时成功，不能覆盖最后失败。持续上游限流的来源/账号总请求预算仍需进一步定位；不以重复重跑、改变身份、清除真实任务、放宽隔离或伪造成功规避。原Chrome标签保留现场。
