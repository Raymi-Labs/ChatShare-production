"""Discover Classic Chat's two required routes before the root module executes."""
from html import escape
from html.parser import HTMLParser
import re

_MANIFEST = re.compile(r'''import\s+["'](/cdn/assets/manifest-[A-Za-z0-9_-]+\.js)["']\s*;''')
_ROUTES = ('routes/_conversation', 'routes/_conversation._index')
# Verified immutable import chain, not a guess across builds: this core imports
# this locale loader, whose zh-CN branch imports this exact message module.
# Unknown core versions retain official discovery. Provenance: perf/报告.md.
_CHINESE_MODULES = {
    '/cdn/assets/4813494d-k8irhwgyndslitf0.js': (
        '/cdn/assets/70025534-dre9h8ex55hm3n2o.js',
        '/cdn/assets/04a8820c-nidi2mzu6wv9l7sn.js',
    ),
    '/cdn/assets/4813494d-bspxpdlg97ryykno.js': (
        '/cdn/assets/70025534-dre9h8ex55hm3n2o.js',
        '/cdn/assets/04a8820c-nidi2mzu6wv9l7sn.js',
    ),
}


def chinese_dependencies(paths):
    """Public immutable dependencies for a positively identified core build."""
    known = set(paths)
    return tuple(dict.fromkeys(path for core, modules in _CHINESE_MODULES.items()
                               if core in known for path in modules))


class _Modules(HTMLParser):
    def __init__(self):
        super().__init__()
        self.attrs = None
        self.parts = []
        self.hint = ''
        self.language = None
        self.preloads = {}

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == 'html':
            self.language = values.get('lang')
        if tag == 'link' and values.get('rel') == 'modulepreload':
            self.preloads[values.get('href')] = values.get('nonce')
        if tag == 'script':
            self.attrs = values if values.get('type') == 'module' and not values.get('src') else None
            self.parts = []

    def handle_data(self, data):
        if self.attrs is not None:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag != 'script' or self.attrs is None:
            return
        source = ''.join(self.parts)
        manifest = _MANIFEST.search(source)
        # Only the existing Classic-to-Chat conversion needs these hints.
        # Other pages/builds retain their original loading path.
        if manifest and all(
            f'window.__reactRouterRouteModules["{route}"] = await import('
            f'window.__reactRouterManifest.routes["{route}"].module);' in source
            for route in _ROUTES
        ):
            nonce = self.attrs.get('nonce')
            attr = f' nonce="{escape(nonce, quote=True)}"' if nonce else ''
            self.hint = f'<script type="module" id="chatshare-route-hints"{attr}>import "{manifest[1]}";\n' + r'''
for (const id of ["routes/_conversation", "routes/_conversation._index"]) {
  const href = window.__reactRouterManifest?.routes?.[id]?.module;
  if (typeof href !== 'string' || !/^\/cdn\/assets\/[A-Za-z0-9_.-]+\.js$/.test(href)) continue;
  if (Array.from(document.querySelectorAll('link[rel="modulepreload"]')).some(link => link.getAttribute('href') === href)) continue;
  const link = document.createElement('link');
  link.rel = 'modulepreload'; link.href = href;
  document.head.append(link);
}
</script>'''
        self.attrs = None


def route_hints(document: str) -> str:
    """Discover route paths live; hint locale only for its verified exact build."""
    parser = _Modules()
    parser.feed(document)
    locale = []
    if parser.language == 'zh-CN':
        for source, modules in _CHINESE_MODULES.items():
            if source not in parser.preloads:
                continue
            nonce = parser.preloads[source]
            attr = f' nonce="{escape(nonce, quote=True)}"' if nonce else ''
            for path in modules:
                if path not in parser.preloads:
                    locale.append(f'<link rel="modulepreload" href="{path}"{attr}>')
                    parser.preloads[path] = nonce
    return ''.join(locale) + parser.hint
