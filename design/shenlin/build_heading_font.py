"""Build the self-hosted Noto Serif SC heading subset shared by both ChatShare sites.

Headings (h1, h2, .brand, .price, .metric) use Noto Serif SC; body text uses system
fonts. Only glyphs that can appear in those elements are kept, so each weight stays
well under the 300KB-per-page font budget.

Requires: fonttools and brotli (not runtime dependencies of either site).
Usage:
  python -I build_heading_font.py SOURCE_VF_TTF OUT_DIR TEMPLATE_DIR [TEMPLATE_DIR ...]
    SOURCE_VF_TTF  NotoSerifSC[wght].ttf from google/fonts (OFL), commit 8b0a1d0f
    OUT_DIR        receives NotoSerifSC-<weight>.<sha8>.woff2 and heading-chars.txt
Characters outside the subset fall back to Songti SC / STSong per glyph.
"""
import hashlib
import json
import pathlib
import re
import sys

from fontTools import subset
from fontTools.ttLib import TTFont
from fontTools.varLib import instancer

WEIGHTS = (500, 700)
SERIF = re.compile(r"<h[12][^>]*>(.*?)</h[12]>|class=\"[^\"]*\b(?:brand|price|metric|sl-display)\b[^\"]*\"[^>]*>(.*?)</", re.S)
BASE = {chr(c) for c in range(0x20, 0x7F)} | set("¥·，。、：；？！（）—…“”「」《》")


def heading_chars(template_dirs):
    chars = set(BASE)
    for root in template_dirs:
        root = pathlib.Path(root)
        for f in root.rglob("*.html"):
            for m in SERIF.finditer(f.read_text(encoding="utf-8")):
                chars |= set(re.sub(r"<[^>]+>|\{[{%#].*?[}%#]\}", "", m.group(1) or m.group(2) or ""))
        content = root.parent / "content.json"
        if content.exists():
            stack = [json.loads(content.read_text(encoding="utf-8"))]
            while stack:
                o = stack.pop()
                if isinstance(o, dict):
                    stack.extend(o.values())
                    chars |= set(o.get("title", "") if isinstance(o.get("title"), str) else "")
                elif isinstance(o, list):
                    stack.extend(o)
    return {c for c in chars if not c.isspace() or c == " "}


def main(src, out, dirs):
    out = pathlib.Path(out)
    out.mkdir(parents=True, exist_ok=True)
    chars = heading_chars(dirs)
    (out / "heading-chars.txt").write_text("".join(sorted(chars)), encoding="utf-8")
    opts = subset.Options()
    opts.layout_features = ["kern", "liga", "calt", "ccmp", "locl", "palt"]
    opts.hinting = False
    opts.notdef_outline = True
    for weight in WEIGHTS:
        font = TTFont(src)
        sub = subset.Subsetter(opts)
        sub.populate(text="".join(chars))
        sub.subset(font)
        static = instancer.instantiateVariableFont(font, {"wght": weight}, inplace=False)
        static.flavor = "woff2"
        tmp = out / f"NotoSerifSC-{weight}.woff2.tmp"
        static.save(tmp)
        digest = hashlib.sha256(tmp.read_bytes()).hexdigest()[:8]
        final = out / f"NotoSerifSC-{weight}.{digest}.woff2"
        tmp.rename(final)
        print(f"{final.name}\t{final.stat().st_size}")
    print(f"chars\t{len(chars)}")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2], sys.argv[3:])
