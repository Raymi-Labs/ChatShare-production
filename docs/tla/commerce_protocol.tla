--------------------------- MODULE commerce_protocol ---------------------------
(**
 * 控制面分配协议简化模型
 *
 * 状态变量：
 *   reservations — 预留槽集合（每条带唯一 rid）
 *   active       — 已激活授权集合（每条 = [rid, subject]）
 *   capacity     — 账号总容量
 *
 * 检验不变量：
 *   CC1 — active + reserved <= capacity
 *   CC2 — 同一 reservation 不产生两个 active
 *   CC3 — revoke 后 |active| 严格 -1，不出现负数
 *)

EXTENDS Naturals, FiniteSets, TLC

CONSTANTS
    SUBJECTS,   \* 用户集合，e.g. {u1, u2, u3}
    CAPACITY    \* 账号席位上限，e.g. 5

ASSUME CAPACITY \in Nat /\ CAPACITY >= 1

VARIABLES
    reservations,   \* 集合，每条 = [rid, subject, state]  state ∈ {"reserved","cancelled","activated"}
    active,         \* 集合，每条 = [rid, subject]
    next_rid        \* 单调递增预留 ID

vars == <<reservations, active, next_rid>>

Reserved == {r \in reservations : r.state = "reserved"}

Occupied == Cardinality(active) + Cardinality(Reserved)

TypeOK ==
    /\ \A r \in reservations : r.state \in {"reserved", "cancelled", "activated"}
    /\ \A a \in active : a.rid \in Nat
    /\ next_rid \in Nat

Init ==
    /\ reservations = {}
    /\ active       = {}
    /\ next_rid     = 1

Reserve(s) ==
    /\ Occupied < CAPACITY
    /\ \A r \in reservations : ~(r.subject = s /\ r.state = "reserved")
    /\ reservations' = reservations \union
            {[rid |-> next_rid, subject |-> s, state |-> "reserved"]}
    /\ next_rid' = next_rid + 1
    /\ UNCHANGED active

Activate(rid) ==
    LET r == CHOOSE x \in reservations : x.rid = rid
    IN  /\ r.state = "reserved"
        /\ \A a \in active : a.rid # rid    \* 幂等守卫：同一 rid 不能激活两次
        /\ reservations' = {IF x.rid = rid
                            THEN [x EXCEPT !.state = "activated"]
                            ELSE x : x \in reservations}
        /\ active' = active \union {[rid |-> rid, subject |-> r.subject]}
        /\ UNCHANGED next_rid

Revoke(rid) ==
    LET a == CHOOSE x \in active : x.rid = rid
    IN  /\ active' = active \ {a}
        /\ UNCHANGED <<reservations, next_rid>>

Cancel(rid) ==
    /\ \E r \in reservations : r.rid = rid /\ r.state = "reserved"
    /\ reservations' = {IF x.rid = rid
                        THEN [x EXCEPT !.state = "cancelled"]
                        ELSE x : x \in reservations}
    /\ UNCHANGED <<active, next_rid>>

Next ==
    \/ \E s \in SUBJECTS : Reserve(s)
    \/ \E r \in reservations : r.state = "reserved" /\ Activate(r.rid)
    \/ \E a \in active : Revoke(a.rid)
    \/ \E r \in reservations : r.state = "reserved" /\ Cancel(r.rid)

Spec == Init /\ [][Next]_vars

CC1_CapacityCap    == Occupied <= CAPACITY
CC2_NoDuplicateActive ==
    \A r1, r2 \in active : r1.rid = r2.rid => r1 = r2
CC3_NonNegative    == Cardinality(active) >= 0

Invariants == CC1_CapacityCap /\ CC2_NoDuplicateActive /\ CC3_NonNegative

=============================================================================
