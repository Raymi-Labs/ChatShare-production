import pytest
from mirror.config import load_settings


def test_managed_control_enables_core_without_business_flags(monkeypatch,tmp_path):
    path=tmp_path/'unused.json';path.write_text('not valid json: must never be read in managed mode')
    monkeypatch.setenv('MIRROR_CREDS',str(path))
    monkeypatch.setenv('MIRROR_CONTROL','http://control.test')
    monkeypatch.setenv('MIRROR_CONTROL_KEY','synthetic-test-key')
    monkeypatch.delenv('MIRROR_SEAT_PAGE',raising=False)
    settings=load_settings()
    assert settings.managed_sessions and settings.control_ready
    assert settings.quota_off=='all'
    assert not settings.seat_page
    assert settings.cookies=={}


def test_configured_control_without_internal_key_fails_closed(monkeypatch):
    monkeypatch.setenv('MIRROR_CONTROL','http://control.test')
    monkeypatch.delenv('MIRROR_CONTROL_KEY',raising=False)
    with pytest.raises(ValueError,match='MIRROR_CONTROL_KEY'):
        load_settings()
