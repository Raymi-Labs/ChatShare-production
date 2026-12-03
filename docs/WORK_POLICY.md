# Work 执行边界

`gateway/work_policy.py` 为已取证的 HTTP 生成入口提供统一策略。`conversation_origin=tpp` 直接返回 403；客户端写 `chat` 或删除来源字段不能覆盖上游模型目录的 `is_work_mode_model=true`。模型必须在服务端读取的 `/backend-api/models` 中有明确布尔分类，未知或缺字段返回 `protocol_unsupported`，不替换模型或修改消息内容。含重复键的生成 JSON 被拒绝，避免本地与上游解析出不同分类。

当前接入 `/backend-api/conversation`、`/backend-api/f/conversation`、`/backend-api/f/conversation/prepare` 及对应 `backend-alt` 别名；旧 `NO_SENTINEL` 显式生成处理器也接入同一策略。分类在试用预留、sentinel 交换和生成写入前完成。已知属于其他用户的会话先返回 404，不读取上游目录或会话详情。prepare 不预留试用。

续聊必须携带 UUID 形状的会话 ID。服务端以本账号的代理、凭据和 workspace 读取上游详情，禁止重定向并绕过缓存，响应的 `conversation_id` 必须与请求相同。详情 `conversation_origin=tpp` 拒绝生成，即使客户端删除来源字段或改用 Chat 模型也无法继续 Work。明确 `null` 或 `chat` 的会话可以继续；缺字段、未知来源、读取失败或 ID 不符只拒绝新生成。单独读取历史不受此分类策略影响。尚未被镜像记录归属的 ID 沿用原有归属规则；此处不宣称补齐会话隔离。

已取证的转换入口 `/backend-api/tpp/work-handoff/convert` 及别名直接返回 403，出网与试用预留均为零。对应官方请求体包含 `conversion_kind`、`handoff_id`、`source_conversation_id`、`work_model_slug`。此限制只覆盖已知转换入口，不代表所有未来 Work 专用端点都已覆盖。

模型目录缓存按账号、上游地址和 workspace 隔离，键只保留摘要；60 秒后重新读取，最多 256 个作用域。缓存不认识的模型当次重新读目录，仍未知就拒绝该请求。目录失败不改变账号健康状态；默认或省略 model 以及未知别名均不猜测为 Chat。

## Celsius WebSocket

出站只接受官方客户端已经观察到的 JSON 数组：每项恰为整数 `id` 和 `command`。支持 `connect` 加嵌套 presence、`presence` 的 foreground/background、`subscribe` 的非空 topic_id 与可选标量 offset（字符串或整数），以及 `unsubscribe` 的 topic_id。空数组合法。额外字段、重复键、未知命令、二进制，以及混入不合格项的整批请求都不转发，并关闭连接，代码为 1008。

入站事件仍原样转发。此策略限制出站执行形状，不验证 topic 归属，也不构成全资源隔离；不能据此宣称共享账号 WS 消息已经按用户隔离。官方源码是协议形状依据，真实服务器接受和浏览器到上游的完整链路尚需另行验证，未执行真实 Work 请求。

## 验证与限制

`gateway/chat_ui_policy.py` 在新聊天和已有会话的真实 HTML 渲染中注入 Work 提示。仅匹配已观察到的同一 `radiogroup` 内、名称恰为 `Chat` 和 `Work` 的 `radio` 控件；普通包含 work 的文字和按钮不受影响。Window 捕获阶段阻止 Work 的指针/点击、Enter/Space 与方向键选择，动态挂载的控件沿事件委托处理。原聊天模式、输入内容和发送动作均不变；可访问的原生对话框提供“返回 Chat”，关闭后恢复 Chat 控件焦点。

注入位于上游应用脚本之前，重复处理不会重复安装。原 HTML 带 script nonce 时，注入的 script/style 复用并转义该 nonce；不放宽 CSP、不添加 unsafe-inline。实际页面没有 nonce 时不会虚构 CSP 授权。上游若更改模式选择器语义，需要重新取证和适配；UI 提示不替代服务端出网拒绝。

在仓库根目录使用项目虚拟环境重跑（均为隔离合成上游）：

```sh
PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -o addopts= -q \
  tests/acceptance/chatshare/test_tc_001_work.py \
  tests/acceptance/chatshare/test_tc_001_work_boundary.py \
  tests/acceptance/chatshare/test_tc_001_work_ui.py tests/test_chat_ui_policy.py \
  tests/test_work_policy.py tests/test_ws_relay.py
```

在隔离 worktree 可使用主仓库虚拟环境的绝对路径。测试检查 Work 拒绝前写入及试用预留为零、Chat 流完成、旧 Work 续聊无法伪装、归属检查早于详情查询、历史读取兼容，以及模型缓存和 WS 形状边界。

UI 验收调用本地 Chromium 检查真实渲染 HTML 的点击、Enter、Space、方向键、动态模式控件、会话页以及普通 Chat 对照，断言草稿可继续编辑且上游 Work 切换计数为零。浏览器依赖沿 `tests/acceptance/chatshare/work_ui_browser.cjs` 的 Playwright 查找规则。

本批仍只是 TC-001 的已取证子集：未取证的执行入口及真实上游完整浏览器验收仍待后续验证，不能标为完整 Work 零执行验收通过。

## 首屏模型准备

真实官网页面在 `/backend-api/models` 和 `/backend-api/conversation/init` 完成前就展示输入框。2026-09-18 镜像取证：约1.1秒可编辑，约4.8秒取得当前模型；提前发送保留旧默认 `gpt-5-3`，服务端正确返回422。输入框可见不等于模型已准备好。

UI 注入在首次模型目录与初始化响应成功解析、应用有机会完成渲染后才放行发送。此前点击、回车或表单提交只提示准备中，草稿可编辑；Shift+Enter、输入法组合键和其它控件不拦截。失败提示先复制草稿再刷新；就绪后由用户再次发送，不自动重放，不替换请求中的模型。后台 Work 分类、未知模型拒绝及试用结算保持不变。这是首屏就绪保护，不承诺初始化后的上游可用性。

复跑：`PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -o addopts= -q tests/test_chat_ui_readiness.py tests/test_chat_ui_policy.py tests/acceptance/chatshare/test_tc_001_work_ui.py`。本地 Chromium 覆盖提前点击/回车/submit、响应乱序、失败后恢复、草稿和非发送操作；真实官网初始化兼容性另外通过镜像浏览器验证。
