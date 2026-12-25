"""How Graph send failures are classified (issue #31)."""
from __future__ import annotations

import io
import json
import urllib.error
from types import SimpleNamespace

import pytest

from app import sender
from app.sender import SendFailure, SendResult

GRAPH = "https://graph.microsoft.com/v1.0/me/"


class _Response(io.BytesIO):
    def getcode(self):
        return 202


@pytest.fixture
def graph(monkeypatch):
    """Fake Graph: ``errors`` maps "METHOD path-suffix" to (status, code)."""
    state = SimpleNamespace(errors={}, calls=[])

    def urlopen(req, timeout=None):
        call = f"{req.get_method()} {req.full_url.removeprefix(GRAPH)}"
        state.calls.append(call)
        if call in state.errors:
            status, code = state.errors[call]
            body = json.dumps({"error": {"code": code, "message": "nope"}}).encode()
            raise urllib.error.HTTPError(req.full_url, status, "error", {}, io.BytesIO(body))
        return _Response(json.dumps({"id": "draft", "conversationId": "conv"}).encode())

    monkeypatch.setattr(sender.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(sender, "_fetch_sent_message_ids", lambda *a, **k: None)
    return state


def _send(reply_id=None):
    return sender._send_via_office365(
        to_email="lead@example.com", subject="Hi", body="Body", from_email="me@example.com",
        office365_account=SimpleNamespace(access_token="token", refresh_token=None),
        reply_graph_message_id=reply_id,
    )


def test_refused_recipient_is_permanent(graph):
    graph.errors["POST sendMail"] = (400, "ErrorInvalidRecipients")
    result = _send()
    assert isinstance(result, SendFailure)
    assert result.error_type == "invalid_recipient"


@pytest.mark.parametrize("status,code", [(400, "ErrorInvalidRequest"), (404, "ErrorItemNotFound")])
def test_a_request_problem_keeps_the_lead(graph, status, code):
    graph.errors["POST sendMail"] = (status, code)
    assert _send().error_type == "request_rejected"


@pytest.mark.parametrize("step,status,draft_made", [
    ("POST messages/orig/createReply", 404, False),
    ("PUT messages/draft/$value", 400, True),
    ("PUT messages/draft/$value", 405, True),
    ("POST messages/draft/send", 400, True),
])
def test_a_failed_reply_draft_falls_back_to_a_plain_send(graph, step, status, draft_made):
    graph.errors[step] = (status, "ErrorItemNotFound")
    assert isinstance(_send("orig"), SendResult)
    assert graph.calls[-1] == "POST sendMail"
    assert ("DELETE messages/draft" in graph.calls) is draft_made


def test_refused_recipient_on_a_reply_is_not_sent_twice(graph):
    graph.errors["POST messages/draft/send"] = (400, "ErrorInvalidRecipients")
    assert _send("orig").error_type == "invalid_recipient"
    assert "POST sendMail" not in graph.calls


def test_server_errors_do_not_resend(graph):
    """The draft may have gone out, so a plain send could duplicate it."""
    graph.errors["POST messages/draft/send"] = (503, "ServiceUnavailable")
    assert _send("orig") is None
    assert "POST sendMail" not in graph.calls
