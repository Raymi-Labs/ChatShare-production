"""Exercise follow-up ownership, streaming and admission through real sockets.

This intentionally does not emulate Sentinel or establish public-account health.
"""
import json

from tests.conftest import as_seat


async def test_three_completed_sends_keep_the_claimed_conversation(proxy, monkeypatch):
    client, base, _, upstream = proxy
    original = upstream._respond
    sent = []
    conversation = "fixture-conversation"

    async def reply(writer, path):
        if path != "/backend-api/f/conversation":
            return await original(writer, path)
        payload = json.loads(upstream.seen[-1].body)
        index = len(sent)
        assert payload.get("conversation_id") == (conversation if index else None)
        assert payload["parent_message_id"] == (f"assistant-{index}" if index else "root")
        sent.append(payload)
        word = payload["messages"][0]["content"]["parts"][0].rsplit(": ", 1)[1]
        event = {"conversation_id": conversation, "message": {"id": f"assistant-{index + 1}",
                 "author": {"role": "assistant"}, "content": {"content_type": "text", "parts": [word]}}}
        body = ("data: " + json.dumps(event) + "\n\ndata: [DONE]\n\n").encode()
        await upstream._send(writer, "200 OK", {"content-type": "text/event-stream"}, body)

    monkeypatch.setattr(upstream, "_respond", reply)
    for index, word in enumerate(("pong", "two", "three")):
        payload = {"messages": [{"author": {"role": "user"}, "content": {
            "content_type": "text", "parts": ["Reply with exactly one word: " + word]}}],
            "parent_message_id": f"assistant-{index}" if index else "root"}
        if index:
            payload["conversation_id"] = conversation
        response = await client.post(base + "/backend-api/f/conversation", json=payload,
                                     headers=as_seat("seat-1"))
        assert response.status_code == 200
        events = [json.loads(line[6:]) for line in response.text.splitlines()
                  if line.startswith("data: {")]
        assert events[0]["conversation_id"] == conversation
        assert events[0]["message"]["content"]["parts"] == [word]
        assert "data: [DONE]" in response.text
    assert len(sent) == 3
    # The conversation stays private even after repeated sends.
    refused = await client.post(base + "/backend-api/f/conversation", json=payload,
                                headers=as_seat("seat-2"))
    assert refused.status_code == 403
    assert len(sent) == 3
