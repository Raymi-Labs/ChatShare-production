# ChatShare 重建 v2 技术方案

依据：[产品需求 docs/prd-v2](../prd-v2/README.md)。本目录是方案设计稿，逐章评审。每章通过后才进入实施计划。

## 怎么看

每章的结构相同：

1. 一句话说清楚这一章设计了什么。
2. 一张图。
3. 生活中的类比，先讲明白道理。
4. 技术要点。
5. 为什么不选另一种做法。
6. 需要你拍板的事。

浏览器阅读版（带渲染好的图）：运行 `review/build.sh`，打开 `review/out/` 下对应的 HTML。

## 章节

| 章 | 文件 | 内容 | 状态 |
|---|---|---|---|
| 1 | [01-architecture.md](01-architecture.md) | 总体架构与技术选型 | 草稿，待镜像层和生产数据补齐 |
| 2 | [02-data-migration.md](02-data-migration.md) | 数据模型与迁移 | 草稿 |
| 3 | [03-mirror-chat.md](03-mirror-chat.md) | 镜像与聊天链路：名单制、付费界面拦截、请求路径 | 草稿，2 处待拍板 |
| 4 | [04-pool-health.md](04-pool-health.md) | 号池调度与健康检查 | 草稿 |
| 5 | [05-commerce.md](05-commerce.md) | 订单、权益、体验次数、福利、升级 | 草稿 |
| 6 | [06-web-frontend.md](06-web-frontend.md) | 前端与性能：三段耗时、静态文件、忙时排队、Dashboard | 草稿，3 处待拍板 |
| 7 | [07-observability.md](07-observability.md) | 日志与可观测：六种结局、四个信号、两个家、三条硬约束 | 草稿，3 处待拍板 |
| 8 | [08-admin.md](08-admin.md) | 管理后台：单角色、首页四块、报障查询、留痕 | 草稿，3 处待拍板 |
| 9 | [09-testing.md](09-testing.md) | 测试与验收体系 | 草稿，3 处待拍板 |
| 10 | [10-cutover.md](10-cutover.md) | 切换演练：对账、性能对照、测试账号、验收分工、上线门 | 草稿，3 处待拍板 |

需求覆盖情况：[traceability.md](traceability.md)。
专题附注：

- [指纹现状取证](notes/fingerprint-reality.md)
- [不要转发官方的「要钱」界面](notes/paid-surfaces.md)
- [功能额度的现状：我们掌握到什么程度](notes/quota-reality.md)

| 11 | [11-implementation-plan.md](11-implementation-plan.md) | 实施计划：工作分解、关键路径、取舍、风险 | 草案，待确认 |

## 方案状态

**正文十章已全部成稿。** 待逐章评审通过后进入实施计划。

## 本阶段边界

只做设计，不改生产、不改业务代码、不部署。生产访问只有只读查询（用户已授权）。
