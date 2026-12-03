#!/usr/bin/env python3
"""Render patched/<file> from live/<file>: clear the edge trust headers on every
public-benefit production proxy path (M2, logging v2 readiness review).

Rule, following nginx inheritance: proxy_set_header is inherited from the
server level only by locations that set none of their own. So
  * a location with its own proxy_set_header gets the two lines inside it;
  * a server whose proxying locations inherit gets the two lines at server level.
Same lines commercial production already uses on both hosts.

    python3 -I make_patched.py            # writes patched/, prints a summary
    python3 -I make_patched.py --check    # exit 1 if patched/ is stale
"""
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
CLEAR = ('proxy_set_header X-CS-Edge-Trusted "";', 'proxy_set_header X-CS-Edge-Context "";')
MARK = "# logging v2 (M2): the client must not vouch for its own request number."
FILES = ("chatshare-chat", "chatshare-chat-wildcard", "chatshare-tv",
         "chatshare-edge", "chatshare-research")


def blocks(lines):
    """Yield (start, end, kind) for server/location blocks (line indexes, end = closing brace)."""
    stack = []
    for i, raw in enumerate(lines):
        code = raw.split("#", 1)[0]
        for ch in re.findall(r"[{}]", code):
            if ch == "{":
                head = code.split("{", 1)[0].strip().split()
                stack.append((i, head[0] if head else "?"))
            else:
                start, kind = stack.pop()
                yield start, i, kind


def directives(lines, start, end):
    """Directive lines that belong directly to the block [start, end] (not nested blocks)."""
    depth, own = 0, []
    for i in range(start, end + 1):
        code = lines[i].split("#", 1)[0]
        if depth == 1 and code.strip() and "{" not in code and "}" not in code:
            own.append(i)
        depth += code.count("{") - code.count("}")
        if i == start and "{" in code and "}" in code and code.index("{") < code.rindex("}"):
            # one-line block such as `location / { return 301 ...; }`
            inner = code[code.index("{") + 1:code.rindex("}")]
            if inner.strip():
                own.append(i)
    return own


def patch(text):
    lines = text.split("\n")
    inserts = {}  # line index -> indentation (insert after this line)
    found = list(blocks(lines))
    for start, end, kind in found:
        if kind != "server":
            continue
        locs = [(s, e) for s, e, k in found if k == "location" and start < s and e < end]
        server_own = directives(lines, start, end)
        server_psh = [i for i in server_own if lines[i].strip().startswith("proxy_set_header")]
        inherit_needed = False
        for s, e in locs:
            own = directives(lines, s, e)
            proxies = any(re.match(r"\s*(proxy_pass|include /etc/nginx/snippets/cs-static)", lines[i].split("{")[-1])
                          or "proxy_pass" in lines[i] or "cs-static.inc" in lines[i] for i in own)
            if not proxies:
                continue
            psh = [i for i in own if lines[i].strip().startswith("proxy_set_header")]
            if psh:
                inserts[psh[-1]] = re.match(r"\s*", lines[psh[-1]]).group(0)
            else:
                inherit_needed = True
        if inherit_needed:
            if not server_psh:
                raise SystemExit("server at line %d: inheriting locations but no server-level proxy_set_header" % (start + 1))
            inserts[server_psh[-1]] = re.match(r"\s*", lines[server_psh[-1]]).group(0)
    out = []
    for i, line in enumerate(lines):
        out.append(line)
        if i in inserts:
            ind = inserts[i]
            out.extend([ind + MARK, ind + CLEAR[0], ind + CLEAR[1]])
    return "\n".join(out), len(inserts)


def main():
    check = "--check" in sys.argv
    stale = False
    for name in FILES:
        live = (HERE / "live" / name).read_text()
        if "X-CS-Edge-Trusted" in live:
            raise SystemExit(name + ": live file already mentions X-CS-Edge-Trusted; re-baseline first")
        new, n = patch(live)
        target = HERE / "patched" / name
        if check:
            stale |= not target.exists() or target.read_text() != new
        else:
            target.write_text(new)
        print(f"{name}: {n} insertion point(s)")
    if check and stale:
        raise SystemExit("patched/ is stale")


if __name__ == "__main__":
    main()
