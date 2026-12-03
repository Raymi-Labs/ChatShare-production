import importlib.util
import json
from pathlib import Path


spec = importlib.util.spec_from_file_location("verify_chat_turns", Path(__file__).resolve().parents[1]
                                             / "tools/verify_chat_turns.py")
verify = importlib.util.module_from_spec(spec)
spec.loader.exec_module(verify)


def test_followups_must_reference_the_conversation_created_by_turn_one():
    rows = [{"response_conversation": "fixture-a"}, {"conversation": "fixture-a"},
            {"conversation": "fixture-a"}]
    assert verify.same_conversation(rows)
    assert not verify.same_conversation(rows[:2])
    assert not verify.same_conversation([{}, *rows[1:]])
    assert not verify.same_conversation([rows[0], {"conversation": "fixture-b"}, rows[2]])


def test_network_evidence_does_not_export_ids_headers_or_response_bodies():
    url = "https://chat.chatshare.tv/backend-api/f/conversation"
    events = [
        {"method": "Network.requestWillBeSent", "params": {"requestId": "request-private",
          "request": {"url": url, "method": "POST", "headers": {"Cookie": "private"},
                      "postData": json.dumps({"conversation_id": "conversation-private"})}}},
        {"method": "Network.responseReceived", "params": {"requestId": "request-private",
          "response": {"url": url, "status": 403}}},
        {"method": "Network.loadingFinished", "params": {"requestId": "request-private"}},
    ]
    proof = verify.NetworkProof(lambda *a, **kw: {"body": "private Unusual activity"}, lambda: events)
    proof.poll()
    result = proof.safe_result()
    assert result["send_statuses"] == [403]
    assert result["refusals"][0]["markers"] == ["unusual_activity"]
    assert "private" not in json.dumps(result)


def test_successful_headers_alone_are_not_stream_completion():
    proof = verify.NetworkProof(None, None)
    proof.sent = {"request": {"status": 200}}
    assert proof.safe_result()["completed_streams"] == 0
    assert not proof.safe_result()["same_conversation"]


def test_completion_survives_chunk_boundaries_and_client_read_cancellation():
    events = [{"method": "Network.loadingFailed", "params": {
        "requestId": "fixture", "errorText": "net::ERR_ABORTED"}}]
    proof = verify.NetworkProof(None, lambda: events)
    proof.sent = {"fixture": {"status": 200}}
    proof.stream_chunk("fixture", 'data: {"conversation_id":"fixture-conversation"}\n\ndata: [DO')
    assert proof.safe_result()["completed_streams"] == 0
    proof.stream_chunk("fixture", 'NE]\n\n')
    proof.poll()
    assert proof.safe_result()["completed_streams"] == 1
    assert proof.sent["fixture"]["response_conversation"] == "fixture-conversation"
    assert proof.safe_result()["transport_failures"] == ["net::ERR_ABORTED"]
