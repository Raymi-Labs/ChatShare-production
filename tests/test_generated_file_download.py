"""Real mirror-context download response behind TLS-terminating nginx."""
import asyncio
import json
import pytest
from gateway import reverseProxy
from test_identity_scrub_policy import conversation_upstream, _proxy_request
from test_browser_session_rotation import bound_account


@pytest.mark.parametrize('tier', ['free', 'plus', 'pro'])
def test_generated_download_keeps_browser_https(bound_account, conversation_upstream, tier):
    path = 'backend-api/conversation/test-conversation/interpreter/download'
    conversation_upstream['body'] = json.dumps({'status': 'success', 'download_url':
        'https://chatgpt.com/backend-api/estuary/content?id=file-test&sig=opaque&cd=attachment'}).encode()
    request = _proxy_request(path)
    request.scope['scheme'] = 'http'
    request.scope['headers'] = [(k, v) for k, v in request.scope['headers'] if k != b'host'] + [
        (b'host', f'{tier}.chatshare.tv'.encode()), (b'x-forwarded-proto', b'https')]
    response = asyncio.run(reverseProxy.chatgpt_reverse_proxy(request, path))
    assert response.status_code == 200
    assert json.loads(response.body)['download_url'] == (
        f'https://{tier}.chatshare.tv/backend-api/estuary/content?id=file-test&sig=opaque&cd=attachment')
