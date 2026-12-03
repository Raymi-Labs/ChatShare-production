# 网站导航性能

适用范围：概览、套餐、订单、使用记录。聊天镜像的启动和初始化另行处理。

## 本地发现与修复

这些页面是服务端渲染的完整文档。原页面没有额外字体、JS 或图片下载；每次跳转都会重新鉴权和查询数据，并在 HTML 内重复传输约 13.5 KB 共享 CSS。

套餐页还对 18 个商品逐项计算容量，并计算 4 项模板未使用的旧容量信息。7／30／90 天不改变同一车型当前的余量，因此一次页面请求内可以按档位、使用方式、拼车人数复用结果。现在每次页面只计算 6 种车型，下一次访问和结算仍读取当前库存。

共享样式由 `gateway/website_assets.py` 提供，URL 带 CSS 内容哈希，允许浏览器缓存一年。登录页就会加载这份样式，进入用户页后直接复用；修改 CSS 并重启应用会生成新 URL。HTML、订单、使用记录仍是 `no-store`，不会把个人数据放进公共缓存。点击导航会立即显示忙碌状态；链接保持可点击，取消跳转后可以重试。

## 实测结果

2026-09-21，独立本地数据副本、可见 Chromium、1440×900；每项 5 次，以下为中位数。点击计时到正常导航结束且标题可见，没有等待 `networkidle`。本地服务未启用压缩，正文减少量不能直接等同线上压缩后流量。没有把本地结果当作线上或中国网络的分位数。

| 页面 | 本地点击前→后 | 本地 TTFB 前→后 | 模拟 150 ms 网络延迟点击前→后 |
|---|---:|---:|---:|
| 套餐 | 156→98 ms | 77→28 ms | 233→219 ms |
| 订单 | 78→76 ms | 4→5 ms | 217→216 ms |
| 使用记录 | 73→74 ms | 3→3 ms | 220→223 ms |
| 概览 | 77→75 ms | 9→9 ms | 230→207 ms |

套餐查询有明确改善；订单和使用记录在这组本地样本里原本就很快，变化属于噪声，不能宣称显著提速。三页 HTML 分别从约 41／23／29 KB 降至 28／10／16 KB，共享 CSS 后续访问实际命中浏览器缓存，没有再次传输正文。

浏览器覆盖套餐三轴选择、订单与用量筛选、重复点击、前进后退、新订单下次访问可见、退出后后退、会话吊销后继续导航、桌面和 390 px 移动端布局、页面脚本无错误。没有读取或改动线上数据。

## 为什么没有缓存整页

实验中，普通 `link rel=prefetch` 不能复用这些 `no-store` 页面；Chrome Speculation Rules 可以复用，但会省略点击时的服务端鉴权，可能呈现已吊销会话或过时订单。当前没有使用私有 HTML 预取、持久快照或 SPA 替换，支付、登出等写操作也没有预取。

完整文档导航仍有网络往返下限。用户若在线上继续遇到秒级等待，应在聊天性能修复集成后测量网站请求的排队、TTFB、下载时间；现有样本没有证明订单数据库或浏览器渲染存在秒级瓶颈。不能用展示旧数据掩盖实际等待。

## 回归命令

在仓库根目录、独立测试环境运行：

```sh
python -m pytest -q tests/test_navigation_performance.py tests/test_catalog_pages.py tests/test_user_page_csrf.py tests/test_usage_details.py tests/test_onboarding_commerce.py
```

`test_navigation_performance.py` 验证容量计算去重且下一次请求立即反映账号健康变化、私有页不缓存，以及公共样式版本与缓存响应。浏览器证据和重放脚本保存在本地忽略目录 `work/navigation/`；该目录中的数据副本和登录夹具不得提交。


## 2026-09-21 生产对照（beta23 → beta24）

同一台 Mac、Chromium 显式关闭浏览器代理、直接访问 `https://chatshare.tv`。每页 10 次，从导航点击至目标页标题可见；中位数如下，未同时运行构建或其他浏览器测速。

| 页面 | 点击至可见 | TTFB | HTML 传输量 |
|---|---:|---:|---:|
| 套餐 | 1,257→646 ms（约49%） | 1,029→437 ms | 11.9→8.2 KB |
| 订单 | 552→405 ms（约27%） | 339→336 ms | 8.7→5.0 KB |
| 使用记录 | 587→581 ms（基本不变） | 366→368 ms | 10.5→7.2 KB |
| 概览 | 532→434 ms（约19%） | 383→367 ms | 8.3→4.8 KB |

套餐后端计算减少有明确收益；订单的服务端／网络等待基本没变，总点击耗时有所下降，不能把全部收益归因于数据库。使用记录这次没有明显速度改善，剩余往返延迟仍在。没有用缓存旧订单、旧用量来制造快速显示。

生产桌面及 390px 套餐页截图通过，无横向溢出。采样不创建订单、不充值、不占用测试席位；登录设备在结束时撤销。原始数据与截图：主仓库 ignored `work/performance-release/nav-before.json`、`nav-after.json`、`nav-*-mobile.png`；发布代码 `d48dd25`，tag `v1.8.8-beta24`。


## 方案依据：参考 New API 的站内导航（2026-09-21）

用户希望参考 New API 的快速切页，并讨论 Dashboard 展示期间预加载套餐、订单、使用记录。以下为批准前的源码研究依据；用户随后批准五项建议，实施与验证结果见下一节。

本次读取 `QuantumNous/new-api` 的 main 快照 **9a0be8750a6d736d9692535ed2cd68f8eec46529**。没有运行该项目或测量用户所体验实例的版本／速度，不能将所有体感差异归因于前端架构。

| 源码事实 | 对 Chat-Share 的意义 |
|---|---|
| React + TanStack Router；AuthenticatedLayout 保留 AppHeader、AppSidebar，路由内容放入 AnimatedOutlet；导航使用 Link | 切页不重新下载／解析完整文档，固定框架立即响应 |
| main.tsx 配置 defaultPreload: intent、defaultPreloadStaleTime: 0；侧栏移动端显式关闭 preload | 提前准备目标路由，但不等于每个业务接口都会预取；须看该路由是否有数据 loader |
| QueryClient 全局 staleTime 10秒；定价查询独立设置5分钟；status查询5分钟新鲜、30分钟回收 | 按数据特性配置新鲜度，不把所有数据统一缓存很久 |
| status通过共享查询入口合并请求；品牌可先读localStorage，后台更新；Query缓存本身只在内存 | 公共品牌可持久复用，订单／用量用当前会话内存；预取与实际点击复用同一份请求 |
| useBillingHistory 在 useEffect 中按页码、关键词请求；请求序号阻止旧响应覆盖新结果 | 没有证据支持“New API进入Dashboard时已经加载全部账单”；快速切换与数据立即齐全是两个指标 |
| clearAuthenticatedClientState 清空QueryClient后清认证，支持跨标签退出同步 | 用户／设备会话变化时清掉私人缓存，迟到响应也不能回填旧用户数据 |

### 推荐范围

保留现有 Swiss 外观和业务规则。先针对 Dashboard、套餐、订单、使用记录建立共同页面框架和站内路由，再让 Dashboard 核心显示后低优先级预取其他三页的默认首屏数据；鼠标悬停／键盘聚焦提升目标页优先级。预取并发上限建议2，离开网站进入聊天时停止无用预取，避免抢占聊天启动网络。

数据展示与业务操作分开：公开商品说明较长复用；订单、用量、权益与库存按短期会话缓存管理，付款返回／取消订单／兑换后主动失效关联数据，未知变化在重新访问或适当刷新时核对。筛选、页码、用户和会话属于缓存键；预取失败不跳转、不弹全站错误，实际访问可重试。结算、付款、聊天授权仍由服务端实时检查。

缓存命中后内容可见目标约100ms，是待验证目标。未命中先显示页面结构及局部加载态，分别记录“导航反馈”“内容可见”“数据最新”，不能把骨架屏算完整内容。验证还需覆盖深链接、前进后退、筛选状态、付款返回、跨标签退出、换账号、过期登录和并发请求顺序。

当前是 Jinja 完整HTML导航，不能只加 prefetch 标签就获得上述行为。推荐学习固定框架、局部更新、请求合并和缓存失效机制；具体用现有模板增强还是引入小范围客户端路由应在实现方案中比较，不能为模仿参考项目先重写全站。现有“每次切页服务端重新鉴权”的行为会受客户端快切影响：本地缓存不会主动获知管理员在另一设备撤销会话，必须明确下次鉴权／后台校验的清理边界，不能声称同时具备零往返和实时远程撤销可见性。

源码链接（固定提交）：

- [入口与预加载](https://github.com/QuantumNous/new-api/blob/9a0be8750a6d736d9692535ed2cd68f8eec46529/web/src/main.tsx)
- [固定布局](https://github.com/QuantumNous/new-api/blob/9a0be8750a6d736d9692535ed2cd68f8eec46529/web/src/components/layout/components/authenticated-layout.tsx)
- [查询默认值](https://github.com/QuantumNous/new-api/blob/9a0be8750a6d736d9692535ed2cd68f8eec46529/web/src/lib/query-client.ts)、[公共配置缓存](https://github.com/QuantumNous/new-api/blob/9a0be8750a6d736d9692535ed2cd68f8eec46529/web/src/lib/status-query.ts)
- [账单按需请求](https://github.com/QuantumNous/new-api/blob/9a0be8750a6d736d9692535ed2cd68f8eec46529/web/src/features/wallet/hooks/use-billing-history.ts)
- [退出与缓存清理](https://github.com/QuantumNous/new-api/blob/9a0be8750a6d736d9692535ed2cd68f8eec46529/web/src/lib/auth-session.ts)

研究副本位于 ignored `work/references/new-api-navigation/`，只读取源码，没有执行参考项目脚本。


## 五项优化实现与本地验证（beta25）

Dashboard、套餐、订单、使用记录现在共用一份页面框架；只替换内容区及其样式，保留真实地址、筛选与前进后退。沿用 Jinja 和服务端鉴权，没有引入新前端框架。进入结算、支付结果、账户设置或聊天仍正常完整导航。

Dashboard 完成首屏绘制后，后台最多同时预取两页；鼠标悬停和键盘聚焦可提升优先级。预取与点击合并同 URL 请求。缓存最多12个完整URL，仅在当前文档内存，10秒内不重复预取，超过60秒不展示旧快照；每次实际访问仍后台核对数据。缓存命中直接展示内容，未命中在内容区显示加载／重试，导航和页脚保留。

私人HTML及会话探针保持 `no-store`，公共脚本按内容与发布版本生成不可变URL。缓存scope由真实会话签名派生，不泄露邮箱、设备ID或登录凭据。退出、401/403、跨标签会话变化和bfcache恢复清理旧快照；迟到响应无法回填。写操作广播失效，用户正在输入时保留表单和焦点，更新只进入缓存。结算、聊天授权仍实时校验。

验证命令（仓库根目录，设置 `PYTHON_DOTENV_DISABLED=1`）：

- `.venv/bin/python -m pytest -o addopts= -q tests/test_website_navigation.py tests/test_empty_states_a11y.py`：43 passed。
- `QA_BASE_URL=https://chatshare.test:8837 QA_EMAIL=... QA_CREDENTIALS_FILE=... PLAYWRIGHT_MODULE=... node tests/website_navigation_browser.cjs`：仅允许本地目标；9类真实浏览器场景通过、0 pageerror、桌面与390px无溢出。
- 补充真实隔离库浏览器：订单新增后的后台更新、取消订单跨标签失效、编辑草稿保留、CSV下载后继续站内切页、本地mock支付与回跳后订单／权益可见。没有调用真实支付渠道。

原始证据在 ignored `work/navigation-release/`。生产比较单列于下，不将本地浏览器延迟当成公网速度。

支付表单的 `name="method"` 控件会遮蔽DOM同名属性；新增真实浏览器提交回归先RED后GREEN，导航处理器改读HTML属性。CSV导出保持原生下载；筛选后的dirty状态只属于当前页，避免阻塞新内容。

最终全仓：`PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -o addopts= -q --tb=short`，4730 passed / 270.22秒。首轮5项旧静态脚本加载断言已适配真实公共资源；最终没有跳过失败测试。


## 生产对照：beta24 → beta25（2026-09-21）

同一Mac、Chromium显式直连 `https://chatshare.tv`，每页10次；从导航点击到**正确目标标题及真实内容出现**计时，包含首次尚未预加载完成的访问。不是点击高亮或骨架时间。

| 页面 | beta24中位数 | beta25中位数 | 降幅 | beta25首次访问 |
|---|---:|---:|---:|---:|
| 套餐 | 639 ms | 68 ms | 89.4% | 618 ms |
| 订单 | 398 ms | 74 ms | 81.4% | 127 ms |
| 使用记录 | 587 ms | 74 ms | 87.4% | 134 ms |
| Dashboard | 437 ms | 73 ms | 83.4% | 70 ms |

Dashboard刚出现就立即点套餐，预取还未完成，首个样本618ms，仍要等待网络。其后9次各页中位数依次68／66／73／75ms；40次切页document请求数为0、pageerror为0。个别已预热样本仍有调度波动（订单最大216ms），不是保证每次均小于100ms。

缓存命中先呈现短期快照，后台仍鉴权并更新数据；这张表衡量内容可见，不把后台“数据已是最新”混成同一个指标。首次文档的NavigationTiming在站内导航后不会更新，因此原始探针中的TTFB/bytes字段**不得**拿来当每次切页的值比较。

生产桌面及390px截图检查通过。代码tag `v1.8.8-beta25` → `07de6bcfc7ab9e44a2f077ee5a4c81563ebdcadb`。证据为ignored `work/navigation-release/nav-{before,after}.json`、`comparison.json`、`nav-after-summary.json`、截图；运行身份、聊天冒烟及台账见 `RELEASE_PLAN.md`。
