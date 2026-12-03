# ChatShare 商业站布局方向

状态：用户已选A方向，按反馈迭代；FAQ三版待选择。不是生产前端，不连接账户、支付或镜像。

入口 `index.html`，A为选定方向，B/C仅保留前轮比较，原三个方向分别为 `a.html` / `b.html` / `c.html`，共用 `styles.css` 与 `app.js`。可直接文件打开；完整本地预览建议从项目 `design` 启动 HTTP 服务，访问 `/commercial/directions/`，以支持剪贴板与可靠的 sessionStorage。

## 已确认约束

主题以 https://metar.uk/ 与 https://github.com/nanashiwang/meta-pulse 为准，2026-10-27 现场查验；配色来自共享 theme-tokens.css，与 `../../meta-pulse/theme.json` 对齐。系统字体，白底、森林绿、小圆角、细分隔线。三版只比较排版，不重新选择品牌。

统一顶部导航，无侧栏。首页紧凑介绍；Dashboard 以 Plus/Pro 服务卡为中心；无独立生图/研究功能卡或直达。公告新标签首次进入弹出，同标签关闭后不再自动弹，顶部可随时查看。原型以 sessionStorage 模拟，正式实现须额外处理复制标签/opener 导致的 sessionStorage 拷贝，不把原型实现直接当生产实现。

## 资产与演示边界

- 群二维码：`../assets/community-qq.png`，现有已授权公益/商业资产；群号 1126584370。
- 品牌显示为 ChatShare 字标，没有借用 METAR 或 OpenAI 标志。
- 首页真实截图：`actual-image-result.png`，直接复制本项目 `work/commercial-public/plus-image.png`，来自已执行的Plus生图验收，画面为蓝色纸船及橙色太阳，含实际编辑/下载控件。没有拼接或伪造对话，无账户身份信息。图注注明测试截图，点击可查看大图。
- 公告、日期、账户权益和健康状态为排版示例，不构成真实服务记录。
- 价格取既有 PRD，无自动调用或收费。进入服务按钮只显示原型提示。

## 本地查看

从仓库根目录运行：`python3 -m http.server 18914 --bind 127.0.0.1 --directory design`

打开 `http://127.0.0.1:18914/commercial/directions/`。

## 验证

主Agent使用独立后台有头浏览器检查三方向桌面/手机截图、公告自动弹出及关闭后刷新/切页、二维码加载、Dashboard状态切换、套餐价格联动及无横向溢出。结果文件在任务 `work/interaction-research/design-check/`，并非公网验收或生产部署证据。

FAQ草稿入口 `qa.html`，内容源 `faq-drafts.js`，三版各7组问答。首页FAQ选择器仅用于文案审阅，不是未来产品控件。使用 humanizer 原则自查：采用具体权益与售后方式，不承诺不限流、永久存储、绝对隐私、24小时即时响应或无条件退款。

本轮A修订已验证1440px与390px：首页真实截图加载、三档共享方式显示、FAQ三版切换、21组问答完整渲染、无横向溢出。证据位于 `work/interaction-research/design-check/a-revised-*.png` 与 `qa-*.png`。

### 2026-10-27：A 版真实素材图集与合并 FAQ

用户选定 A；本轮保留视觉方向，首页采用手动图集，无自动播放。共 4 张 OpenAI 网络参考素材（文件表格、分析下载、研究来源设置、生图结果），另保留 1 张本站实测截图。完整来源、原始 CDN 地址及具体截帧时间保存在 `media-candidates.js`，候选页为 `gallery.html`。视频截帧：tables 22 秒，charts 39 秒；仅等比例缩小和 WebP 编码，无界面重绘、拼接或裁切。素材为设计参考，非本站功能验收证据；研究设置不冒充完整研究报告，生图结果不冒充聊天截图。正式营销使用前需确认素材复用许可或替换为本站无私人内容实测素材。

FAQ 第 1、2 版已合并，价值与 Webchat 体验在前，套餐、历史、席位、计时、续费、限流与售后在后。`qa.html` 展开全部 10 问供审阅；尚未发布生产。旧三稿由 Git 历史保留。

检查：`node work/interaction-research/design-check/media-faq.cjs`，1440/390 宽，图片解码、上一张/下一张/循环/键盘选择、10 问展开、无横向溢出及 JS 错误。截图位于 `work/interaction-research/design-check/`。

2026-10-27 后续审阅：FAQ 收敛为8问；删除首页素材差异小字；新增顶部公益入口。统一首页上线前需切换公益目标地址，避免与新首页同址循环；本轮仅设计。
