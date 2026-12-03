# Feature Map

Feature map for the two ChatShare sites. Each row is one user-visible capability; a change to that capability must produce evidence for every check listed.

Format: **Path to reach** → **What normal looks like** (server-side check, page check)

---

## 商业站 chatshare.tv

### 身份

| 功能 | 路径 | 正常判据 |
|---|---|---|
| 注册 | `/register` → POST `/api/auth/register` | 200，邮箱已存在返回 409 而不是 500，收到验证码邮件 |
| 验证码登录 | `/login` → POST `/api/auth/code` → POST `/api/auth/login` | session cookie 设上，`GET /api/session` 返回当前用户 |
| 密码登录 | `/login` → POST `/api/auth/login` | 同上 |
| 找回密码 | `/recover` → POST `/api/auth/reset` | 200，收到重置邮件 |
| 退出 | POST `/api/auth/logout` | session cookie 清掉，`GET /api/session` 返回 401 |

### 购买与支付

| 功能 | 路径 | 正常判据 |
|---|---|---|
| 查看套餐 | `/plans` → `GET /api/products` | 返回 ≥1 个商品，价格单位是分，整数 |
| 创建订单 | POST `/api/orders` | 返回 order_id，状态 `pending_payment` |
| 发起支付 | 跳转易支付页面 | 能跳回 `/pay/epay/return` |
| 支付回调 | POST epay callback | 权益创建，`GET /api/entitlements` 包含新建的 eid |
| 查单 | POST `/api/orders/{oid}/check-payment` | 若已付款，状态变 `paid` 或 `active` |
| 取消未付订单 | POST `/api/orders/{oid}/cancel` | 状态变 `cancelled`，库存释放 |

### 权益与进入

| 功能 | 路径 | 正常判据 |
|---|---|---|
| Dashboard | `/app` → `GET /api/entitlements` | 显示当前有效权益列表 |
| 进入聊天 | POST `/api/entitlements/{eid}/entry` → POST `/enter/{eid}` | 302 跳转到镜像，Cookie 带签名 ticket |
| 有效期显示 | Dashboard | 到期时间正确，续期按钮在有效期内显示 |
| 续期入口 | Dashboard → `/checkout` | 相同档位、相同共享方案，不自动换车 |
| 保留期 | 到期后 | 聊天进入被拒，Dashboard 仍显示该权益 |

### 福利与邀请

| 功能 | 路径 | 正常判据 |
|---|---|---|
| 活动码 | `/register` 或 `/profile` 填写 | 领取后 `GET /api/campaign` 返回奖励 |
| 邀请好友 | `/rewards` → 复制链接 | 好友注册后，邀请人和被邀人各自得到对应时长 |
| 签到 | `/rewards` → POST `/api/rewards/{rid}/claim` | 200，累计天数 +1 |

### 公益入口

| 功能 | 路径 | 正常判据 |
|---|---|---|
| 进入公益 | 首页或 Dashboard 公益入口 | 302 跳转到 `public.chatshare.tv` |

---

## 公益站 public.chatshare.tv

> **设计定位**：公益站是付费商业站的试用漏斗，不是独立产品。核心差异：所有用户共享同一个号上的所有对话和资源，没有隔离。这既是功能差异，也是转化机制——用户体验到共享的局限性后，自然有付费动机。

### 准入

| 功能 | 路径 | 正常判据 |
|---|---|---|
| 进入公益站 | 商业站首页或 Dashboard 的公益入口 | 302 跳转到 `public.chatshare.tv`；未登录时重定向到商业站登录页，不显示目录 |
| 裸访问拦截 | 直接访问 `public.chatshare.tv` | 未登录跳到商业站登录，登录后跳回公益站目录 |

### 席位目录

| 功能 | 路径 | 正常判据 |
|---|---|---|
| 目录页 | `GET /` | 显示当前公益号（目前 1 个 Plus 号）的 6 个席位，每个席位显示空闲或占用中 |
| 进入席位 | 点击空闲席位 | 302 跳转到镜像；6 个席位全满时返回 429 并提示稍后重试；lease 建立，计时开始 |
| 占用状态 | 目录刷新 | 有人在用的席位显示"占用中"；用户不关心是谁占用的，只关心有没有空位 |

### 共享对话

| 功能 | 路径 | 正常判据 |
|---|---|---|
| 进入后看到共享历史 | 进入席位后 | 看到这个号上所有用户的全部对话记录，不隔离；这是设计，不是 bug |
| 接着别人的对话继续 | 在历史记录里选一条继续 | 能发消息，回复正常出现，其他在线用户同样可见 |
| 上传和下载资源 | 在聊天里操作文件 | 能上传文件，能下载生成的文件；其他用户同样可以访问这些文件 |

### 时间额度

| 功能 | 路径 | 正常判据 |
|---|---|---|
| 单次限时 | 进入席位后计时 | 15 分钟；倒计时与服务端 lease 到期时间一致 |
| 7 天累计上限 | 累计计时 | 单个账号 7 天内累计不超过 150 分钟；超出后进入只读状态，不能进入新席位 |
| 主动离开 | 点击"离开"或 POST `/release/{lease_id}` | 停止计时，当次已用时间计入累计；席位释放，其他用户可进入 |
| 时间用完（单次或累计） | lease 超时或累计达上限 | 镜像停止接受新发消息（非 5xx，不白屏）；用户仍可浏览和下载共享历史 |
| 只读状态 | 时间用完后 | 能看所有历史，能下载文件，不能发新消息；退出后席位释放 |

### 转化引导

| 功能 | 路径 | 正常判据 |
|---|---|---|
| 时间用完时引导付费 | 超限提示页 | 显示剩余累计时间（或已用完），提供直接跳转商业站购买的链接 |
| 累计将尽时提示 | 距上限 ≤ 30 分钟 | 页面提示"本周剩余 X 分钟"，提供购买入口 |

---

## 通用验收约束（两站共用）

1. **正常 = 有页面内容 + 没有 5xx + 功能可操作**，不以 HTTP 200 或骨架屏代替。
2. **浏览器路径**：每项最终要在真实浏览器里走一遍，不以 API 通过代替。
3. **新旧版本对照**：发版后用 `tools/cs` 对比关键响应，不能让已有功能悄悄退化。
4. **时间类测试**不用真实等待；用数据库直接设截止时间验证到期行为。
5. **付款相关**只在验收站测，不用真实金额；只用零元权益或 mock callback。
6. **凭据不打印**，不进 Git，不进日志。

---

*2026-11-26 由 Step 2 生成，停点 2 需要你审：每个功能的「正常判据」写得对不对是产品判断。*
