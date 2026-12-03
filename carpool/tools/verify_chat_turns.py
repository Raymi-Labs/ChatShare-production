"""Public, headed three-turn check; run from the repository root via browser-use.

CHAT_VERIFY_SID_FILE=/tmp/walks/me.sid CHAT_VERIFY_TIER=pro \
  BU_CDP_URL=http://127.0.0.1:9222 BH_RECORD=0 \
  browser-use < carpool/tools/verify_chat_turns.py

Uses a new background browser context, selects the requested entitlement card,
and closes only that context. Evidence contains no credentials or conversation
identifiers. This sends exactly three prompts, with no generation retries.
"""
from __future__ import annotations

import base64
import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

SEND = "/backend-api/f/conversation"
WORDS = ("pong", "two", "three")


def classify(body: str) -> list[str]:
    sample = body[:65536].lower()
    return [label for label, needle in (
        ("unusual_activity", "unusual activity"),
        ("javascript_required", "enable javascript"),
        ("cloudflare_challenge", "/cdn-cgi/challenge-platform/"),
        ("challenge_page", "just a moment"),
    ) if needle in sample]


def same_conversation(sent: list[dict]) -> bool:
    """Tie both follow-up POSTs to the id assigned by the first response."""
    if len(sent) != 3:
        return False
    first = sent[0].get("response_conversation")
    return bool(first) and all(row.get("conversation") == first for row in sent[1:])


class NetworkProof:
    def __init__(self, call, events):
        self.call, self.events = call, events
        self.sent: dict[str, dict] = {}
        self.responses: dict[str, dict] = {}
        self.tails: dict[str, str] = {}

    def stream_chunk(self, key, body):
        pending = self.tails.get(key, "") + body
        while True:
            boundary = re.search(r"\r?\n\r?\n", pending)
            if boundary is None:
                break
            frame, pending = pending[:boundary.start()], pending[boundary.end():]
            data = "\n".join(line[5:].lstrip(" ") for line in frame.splitlines() if line.startswith("data:"))
            row = self.sent[key]
            if data == "[DONE]":
                row["completed"] = True
                continue
            try:
                event = json.loads(data)
            except ValueError:
                continue
            if isinstance(event, dict):
                if event.get("conversation_id"):
                    row["response_conversation"] = event["conversation_id"]
                if event.get("type") == "message_stream_complete":
                    row["completed"] = True
                if event.get("error") or event.get("type") in ("error", "stream_error"):
                    row["stream_error"] = True
        if len(pending) > 1048576:
            self.sent[key]["stream_error"] = True
            pending = ""
        self.tails[key] = pending

    def poll(self):
        for event in self.events():
            method, p = event.get("method"), event.get("params", {})
            key = p.get("requestId", "")
            if method == "Network.requestWillBeSent":
                r = p.get("request", {})
                if urlsplit(r.get("url", "")).path == SEND and r.get("method") == "POST":
                    try:
                        body = json.loads(r.get("postData", "{}"))
                    except ValueError:
                        body = {}
                    self.sent[key] = {"conversation": body.get("conversation_id")}
            elif method == "Network.responseReceived":
                r = p.get("response", {})
                path = urlsplit(r.get("url", "")).path
                kind = ("send" if key in self.sent else "prepare" if path == SEND + "/prepare"
                        else "sentinel" if "/sentinel/" in path else "document"
                        if p.get("type") == "Document" else "")
                if kind:
                    self.responses[key] = {"kind": kind, "status": r.get("status", 0)}
                    if key in self.sent:
                        self.sent[key]["status"] = r.get("status", 0)
                        try:
                            got = self.call("Network.streamResourceContent", requestId=key)
                            self.stream_chunk(key, base64.b64decode(got.get("bufferedData", "")).decode("utf-8", "replace"))
                        except Exception:
                            pass  # Older Chrome: loadingFinished remains the proof path.
            elif method == "Network.dataReceived" and key in self.sent and p.get("data"):
                self.stream_chunk(key, base64.b64decode(p["data"]).decode("utf-8", "replace"))
            elif method == "Network.loadingFailed" and key in self.sent:
                error = p.get("errorText", "")
                self.sent[key]["transport_failed"] = error if error in (
                    "net::ERR_ABORTED", "net::ERR_HTTP2_PROTOCOL_ERROR", "net::ERR_CONNECTION_CLOSED"
                ) else "transport_error"
            elif method == "Network.loadingFinished" and key in self.responses:
                row = self.responses[key]
                if key not in self.sent and row["status"] != 403:
                    continue
                try:
                    got = self.call("Network.getResponseBody", requestId=key)
                    body = got.get("body", "")
                    if got.get("base64Encoded"):
                        body = base64.b64decode(body).decode("utf-8", "replace")
                    if row["status"] == 403:
                        row["markers"] = classify(body)
                    if key in self.sent:
                        self.stream_chunk(key, body)
                except Exception:
                    row["body_unavailable"] = True

    def safe_result(self):
        return {"post_count": len(self.sent),
                "same_conversation": same_conversation(list(self.sent.values())),
                "send_statuses": [x.get("status") for x in self.sent.values()],
                "completed_streams": sum(bool(x.get("completed")) for x in self.sent.values()),
                "transport_failures": [x["transport_failed"] for x in self.sent.values() if x.get("transport_failed")],
                "refusals": [x for x in self.responses.values() if x["status"] == 403]}


STATE = r"""(() => {
  const visible = n => n && n.getClientRects().length > 0;
  const body = document.body ? document.body.innerText : '';
  let nodes = [...document.querySelectorAll('[data-turn="assistant"]')];
  if (!nodes.length) nodes = [...document.querySelectorAll('[data-message-author-role="assistant"]')];
  if (!nodes.length) nodes = [...document.querySelectorAll('[data-dil-message-id]')];
  let reply = '';
  if (nodes.length) {
    const root = nodes[nodes.length - 1];
    const markdown = [...root.querySelectorAll('.markdown')];
    reply = (markdown.length ? markdown[markdown.length - 1].innerText : root.innerText).trim();
  }
  return {replies: nodes.length, reply,
    stop: [...document.querySelectorAll('button[data-testid="stop-button"], button[aria-label*="Stop"], button[aria-label*="停止"]')].some(visible),
    error: body.includes('Something went wrong') || body.includes('由于发生错误，无法显示此消息'),
    challenge: body.includes('Enable JavaScript and cookies to continue') || document.title.includes('Just a moment') || document.title.includes('请稍候'),
    path: location.pathname};
})()"""


def run(scope) -> int:
    sys.path.insert(0, str(Path(os.environ.get("CHAT_VERIFY_TOOLS", "carpool/tools")).resolve()))
    import fastlib
    fastlib.bind(scope)
    call = scope["cdp"]
    tier = os.environ.get("CHAT_VERIFY_TIER", "pro")
    if tier not in ("pro", "plus"):
        raise ValueError("CHAT_VERIFY_TIER must be pro or plus")
    sid_file = Path(os.environ["CHAT_VERIFY_SID_FILE"])
    output = Path(os.environ.get("CHAT_VERIFY_OUTPUT", "work/consecutive-chat/public.json"))
    gap = float(os.environ.get("CHAT_VERIFY_GAP", "0"))
    if not 0 <= gap <= 60:
        raise ValueError("CHAT_VERIFY_GAP must be between 0 and 60 seconds")
    result = {"started_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
              "tier": tier, "gap_seconds": gap, "turns": [], "passed": False}
    context, target = None, None
    proof = NetworkProof(call, scope["drain_events"])
    stage = "browser_setup"
    try:
        context = call("Target.createBrowserContext")["browserContextId"]
        target = call("Target.createTarget", url="about:blank", background=True,
                      browserContextId=context)["targetId"]
        scope["switch_tab"](target)
        call("Network.enable", maxTotalBufferSize=10000000, maxResourceBufferSize=1000000,
             enableDurableMessages=True)
        call("Emulation.setFocusEmulationEnabled", enabled=True)
        call("Network.setCookie", name="cs_sid", value=sid_file.read_text().strip(),
             domain="chatshare.tv", path="/", secure=True, httpOnly=True)
        stage = "dashboard"
        scope["goto_url"]("https://chatshare.tv/dashboard")
        selector = f'.ent--{tier}:not(.ent--off) form[action="/chat/enter"]'
        if fastlib.wait_until(f"!!document.querySelector({json.dumps(selector)})", 15) is None:
            raise AssertionError("selected_entitlement_unavailable")
        stage = "chat_entry"
        fastlib.submit_form(selector)
        until = time.monotonic() + 35
        while time.monotonic() < until:
            proof.poll()
            if fastlib.value(STATE).get("challenge"):
                raise AssertionError("upstream_challenge_at_entry")
            if fastlib.composer_real():
                break
            time.sleep(0.3)
        else:
            raise AssertionError("composer_unavailable")
        if fastlib.account_status() != 200:
            raise AssertionError("account_not_ready")
        print("PASS selected entitlement and composer ready", flush=True)
        conversation_path = None
        for index, word in enumerate(WORDS, 1):
            stage = f"turn_{index}"
            if index > 1 and gap:
                print(f"Waiting {gap:g}s before turn {index}", flush=True)
                time.sleep(gap)
            previous = fastlib.value(STATE)["replies"]
            prompt = "Reply with exactly one word: " + word
            fastlib._focus_real()
            call("Input.insertText", text=prompt)
            time.sleep(0.3)
            if fastlib._composer_text().strip() != prompt:
                raise AssertionError("prompt_not_entered")
            started = time.monotonic()
            fastlib.press_enter()
            clicked, next_beat = False, started + 10
            while time.monotonic() - started < 90:
                proof.poll()
                state = fastlib.value(STATE)
                if state["error"] or state["challenge"]:
                    raise AssertionError("page_error")
                if any(x.get("status", 0) >= 400 or (x.get("transport_failed") and not x.get("completed")) for x in proof.sent.values()):
                    raise AssertionError("send_failed")
                if (state["replies"] > previous and state["reply"] == word and not state["stop"]
                        and len(proof.sent) == index
                        and list(proof.sent.values())[-1].get("completed")):
                    current_path = state["path"] if "/c/" in state["path"] else None
                    if conversation_path and current_path != conversation_path:
                        raise AssertionError("conversation_path_changed")
                    conversation_path = current_path or conversation_path
                    result["turns"].append({"turn": index, "reply_exact": True,
                        "stop_gone": True, "page_error": False,
                        "seconds": round(time.monotonic() - started, 2)})
                    print(f"PASS turn {index}: {word}, stream complete, stop gone", flush=True)
                    break
                # Only a UI fallback when Enter did not submit; never replay a POST.
                if not clicked and time.monotonic() - started > 2 and len(proof.sent) < index:
                    clicked = True
                    if fastlib._composer_text().strip() == prompt:
                        fastlib.click_js('button[data-testid="send-button"], button[aria-label="Send prompt"], button[aria-label="发送提示"]')
                if time.monotonic() >= next_beat:
                    print(f"Waiting for turn {index} completion", flush=True)
                    next_beat += 10
                time.sleep(0.3)
            else:
                result["last_turn_state"] = {"reply_exact": state["reply"] == word,
                    "reply_contains_expected": word in state["reply"], "reply_chars": len(state["reply"]),
                    "assistant_count": state["replies"], "stop_gone": not state["stop"]}
                raise AssertionError("turn_deadline")
        if not same_conversation(list(proof.sent.values())):
            raise AssertionError("conversation_not_proven")
        result["passed"] = True
    except Exception as exc:
        result.update({"failed_stage": stage, "error_type": type(exc).__name__})
        # Arbitrary browser exceptions can contain tokens or URLs. Log fixed errors only.
        if isinstance(exc, AssertionError):
            result["failure"] = str(exc)
    finally:
        try:
            proof.poll()
        except Exception:
            result["network_capture_failed"] = True
        result.update(proof.safe_result())
        if context:
            try:
                call("Target.disposeBrowserContext", browserContextId=context)
            except Exception:
                result["cleanup_failed"] = True
        try:
            result["task_tab_closed"] = not target or all(t.get("target_id") != target for t in scope["list_tabs"]())
        except Exception:
            result["task_tab_closed"] = False
        result["finished_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        result["passed"] = result["passed"] and result["task_tab_closed"] and not result.get("cleanup_failed")
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(result, indent=2), flush=True)
    return 0 if result["passed"] else 1


if "cdp" in globals():
    raise SystemExit(run(globals()))
