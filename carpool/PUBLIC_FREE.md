# Free 公益入口

Free、Plus、Pro 使用同一匿名身份、租约、任务保护、历史归属和回收逻辑。
每个真实可用账号提供 5 个访客席位；VM 装载账号数不改变此规则。
首页按通过 serviceability 检查的账号动态求和，暂停、失效或未就绪账号不计入新容量。
Free 不接入邮件预约，原 Plus/Pro 邮件预约和邮箱存档保持原规则。

部署需先备份业务 SQLite，再运行标准 Db.migrate() 到 0031。
该迁移通过既有 foreign_keys=off 事务协议重建 pb_leases 的档位约束，
保留全部租约字段、主键及两个索引，不修改 pb_tasks、pb_tickets 或邮箱存档。
迁移后必须检查 PRAGMA foreign_key_check、原租约/任务/票据数量及内容不变。
Free 已建立租约后回退旧应用只能隐藏其入口；不要回退数据库或删除 Free 历史。

聚焦验证（仓库根，项目 venv）：
`PYTHONPATH=carpool:mirror-mvp python -m pytest carpool/tests/test_public_free.py carpool/tests/test_public_benefit.py carpool/tests/test_public_queue.py carpool/tests/test_public_stylesheet_version.py -q`

真实新账号、代理接入、候选及正式 Free 回复、桌面/移动布局由主 Agent 集成验收。
本模块的本地测试不证明新账号已上架或公网已部署。

2026-10-23：Free/Plus/Pro统一5席。已有超额租约继续有效，不强制回收；自然释放后占用低于5才重新准入。席位限制不改变生成/上传并发限制。
