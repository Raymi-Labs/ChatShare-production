# Work 面开放 Stage A：切换器可用、强制聊天表面撤销

**状态：implemented（本地完整回归通过；生产部署与浏览器验收见 RELEASE_PLAN 本轮记录）。**

## 翻转的决策

2026-10-20 的 `2026-10-20-work-switcher.md` 与 `DEPLOY.md` 决定：Work 不可用时，
把整个模式切换器关掉（`Scope(..., allow=(), closes_itself=True)`），并在每个文档上
强制 `oai-chat-surface-mode=chat`。

Stage A 要求**两个面都可达**，这两条都必须翻转：

1. **不能整个关掉切换器。** 关闭后只剩一个可点位置，等于只能停在聊天——而需求是
   聊天和工作都能选。
2. **不能在每个文档上强制 `chat`。** 应用在乘客切换时自己写这个 cookie，启动时读、
   读完清掉；服务端每次覆盖成 `chat` 会让 `工作` 永远活不过一次刷新。

## 实测（沿用 Phase 0，不重测）

- 容器 `[757, 8, 216, 36]`，`role=radiogroup`/`role=group`，`tabindex=0`，
  `cursor:pointer`，`touch-pan-y`；聊天 radio 只占左半边 `[757, 8, 108, 36]`。
  点聊天正中心测到 `聊天=false 工作=true`，cookie 翻成 `work`。
- 两种构建：`aria-label=选择聊天界面` + 子 `role=radio`；`aria-label=撰写器模式`
  + 子 `aria-pressed`；英文 `Composer mode`。
- Work 与聊天同一条发送路径（`/backend-api/f/conversation/prepare` +
  `/backend-api/f/conversation`），模型 `gpt-6.2-sol-wm`，
  `conversation_origin=tpp`，`local_function_names=["local.continue_in_work"]`。
- 默认就是聊天：只有 cookie 值为 `work` 时 Work 才启动。

## 实现

`policy.ModeSwitch`（不是 `Scope`）：

- 容器 `pointer-events: none`：它的 padding/gap 不再是点击目标。
- 子控件 `pointer-events: auto`：`pointer-events` 会继承，必须显式写回；
  聊天和工作都可点，且不变灰。
- `guard.py` 在 window 捕获阶段吃掉容器内的 `pointerdown`/`mousedown`——那是把点击
  导去工作的拖拽手势；普通 `click` 是另一个事件，仍然到达 radio。
  容器自身 padding 的 `click` 也拒绝。
- 三个 `aria-label` 都命名，覆盖两种构建加英文。

`app.py` 不再发 `oai-chat-surface-mode`。Work 页面路由加入 `_PAGE_ROUTES`，
`work` 加入 `_OFFERED_ROUTES`（loader data 一并开放）。

Wall：新增 `backend-api/files/library[/…]`（挂载文件）与 `backend-api/automations[/…]`
读取；四条低风险 POST 读取（`tpp/default-tab-recommendation`、
`wham/onboarding/web/tiles`、`settings/announcement_viewed`、
`amphora/clear_settings_cache`）。它们同时加入 `readonly_init`，因为它们是"只读语义"，
不应让一次已完成的歷史读失效。

席位：挂载文件库仍按内容 id `library` 经 `authorize_resources` 判给号主席位
（**没有**把 `library` 加进 `SeatScoped.literals`）；其余账号级集合用
`SeatScoped(mode="owner")`，非号主席位拿到空集合或 403。`exclusive_restricted`
移除 `work` 段并精确放行四条 POST 读取；Codex 仍全部关闭。

## 测试

- `test_guard.py`：两种构建的容器/子控件规则、pointerdown 手势拦截、click 放行。
- `test_policy.py` / `test_commercial_policy.py`：新路由所有者放行、其他席位 403 或空集合。
- `test_exclusive_webchat.py`：`/work` 页面可达，`backend-api/work/**`、Codex 仍不可达。
- `test_proxy.py`：镜像不再发任何表面 cookie。
- 完整 mirror 套件见本轮发布记录。

## 生产验收（2026-11-22）

运行镜像 `chatshare-mirror:work-stage-a-e4ddc6ae`，
revision `e4ddc6ae16d11f6d147bc7ca6f173ef47f0f1a8f`，
digest `sha256:1a99c417119c6dd31890d17dac5dd8cc644f7a85b71eb24c5ffa88931a58c6ae`。
仅替换 `commercial-production-mirror`；site/control/observer/公益镜像未动。
回退容器 `commercial-production-mirror-before-work-stage-a-e4ddc6ae`
（原镜像 `chatshare-mirror:p0-files-aded8903`，digest
`sha256:be06f93ab7df1011f6fba80f6cd26c662f03afdaa1af34d4b0e9af102597d1a0`）。

隔离浏览器（临时商业席位 `pb-84`，1 小时租约，验收后已 revoke，
账号当前 0 个 active 商业租约）：

1. Work 页正常启动；切换器容器 `pointer-events:none`，聊天/工作两个子控件
   `pointer-events:auto`、opacity 1；Work UI 标记（"我们要做什么？"、GPT-6.2 Sol、
   推理档位、打开桌面应用）出现。
2. 点聊天：`aria-pressed` 在聊天上，URL 留在 `/`。
3. 点工作：`aria-pressed` 在工作上，Work 面保持；发送 payload 为
   `model=gpt-6.2-sol-wm`、`conversation_origin=tpp`、
   `local_function_names=["local.continue_in_work"]`，响应 **200**，回复 ok。
4. 切回聊天再发一条：响应 **200**，模型 `gpt-6`。

路由（商业 `shared_5` 席位 `pb-84`）：四条低风险 POST 读取全部非 403
（200/200/422/200，422 来自上游 body 校验）；`automations` 200（非号主席位
拿到空集合）；`files/library/mounted/capabilities` 对非号主席位 403——
`authorize_resources` 按内容 id `library` 判归属，号主席位放行的行为由
`test_work_account_level_routes_are_owned_by_the_owner_seat` 钉住。

## 未验证/边界

- 测试账号是 `shared_5`（control 对 inventory 号的默认策略），不是独享号。
  `/work` 页面、切换器与发送链路已按共享席位验收；`files/library` 与
  `automations` 的"号主席位 200"只在单元/ASGI 层验证，因为共享席位不是
  `seats.OWNER`，生产上按设计 403/空集合。
- 上游若把默认表面改成 Work，需要按上面第二条的说明"只对没有 cookie 的文档设一次
  chat"，而不是恢复每个文档强制。
