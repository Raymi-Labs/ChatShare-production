# Phase 2 生产证据（2026-11-20）

本文档只记录**可复核的事实**：提交号、部署镜像、生产断言输出。设计见
`POOL_UNIFICATION_FINAL.md`。

---

## 1. 部署清单

| 服务 | 镜像 | 提交 |
|---|---|---|
| 商业控制面 | `chatshare-control:p2-b` | `5c546dab` + 后续模块提交 |
| 商业镜像 | `chatshare-mirror:subscribe-fix` | 待 N5/N8 修复后更新 |
| 公益镜像 | `chatshare-public-mirror:diag-13da4e28` | `13da4e28` |

回滚点（容器保留，未删除）：

- `commercial-production-control-before-capacity-<ts>`
- `commercial-production-mirror-before-subscribe-<ts>`
- `chatshare-public-mirror:admission-5ffaa2c6` / `quota-340bef4b`

---

## 2. 生产断言（控制面）

命令：

```bash
docker exec -e MANAGEMENT_KEY=... -e PYTHONPATH=/app -w /app \
  commercial-production-control python /tmp/phase2_control.py --base http://127.0.0.1:8910
```

真实输出：

```
PASS A1 per-account formula accounts=6
PASS A2 totals borrowable=6 capacity=30 occupied=21
PASS A6 replay deterministic occupied=2
RESULT PASS
```

逐账号（`capacity-view`）：

| 账号 | C | O | R | B |
|---|---|---|---|---|
| 34089f9c | 5 | 5 | 1 | 0 |
| ad8c5ae9 | 5 | 5 | 1 | 0 |
| b5d96623 | 5 | 1 | 1 | 3 |
| ce0373ce | 5 | 5 | 1 | 0 |
| dcf69745 | 5 | 4 | 1 | 0 |
| dd4588db | 5 | 1 | 1 | 3 |

`dcf69745` 是预留水位生效的直接证据：4 人占用时，`R=1` 让可借为 0。

---

## 3. 席位 ID 撞号（迁移硬约束）

生产只读审计：商业 36 个席位 ID **全部**与公益重叠（100%），即旧命名空间
`pb-<id>` 完全不可判定归属。详见 `SEAT_ID_COLLISION_AUDIT.md`。

---

## 4. 越权负例

`mirror/tests/test_unification_isolation.py` 覆盖 N1–N8。首轮结果：
**6 通过，2 真实漏洞**（N5 WS topic 越权、N8 未知 Host 被服务），修复进行中。

---

## 5. 服务健康（部署后）

| 检查 | 结果 |
|---|---|
| chat.chatshare.tv | 401（入口墙） |
| mirror.chatshare.tv | 401（入口墙） |
| public.chatshare.tv | 200 |
| chatshare.tv | 200 |
| 逐 host 探针 5 项 | 全绿 |
| 控制面 10 分钟请求 | 442 次，无 Traceback |

---

## 6. 测试总量

| 套件 | 数量 |
|---|---|
| 控制面 | 415 passed |
| 商业镜像 | 1650 passed / 2 failed（N5、N8 待修） |
| 公益镜像 | 1582 passed |
| 三层验收（L1/L2/L3） | L1 3 通过 4 显式跳过；L2 2149 通过；L3 8 通过 |

---

## 7. 终局（2026-11-20 部署后）

| 项 | 状态 |
|---|---|
| 2.1 代码收敛 | ✅ 7 处移植（各带反证测试），报告见 `MIRROR_CONVERGENCE.md` |
| N5 WS topic 越权 | ✅ 已修：订阅准入 + 帧时复核，双判据 `book.owns` |
| N8 未知 Host | ✅ 已修：`route_of` 改白名单，应用层 444 |
| 三层验收 | ✅ L1 3 通过 / 4 显式跳过；L2 2306 通过；L3 8 通过 |
| 商业镜像 | `chatshare-mirror:p2-7249d39b` |
| 商业控制面 | `chatshare-control:p2-b` |

### 仍未做（属 Phase 3）

- **席位 ID 数据切换**：runbook 就绪（`SEAT_ID_CUTOVER_RUNBOOK.md`），未执行。
- **分配器接线**：`Allocator` 已实现并测试，但**尚未接入线上请求路径**——生产分配行为未改变。
- **公益侧切换到统一镜像**：Phase 3 的迁移步骤，未开始。

这三项都不是 Phase 2 的实现任务，而是"让新代码接管流量"的迁移动作。
