# 公益意见反馈

首页醒目入口 `/feedback`，独立于席位。使用现有 `/identity`、匿名 HttpOnly Cookie 与 Web Locks；不增加登录、邮箱或邮件。文本10–4000字，可附最多3张截图（每张≤3MiB，总请求≤10MiB）。支持静态PNG/JPEG/WebP，Pillow验证并解码后重编码JPEG，只保存像素，丢弃EXIF/其他元数据及追加内容。拒绝SVG/HTML、损坏文件、动图、超过1200万像素图。

提交返回随机工单号；当前匿名身份可查询最近20单和私有详情。管理员入口 `/admin/feedback` 每页30条，查看描述和图片、修改未处理/处理中/已解决状态，状态审计不记录反馈正文。首页及槽位后台导航均可进入反馈，主后台展示未处理数量。

安全：要求同源Origin和Cookie绑定CSRF；整个请求在multipart解析前限制10MiB（含无Content-Length流式请求）。图片读取额外限制3MiB并在线程解码。附件仅提交者或已鉴权管理员能读取；HTML文本自动转义，图片使用固定MIME和文件名，继承no-store/nosniff。每匿名身份持久限制5单/小时，尝试限流每身份30次/小时、每ASGI来源120次/小时，不信任客户端X-Forwarded-For；尝试限流沿用单进程内存约定。重试key按匿名身份唯一，事务内去重，失败不留图片孤儿。管理员图像访问和状态写入均有独立鉴权，状态写入另校验CSRF。

数据：新增兼容迁移0033_public_feedback.sql，只新增pb_feedback和pb_feedback_images两表/索引。截图BLOB与工单同事务保存在现有site-state/public.sqlite3，沿用SQLite一致性备份流程，无额外挂载、外部存储或可公开访问文件。备份包含用户反馈和截图，按原数据库私密级别保管。最多每单9MiB，需监测数据库增长；本次不自动清理用户反馈。迁移前备份，旧版本可忽略新表运行；回退应用保留新增数据，不执行DROP或schema降级。

依赖：site requirements增加Pillow>=12.1,<13（测试环境12.3.0）。worker也安装site requirements，构建身份应记录该依赖变化。没有修改mirror或部署脚本。

测试：最初RED提交36eb28ae，两个ASGI回归因反馈session接口不存在失败。GREEN覆盖实际SQLite事务、中文文本与PNG、无席位提交、幂等/并发、跨匿名身份附件拒绝、管理员鉴权与CSRF、状态更新、Origin、伪装SVG/HTML/截断PNG拒绝、文件数/体积/像素、动图、重编码去除追加内容、持久限流，以及新建DB/app实例读取既有工单图片。

主Agent最终验收（尚未由本分支执行）：
1. 用户本机常用Chrome打开候选首页，桌面/移动检查入口与反馈表单；不换身份证明原访客流程。
2. 无席位提交中文说明与截图，确认工单号和缩略图，刷新后仍在。
3. 管理员候选后台查看工单图片，修改处理中/已解决；访客刷新看到状态。
4. 第二匿名身份不能访问原工单/截图；SVG/HTML与超限文件得到明确失败，表单内容保留供修正重试。
5. 构建/发布后生产同路径smoke，记录SHA、截图和匿名工单号；测试材料不含ST/私人聊天。

兼容核查：Db.migrate仅遍历自身迁移文件并核验其checksum，旧版本1..32忽略数据库新增的33。新增测试模拟旧迁移集合重跑已33数据库通过。site Dockerfile schema_max已升33；worker Dockerfile由主Agent协调，未在此分支改动。通用release_set.py校验镜像schema_max标签，旧worker声明32时会拒绝33，即运行可兼容不等于发布门已兼容，应重新构建准确声明33的worker。回退不应伪造镜像标签，保留新增表并按已实测兼容路径执行。

## 主Agent完成的整合与生产验收

v3.4.14 / d11fe6eb8c60c0722540befbb7a4928eb6c8c5c6已部署。站点完整1252 passed/1 warning：carpool cwd，`PYTHON_DOTENV_DISABLED=1 PYTHONPATH=.:../mirror-mvp /Users/Zhuanz/chat-mirror/carpool/.venv/bin/python -m pytest tests -q`。早期环境缺Pillow及跨模块PYTHONPATH、旧schema断言已修正后重跑，未跳过测试。
独立候选和用户本机常用Chrome生产均完成中文+图片提交、刷新持久化、后台读取/状态更新及访客回显。生产合成工单FB-32A541A5F95694FB已解决，附件640px，独立无鉴权附件访问404。生产schema33 quick_check=ok/FK0，迁移前备份可用。
后台状态用DOM设置select并派发事件，然后真实点击保存；不冒充原生select键盘交互验证。桌面和移动视口已截图，硬件Android/iOS未测。版本发布脚本基于实测旧worker运行兼容性保持worker，不伪造其32标签。详见唯一RELEASE_PLAN和ignored work/images-feedback-20261021证据。
