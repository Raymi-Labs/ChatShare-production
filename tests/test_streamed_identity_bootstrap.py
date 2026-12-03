"""SSR query hydration must not race the mirror's projected session identity."""
import json
import subprocess

import pytest

from gateway import chatgpt


def _query(key, value):
    encoded = json.dumps(json.dumps([key], separators=(',', ':')))
    return (f'window.__REACT_QUERY_CACHE__[{encoded}] = Promise.withResolvers();\n'
            f'window.__REACT_QUERY_CACHE__[{encoded}].resolve(({value}));\n')


@pytest.mark.parametrize('tier', ['plus', 'pro'])
def test_streamed_identity_uses_sanitized_network_fallback_and_preserves_models(tier):
    # The official frontend compares account-status against client-bootstrap,
    # and reloads when its account id differs. SSR streams bypass API rewriting.
    script = ''.join([
        _query('user', '{id:"upstream-user",name:"Pool Owner"}'),
        _query('account-status', '{accounts:{"upstream-account":{}},account_ordering:["upstream-account"]}'),
        _query('account-optimized', '{account:{name:"Pool Owner"},features:["chat"]}'),
        _query('models', '{models:[{slug:"real-model"}]}'),
    ])
    session = {'user': {'id': 'local-user', 'name': 'ChatGPT'},
               'account': {'id': 'local-workspace', 'planType': tier}}
    bootstrap = '<script id="client-bootstrap">' + json.dumps({'session': session}) + '</script>'
    page = '<html>' + bootstrap + '<script nonce="observed">' + script + '</script></html>'
    result = chatgpt._rewrite_client_bootstrap(page, session)
    assert 'Pool Owner' not in result
    assert 'upstream-account' not in result
    assert _query('models', '{models:[{slug:"real-model"}]}') in result
    assert chatgpt._strip_streamed_identity_queries(result) == result
    # Execute the actual remaining JS, then model the observed official fallback:
    # absent cache promise -> normal sanitized API query; never a pending promise.
    javascript = result.split('<script nonce="observed">')[1].split('</script>')[0]
    run = subprocess.run(['node', '-e', '''
const assert=require('node:assert/strict');
global.window={__REACT_QUERY_CACHE__:{}};
''' + javascript + '''
for (const key of ['user','account-status','account-optimized'])
  assert.equal(window.__REACT_QUERY_CACHE__[JSON.stringify([key])],undefined);
window.__REACT_QUERY_CACHE__['["models"]'].promise.then(value=>assert.equal(value.models[0].slug,'real-model'));
'''], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr


def test_unrelated_scripts_and_query_values_are_not_rewritten():
    page = '<script>const example="account-status";const user={name:"Document author"};</script>'
    assert chatgpt._strip_streamed_identity_queries(page) == page


def test_multiline_identity_stream_is_removed_without_partial_javascript():
    # Multiline values must not leave a dangling object literal or identity.
    page = '<script>' + _query('user', '{\nname:"Pool Owner"\n}') + '</script>'
    assert 'Pool Owner' not in chatgpt._strip_streamed_identity_queries(page)


def test_nested_serialized_values_do_not_truncate_neighboring_preloads():
    script = _query('user', '{name:"A;\\\"B",extra:(()=>({items:[1,2]}))()}')
    models = _query('models', '{models:[{slug:"model;with-semicolon"}]}')
    result = chatgpt._strip_streamed_identity_queries('<script>' + script + models + '</script>')
    assert result == '<script>\n\n' + models + '</script>'


def test_incomplete_identity_stream_fails_closed_in_page_renderer():
    from gateway.frontend_sync import FrontendSessionError
    page = '<script id="client-bootstrap">{"session":{}}</script>'
    page += '<script>window.__REACT_QUERY_CACHE__["[\\"user\\"]"].resolve(({name:"Owner"})</script>'
    with pytest.raises(FrontendSessionError, match='identity hydration'):
        chatgpt._rewrite_client_bootstrap(page, {})


@pytest.mark.parametrize('tier', ['free', 'plus', 'pro'])
def test_mirror_bootstrap_uses_official_chinese_catalog_without_losing_config(tier):
    session = {'user': {'id': 'local-user'}, 'account': {'id': 'local', 'planType': tier}}
    config = {'session': session, 'locale': 'en-US', 'features': ['chat'], 'cluster': 'test'}
    page = '<html lang="en-US"><script id="client-bootstrap">' + json.dumps(config) + '</script></html>'
    result = chatgpt._rewrite_client_bootstrap(page, session)
    bootstrap = json.loads(result.split('<script id="client-bootstrap">')[1].split('</script>')[0])
    assert bootstrap['locale'] == 'zh-CN'
    assert '<html lang="zh-CN">' in result
    assert bootstrap['features'] == ['chat']
    assert bootstrap['cluster'] == 'test'
    assert chatgpt._rewrite_client_bootstrap(result, session) == result
