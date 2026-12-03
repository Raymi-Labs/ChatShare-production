# V3-2 传输侧调研（2026-10-11）

这份只记**数据侧**的实测结果（我做的）；UI 交互面的逐项清单在
`notes/v3-2-interactions.md`（另一个调研在写）。所有结论都标了是"实测"还是"待确认"。

## 一、结论先说：UI 层可以由**数据**驱动，不必往 HTML 里注入

前端不是把每个功能写死的。它从上游拿两份列表，UI 按列表渲染：

| 来源 | 字段 | 决定什么 |
| --- | --- | --- |
| `GET /backend-api/models` | 每个模型的 `enabled_tools` | 该模型下"+"菜单里有哪些工具（实测：31 KB，13 个模型，每个都带 `enabled_tools`） |
| 同上 | 模型本身在不在这个列表里 | 模型选择器里有哪些模型 |
| `GET /backend-api/accounts/check/v4-2023-04-27` | `entitlement` | 订阅状态（**这个号没有 `features` 表**，实测 `features: 0 项`） |

也就是说：**把 `/backend-api/models` 里不允许的模型和工具删掉，前端自己就不会显示它们**——
不用注入 `<style>`/`<script>`，不用按 class 名去遮 DOM。

### 证据（静态，来自 bundle）

`conversation-small-*.js`（5.4 MB）里，工具列表是这样构造的：

```js
function vw(e){ return [`tools`,`tools2`,`search`,
  e?.noCanvas ? null : `canvas`,
  Md() ? `image_gen_tool_enabled` : `dalle_3`,
  Fe()?.hasPaidFeatures() ? `app_pairing` : null].filter(x => x != null) }
```

另一处把服务端字段直接映射进模型对象：

```js
function f$e(e){ return { id:e.slug, maxTokens:e.max_tokens, title:e.title,
  tags:e.tags, enabledTools: `enabled_tools` in e ? e.enabled_tools : void 0,
  product_features: e.product_features ?? {}, ... } }
```

所以 `enabled_tools` 是服务端说了算的字段（有就用，没有才用本地默认），
而菜单是它的消费者。**这意味着它是可用的闸门。**

### 实测到的模型表（Free 号，13 个）

`gpt-5-5` / `gpt-5-6` / `gpt-5-3-mini` / `gpt-5-5-mini` / `gpt-5-6-mini` /
`gpt-5-6-t-mini` / `gpt-5-6-t-mini-mini` / **`research`**（Deep Research）/
`gpt-6` / `gpt-6-t-mini` / `gpt-6-mini` / `gpt-6-t-mini-mini` / `auto`

统一的 `enabled_tools`：`['canvas','image_gen_tool_enabled','search','tools','tools2']`

**待确认（要浏览器验证）**：点"+"菜单里的「深度研究」是不是等价于切到模型 slug
`research`。如果是，那么**模型列表就是把深度研究关掉的地方**，不需要单独一条规则。

## 二、UI 层不是墙，传输层才是

上面那份列表只改*显示*。上游本身仍然接受请求，所以：

- 数据驱动的列表 = **礼貌层**（用户不会撞墙、不会看到能点但点不通的按钮）
- **传输层白名单 = 唯一的墙**（默认拒绝，白名单外回 403）

而传输层之所以真能当墙，是因为 V3-1 回退时**保住了真 token 不下发**：
浏览器手里只有替身，它没法绕开我们去直接调上游。这两件事是配套的。

## 三、传输层的两条抓手（都可实测）

1. **路径白名单**：按路径前缀分组到功能（`/backend-api/conversation` = 聊天、
   `/models` = 模型表、`/ecosystem/*` = 深度研究 widget……）。
   基线流量（页面加载 + 一次普通对话）必须整组放行，否则页面根本不工作。
2. **请求体里的工具意图**：发消息时工具是写在请求体里的（`tools` / `system_hints`
   之类）。这是比路径更精确的闸门——同一条聊天路径，可以只放行"不带工具"的请求。

第 2 条的具体字段要等 UI 调研那侧的操作日志确认，不在猜的基础上实现。

## 四、已知的坑（避免重复踩）

- `POST /backend-api/accounts/check` → **405**。它是 **GET**，且必须带版本段：
  `GET /backend-api/accounts/check/v4-2023-04-27`（版本常量在 bundle 里是 `tfe`）。
  我先按 POST 试了一次，得到的 405 一模一样，看起来像"没有这个接口"。
- 首页 HTML（633 KB）里**没有**任何 feature/entitlement 字段，也没有
  `/backend-api` 字面量——这些都在客户端运行时才拉。想在 HTML 里找答案会白费功夫。
- `/backend-api/models` 里 13 个模型的 `max_tokens` 全都非空，**不能**用它判断
  某个模型对当前 plan 是否可用。
