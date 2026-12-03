"""Normalize the official Classic GPT-list shell into the Chat landing route.

Used only when the upstream account receives the merged Work application at /.
The official routing manifest still serves /gpts/mine with Classic's own build.
No account bootstrap, feature gates or credential identity are borrowed.
"""
import json
import re

_STREAM = re.compile(r'(window\.__reactRouterContext\.streamController\.enqueue\()("(?:[^"\\]|\\.)*")(\);)')


def chat_landing(document: str) -> str:
    changed = False

    def rewrite(match):
        nonlocal changed
        try:
            table = json.loads(json.loads(match[2]))
        except (ValueError, TypeError):
            return match[0]
        if not isinstance(table, list) or not table or not isinstance(table[0], dict):
            return match[0]
        root = {table[int(k[1:])]: v for k, v in table[0].items()}
        loaders = table[root['loaderData']]
        names = {table[int(k[1:])]: k for k in loaders}
        if set(names) != {'root', 'routes/gpts.mine'} or loaders[names['routes/gpts.mine']] != -5:
            raise ValueError('Unexpected Classic page loader')
        del loaders[names['routes/gpts.mine']]

        def add(value):
            table.append(value)
            return len(table) - 1

        false = add(False)
        flags = {f'_{add(name)}': false for name in (
            'shouldPrefetchModels', 'shouldPrefetchInternalModels',
            'shouldPrefetchStarterPrompts', 'shouldPrefetchHistory',
            'shouldPrefetchStarredConversations', 'shouldDeepLinkHomepageToNativeApp')}
        flags[f'_{add("prefetchSearchPromises")}'] = -7
        flags[f'_{add("prefetchSearch")}'] = -7
        loaders[f'_{add("routes/_conversation")}'] = add(flags)
        loaders[f'_{add("routes/_conversation._index")}'] = -5
        changed = True
        return match[1] + json.dumps(json.dumps(table, separators=(',', ':')) + '\n').replace('<', '\\u003c') + match[3]

    document = _STREAM.sub(rewrite, document)
    document, count = re.subn(
        r'window\.__reactRouterRouteModules\s*=\s*\{"root":(\w+),"routes/gpts\.mine":\w+\};',
        lambda m: 'window.__reactRouterRouteModules = {"root":' + m[1] + '};\n' + '\n'.join(
            f'window.__reactRouterRouteModules[{json.dumps(route)}] = await import('
            f'window.__reactRouterManifest.routes[{json.dumps(route)}].module);'
            for route in ('routes/_conversation', 'routes/_conversation._index')),
        document, count=1)
    if not changed or count != 1:
        raise ValueError('Classic Chat route cannot be prepared')
    return document
