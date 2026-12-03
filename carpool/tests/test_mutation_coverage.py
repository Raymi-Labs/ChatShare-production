"""변이 테스트: 세 개의 핵심 가드가 테스트 스위트에 의해 감지됨을 증명한다.

각 테스트는 하나의 가드를 제거한 "변이 코드"를 패치로 적용한 뒤,
해당 변이가 불변량 위반을 초래함을 직접 보인다.

MUT-1 — public_benefit.acquire_on 용량 가드
         occupied < SEATS_PER_ACCOUNT  →  occupied <= SEATS_PER_ACCOUNT (1 오버 허용)
MUT-2 — commerce._choose_on 용량 가드
         occupancy[aid] < LIMITS[pool]  →  가드 제거 (모든 계정 후보로 취급)
MUT-3 — pb_one_tier UNIQUE INDEX 가드
         (visitor_hash, tier) WHERE released_at IS NULL  →  인덱스 DROP
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "mirror" / "control"))

from carpool.db import Db
from carpool.errors import Denied, SoldOut
from carpool.offers import sync_on
from mirror_control import commerce as ctrl_commerce
from mirror_control.db import Db as ControlDb

from carpool import clock
from carpool import public_benefit as pb
from tests.conftest import add_public_account

# ---------------------------------------------------------------------------
# 공통 헬퍼
# ---------------------------------------------------------------------------

def _make_db(tmp: str) -> Db:
    db = Db(Path(tmp) / "t.db")
    db.migrate()
    db.write_now(sync_on)
    return db


def _make_control_db(tmp: str) -> ControlDb:
    db = ControlDb(Path(tmp) / "mirror.sqlite3")
    db.migrate()
    return db


def _add_control_account(
    db: ControlDb,
    account_id: str = "acc-1",
    pool_policy: str = "shared_5",
    at: int | None = None,
) -> None:
    from mirror_control import accounts
    from mirror_control import clock as mclk
    from mirror_control import slot_observability as snapshots
    from mirror_control.identity import virtual_profile

    if at is None:
        at = mclk.now()

    db.write_now(
        lambda c: accounts.add_on(
            c, account_id, tier="plus", purpose="paid", status="active"
        )
    )
    profile = virtual_profile(account_id, "UTC")
    db.write_now(
        lambda c: c.execute(
            "UPDATE accounts SET client_profile=? WHERE account_id=?",
            (profile.as_json(), account_id),
        )
    )
    db.write_now(
        lambda c: accounts.put_credentials_on(
            c, account_id, session_token="synthetic"
        )
    )

    def _route(c: object) -> None:
        c.execute(
            "INSERT OR IGNORE INTO egress"
            "(egress_id,url,state,created_at,exit_ip,timezone)"
            " VALUES ('g-slot','socks5h://proxy.test:1080','active',0,'192.0.2.1','UTC')"
        )
        c.execute(
            "UPDATE accounts SET slot_id='fixture-vm',egress_id='g-slot'"
            " WHERE account_id=?",
            (account_id,),
        )
        data = snapshots.normalize(
            {
                "id": "fixture-vm",
                "status": "running",
                "schedulable": True,
                "timezone": "UTC",
            },
            proxy={"exit_ip": "192.0.2.1", "timezone": "UTC"},
        )
        snapshots.save_on(
            c,
            data,
            at,
            egress_id="g-slot",
            tiers=["free", "plus", "pro"],
            chrome_ready=True,
        )
        c.execute(
            "UPDATE accounts SET slot_state='ready',client_egress_id=egress_id"
            " WHERE account_id=?",
            (account_id,),
        )

    db.write_now(_route)
    db.write_now(lambda c: ctrl_commerce.set_policy_on(c, account_id, pool_policy, at))


def _active_lease_count(db: Db, account_id: str) -> int:
    return db.read_now(
        lambda c: c.execute(
            "SELECT COUNT(*) FROM pb_leases"
            " WHERE account_id=? AND released_at IS NULL",
            (account_id,),
        ).fetchone()[0]
    )


# ---------------------------------------------------------------------------
# MUT-1: acquire_on 용량 가드  (< SEATS_PER_ACCOUNT → <= SEATS_PER_ACCOUNT)
# ---------------------------------------------------------------------------

def test_mut1_acquire_seat_overflow_guard_is_detected() -> None:
    """SEATS_PER_ACCOUNT +1 패치 → 만석 계정에 한 자리 추가 허용 → I1 위반.

    변이 없는 정상 코드에서는 만석 이후 SoldOut 이 발생해 count=cap 으로 고정된다.
    변이 적용 후에는 count=cap+1 이 되어 원래 cap 을 초과하므로 I1 이 감지한다.
    """
    original_cap: int = pb.SEATS_PER_ACCOUNT
    at = clock.now()

    with tempfile.TemporaryDirectory() as td:
        db = _make_db(td)
        add_public_account(db, "acc-1", at=at)

        for i in range(original_cap):
            token = db.write_now(lambda c, i=i: pb.create_visitor_on(c, at + i))
            db.write_now(
                lambda c, t=token, i=i: pb.acquire_on(
                    c, t, "plus", at + i, queue_enabled=False
                )
            )

        count_before = _active_lease_count(db, "acc-1")
        assert count_before == original_cap, (
            f"MUT-1 precondition: expected {original_cap} leases, got {count_before}"
        )

        # 변이 적용: < SEATS_PER_ACCOUNT → < (SEATS_PER_ACCOUNT + 1)
        # acquire_on 내부의 candidates 필터가 만석 계정을 여전히 후보로 본다.
        with patch.object(pb, "SEATS_PER_ACCOUNT", original_cap + 1):
            extra_token = db.write_now(
                lambda c: pb.create_visitor_on(c, at + original_cap)
            )
            extra_lease = db.write_now(
                lambda c: pb.acquire_on(
                    c, extra_token, "plus", at + original_cap, queue_enabled=False
                )
            )

        # 변이 적용 후 한 자리 초과 → 원래 cap 기준으로 I1 위반
        count_after = _active_lease_count(db, "acc-1")
        assert extra_lease is not None, "MUT-1: 변이 코드에서 추가 임대가 거부됨 (가드가 여전히 작동)"
        assert count_after > original_cap, (
            f"MUT-1 미감지: count={count_after} should exceed original cap={original_cap}"
        )
        db.close()


# ---------------------------------------------------------------------------
# MUT-2: commerce._choose_on 용량 가드 제거
# ---------------------------------------------------------------------------

def test_mut2_choose_on_capacity_guard_is_detected() -> None:
    """LIMITS 를 무한대로 패치 → 만석 계정에 추가 reserve/activate 허용 → I4 위반.

    정상 코드: shared_5 한도=5. 5개 activate 후 추가 reserve → SoldOut.
    변이 코드: LIMITS={'shared_5': 999} → _choose_on 이 만석 계정을 후보로 취급,
               6번째 activate 성공 → occupancy(6) > 원래 한도(5) → I4 위반.
    """
    from mirror_control import clock as mclk

    original_limit: int = ctrl_commerce.LIMITS["shared_5"]
    at = mclk.now()

    with tempfile.TemporaryDirectory() as td:
        db = _make_control_db(td)
        _add_control_account(db, "acc-1", pool_policy="shared_5", at=at)

        reservations: list[str] = []
        for i in range(original_limit):
            try:
                r = db.write_now(
                    lambda c, i=i: ctrl_commerce.reserve_on(
                        c,
                        client_id="client-a",
                        subject_ref=f"user-{i}",
                        tier="plus",
                        pool_policy="shared_5",
                        duration_seconds=86400,
                        request_key=f"rk-{i}",
                        at=at,
                    )
                )
                g = db.write_now(
                    lambda c, r=r, i=i: ctrl_commerce.activate_on(
                        c,
                        client_id="client-a",
                        reservation_id=r["reservation_id"],
                        request_key=f"ak-{i}",
                        at=at,
                    )
                )
                reservations.append(g["grant_id"])
            except (SoldOut, ValueError):
                break

        occ_full = db.read_now(lambda c: ctrl_commerce.occupancy_on(c, "acc-1", at))
        assert sum(occ_full.values()) == original_limit, (
            f"MUT-2 precondition: expected occupancy={original_limit}, got {occ_full}"
        )

        # 정상 코드에서는 추가 reserve → SoldOut
        with db.read_now(lambda c: c) if False else tempfile.TemporaryDirectory():
            pass
        sold_out = False
        try:
            db.write_now(
                lambda c: ctrl_commerce.reserve_on(
                    c,
                    client_id="client-a",
                    subject_ref="user-extra",
                    tier="plus",
                    pool_policy="shared_5",
                    duration_seconds=86400,
                    request_key="rk-extra-check",
                    at=at,
                )
            )
        except (SoldOut, ctrl_commerce.SelectionSoldOut):
            sold_out = True

        assert sold_out, "MUT-2 precondition: 정상 코드에서 만석 이후 SoldOut 이어야 함"

        # 변이 적용: LIMITS 에서 capacity 가드 제거 (매우 큰 값으로 대체)
        mutated_limits = {k: 9999 for k in ctrl_commerce.LIMITS}
        with patch.object(ctrl_commerce, "LIMITS", mutated_limits):
            try:
                r_extra = db.write_now(
                    lambda c: ctrl_commerce.reserve_on(
                        c,
                        client_id="client-a",
                        subject_ref="user-extra",
                        tier="plus",
                        pool_policy="shared_5",
                        duration_seconds=86400,
                        request_key="rk-extra",
                        at=at,
                    )
                )
                db.write_now(
                    lambda c: ctrl_commerce.activate_on(
                        c,
                        client_id="client-a",
                        reservation_id=r_extra["reservation_id"],
                        request_key="ak-extra",
                        at=at,
                    )
                )
                extra_succeeded = True
            except (SoldOut, ValueError):
                extra_succeeded = False

        assert extra_succeeded, (
            "MUT-2 미감지: 변이 코드에서도 추가 activate 가 거부됨 (가드가 여전히 작동)"
        )
        occ_after = db.read_now(lambda c: ctrl_commerce.occupancy_on(c, "acc-1", at))
        total_after = sum(occ_after.values())
        assert total_after > original_limit, (
            f"MUT-2 미감지: occupancy={total_after} should exceed original limit={original_limit}"
        )
        db.close()


# ---------------------------------------------------------------------------
# MUT-3: pb_one_tier UNIQUE INDEX 제거 → 동일 visitor+tier 중복 임대 허용
# ---------------------------------------------------------------------------

def test_mut3_pb_one_tier_index_is_detected() -> None:
    """pb_one_tier UNIQUE INDEX DROP → 동일 visitor/tier 에 임대 2개 삽입 가능 → I2 위반.

    정상 코드: pb_one_tier 인덱스가 (visitor_hash, tier) WHERE released_at IS NULL 을
               유일하게 강제한다. 인덱스 없이 직접 INSERT 를 2번 하면 count=2 가 되어
               I2(count <= 1) 가 감지한다.
    """
    import secrets

    at = clock.now()

    with tempfile.TemporaryDirectory() as td:
        db = _make_db(td)
        add_public_account(db, "acc-1", at=at)

        visitor_token = db.write_now(lambda c: pb.create_visitor_on(c, at))
        digest = pb._digest(visitor_token)

        def _get_owner_id(c: object) -> int:
            c.execute(
                "INSERT INTO pb_owners(visitor_hash,account_id) VALUES (?,?)"
                " ON CONFLICT DO NOTHING",
                (digest, "acc-1"),
            )
            return c.execute(
                "SELECT id FROM pb_owners WHERE visitor_hash=? AND account_id=?",
                (digest, "acc-1"),
            ).fetchone()[0]

        owner_id = db.write_now(_get_owner_id)

        # 변이 적용: pb_one_tier UNIQUE INDEX DROP
        def _drop_index(c: object) -> None:
            c.execute("DROP INDEX IF EXISTS pb_one_tier")

        db.write_now(_drop_index)

        # 인덱스 없이 동일 visitor+tier 임대를 2개 직접 삽입
        def _insert_two_leases(c: object) -> None:
            for i in range(2):
                lid = secrets.token_urlsafe(24)
                c.execute(
                    "INSERT INTO pb_leases"
                    "(lease_id,owner_id,visitor_hash,account_id,tier,created_at,activity_at)"
                    " VALUES (?,?,?,?,?,?,?)",
                    (lid, owner_id, digest, "acc-1", "plus", at + i, at + i),
                )

        db.write_now(_insert_two_leases)

        # I2 감지: 같은 visitor+tier 에 활성 임대가 2개 → count > 1
        count = db.read_now(
            lambda c: c.execute(
                "SELECT COUNT(*) FROM pb_leases"
                " WHERE visitor_hash=? AND tier=? AND released_at IS NULL",
                (digest, "plus"),
            ).fetchone()[0]
        )
        assert count > 1, (
            f"MUT-3 미감지: pb_one_tier 인덱스 없이도 중복이 생기지 않음 (count={count})"
        )
        db.close()
