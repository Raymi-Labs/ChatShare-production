"""Gate-only spike scaffolding. Production refuses until captured protocol is verified.

No model slug or Sentinel request schema is guessed. `Protocol` is injected only
by an explicit spike after quota approval and a sanitized browser shape capture.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import re
import time
import unicodedata
import uuid
from dataclasses import dataclass

from fastapi import Request
from fastapi.responses import JSONResponse

from .observability import Completion, emit, error_class

CANDY_PROMPT = """一个黑色袋子里有三种口味（苹果、桃子、西瓜）、两种形状（圆形、五角星形）的糖果。
形状可以靠手感分辨，味道不能。糖果数量如下：
圆形：苹果 7 颗、桃子 9 颗、西瓜 8 颗；
五角星形：苹果 7 颗、桃子 6 颗、西瓜 4 颗。
问：最少取出多少颗糖果，才能保证手中同时拥有不同形状的苹果味和桃子味糖果
（即：圆形苹果 + 五角星桃子，或 圆形桃子 + 五角星苹果）？
请不要使用任何工具或联网，直接作答，并简要说明理由。"""


def solve(seed: str, difficulty: str, config: list, budget=500000):
    """Only the SHA3/base64 algorithm is ported, no old transport or host config."""
    if len(config) < 10 or len(difficulty) % 2 or not 0 < len(difficulty) <= 128:
        raise ValueError("pow config")
    target = bytes.fromhex(difficulty)
    value = list(config)
    for nonce in range(budget):
        value[3] = nonce
        value[9] = nonce >> 1
        encoded = base64.b64encode(
            json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode()
        )
        if hashlib.sha3_512(seed.encode() + encoded).digest()[: len(target)] <= target:
            return "gAAAAAB" + encoded.decode()
    raise ValueError("pow budget exhausted")


@dataclass(frozen=True)
class Protocol:
    model: str
    prepare: object  # callable(Gate) -> dict, captured current request shape
    finalize: object  # callable(prepare_response, proof) -> dict
    pow_config: object  # callable(Gate) -> list, fixed account identity
    headers: object  # callable(finalize_response) -> dict, ephemeral only


async def send_once(gate, protocol: Protocol):
    origin = gate.settings.upstream_origin.rstrip("/")

    async def call(path, payload, extra=None):
        headers = gate.outbound_headers(
            {"Content-Type": "application/json", **(extra or {})},
            "POST",
            origin,
            authorization=await gate.access_token(),
        )
        return await gate.open(
            method="POST",
            url=origin + path,
            headers=headers,
            body=json.dumps(payload, ensure_ascii=False).encode(),
        )

    async def metadata(path, payload):
        response = await call(path, payload)
        if response.status >= 400:
            status = response.status
            await response.close()
            raise Refused(
                error_class(
                    status, challenge=response.header("cf-mitigated") == "challenge"
                )
            )
        raw = await response.read()
        if len(raw) > 100000:
            raise Refused("invalid_request")
        return json.loads(raw)

    prepare = await metadata(
        "/backend-api/sentinel/chat-requirements/prepare", protocol.prepare(gate)
    )
    proof = ""
    work = prepare.get("proofofwork", {})
    if work.get("required"):
        proof = await asyncio.to_thread(
            solve, work["seed"], work["difficulty"], protocol.pow_config(gate)
        )
    final = await metadata(
        "/backend-api/sentinel/chat-requirements/finalize",
        protocol.finalize(prepare, proof),
    )
    payload = {
        "action": "next",
        "model": protocol.model,
        "conversation_id": None,
        "parent_message_id": str(uuid.uuid4()),
        "messages": [
            {
                "id": str(uuid.uuid4()),
                "author": {"role": "user"},
                "content": {"content_type": "text", "parts": [CANDY_PROMPT]},
            }
        ],
    }
    response = await call(
        "/backend-api/f/conversation", payload, protocol.headers(final)
    )
    if response.status >= 400:
        status = response.status
        await response.close()
        raise Refused(
            error_class(
                status, challenge=response.header("cf-mitigated") == "challenge"
            )
        )
    parser = Completion()
    buffer = b""
    answer = ""
    try:
        async for chunk in response.stream():
            parser.feed(chunk)
            buffer += chunk
            if len(buffer) > 1024 * 1024:
                raise Refused("invalid_request")
            while b"\n" in buffer:
                line, buffer = buffer.split(b"\n", 1)
                if not line.startswith(b"data:"):
                    continue
                try:
                    data = json.loads(line[5:].strip())
                except (ValueError, UnicodeError):
                    continue
                if not isinstance(data, dict):
                    continue
                message = data.get("message", {})
                if (
                    isinstance(message, dict)
                    and message.get("author", {}).get("role") == "assistant"
                ):
                    parts = message.get("content", {}).get("parts", [])
                    answer = "".join(p for p in parts if isinstance(p, str))
        if not parser.done:
            raise Refused("stream_interrupted")
        return answer
    finally:
        await response.close()


class Refused(Exception):
    pass


def parse_verdict(text):
    """Same fixed verdict contract as carpool.console.candy; no response escapes."""
    text = unicodedata.normalize("NFKC", text)
    text = re.sub(r"(?<=\d),(?=\d{3}(?:\D|$))", "", text)
    number_chars = "一二三四五六七八九十百千万"

    def contains(number, chinese):
        return bool(
            re.search(
                rf"(?<![\d.]){number}(?![\d.])|(?<![{number_chars}]){chinese}(?![{number_chars}])",
                text,
            )
        )

    a, b = contains("21", "二十一"), contains("29", "二十九")
    return {
        "state": "healthy" if a else "degraded" if b else "unknown",
        "answer": "both" if a and b else "21" if a else "29" if b else "unknown",
    }


async def run_detection(gate, protocol):
    start = time.monotonic()
    try:
        for _ in range(2):
            verdict = parse_verdict(
                await asyncio.wait_for(send_once(gate, protocol), 150)
            )
            if verdict["state"] != "unknown":
                break
        if verdict["state"] == "unknown":
            verdict["detail"] = "无法判定"
    except TimeoutError:
        verdict = {"state": "error", "detail": "timeout"}
    except Refused as exc:
        reason = str(exc)
        verdict = {
            "state": "skipped"
            if reason in ("rate_limit", "quota", "cf_challenge")
            else "error",
            "detail": reason,
        }
    except Exception:
        # Sentinel/protocol parsing failures must never include tokens or bodies.
        verdict = {"state": "error", "detail": "protocol_error"}
    verdict["duration_ms"] = int((time.monotonic() - start) * 1000)
    return verdict


def register(app, pool):
    if not pool.template.control_key:
        return

    @app.post("/internal/candy")
    async def candy(request: Request):
        if not hmac.compare_digest(
            request.headers.get("x-mirror-internal-key", "").encode(),
            pool.template.control_key.encode(),
        ):
            return JSONResponse({"error": "denied"}, 403)
        # No default guessed model. No job/scheduler can bypass the spike gate.
        protocols = getattr(app.state, "verified_candy_protocols", {})
        if not protocols:
            return JSONResponse(
                {"state": "skipped", "detail": "spike_not_verified"}, 503
            )
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > 4096:
                return JSONResponse({"error": "too large"}, 413)
        try:
            body = json.loads(raw)
            if (
                not isinstance(body, dict)
                or set(body) != {"account_id"}
                or not isinstance(body["account_id"], str)
            ):
                raise ValueError()
            account_id = body["account_id"]
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", account_id):
                raise ValueError()
        except (ValueError, TypeError):
            return JSONResponse({"error": "invalid account"}, 400)
        worker = await pool.worker(account_id)
        if worker is None:
            return {"state": "skipped", "detail": "absent"}
        protocol = protocols.get(worker.gate.settings.plan_type)
        if protocol is None:
            return {"state": "skipped", "detail": "model_not_verified"}
        emit("candy", "candy.start", account_id=account_id)
        verdict = await run_detection(worker.gate, protocol)
        name = {
            "unknown": "candy.unknown",
            "skipped": "candy.skip",
            "error": "candy.error",
        }.get(verdict["state"], "candy.answer")
        emit(
            "candy",
            name,
            account_id=account_id,
            detail=verdict["state"],
            ok=verdict["state"] == "healthy",
            ms=verdict["duration_ms"],
        )
        return verdict
