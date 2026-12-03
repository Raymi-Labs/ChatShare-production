# 同一会话三条消息的验证

## 本地回归

在本次 worktree 内分别运行两个项目的完整测试。已有 venv 可以通过绝对路径复用，
导入的业务代码由当前目录确定：

```sh
cd /Users/Zhuanz/chat-mirror/.claude/worktrees/codex-bugfix/mirror-mvp
/Users/Zhuanz/chat-mirror/mirror-mvp/.venv/bin/python -m pytest -q
cd ../carpool
/Users/Zhuanz/chat-mirror/carpool/.venv/bin/python -m pytest -q
```

`test_consecutive_turns.py` 通过真实 socket 验证首次归属登记、后续两次发送、SSE
完成及跨席位拒绝；`test_identity_runtime.py` 实际执行注入的 JS。假上游不实现
Sentinel 或 Cloudflare，测试通过不代表真实账号发送可用。

## 公网真机

由主协调者部署待验收提交后，在已经开放 CDP 的有头 Chrome 上运行。测试会创建
独立后台浏览器上下文，使用指定文件里的现成测试会话，从公网业务站的指定权益卡
进入聊天，结束后关闭自己的上下文。不会导航或关闭既有标签，不创建登录会话，
不修改账号/出口，不重试生成请求。运行前确认同一测试账号没有其他人在做发送实验。

```sh
cd /Users/Zhuanz/chat-mirror/.claude/worktrees/codex-bugfix
CHAT_VERIFY_SID_FILE=/tmp/walks/me.sid CHAT_VERIFY_TIER=pro \
  BU_CDP_URL=http://127.0.0.1:9222 BH_TAB_MARKER=0 BH_RECORD=0 \
  browser-use < carpool/tools/verify_chat_turns.py
```

Plus 对照用 `CHAT_VERIFY_TIER=plus`。间隔对照用 `CHAT_VERIFY_GAP=25`（允许
0–60 秒）；若未完成首条，结果不能用来判断第二条是否受间隔影响。默认结果文件是
`work/consecutive-chat/public.json`，可用 `CHAT_VERIFY_OUTPUT` 指定路径。

脚本失败返回非零状态。通过要求：

- 同页依次输入固定提示，助手正文分别严格等于 `pong`、`two`、`three`。
- 每条结束后停止按钮不可见，页面没有指定的中英文错误提示。
- 浏览器实际发出三次 POST；三条都收到流完成标志，第二、三次请求体的
  `conversation_id` 等于第一条流返回的 ID。ID 只在内存比较，不写入报告。
- 输出中 `passed=true`、`post_count=3`、`same_conversation=true`、
  `completed_streams=3`、`send_statuses=[200,200,200]`、`task_tab_closed=true`。

Chrome 可能在收到完成事件后取消读取，产生 `net::ERR_ABORTED`。只有在已经观察到
完整结束标志且页面回复/按钮均正确时才接受这种情况；200 响应头本身不能通过。

还须读取结果时间窗内的生产镜像及跳板日志，确认目标账号和出口、发送完成记录及
`POST /backend-api/f/conversation` 无上游 403。**浏览器通过不会自动证明日志验收。**

```sh
python3 carpool/tools/verify_chat_logs.py \
  work/consecutive-chat/public.json work/consecutive-chat/production-logs.json
```

该工具只执行 SSH 读日志，输出状态计数，不打印原始日志。结束时间增加 2 秒，
容纳最后一条流的清理日志；每层都应有 `three_sends_observed=true` 和
`no_send_403_observed=true`。不满足时不能把缺失日志当作没有错误。

镜像 Gate 日志当前不带账号关联字段，多账号并发时不能把整个时间窗的总数当成单账号
证据。日志只输出路径类别、状态和固定拒绝分类，不转储完整请求、Cookie、票据或
响应正文。新版拒绝日志扫描正文前 64 KB，并给出 `scan_truncated`；`marks=()`
表示没有识别出已知文本，不能据此认定不存在挑战。

若入口已返回挑战页或测试会话失效，记录环境失败，先由主协调者恢复可用的指定
测试车位，再重跑同一个检查。不要用自动换出口、重发生成或放开乘客 WS 来掩盖失败。
