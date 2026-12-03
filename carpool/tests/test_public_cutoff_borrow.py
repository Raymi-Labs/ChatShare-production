"""A3: 公益站切断借号——CARPOOL_CONTROL_ALLOC 只警告，不影响启动。"""
import logging

from tests.conftest import add_public_account as add_account


def _build(db):
    from carpool.public_web import build
    add_account(db, 'plus')
    return build(db, origin='https://public.test',
                 mirror_origin='https://mirror.test', entry_key='test-key')


async def test_control_alloc_set_build_still_succeeds_with_warning(db, at, monkeypatch, caplog):
    monkeypatch.setenv('CARPOOL_CONTROL_ALLOC', '1')
    with caplog.at_level(logging.WARNING, logger='carpool.public'):
        app = _build(db)
    assert app is not None
    assert any('CARPOOL_CONTROL_ALLOC' in r.message for r in caplog.records)


async def test_control_alloc_unset_build_starts_without_warning(db, at, monkeypatch, caplog):
    monkeypatch.delenv('CARPOOL_CONTROL_ALLOC', raising=False)
    with caplog.at_level(logging.WARNING, logger='carpool.public'):
        app = _build(db)
    assert app is not None
    assert not any('CARPOOL_CONTROL_ALLOC' in r.message for r in caplog.records)
