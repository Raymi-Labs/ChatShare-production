"""Remove upstream identity queries from optional React Query SSR hydration.

The official client falls back to its normal queryFn when a cache entry is
absent. Those network responses already use the mirror identity projection.
Keep model and other non-identity preloads, without evaluating upstream JS.
"""
import json
import re

_SCRIPT = re.compile(r'(<script\b[^>]*>)(.*?)(</script>)', re.S)
_QUERY_WRITE = re.compile(
    r'window\.__REACT_QUERY_CACHE__\[("(?:\\.|[^"\\])*")\]'
    r'(?=\s*=\s*Promise\.withResolvers\(\)|\.resolve\()')
_IDENTITY_QUERIES = {'user', 'account-status', 'account-optimized'}


def _statement_end(source, start):
    """Find the semicolon outside the serialized expression and its strings."""
    depth = 0
    quote = None
    escaped = False
    for index in range(start, len(source)):
        char = source[index]
        if quote:
            if escaped:
                escaped = False
            elif char == '\\':
                escaped = True
            elif char == quote:
                quote = None
        elif char in '\"\'`':
            quote = char
        elif char in '([{':
            depth += 1
        elif char in ')]}':
            depth -= 1
        elif char == ';' and depth == 0:
            return index + 1
    raise ValueError('Incomplete identity hydration statement')


def strip_streamed_identity_queries(document):
    def rewrite(match):
        script = match[2]
        parts, cursor = [], 0
        for query in _QUERY_WRITE.finditer(script):
            if query.start() < cursor:
                continue
            key = json.loads(json.loads(query[1]))
            if (not isinstance(key, list) or len(key) != 1
                    or not isinstance(key[0], str) or key[0] not in _IDENTITY_QUERIES):
                continue
            parts.append(script[cursor:query.start()])
            cursor = _statement_end(script, query.end())
        parts.append(script[cursor:])
        return match[1] + ''.join(parts) + match[3]
    return _SCRIPT.sub(rewrite, document)
