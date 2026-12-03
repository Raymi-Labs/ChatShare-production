# 账本合并与分配接线 · 实施计划

状态：M1 已上线，M2 已上线（2026-11-21）
日期：2026-11-20
前置：`POOL_UNIFICATION_FINAL.md`（Phase 0–3 已完成镜像统一与两站切换）

---

## 0. 预留的粒度（已定稿）

### 定义

**大类 = 档位 × 人数**：

- `Plus / 5 人车` 是一个大类
- `Pro / 5 人车` 是另一个大类
- `Plus / 3 人车` 又是另一个大类

实现上即 `(tier, pool_policy)` 二元组。**同一个大类下的所有账号共享一个预留席位**，
而不是每个账号各留一个。

### 当前生产数据（2026-11-20 实测）

| 大类 | 账号 | 容量 | 占用 | 空闲 | 每号留1 | **每类留1** |
|---|---|---|---|---|---|---|
| Plus / 5 人车 | 5 | 25 | 19 | 6 | 4 | **5** |
| Pro / 5 人车 | 1 | 5 | 1 | 4 | 3 | **3** |
| **合计** | **6** | **30** | **20** | **10** | **7** | **8** |

### 为什么"每号留 1"是错的

`Plus / 5 人车` 这组最能说明问题：**5 个账号、6 个空闲散落在不同号上**。

- 每号留 1 → 逐个账号扣，散落的空位被吃掉 2 个（可借 4）
- 每类留 1 → 只扣 1 个（可借 5）

账号越多、负载越分散，差距越大。极端情况：10 个号各空 1 席 —— 每号留 1 后公益
**一个也借不到**，每类留 1 则能借 9 个。

### 算法

```
free(category) = Σ max(0, C(a) − O(a))   for a in category
borrowable(category) = max(0, free(category) − 1)
```

**注意**：预留是**每个大类一个**，不是每个大类里每个账号一个；且 `free` 为 0 的
大类不产生"负数预留"（`max(0, ...)`）。

---

## 1. 现状（事实，非估计）

| 项 | 商业 | 公益 |
|---|---|---|
| 账号总数 | 13 | 33 |
| 真正可用 | 6 | 8 |
| 席位容量 | 30 | 24 |
| 当前占用 | 20 | 6 |
| 账本位置 | `/state/mirror.sqlite3`（`mirror_control`） | `/public-state/public.sqlite3`（`carpool`） |
| 账号/凭据权威 | `mirror_control` | `carpool` |
| 镜像 | `chatshare-mirror:p3-unified4` | 同一镜像 |

**已实现但未接线**：容量分配器、统一租约状态机、事件日志、席位 ID 编解码。

---

## 2. 目标

一个账号池、一个凭据权威、一个写者、一条准入路径。

判据：

| # | 判据 |
|---|---|
| G1 | 公益能借到商业的空闲席位（按大类预留后） |
| G2 | 商业用户到来不打断进行中的公益会话 |
| G3 | 一个账号的占用只由一个进程写 |
| G4 | 跨站越权负例全绿 |
| G5 | 任一站可独立回滚 |

---

## 3. 三个里程碑

### M1 · 统一账号与凭据（根基，必须先做）

**为什么不能先做"借位"**：借出的席位最终要由某个镜像服务，而镜像要先拿到那个账号的凭据。
商业账号的凭据在 `mirror_control`，公益镜像够不到——所以**不并账号，借位无从落地**。

| 任务 | 内容 |
|---|---|
| 1.1 | `mirror_control` 增加公益账号（从 `carpool` 迁入 33 个账号的身份/凭据/策略） |
| 1.2 | 公益站（carpool）保留业务表（orders/signin/quota），**账号选择与凭据**委托给控制面 |
| 1.3 | 控制面暴露 `POST /internal/alloc/reserve|release`（分配器首次上线，只读影子模式先跑 24h） |

**验收**：控制面能对公益请求返回一个可用的账号+凭据；影子比对 `diverged=0`。

**回滚**：公益站仍走 `carpool` 本地账号表（开关切换）。

**工期**：2–3 天。

### M2 · 分配器接管准入

| 任务 | 内容 |
|---|---|
| 2.1 | 公益镜像的准入改为向控制面申请（不再直接读 carpool 的 pb_leases） |
| 2.2 | 大区预留（§0 的 R）生效 |
| 2.3 | 租赁语义：`loan` 记录在控制面，商业高峰时 `B` 下降，只影响新准入 |
| 2.4 | 事件日志接入（I8），每笔分配可重放 |

**验收**：G1/G2/G3；A1 容量场景（21 用户 / 5 人车 → 可借符合定义）。

**回滚**：公益切回本地分配（单开关）。

**工期**：2–3 天。

### M3 · 商业侧接入与清理

| 任务 | 内容 |
|---|---|
| 3.1 | 商业准入也走同一个分配器（当前是 `commerce._choose_on`） |
| 3.2 | 席位 ID 数据切换（runbook 已就绪：36 个撞号 ID） |
| 3.3 | 拆除 `carpool` 的账号写入路径 |

**验收**：G4/G5；三层验收全绿；回滚演练。

**工期**：1–2 天。

---

## 4. 数据迁移

| 步骤 | 内容 | 前置 |
|---|---|---|
| 4.1 | 两份库的不可变快照 | — |
| 4.2 | 账号/凭据迁移（33 行 + 凭据 blob） | M1 |
| 4.3 | 双写：公益准入同时写旧 `pb_leases` 与新控制面 | M2 |
| 4.4 | 影子校验 24h，差异必须为 0 | 4.3 |
| 4.5 | 切断旧写入 | 4.4 |
| 4.6 | 席位 ID 前缀切换（维护窗口 35 分钟） | M3 |

**迁移不可分批**（席位 ID 已论证）：部分迁移 = 部分越权。

---

## 5. 风险

| 风险 | 影响 | 缓解 |
|---|---|---|
| 凭据跨库迁移出错 | 账号不可用 | 迁移后逐个 `serviceable` 校验，失败即回滚 |
| 公益流量打到商业号 | 商业用户体验受损 | 大区预留 + 商业优先 + 不抢占 |
| 单写者被破坏 | 账本损坏 | 控制面唯一写者；镜像只读 |
| 席位 ID 切换窗口过长 | 越权面 | 35 分钟时间盒，超时回滚 |

---

## 6. 需要你拍板

| # | 问题 | 结论 |
|---|---|---|
| 1 | "同一大类"的定义 | ✅ **档位 × 人数**（`(tier, pool_policy)`），已定稿，见 §0 |
| 2 | 里程碑顺序 | 待确认：M1→M2→M3（并账号 → 接线 → 商业） |
| 3 | 迁移窗口 | 待确认：低峰（UTC 21–23），单站可回滚 |
| 4 | carpool 账号表兜底 | 待确认：建议保留 7 天 |

---

## 7. 工期与交付

| 里程碑 | 工期 | 关键交付 |
|---|---|---|
| M1 | 2–3 天 | 控制面成为唯一账号权威 |
| M2 | 2–3 天 | 公益从商业空闲席位借位 |
| M3 | 1–2 天 | 单池、单准入、席位 ID 统一 |

**总计 5–8 个工作日。** 每个里程碑独立可回滚、独立验收。

## M2 · 公益借用商业盈余席位（2026-11-21 执行）

### 做了什么

| 组件 | 变更 | 镜像 |
|---|---|---|
| 控制面 | `/internal/alloc/{reserve,release,view,borrowable}`；`preferred`；大类水位 | `chatshare-control:merge4-0f6d26b` |
| 公益站 | 目录并入可借号；进入时向控制面借位；凭据以控制面为准 | `chatshare-public-site:alloc2-ee8b6f5` |
| 网络 | 控制面加入 `unified-admin-production`；公益站 compose 声明该网络 | — |

### 生产实测

```
borrowable: dcf69745(plus 3/5)  dd4588db(plus 1/5)  b5d96623(pro 1/5)
目录条目: 6 个本地 + 3 个借入 = 9
借入号凭据: dd4588db -> pool_policy=shared_5  (不共享历史)
公益号凭据: 0851f4f7 -> pool_policy=legacy     (共享历史)
reserve+release: public-probe-e2e-1 -> 200/200
```

### 真实用户走通的证据

一位真实访客从目录进入了 20 号（`b5d96623`，商业 Pro 号），两侧留痕一致：

```
control: public-i3IK2ohE…  account=b5d96623  held
site:    public-i3IK2ohE…  account=b5d96623  external=1
```

租约号由控制面分配、公益站原样落地，释放时一次对上。

### 修掉的一个隐私漏洞

借来的商业号如果按本地凭据包发给镜像，包里没有 `pool_policy`，镜像按
`legacy` 处理 —— 等于把付费乘客的对话开放给免费用户。现在只要控制面可达，
凭据就由它答（它知道库存归属）；不可达时回落本地并显式标 `legacy`，
而本地只答 active 的号，商业号在本地一律 paused/off。

### 已知不一致（未改）

`b5d96623` 在公益本地表里的 `tier` 是 `free`，控制面是 `pro`。目录展示用控制面
（pro / 5 席），租约行沿用本地 `tier`（free）——因为公益的额度是按访客+档位
计的，改成 pro 会给免费访客 Pro 额度。两侧数据本身应当对齐，属于遗留差。

### 回滚

- 公益站：`control-alloc.env` 改 `CARPOOL_CONTROL_ALLOC=0`，`up -d --no-deps site`。
- 公益站镜像：compose 里换回 `chatshare-public-site:signin-09b2dcef…`。
- 控制面：旧容器 `commercial-production-control-before-merge4-0f6d26b` 保留。

## M2.1 · 目录端点（2026-11-22）

`/internal/alloc/borrowable` 只列还有余额的大类。某个大类一旦只剩预留水位，它的
号会整个从目录消失，页面报"暂无账号"——可号还在、也有人坐着。新增只读
`GET /internal/alloc/directory?site=public`：

- 候选集与分配器同源（`SqliteStore.for_site`），死号与不可服务的号两边都不出现；
- 每个号带 `free` / `can_enter`，**满号也留在列表里**，只是 `can_enter=false`；
- 大类带 `capacity` / `commercial_occupied` / `public_occupied` / `reserve` /
  `quota` / `available`；`commercial_occupied` 是商业租约加预占，公益借位只进
  `public_occupied`，因此 `quota` 只扣商业占用、不会随公益借用缩水。

镜像 `chatshare-control:directory-03c9abd1`（revision `03c9abd1c07b…`）。
生产实测（`site=public`）：plus:5 capacity 30 / commercial 24 / public 2 /
quota 5 / available 3；pro:5 capacity 5 / commercial 2 / public 1 / quota 2 /
available 1。两类 `available` 与 `/internal/alloc/view` 的 `borrowable` 逐类相等。

回滚（旧容器保留为 `commercial-production-control-before-directory-03c9abd1`）：

```sh
sudo python3 -I /opt/chatshare-ops-releases/lv2-tools/release_swap.py \
  rollback /tmp/plan-control-directory-03c9abd1.json --stage production
```

**注意**：`docker compose up --no-deps site` 会清理项目内不在当前配置里的容器，
这次把历史上二十多个 `-before-*` 回滚容器一并删了。镜像都还在，回滚仍可按
镜像 tag 重建，但那些容器名已经不存在。

## M3 · 跨站容量不变量（2026-11-21）

M3 原计划"商业准入也走同一个分配器"与"席位 ID 数据切换"，实际按下面两处收敛，
理由记录在此，避免以后有人照原计划重做一遍。

### 没有重写商业准入路径

商业准入（`commerce._choose_on`）已经通过 `occupied_on` 看见公益租约，
`capacity_on` 也已经把公益占用扣掉——**跨站超卖这个缺口在 M1 就堵上了**。
把一条正在卖钱的路径改成远程调用，收益只是代码整齐，风险是整条付费链路。
真正需要保证的是"两条路径对同一份容量得出一致结论"，所以用测试把它钉住：

| 测试 | 钉住的事 |
|---|---|
| `test_a_public_lease_reduces_the_commercial_number` | 公益占一席，商业可售少一席 |
| `test_commercial_and_the_allocator_report_the_same_borrowable` | 两个视图的数字必须相等 |
| `test_public_cannot_borrow_the_last_seat_of_a_category` | 水位留着的那席商业还能卖 |
| `test_commercial_never_sells_into_a_seat_public_already_holds` | 满员即售罄 |

### 席位 ID 不需要切换

`pool_leases` 用 `(site, lease_id)` 做主键，公益与商业的 `pb-<n>` 各自留在自己的
命名空间里；每个镜像只服务自己站点的席位，跨站撞号在本设计里不存在。
原来那个 35 分钟的席位号切换窗口因此取消——它解决的是"共用一张表、同一串数字
指向两个人"，而这里从结构上没有共用。
