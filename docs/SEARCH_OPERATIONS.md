# 搜索收录与公开页面

ChatShare 的公开入口是 https://chatshare.tv/ 。搜索引擎先发现和抓取页面，再决定是否收录、如何排名；部署、提交 sitemap、甚至抓取成功都不保证排名。

## 公开内容

| 页面 | 回答的问题 |
|---|---|
| `/` | ChatShare 是什么，能用来做什么？ |
| `/store` | Plus / Pro 拼车和独享当前多少钱？匿名可看真实商品，结算仍需登录。 |
| `/free-trial` | Free 公益与一小时 Plus 试用有什么区别？ |
| `/deep-research` | 深度研究如何从草案开始、核对来源和下载？ |
| `/guide` | 如何注册、进入聊天、查看历史和续费？ |
| `/help` | 常见问题与 QQ 群支持从哪里找？ |
| `/about` | 谁提供服务，与 OpenAI 是什么关系？ |
| `/privacy` | 数据如何处理，共享账号有哪些边界？ |
| `/terms` | 计时、续费、保留期与购买规则是什么？ |

内容直接由服务端输出，不依赖 JavaScript 才能看到正文。价格读取现有商品目录；不要在文章中复制容易过期的价目表。保留现有绿色主题与资源缓存，不增加外部字体或营销追踪脚本。

`utils/search_indexing.py` 是公开路由、标题、描述和 sitemap 的唯一名单。所有公开页使用固定 `https://chatshare.tv` canonical，具有互相可发现的普通链接；`/landing` 合并至首页 canonical。新增文章时同时补名单、导航/相关链接和测试，不要批量生成只替换关键词的薄页面。

## 购买词与真实教程的页面分工

2026-09-24 内容增量沿用现有九页，不为相似关键词批量创建薄页面。下表是内容目标，不是已有排名或搜索量报告。

| 搜索意图 | 页面 | 具体内容 |
|---|---|---|
| ChatGPT Plus / Pro 拼车价格 | `/store` | 真实在售价格；Plus/Pro选择；周期总价、人数、时长 |
| ChatGPT 拼车和独享区别 | `/store#sharing` | 设置、个人空间、历史、固定车位额度与账号所有权边界 |
| ChatGPT 短期使用、一天体验 | `/store#short-term`、`/free-trial` | 只承诺已上架时长；一小时主动起算、到期与保存规则 |
| ChatGPT 深度研究教程、Plus/Pro额度 | `/deep-research` | 选择工具、草案确认、真实进度截图、计次观察、分配示例、下载和排查 |
| 查看自己的研究次数、开始使用 | `/guide#quota` | 概览个人余额、同步入口、续费不重置，链接至详细规则 |

事实来源：`templates/_service_comparison.html`、Dashboard额度控件、`docs/FEATURE_QUOTAS_PLAN.md`和本仓发布记录。当前功能说明核验于2026-09-24；价格始终读取商品目录，不复制到静态文章。研究25→24、250→249及停止249→248为实际测试账号观测，页面明确不是每位用户的购买承诺；分配20次的案例标明是假设。

图片 `templates/research-progress.webp` 来自固定测试的 `work/quota-discovery/consume.png`，裁切坐标(450,210,1060,565)，仅保留610×355研究进度区域，WebP quality85，约16KB；没有账号、侧栏、会话地址或用户资料，未重绘。原始测试材料留在原工作树ignored work中，不发布原始网络日志。版本哈希资源沿用网站现有immutable缓存，图片延迟加载并预设尺寸。截图只证明研究进行中，不冒充完成报告。数字证据见原始reopen/cancel-pro/cancel-reopen中的deep_research余额与发布验收记录。

上游功能参考 [OpenAI 深度研究说明](https://help.openai.com/en/articles/10500283)。公开教程不承诺所有账号都有相同导出格式；没有把本轮内容检查描述成重新完成一次研究或验证所有下载格式。更新时同时核对试用时长、商品与额度规则，保留内容日期的真实性。

## 抓取与隐私边界

- `/robots.txt` 和 `/sitemap.xml` 无需登录，支持 GET / HEAD。sitemap 只含上表九个页面。
- 个人中心、订单、结算、后台、镜像子域名、带 token 的入口和错误响应保持 `noindex`。它不替代登录权限；禁止把用户会话或账号凭据加入 sitemap。
- 正站 robots 允许访问，以便爬虫读取非公开页面的 `noindex`；镜像域名 robots 禁止抓取。
- 包含 CSRF Cookie 或登录态的 HTML 不允许共享缓存。继续缓存已有带版本号的静态资源，不为了速度缓存用户页面。
- Cloudflare 必须允许经过验证的 Googlebot/Bingbot 抓取公开页面，不能只根据 User-Agent 放行冒名爬虫。遇到人机验证、403、429，先用站长平台实际抓取与 Cloudflare 事件定位，不全站关闭防护。

## 站长平台接入

2026-09-24 实际平台状态：

- Google：`chatshare.tv` 域名属性已完成 DNS 验证。sitemap 已提交，报告仍为“无法抓取”；实际 URL 实时测试显示允许抓取且获取成功。首页报告已收录，重新索引请求已提交；不能将此推及其余页面。
- Bing：`https://chatshare.tv/` 已完成 CNAME 验证；sitemap 已提交并处理成功（Success），发现9个URL，错误0、警告0；发现不等于全部已收录。
- 百度：文件验证已成功；首次网络连接失败，重试成功。sitemap 当前配额0，未提交；手动提交已填入9个公开URL，等待所有者完成提交安全验证，尚无提交成功证据。指定 HTML 文件的精确路径在 `utils/search_indexing.py` 中，仅官网开放，须长期保留。

不要将“已提交”当成“已收录”。验证记录与文件应长期保留，不记录后台密码。

1. [Google Search Console](https://search.google.com/search-console)：使用长期管理账号建立 `chatshare.tv` 域名属性并按提示验证 DNS；若使用 URL 前缀属性，则必须精确为 `https://chatshare.tv/`。提交 `https://chatshare.tv/sitemap.xml`，对首页、套餐页和指南做实时 URL 检查，必要时请求编入索引。
2. [Bing Webmaster Tools](https://www.bing.com/webmasters/)：可从已验证的 Google 属性导入，或独立验证；提交同一 sitemap，检查抓取状态。
3. [百度搜索资源平台](https://ziyuan.baidu.com/)：以当前平台要求验证站点；使用账号实际开放的链接提交功能。若 sitemap 能力未开放，记录限制，不能声称已提交成功。

HTML 验证文件需要精确公开路由，不能假设未知路径会返回验证文件。DNS 验证保留原记录，不覆盖邮件、代理或业务记录。站长工具登录、验证码或所有权缺失时由所有者完成，不能用伪造提交记录替代。

## 如何判断有进展

首周先观察是否发现九个 URL、最后抓取时间、抓取状态和索引排除原因。随后按周看品牌词与功能相关查询的展示、点击、页面表现，以及自然搜索访客注册/购买的变化。真实业务转换需经过验证的统计来源，本轮没有添加新的追踪脚本，也不把访问日志推断成成功付款归因。

优先补充来自 QQ 群真实问题的原创使用指南和可核对的示例，定期核对现有指南是否与产品一致。可在自己控制的公开产品介绍页提供正常链接；QQ群内分享有助于用户发现，但不能等同于搜索引擎可抓取的外链。不要买垃圾外链、编造用户评价或把私有仓库改公开。

性能以生产浏览器和站长平台数据为准。本轮有桌面与手机布局、响应时间记录，但它不是有足够用户样本的 Core Web Vitals 结论。后续关注 LCP ≤2.5s、INP ≤200ms、CLS ≤0.1 的第75百分位，低流量没有数据时保留“无样本”，不填写假分数。

## 开发与验收

定向回归：

```sh
PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest tests/test_public_search_pages.py tests/test_search_indexing.py tests/test_catalog_pages.py tests/test_website_navigation.py tests/test_user_sessions.py -q -o addopts=''
```

生产验收查看九个页面、robots/sitemap、canonical、私有页面 noindex，以及匿名选套餐到登录的跳转。无须支付、发送聊天或创建生产测试用户。本轮后台有头浏览器证据位于 SEO 工作树 ignored `work/seo/`；发布版本和最终结果见 [发布记录](archive/root/RELEASE_PLAN.md)。

基础依据：[Google 技术要求](https://developers.google.com/search/docs/essentials/technical)、[sitemap 说明](https://developers.google.com/search/docs/crawling-indexing/sitemaps/overview)。
