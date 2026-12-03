"""Fixed diagnostic, transient response parsing; never persist response text."""

from __future__ import annotations

import asyncio
import hashlib
import re
import unicodedata
from dataclasses import dataclass

CANDY_PROMPT = """一个黑色袋子里有三种口味（苹果、桃子、西瓜）、两种形状（圆形、五角星形）的糖果。
形状可以靠手感分辨，味道不能。糖果数量如下：
圆形：苹果 7 颗、桃子 9 颗、西瓜 8 颗；
五角星形：苹果 7 颗、桃子 6 颗、西瓜 4 颗。
问：最少取出多少颗糖果，才能保证手中同时拥有不同形状的苹果味和桃子味糖果
（即：圆形苹果 + 五角星桃子，或 圆形桃子 + 五角星苹果）？
请不要使用任何工具或联网，直接作答，并简要说明理由。"""
PRECONDITIONS = {
    "session_dead",
    "cf_challenge",
    "rate_limited",
    "upstream_error",
    "unreachable",
    "no_credential",
    "api_mismatch",
    "anonymous_credential",
    "probe_failed",
    "absent",
}


@dataclass(frozen=True)
class Result:
    state: str
    answer: str = "unknown"
    detail: str = ""
    duration_ms: int = 0
    tokens: int = 0


def parse(text: str) -> Result:
    text = unicodedata.normalize("NFKC", text)
    text = re.sub(r"(?<=\d),(?=\d{3}(?:\D|$))", "", text)
    has21 = bool(
        re.search(
            r"(?<![\d.])21(?![\d.])|(?<![一二三四五六七八九十百千万])二十一(?![一二三四五六七八九十百千万])",
            text,
        )
    )
    has29 = bool(
        re.search(
            r"(?<![\d.])29(?![\d.])|(?<![一二三四五六七八九十百千万])二十九(?![一二三四五六七八九十百千万])",
            text,
        )
    )
    if has21:
        return Result("healthy", "both" if has29 else "21")
    if has29:
        return Result("degraded", "29")
    return Result("unknown", detail="无法判定")


async def run(send_new, *, state: str, tier: str) -> Result:
    if state != "ok" or tier not in ("plus", "pro"):
        return Result("skipped", detail="前置检查未通过，跳过糖果检测")
    for _ in range(2):
        try:
            response = await asyncio.wait_for(send_new(CANDY_PROMPT), 150)
        except TimeoutError:
            return Result("error", detail="timeout")
        if isinstance(response, Result):
            return response  # refusal/error: never retry quota or challenge
        result = parse(response)
        if result.state != "unknown":
            return result
    return Result("unknown", detail="无法判定")


def due(row: dict, at: int) -> bool:
    jitter = int(hashlib.sha256(row["account_id"].encode()).hexdigest()[:8], 16) % 1800
    return (
        row["tier"] in ("plus", "pro")
        and row["status"] == "active"
        and row["state"] == "ok"
        and 600 <= at - row["checked_at"] <= 6 * 3600
        and at >= row.get("candy_at", 0) + 6 * 3600 + jitter
    )
