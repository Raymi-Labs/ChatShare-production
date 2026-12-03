# History 429 amplification: evidence and operational bounds

The user approved cache fixes, foreground/recovery coordination and attribution,
without proxy changes. Production baseline is v3.4.15. This note is not a release
acceptance claim; the canonical release record owns deployment evidence.

## Evidence

The 48-hour telemetry analysis found 9,107 history 429s out of 9,213 observed
upstream 429s (98.85%). Background Gate calls previously lacked a trace context,
so these are observed requests, not a complete network census. Local 429 replies
must never be added to upstream 429 counts.

The follow-up 24-hour sample ending Unix 1792647416 groups failures with gaps of
at most 120 seconds. Pro: 1,206 failures / 101 clusters, largest 306 failures;
plus-06: 284 / 117; plus-07: 73 / 12; plus-08: 167 / 31. A cluster does not prove a
single upstream cause or uninterrupted failure. Pro had 304 failures among
1,425 reads with only 0–2 observed history requests in the preceding minute.
Thus neither a universal 3/min quota nor proxy causality is established.
Reproducible tests show five identical terminal messages-format reads resulted
in five upstream calls, and an unrelated conversation write evicted warm data.
Aggregate investigation files: work/429-cause-20261022 (ignored, no credentials).

## Fix and budget

Both observed history schemas qualify only for explicit, ordinary, completed
text. Known conversation mutations use a per-conversation epoch; unknown writes
retain account invalidation. Pending writes and detached streams suppress stale
cache use only for their known conversation. Unknown targets remain conservative.
Epoch metadata is bounded; compaction advances account epochs before dropping
per-conversation entries so old keys cannot become valid again.

One shared in-flight read per account covers foreground lists/details and
recovery, including maintenance/replacement Gates. Foreground waits use a FIFO
lock; background recovery defers when it is occupied or foreground is waiting.
Completion, errors and cancellation release the slot. Cache hits do not use it.
Retry-After cooldown belongs to the same account budget. Existing list 3/60s and
recovery 1/90s cadence remain local safeguards, not claimed upstream limits.
No guessed total requests/min cap is introduced: historical data is incomplete
and shows failures even at low observed rates. Chat, uploads and stop requests
remain outside the history read slot. Upstream quota failures can still occur.

The existing durable reporter now receives background task contexts. Its
upstream.request and health.skip events distinguish actual admission from
local background deferral; upstream.response detail identifies recovery reads.
Signed seat identity is attached before local boundary refusal. Logs contain
metadata only; existing ingestion event names preserve compatibility. Compare upstream responses, local replies and deferred work
separately, using account, trace, route and detail; do not treat every local
cooldown reply as another upstream attempt.

## Reusable pitfalls

- A cache schema allowlist must test each observed schema through the real
  handler, including unfinished/tool negatives; a helper-only test misses call
  site bypasses.
- Pool/account lifetime must own recovery budget. A temporary Gate or credential
  refresh must not reset cooldown or provide a second concurrent read slot.
- A write in flight can return an old terminal snapshot before its result stream
  starts; hold mutation protection through request/stream cleanup.
- Earlier 3/min synthetic upstream tests are regression models, not OpenAI quota
  documentation. Keep their assertions while avoiding causal overclaims.

## 附件历史的缓存缺口（2026-10-22 后续复现）

在活跃 Chrome 上传纯文本并正确得到校验词后，刷新出现历史冷却。真实成功历史包括 api_tool 的 spinner/context_stuff/text 和 assistant reasoning_recap，旧规则全部排除。只接纳有附件及 context_stuff、所有工具消息 finished_successfully、最终 assistant text/end_turn=true 且无 async_status 的已观测组合。保留未知工具、研究、非终态、所有权、变更 epoch、运行流与 15/60 秒时间边界。历史 spinner 的 metadata.status=running 不是任务状态，不能代替 message.status 和最终 tip 判断。不得把这一修复称为消除上游 429；未获取过的历史仍受上游可用性限制。回归：tests/test_attachment_history_cache.py。

实际 SPA 使用复数 conversations 的分页 messages 格式，包含已完成的隐藏 system 文本。v3.4.18 初次复验仍失败，进一步捕获结构后补齐此项；只有 system/text/finished_successfully 可放行，隐藏 assistant/tool 仍拒绝。单数接口成功不能替代 SPA 实际路径验收。

此外，POST conversation/init 读取模型/额度初始化，原未知写入规则却使全账号历史缓存失效。排除这一已知只读初始化；真实写入与未知 POST 继续失效。回归覆盖初始化后上游限流仍读到已完成附件历史。

实际页面启动另有 sentinel/chat-requirements prepare/finalize 和 ces/v1/rgstr POST，同样不是对话编辑。捕获到这三个精确路径后补入只读历史豁免及回归；不按宽前缀放行未知写入。v3.4.19 的刷新失败仍留档。

延迟执行的 ces/statsc/flush 也已观察并纳入回归。amphora/clear_settings_cache 当前本来即403，保持拒绝且不加无用豁免。镜像内测试必须挂载仓库 pytest.ini（asyncio_mode=auto），否则 async 用例会报执行环境错误；httpx 只安装到一次性验收容器，不修改发布镜像。
