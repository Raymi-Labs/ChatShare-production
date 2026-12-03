from gateway.chat_module_hints import route_hints
from gateway.chat_ui_policy import inject_chat_ui_policy


def shell(manifest='/cdn/assets/manifest-abc123.js'):
    return ('<html><head><script type="module" nonce="a&amp;b">'
            f'import "{manifest}";\n'
            + '\n'.join(f'window.__reactRouterRouteModules["{route}"] = await import('
                        f'window.__reactRouterManifest.routes["{route}"].module);'
                        for route in ('routes/_conversation', 'routes/_conversation._index'))
            + '</script></head></html>')


def test_current_build_discovery_precedes_original_module_without_reordering_it():
    source = shell()
    result = inject_chat_ui_policy(source)
    assert 'id="chatshare-route-hints" nonce="a&amp;b"' in result
    assert result.index('id="chatshare-route-hints"') < result.index('window.__reactRouterRouteModules')
    assert result.endswith(source.split('<head>', 1)[1])
    assert inject_chat_ui_policy(result) == result
    assert 'import "/cdn/assets/manifest-abc123.js";' in route_hints(source)
    assert 'manifest-next-build.js' in route_hints(shell('/cdn/assets/manifest-next-build.js'))


def test_unknown_build_or_unrelated_route_never_creates_speculative_requests():
    assert route_hints('<head><script type="module">import "/cdn/assets/manifest-x.js";</script></head>') == ''
    assert route_hints(shell().replace('routes/_conversation._index', 'routes/health')) == ''
    assert route_hints(shell('https://evil.test/manifest-x.js')) == ''
    assert route_hints(shell('/cdn/assets/../manifest-x.js')) == ''
    assert route_hints(shell().replace('type="module"', 'type="application/json"')) == ''


def test_browser_discovers_routes_early_but_executes_in_original_order():
    import subprocess
    from pathlib import Path
    result = subprocess.run(['node', 'tests/chat_module_hints_browser.cjs'],
                            cwd=Path(__file__).resolve().parents[1],
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr


def test_chinese_hint_is_exact_build_and_language_scoped_and_deduplicated():
    source = ('<html lang="zh-CN"><head><link rel="modulepreload" '
              'href="/cdn/assets/4813494d-k8irhwgyndslitf0.js" nonce="a&amp;b"></head></html>')
    hint = route_hints(source)
    assert hint.count('<link ') == 2
    assert route_hints(source.replace('k8irhwgyndslitf0', 'bspxpdlg97ryykno')).count('<link ') == 2
    assert '/cdn/assets/70025534-dre9h8ex55hm3n2o.js' in hint
    assert '/cdn/assets/04a8820c-nidi2mzu6wv9l7sn.js' in hint
    assert 'nonce="a&amp;b"' in hint
    assert route_hints(source.replace('zh-CN', 'en-US')) == ''
    assert route_hints(source.replace('k8irhwgyndslitf0', 'unknown-build')) == ''
    assert route_hints(source.replace('modulepreload', 'stylesheet')) == ''
    assert route_hints(source.replace('</head>', hint + '</head>')) == ''
