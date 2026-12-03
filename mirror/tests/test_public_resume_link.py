from mirror.config import Settings
from starlette.requests import Request

from mirror import app, entry


def test_expired_public_conversation_link_preserves_only_safe_resume_id():
    settings = Settings(upstream_origin='https://upstream.test', proxy=None, cookies={}, user_agent='synthetic', originator='', managed_sessions=True, control_public='https://public.test')
    request = Request({'type':'http','method':'GET','path':'/c/old','headers':[(b'accept',b'text/html')], 'query_string':b''})
    assert app._no_pass('c/old', request, settings).headers['location'] == 'https://public.test/admin/access?resume=old'
    assert app._no_pass('c/../evil', request, settings).headers['location'] == 'https://public.test/admin/access'


def test_landed_destination_is_only_a_local_conversation_path():
    assert 'location.replace("/c/owned")' in entry.landed('/c/owned')
    for unsafe in ('https://evil.test', '//evil.test', '/c/../../evil', '/c/x?token=y', '/c/x";alert(1)'):
        assert 'location.replace("/")' in entry.landed(unsafe)
