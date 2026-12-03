# Feature Map

用户视角的验收规格。每一行是一条可执行的检查路径。

`cs check` 和 `cs_check.py` 按本文件执行；新功能上线前必须在此补对应行；行被删除视为功能下线。

---

<!-- release_swap.py cs_check 字段示例（staging 验收）：
  "cs_check": {"cmd": ["python3", "tools/cs_check.py", "--env", "staging"], "timeout": 120}
-->

## 商业站（chatshare.tv）

| ID  | 路径描述             | HTTP 方法 + URL                              | 期望状态码 | 期望响应字段                              |
|-----|---------------------|----------------------------------------------|-----------|------------------------------------------|
| C1  | 打开首页             | GET `/`                                      | 200       | `Content-Type: text/html`                |
| C2  | 注册页面             | GET `/register`                              | 200       | `Content-Type: text/html`                |
| C3  | 登录页面             | GET `/login`                                 | 200       | `Content-Type: text/html`                |
| C4  | 提交登录             | POST `/login`                                | 200/303   | session cookie 存在 或 Location 头        |
| C5  | 商品页               | GET `/store`                                 | 200       | `Content-Type: text/html`                |
| C6  | 创建订单             | POST `/orders`                               | 200/303/405 | —                                       |
| C7  | 状态页               | GET `/status`                                | 200       | `Content-Type: text/html`                |
| C8  | 用户仪表盘           | GET `/dashboard`                             | 200/303   | —                                        |
| C9  | 进入镜像并发消息     | GET `/backend-api/models`（via mirror）      | 非 5xx    | —                                        |
| C10 | 退出登录             | POST `/logout`                               | 200/303   | —                                        |
| C11 | 管理后台             | GET `/admin`                                 | 200/303   | —                                        |
| C12 | 管理员健康查询       | GET `/admin/health`                          | 200/303/401 | —                                      |
| C13 | 号池导入             | POST `/admin/imports`                        | 200/400/401/403/404 | —                               |
| C14 | 发送验证码（旧站）   | POST `/api/auth/code`                        | 200/400/403 | —                                      |
| C15 | 邮箱登录（旧站）     | POST `/api/auth/login`                       | 200/400/401 | —                                      |
| C16 | 退出登录（旧站）     | POST `/api/auth/logout`                      | 200/204   | —                                        |
| C17 | 商品列表（旧站）     | GET `/api/products`                          | 200       | —                                        |
| C18 | 创建/查询订单（旧站）| GET/POST `/api/orders`                       | 200/400/401 | —                                      |
| C19 | 权益列表（旧站）     | GET `/api/entitlements`                      | 200/401   | —                                        |
| C20 | 获取镜像入口（旧站） | GET `/api/entitlements/{eid}/entry`          | 200/401   | —                                        |

## 公益站（public.chatshare.tv）

| ID  | 路径描述             | HTTP 方法 + URL                              | 期望状态码 | 期望响应字段                              |
|-----|---------------------|----------------------------------------------|-----------|------------------------------------------|
| P1  | 首页目录展示         | GET `/`                                      | 200       | `Content-Type: text/html`，含账号行       |
| P2  | 登录跳转（需有账号） | GET `/login` 或 `/enter/account/{n}`（未登录）| 302/303   | `Location` 含登录 URL                    |
| P3  | 进入账号席位         | POST `/enter/account/{n}`                    | 303       | `Location` 含 mirror 入口                |
| P4  | 容量查询             | GET `/capacity`                              | 200       | `plus.total`                             |
| P5  | 时间额度展示         | GET `/lease/{lease_id}/status`               | 200       | `expires_at` 或 `remaining_seconds`      |
| P6  | 额度耗尽提示         | GET `/lease/{lease_id}/status`（已超时）      | 200       | `state == "expired"` 或 `"quota_exceeded"` |
| P7  | 释放席位             | POST `/release/{lease_id}`                   | 303       | `Location` 含公益站首页                  |
| P8  | 公益站健康检查       | GET `/healthz`                               | 200       | `status == "ok"`                         |

## Mirror（mirror.chatshare.tv）

| ID  | 路径描述             | HTTP 方法 + URL                              | 期望状态码 | 期望响应字段                              |
|-----|---------------------|----------------------------------------------|-----------|------------------------------------------|
| M1  | tab-binding 心跳     | GET `/__chatshare/tab-binding`               | 204       | —                                        |
| M2  | 转发聊天请求         | GET `/backend-api/models`                    | 非 5xx    | —                                        |
| M3  | Mirror 健康检查      | GET `/__chatshare/health`                    | 200       | —                                        |

## 通用路径

| ID  | 路径描述             | HTTP 方法 + URL                              | 期望状态码 | 期望响应字段                              |
|-----|---------------------|----------------------------------------------|-----------|------------------------------------------|
| G1  | 会话隔离验证         | 两席位分别 GET `/backend-api/conversations`   | 200       | 两响应 `items` 互不重叠                   |
