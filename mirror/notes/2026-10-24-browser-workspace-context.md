# 公益首页进入后跳 AUTH：工作区提示与文档不一致

2026-10-24，生产 v3.4.31，用户原豆包浏览器真实复现：公益首页进入 Plus，
首页返回 200，随后进入 `/auth/login?next=%2F`。不是打开旧聊天链接。
同账号 Chrome 正常只能作对照，不能据此认定豆包不兼容。

## 已验证根因

- DevTools 保留网络记录：正常首页、一次被取消的首页刷新、AUTH 导航。
- 在原文档导航前断点停住，调用栈来自上游 `NeIL` 会话监听模块。
  它比较 `sessionCookieContext` 与浏览器 `_account`、
  `oai-client-session-epoch`；不一致即 `markBrowserChatGptSignedOut()`，
  然后刷新。并行请求发现本地登录态已空，又经 `eE/eA` 跳 AUTH。
- 脱敏检查：文档 `authStatus=logged_in`，替代 token 和 user 均存在，
  Statsig JSON 可解析；epoch Cookie 不存在，`_account` 存在且不匹配。
- 只同步原浏览器 `_account` 到文档工作区，保留匿名身份、席位、缓存、
  扩展及其他 Cookie，再点返回聊天，原豆包出现正常询问输入框。

没有证明残留 Cookie 最初来自哪个历史版本或扩展，不把扩展猜测写成根因。
旧 v3.4.25 仅修复 AUTH 死路，本次补它之前的误退出原因。

## 最小修复与边界

只在已授权公益 chat 的成功 HTML 响应中读取官方 `client-bootstrap`。
仅 `logged_in` 且上下文结构有效时，在上游 Set-Cookie 之后同步两个
工作区提示；空 epoch 定向过期，空 account 使用官方 `personal` 默认值。
不把浏览器提示作为账号分配或上游认证依据，不修改 ST、匿名身份、席位、
浏览器其他存储、官方 JS、退出接口或权限策略；不伪造登录状态。
无上下文、重复/非法 bootstrap、未登录响应保持原行为。

## 验证索引

RED commit：`5f271369`，7项中2失败、5通过，失败为旧工作区提示未同步。
定向 GREEN：认证上下文及既有 AUTH 安全回归10通过。
完整测试、CI、精确镜像、豆包及常用Chrome生产验收以
`docs/archive/root/RELEASE_PLAN.md` 本次记录为准；未部署前不称LIVE。
脱敏工作目录：`work/auth-root-20261024/`，不保存Cookie值或用户会话内容。

复用教训：排查首次进入AUTH不能只看服务器401。有效页面可在客户端
因工作区提示不一致先清空运行时身份；必须保留原浏览器、抓导航发起栈，
只记录存在性/相等性，并证明只改变该变量即可恢复。

生产 v3.4.32 已验证：原豆包与用户常用 Chrome 的真实回复及刷新重读通过；合成旧工作区提示在成功 HTML 返回时自动纠正，不再触发误退出。完整范围与发布身份见 RELEASE_PLAN 顶部。
