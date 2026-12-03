#!/usr/bin/env bash
# Build the local review pages for docs/design-v2.
# Renders every diagrams/*.mmd to SVG, then turns each chapter into a
# standalone HTML page under review/ that embeds those SVGs.
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
root="$(cd "$here/.." && pwd)"
diagrams="$root/diagrams"
out="$here/out"
mkdir -p "$out"

shopt -s nullglob
for src in "$diagrams"/*.mmd; do
  svg="${src%.mmd}.svg"
  if [[ ! -f "$svg" || "$src" -nt "$svg" ]]; then
    mmdc -q -i "$src" -o "$svg" -c "$here/mermaid.json" -p "$here/puppeteer.json" -b white
  fi
done

pages=()
for md in "$root"/[0-9][0-9]-*.md "$root"/README.md; do
  [[ -f "$md" ]] || continue
  name="$(basename "${md%.md}")"
  pandoc "$md" \
    --from gfm --to html5 --standalone \
    --resource-path="$root" \
    --embed-resources \
    --css "$here/review.css" \
    --metadata title="$(head -1 "$md" | sed 's/^# *//')" \
    --lua-filter "$here/links.lua" \
    -o "$out/$name.html"
  pages+=("$out/$name.html")
done

printf '%s\n' "${pages[@]}"
