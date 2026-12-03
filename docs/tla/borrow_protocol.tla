---------------------------- MODULE borrow_protocol ----------------------------
(**
 * 公益借位协议简化模型
 *
 * 覆盖：acquire、release、idle sweep 三条路径。
 * 检验不变量：
 *   I1 — 任何账号活跃租约数 <= SEATS_PER_ACCOUNT
 *   I2 — 同一访客同一档位最多一个未到期租约
 *   I3 — release 后 occupied 严格 -1，不出现负数
 *)

EXTENDS Naturals, FiniteSets, TLC

CONSTANTS
    VISITORS,           \* 访客集合，e.g. {v1, v2, v3}
    SEATS_PER_ACCOUNT,  \* 每账号最大席位数，e.g. 5
    IDLE_TTL            \* 空闲超时步数，e.g. 2

ASSUME SEATS_PER_ACCOUNT \in Nat /\ SEATS_PER_ACCOUNT >= 1
ASSUME IDLE_TTL \in Nat /\ IDLE_TTL >= 1

VARIABLES
    occupied,    \* 整型：当前活跃租约计数
    leases,      \* 租约集合，每条 = [visitor, active, idle_since]
    clock        \* 单调时钟

vars == <<occupied, leases, clock>>

TypeOK ==
    /\ occupied \in 0..SEATS_PER_ACCOUNT
    /\ \A l \in leases : l.visitor \in VISITORS /\ l.active \in BOOLEAN
    /\ clock \in Nat

Init ==
    /\ occupied = 0
    /\ leases   = {}
    /\ clock    = 0

ActiveFor(v) ==
    {l \in leases : l.visitor = v /\ l.active}

Acquire(v) ==
    /\ occupied < SEATS_PER_ACCOUNT
    /\ ActiveFor(v) = {}
    /\ leases'   = leases \union {[visitor |-> v, active |-> TRUE, idle_since |-> clock]}
    /\ occupied' = occupied + 1
    /\ UNCHANGED clock

Release(v) ==
    /\ ActiveFor(v) # {}
    /\ LET l == CHOOSE x \in leases : x.visitor = v /\ x.active
       IN  leases' = (leases \ {l}) \union {[l EXCEPT !.active = FALSE]}
    /\ occupied' = occupied - 1
    /\ UNCHANGED clock

Sweep ==
    LET expired == {l \in leases : l.active /\ (clock - l.idle_since) >= IDLE_TTL}
    IN  /\ expired # {}
        /\ leases'   = {IF l \in expired
                        THEN [l EXCEPT !.active = FALSE]
                        ELSE l : l \in leases}
        /\ occupied' = occupied - Cardinality(expired)
        /\ UNCHANGED clock

Tick ==
    /\ clock' = clock + 1
    /\ UNCHANGED <<occupied, leases>>

Next == \/ \E v \in VISITORS : Acquire(v) \/ Release(v)
        \/ Sweep
        \/ Tick

Spec == Init /\ [][Next]_vars

I1_CapacityCap     == occupied <= SEATS_PER_ACCOUNT
I2_OneLeasePerVisitor ==
    \A v \in VISITORS : Cardinality(ActiveFor(v)) <= 1
I3_NonNegative     == occupied >= 0

Invariants == I1_CapacityCap /\ I2_OneLeasePerVisitor /\ I3_NonNegative

=============================================================================
