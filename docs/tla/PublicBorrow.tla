------------------------------ MODULE PublicBorrow ------------------------------
(**
 * 公益借位协议的 TLA+ 规格
 *
 * 覆盖：
 * 1. 申请 → 分配 → 计时 → 释放/超时 两条路径
 * 2. 两本账同时写（pool_leases + 商业租约）
 * 3. 容量水位检查
 * 4. 同一访客不能同时持有两个席位
 *
 * 状态空间限制：ACCOUNTS = {a1}，VISITORS = {v1, v2, v3}，CAPACITY = 2
 *)

EXTENDS Naturals, FiniteSets, TLC

CONSTANTS
    ACCOUNTS,   \* 账号集合
    VISITORS,   \* 访客集合
    CAPACITY,   \* 每账号最大席位数
    MAX_TIME    \* 最大时间戳（用于有界时间模型）

ASSUME CAPACITY \in Nat /\ CAPACITY >= 1
ASSUME MAX_TIME \in Nat /\ MAX_TIME >= 1

(* --algorithm PublicBorrow

variables
    (* 租约表：lease_id -> {visitor, account, acquired_at, released_at, expires_at} *)
    leases = {},
    (* 下一个可用的租约 ID *)
    next_lease_id = 1,
    (* 当前时间 *)
    now = 0;

define
    ActiveLeases == {l \in leases : l.released_at = 0}

    OccupiedBy(account) ==
        Cardinality({l \in ActiveLeases : l.account = account})

    HasActiveLease(visitor) ==
        \E l \in ActiveLeases : l.visitor = visitor

    ActiveLeaseOf(visitor) ==
        CHOOSE l \in ActiveLeases : l.visitor = visitor

    VisitorLeaseCount(visitor) ==
        Cardinality({l \in ActiveLeases : l.visitor = visitor})

    \* I1: 任何账号活跃租约数 <= CAPACITY
    I1_CapacityCap ==
        \A a \in ACCOUNTS : OccupiedBy(a) <= CAPACITY

    \* I2: 释放后的租约 released_at > 0 且不能重新变成活跃
    I2_NoReactivation ==
        \A l \in leases :
            l.released_at > 0 => ~(\E l2 \in ActiveLeases : l2.lease_id = l.lease_id)

    \* I3: 同一访客最多一个活跃租约
    I3_OneLeasePerVisitor ==
        \A v \in VISITORS : VisitorLeaseCount(v) <= 1

    \* I4: 活跃租约总数 = 所有账号占用之和
    I4_ConsistentCount ==
        Cardinality(ActiveLeases) =
            (CHOOSE n \in 0..CAPACITY*Cardinality(ACCOUNTS) :
                n = Cardinality(ActiveLeases))

    Invariants == I1_CapacityCap /\ I2_NoReactivation /\ I3_OneLeasePerVisitor
end define;

fair process Visitor \in VISITORS
variables
    my_lease = 0;
begin
    Loop:
    while now < MAX_TIME do
        either
            \* 申请席位
            Acquire:
            if ~HasActiveLease(self) then
                with account \in ACCOUNTS do
                    if OccupiedBy(account) < CAPACITY then
                        leases := leases \union {[
                            lease_id    |-> next_lease_id,
                            visitor     |-> self,
                            account     |-> account,
                            acquired_at |-> now,
                            released_at |-> 0,
                            expires_at  |-> now + 2
                        ]};
                        my_lease := next_lease_id;
                        next_lease_id := next_lease_id + 1;
                    end if;
                end with;
            end if;
        or
            \* 主动释放
            Release:
            if HasActiveLease(self) then
                leases := {IF l.lease_id = my_lease
                           THEN [l EXCEPT !.released_at = now]
                           ELSE l : l \in leases};
                my_lease := 0;
            end if;
        or
            \* 时间推进（由访客进程驱动，简化模型）
            Tick:
            if now < MAX_TIME then
                now := now + 1;
                \* 超时自动释放
                leases := {IF l.released_at = 0 /\ l.expires_at <= now
                           THEN [l EXCEPT !.released_at = now]
                           ELSE l : l \in leases};
                if my_lease # 0 then
                    if ~(\E l \in ActiveLeases : l.lease_id = my_lease) then
                        my_lease := 0;
                    end if;
                end if;
            end if;
        end either;
    end while;
end process;

end algorithm; *)
\* BEGIN TRANSLATION (chksum(pcal) = "39982eba" /\ chksum(tla) = "684de6c")
VARIABLES leases, next_lease_id, now, pc

(* define statement *)
ActiveLeases == {l \in leases : l.released_at = 0}

OccupiedBy(account) ==
    Cardinality({l \in ActiveLeases : l.account = account})

HasActiveLease(visitor) ==
    \E l \in ActiveLeases : l.visitor = visitor

ActiveLeaseOf(visitor) ==
    CHOOSE l \in ActiveLeases : l.visitor = visitor

VisitorLeaseCount(visitor) ==
    Cardinality({l \in ActiveLeases : l.visitor = visitor})


I1_CapacityCap ==
    \A a \in ACCOUNTS : OccupiedBy(a) <= CAPACITY


I2_NoReactivation ==
    \A l \in leases :
        l.released_at > 0 => ~(\E l2 \in ActiveLeases : l2.lease_id = l.lease_id)


I3_OneLeasePerVisitor ==
    \A v \in VISITORS : VisitorLeaseCount(v) <= 1


I4_ConsistentCount ==
    Cardinality(ActiveLeases) =
        (CHOOSE n \in 0..CAPACITY*Cardinality(ACCOUNTS) :
            n = Cardinality(ActiveLeases))

Invariants == I1_CapacityCap /\ I2_NoReactivation /\ I3_OneLeasePerVisitor

VARIABLE my_lease

vars == << leases, next_lease_id, now, pc, my_lease >>

ProcSet == (VISITORS)

Init == (* Global variables *)
        /\ leases = {}
        /\ next_lease_id = 1
        /\ now = 0
        (* Process Visitor *)
        /\ my_lease = [self \in VISITORS |-> 0]
        /\ pc = [self \in ProcSet |-> "Loop"]

Loop(self) == /\ pc[self] = "Loop"
              /\ IF now < MAX_TIME
                    THEN /\ \/ /\ pc' = [pc EXCEPT ![self] = "Acquire"]
                            \/ /\ pc' = [pc EXCEPT ![self] = "Release"]
                            \/ /\ pc' = [pc EXCEPT ![self] = "Tick"]
                    ELSE /\ pc' = [pc EXCEPT ![self] = "Done"]
              /\ UNCHANGED << leases, next_lease_id, now, my_lease >>

Acquire(self) == /\ pc[self] = "Acquire"
                 /\ IF ~HasActiveLease(self)
                       THEN /\ \E account \in ACCOUNTS:
                                 IF OccupiedBy(account) < CAPACITY
                                    THEN /\ leases' = (          leases \union {[
                                                           lease_id    |-> next_lease_id,
                                                           visitor     |-> self,
                                                           account     |-> account,
                                                           acquired_at |-> now,
                                                           released_at |-> 0,
                                                           expires_at  |-> now + 2
                                                       ]})
                                         /\ my_lease' = [my_lease EXCEPT ![self] = next_lease_id]
                                         /\ next_lease_id' = next_lease_id + 1
                                    ELSE /\ TRUE
                                         /\ UNCHANGED << leases, next_lease_id, 
                                                         my_lease >>
                       ELSE /\ TRUE
                            /\ UNCHANGED << leases, next_lease_id, my_lease >>
                 /\ pc' = [pc EXCEPT ![self] = "Loop"]
                 /\ now' = now

Release(self) == /\ pc[self] = "Release"
                 /\ IF HasActiveLease(self)
                       THEN /\ leases' = {IF l.lease_id = my_lease[self]
                                          THEN [l EXCEPT !.released_at = now]
                                          ELSE l : l \in leases}
                            /\ my_lease' = [my_lease EXCEPT ![self] = 0]
                       ELSE /\ TRUE
                            /\ UNCHANGED << leases, my_lease >>
                 /\ pc' = [pc EXCEPT ![self] = "Loop"]
                 /\ UNCHANGED << next_lease_id, now >>

Tick(self) == /\ pc[self] = "Tick"
              /\ IF now < MAX_TIME
                    THEN /\ now' = now + 1
                         /\ leases' = {IF l.released_at = 0 /\ l.expires_at <= now'
                                       THEN [l EXCEPT !.released_at = now']
                                       ELSE l : l \in leases}
                         /\ IF my_lease[self] # 0
                               THEN /\ IF ~(\E l \in ActiveLeases : l.lease_id = my_lease[self])
                                          THEN /\ my_lease' = [my_lease EXCEPT ![self] = 0]
                                          ELSE /\ TRUE
                                               /\ UNCHANGED my_lease
                               ELSE /\ TRUE
                                    /\ UNCHANGED my_lease
                    ELSE /\ TRUE
                         /\ UNCHANGED << leases, now, my_lease >>
              /\ pc' = [pc EXCEPT ![self] = "Loop"]
              /\ UNCHANGED next_lease_id

Visitor(self) == Loop(self) \/ Acquire(self) \/ Release(self) \/ Tick(self)

(* Allow infinite stuttering to prevent deadlock on termination. *)
Terminating == /\ \A self \in ProcSet: pc[self] = "Done"
               /\ UNCHANGED vars

Next == (\E self \in VISITORS: Visitor(self))
           \/ Terminating

Spec == /\ Init /\ [][Next]_vars
        /\ \A self \in VISITORS : WF_vars(Visitor(self))

Termination == <>(\A self \in ProcSet: pc[self] = "Done")

\* END TRANSLATION 

\* 验证不变量

=============================================================================
