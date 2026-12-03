# 席位 ID 切换 Runbook（Phase 3 · 任务 2.4 的数据部分）

前置：`SEAT_ID_COLLISION_AUDIT.md`（36/36 商业 ID 与公益撞号）
代码：`mirror/control/mirror_control/seat_ids.py`

> **本文档是操作手册，不是设计。** 每一步都有"期望结果"和"不满足就停"的判据。

---

## 0. 不可协商的前置

| # | 条件 | 不满足的后果 |
|---|---|---|
| P1 | 商业与公益的写入方都能被**同时停写**（维护窗口） | 迁移期间新增行会落在旧命名空间，映射漏行 |
| P2 | 两个库都有**不可变快照**（`VACUUM INTO` 或文件级拷贝） | 无法回滚 |
| P3 | 映射表已生成且**哈希固定**（内容不可变） | 迟到的映射会把新行卷进来 |
| P4 | 探针全绿（`host_probe.py` 五项） | 出问题无法区分"迁移坏了"还是"本来就坏" |

---

## 1. 生成映射表（只读，可在生产直接跑）

```sql
-- 商业：席位 ID → 新的 c-<id>
SELECT DISTINCT 'pb-' || owner_id AS legacy, 'c-' || owner_id AS modern
FROM pb_leases;
-- 公益：全部重写为 p-<id>（它们原本就不与商业共享语义，但仍需统一形式）
SELECT 'pb-' || id, 'p-' || id FROM pb_owners;
```

产物：`seat-id-map.json`，键为旧的 `pb-<id>`，值为 `{site, modern}`。

**冲突即停**：同一个 `pb-<id>` 出现两条不同的 `site`，说明映射生成有误（当前审计为 36 个重叠 ID，全部应解析为 `commercial` 的 `c-<id>`，公益侧另起 `p-<id>`）。

计算映射内容的哈希并记录：

```bash
sha256sum seat-id-map.json | tee seat-id-map.sha256
```

---

## 2. 停写

```bash
# 两站同时进入维护（顺序：先公益后商业，与迁移顺序一致）
docker stop chatshare-public-production-mirror-1
docker stop commercial-production-mirror
```

期望：`docker ps` 中两个 mirror 均不在运行；探针立即报警（这是**预期**的报警，不是故障）。

---

## 3. 快照

```bash
# 商业
sqlite3 /state/mirror.sqlite3 "VACUUM INTO '/state/mirror.before-seat-cutover.sqlite3'"
# 公益
sqlite3 /public-state/public.sqlite3 "VACUUM INTO '/public-state/public.before-seat-cutover.sqlite3'"
```

校验：两个快照文件存在且大小接近源库。

---

## 4. 迁移（单事务）

```sql
BEGIN IMMEDIATE;
-- 商业：pb_<owner> → c_<owner>，同时改绑定
UPDATE pb_leases SET lease_id = 'c-' || owner_id WHERE lease_id LIKE 'pb-%';
-- 公益：pb_<owner> → p_<owner>
UPDATE pb_leases SET lease_id = 'p-' || owner_id WHERE lease_id LIKE 'pb-%';
-- 绑定的旧形式 b-<owner> 同样改写，见 §5 的守卫
COMMIT;
```

**注意**：`pb_tickets`、`pb_tasks` 等外键指向 `lease_id` 的表必须在同一事务里一起改，否则会出现"票指向不存在的席位"。迁移脚本必须**枚举所有引用 seat 的列**，而不是只改 `pb_leases`。

---

## 5. 守卫（迁移后立即跑）

```sql
-- 必须为 0：任何残留的旧形式
SELECT COUNT(*) FROM pb_leases WHERE lease_id LIKE 'pb-%';
-- 必须为 0：跨站拼错（商业库里出现 p-，公益库里出现 c-）
SELECT COUNT(*) FROM pb_leases WHERE lease_id LIKE 'p-%';   -- 商业库
SELECT COUNT(*) FROM pb_leases WHERE lease_id LIKE 'c-%';   -- 公益库
```

任一不为 0 → **回滚**（§7），不要继续。

---

## 6. 启服与验证

```bash
docker start chatshare-public-production-mirror-1
docker start commercial-production-mirror
```

逐项验证（缺一不可）：

| # | 断言 | 期望 |
|---|---|---|
| V1 | 探针五项 | 全绿 |
| V2 | `capacity-view` 接口 | `totals` 与迁移前一致（30/21/6） |
| V3 | 公益入席一次 | 新建的席位形如 `p-<id>` |
| V4 | 商业入席一次 | 新建的席位形如 `c-<id>` |
| V5 | 旧 pass 访问 | 403（旧 ID 已失效，**不允许**双解） |
| V6 | 跨站越权 N1–N8 | 全绿 |

---

## 7. 回滚

```bash
docker stop chatshare-public-production-mirror-1 commercial-production-mirror
cp /state/mirror.before-seat-cutover.sqlite3 /state/mirror.sqlite3
cp /public-state/public.before-seat-cutover.sqlite3 /public-state/public.sqlite3
docker start chatshare-public-production-mirror-1 commercial-production-mirror
```

回滚后必须复验 V1–V2；**V5 会变成"旧 pass 可用"**，这是回滚后的正确状态，不要误判为漏洞。

---

## 8. 时间盒

| 步骤 | 预算 | 超时动作 |
|---|---|---|
| 停写 | 2 分钟 | 停止，不继续 |
| 快照 | 5 分钟 | 停止，不继续 |
| 迁移事务 | 10 分钟 | 回滚 |
| 守卫 | 1 分钟 | 回滚 |
| 启服验证 | 15 分钟 | 回滚 |

总预算 **35 分钟**。超过即回滚，不在维护窗口里调试。

---

## 9. 为什么不能分批

分批期间同一个 `pb-12` 会同时存在于两个库、指向两个人，而 pass 已经签发出去。
**部分迁移 = 部分越权**，比不迁移更危险。这是本文档唯一的硬性要求。
