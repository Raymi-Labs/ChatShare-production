# TLA+ 状态图

## 借位协议（borrow_protocol.tla）

```mermaid
stateDiagram-v2
    direction LR

    [*] --> Idle : Init

    Idle --> Acquiring : Acquire(v)\n[occupied < SEATS_PER_ACCOUNT\n∧ no active lease for v]
    Acquiring --> Active : lease inserted\noccupied := occupied + 1

    Active --> Released : Release(v)\noccupied := occupied - 1

    Active --> Swept : Sweep\n[clock - idle_since >= IDLE_TTL]\noccupied := occupied - |expired|

    Released --> [*]
    Swept --> [*]

    state Active {
        [*] --> Holding
        Holding --> Holding : Tick\nclock := clock + 1
    }
```

**关键不变量**

| 编号 | 条件 | 违例场景 |
|------|------|----------|
| I1 | occupied ≤ SEATS_PER_ACCOUNT | 并发 Acquire 超出容量上限 |
| I2 | 同一访客活跃租约数 ≤ 1 | 重复 Acquire 同一 visitor 未 release |
| I3 | occupied ≥ 0 | sweep 计数与实际活跃数不一致时双重释放 |

**边界场景**：同一访客在 sweep 前和 sweep 时各触发一次 release，
若 release 未幂等检查 `released_at IS NULL`，occupied 会减两次变为 -1（I3 违例）。
Python 回放见 `test_tla_replay.py::test_pb_i3_double_release_idempotent`。

---

## 控制面分配协议（commerce_protocol.tla）

```mermaid
stateDiagram-v2
    direction LR

    [*] --> Empty : Init

    Empty --> Reserved : Reserve(s)\n[Occupied < CAPACITY\n∧ no active reservation for s]

    Reserved --> Activated : Activate(rid)\n[state=reserved ∧ rid not in active]
    Reserved --> Cancelled : Cancel(rid)

    Activated --> Revoked : Revoke(rid)\n|active| := |active| - 1

    Revoked --> [*]
    Cancelled --> [*]

    state Reserved {
        [*] --> Pending
        Pending --> Pending : another Reserve\n[Occupied < CAPACITY]
    }
```

**关键不变量**

| 编号 | 条件 | 违例场景 |
|------|------|----------|
| CC1 | \|active\| + \|reserved\| ≤ CAPACITY | reserve 时读到旧占用快照 |
| CC2 | 同一 rid 最多一个 active | 并发 activate 同一 reservation |
| CC3 | \|active\| ≥ 0 | revoke 未检查 active 存在性 |

**边界场景**：request_key 幂等键保证同一 `(client, kind, key)` 只执行一次；
若调用方用不同 request_key 对同一 reservation_id 调用 activate 两次，
两次都能通过幂等检查，但第二次会在 `active_grant_exists` 守卫上被阻断。
Python 回放见 `test_tla_replay.py::test_cc_i5_idempotent_activate_different_keys`。
