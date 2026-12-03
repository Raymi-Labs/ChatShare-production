import json
import re

import pytest

from gateway.classic_frontend import chat_landing


def document(extra=False):
    table = [{'_1': 2}, 'loaderData', {'_3': 4, '_5': -5}, 'root', {}, 'routes/gpts.mine']
    if extra:
        table[2]['_6'] = -5
        table.append('unexpected-private-loader')
    return ('<script>window.__reactRouterContext.streamController.enqueue('
            + json.dumps(json.dumps(table) + '\n') + ');</script>'
            '<script type="module">window.__reactRouterRouteModules = '
            '{"root":route0,"routes/gpts.mine":route1};</script>')


def test_classic_landing_retains_stream_delimiter_and_loads_only_chat_routes():
    html = chat_landing(document())
    chunk = json.loads(re.search(r'enqueue\(("(?:[^"\\]|\\.)*")\);', html)[1])
    assert chunk.endswith('\n')  # turbo-stream frames require this delimiter
    table = json.loads(chunk)
    names = {table[int(k[1:])] for k in table[2]}
    assert names == {'root', 'routes/_conversation', 'routes/_conversation._index'}
    assert 'routes/gpts.mine":route1' not in html
    assert html.count('await import(') == 2


def test_classic_landing_rejects_unexpected_private_loader():
    with pytest.raises(ValueError, match='Unexpected Classic page loader'):
        chat_landing(document(extra=True))


def test_classic_landing_rejects_missing_route_modules():
    with pytest.raises(ValueError, match='cannot be prepared'):
        chat_landing(document().replace('"root":route0', '"root":other.root'))
