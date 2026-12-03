#!/usr/bin/env python3
"""对比度。WCAG 2.1 的公式，照抄。

**这不是装饰性检查。** 这一版的配色里有两处是量出来才发现的：
暗色模式的主按钮白字只有 2.45:1（看着像没点亮），
三级文字 `--faint` 只有 2.62:1（而它被用在席位号、时间戳这些
只出现一次的信息上）。两处肉眼看都「还行」。

用法：python -B tools/contrast.py
"""
from __future__ import annotations


def _lin(channel: int) -> float:
    value = channel / 255
    return value / 12.92 if value <= 0.03928 else ((value + 0.055) / 1.055) ** 2.4


def luminance(hex_colour: str) -> float:
    raw = hex_colour.lstrip("#")
    red, green, blue = (int(raw[i:i + 2], 16) for i in (0, 2, 4))
    return 0.2126 * _lin(red) + 0.7152 * _lin(green) + 0.0722 * _lin(blue)


def ratio(front: str, back: str) -> float:
    high, low = sorted((luminance(front), luminance(back)), reverse=True)
    return (high + 0.05) / (low + 0.05)


# AA 的线：正文 4.5:1，大字（18pt 以上或 14pt 粗体）3:1。
PAIRS = {
    "亮色": {
        "正文 ink/card": ("#20372e", "#fffffb"),
        "次级 gray/card": ("#587267", "#fffffb"),
        "三级 faint/card": ("#5a7265", "#fffffb"),
        "三级 faint/canvas": ("#5a7265", "#f6faf5"),
        "三级 faint/paper": ("#5a7265", "#eff5ec"),
        "主按钮字/accent": ("#ffffff", "#0b7b5e"),
        "链接 accent/canvas": ("#0b7b5e", "#f6faf5"),
        "warn/warn-soft": ("#8a5a00", "#fdf3e3"),
        "danger/danger-soft": ("#a51f1f", "#fdeceb"),
        "tag good": ("#09684f", "#e3f2e5"),
    },
    "暗色": {
        "正文 ink/card": ("#e8f0ea", "#1d2822"),
        "次级 gray/card": ("#a8bdb0", "#1d2822"),
        "三级 faint/card": ("#8da89a", "#1d2822"),
        "三级 faint/canvas": ("#8da89a", "#141b17"),
        "主按钮字/accent": ("#0c1f18", "#4ab896"),
        "链接 accent/canvas": ("#4ab896", "#141b17"),
        "warn/warn-soft": ("#e0b060", "#2e2415"),
        "danger/danger-soft": ("#e08080", "#2e1a1a"),
        "tag good": ("#6ccbab", "#1f3a30"),
    },
}

worst = 99.0
for mode, pairs in PAIRS.items():
    print(mode)
    for name, (front, back) in pairs.items():
        value = ratio(front, back)
        worst = min(worst, value)
        mark = "OK" if value >= 4.5 else ("大字OK" if value >= 3 else "不够")
        print(f"  {name:<22} {value:5.2f}:1  {mark}")
print(f"\n最低 {worst:.2f}:1，AA 正文线是 4.5:1：{'通过' if worst >= 4.5 else '没过'}")
