"""席位标识的编解码与撞号检测（Phase 2 · 任务 2.4）。

每条用例都对应一个"如果它错了，用户会看到什么"。
"""
import pytest

from mirror_control import seat_ids


def test_legacy_id_carries_no_ownership():
    """旧形式解析得出来，但**不告诉你属于哪个站**。

    如果这里返回一个默认站点，两个库的 `pb-12` 就会被当成同一个人——
    合并后任何"按席位查"的授权判断都会查到对方的会话。
    """
    parsed = seat_ids.parse("pb-12")
    assert isinstance(parsed, seat_ids.LegacySeat)
    assert parsed.owner_id == 12
    assert not isinstance(parsed, seat_ids.Seat)


def test_legacy_id_requires_explicit_site_to_become_a_seat():
    legacy = seat_ids.parse("pb-12")
    assert legacy.owned_by("commercial").raw == "c-12"
    assert legacy.owned_by("public").raw == "p-12"
    # 同一个数字，两个不同的人。这正是必须迁移的原因。
    assert legacy.owned_by("commercial") != legacy.owned_by("public")


def test_prefixed_ids_round_trip():
    for site, expected in (("commercial", "c-7"), ("public", "p-7")):
        seat = seat_ids.Seat(site=site, owner_id=7)
        assert seat.raw == expected
        assert seat_ids.parse(expected) == seat


def test_binding_ids_do_not_collide_with_legacy_bindings():
    """`bc-7` / `bp-7` 与旧 `b-7` 不会互相匹配。

    绑定校验一旦把一个站当成另一个站，`tab_binding` 会认为"文档已切换"而
    放行——那是静默的越权，不会报错。
    """
    assert seat_ids.Seat("commercial", 7).binding == "bc-7"
    assert seat_ids.Seat("public", 7).binding == "bp-7"
    assert not seat_ids.LEGACY_BINDING_PATTERN.match(seat_ids.Seat("public", 7).binding)
    assert seat_ids.LEGACY_BINDING_PATTERN.match("b-7")


@pytest.mark.parametrize("raw", ["", "pb-", "pb-x", "c-", "x-1", "pb-1-2", " c-1", None, 12])
def test_unrecognised_shapes_raise_instead_of_returning_none(raw):
    """未知形状必须抛错。

    返回 None 会退化成"无归属"，而无归属在授权判断里通常等于放行。
    """
    with pytest.raises(seat_ids.InvalidSeat):
        seat_ids.parse(raw)


def test_format_rejects_unknown_site_and_negative_owner():
    with pytest.raises(seat_ids.InvalidSeat):
        seat_ids.format_seat("benefit", 1)
    with pytest.raises(seat_ids.InvalidSeat):
        seat_ids.format_seat("public", -1)


def test_collisions_are_the_intersection_sorted():
    found = seat_ids.collisions([1, 2, 3], [3, 4, 1])
    assert [c.owner_id for c in found] == [1, 3]
    assert [c.legacy for c in found] == ["pb-1", "pb-3"]
    assert found[0].commercial() == "c-1" and found[0].public() == "p-1"


def test_no_collisions_when_ledgers_are_disjoint():
    assert seat_ids.collisions([1, 2], [3, 4]) == []
