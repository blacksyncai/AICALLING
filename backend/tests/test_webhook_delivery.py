"""Outbound webhooks: signed payloads, retries on failure, test-send only to the endpoint's own URL."""

import asyncio
import hashlib
import hmac
import json
import uuid

import httpx

from app.services import accounts
from tests.test_accounts import _login, _new_account


def _setup(client, make_client, monkeypatch, replies):
    """A webhook on a (mocked) public URL; `replies` are the status codes the receiver answers with, in order."""
    _, email = _new_account(client, name="Hook Co")
    c = _login(make_client, email)
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        code = replies[min(len(seen), len(replies)) - 1]
        if code == 0:
            raise httpx.ConnectError("refused")
        return httpx.Response(code, text="ok" if code < 400 else "nope")

    real = httpx.AsyncClient
    monkeypatch.setattr(accounts.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    monkeypatch.setattr(accounts, "is_public_url", lambda url: True)
    monkeypatch.setattr(accounts, "RETRY_DELAYS", (0, 0, 0))
    hook = c.post("/api/integrations/webhooks", json={
        "url": "https://hooks.example.com/blacksync", "events": ["call.completed", "contact.qualified"]}).json()
    return c, hook, seen


def test_signed_retried_and_same_event_id(client, make_client, monkeypatch):
    c, hook, seen = _setup(client, make_client, monkeypatch, [503, 0, 200])
    status, error = asyncio.run(accounts.deliver(uuid.UUID(hook["id"]), "contact.qualified", {"call_id": "x"},
                                                 retries=True))
    assert status == 200 and error is None
    assert len(seen) == 3  # 503, network error, then delivered
    ids = {r.headers["X-BlackSync-Delivery"] for r in seen}
    assert len(ids) == 1 and [r.headers["X-BlackSync-Attempt"] for r in seen] == ["1", "2", "3"]
    body = seen[-1].content
    expected = "sha256=" + hmac.new(hook["secret"].encode(), body, hashlib.sha256).hexdigest()
    assert seen[-1].headers["X-BlackSync-Signature"] == expected
    payload = json.loads(body)
    assert payload["event"] == "contact.qualified" and payload["id"] == ids.pop()


def test_client_errors_are_not_retried(client, make_client, monkeypatch):
    _, hook, seen = _setup(client, make_client, monkeypatch, [400])
    asyncio.run(accounts.deliver(uuid.UUID(hook["id"]), "call.completed", {}, retries=True))
    assert len(seen) == 1


def test_retries_give_up(client, make_client, monkeypatch):
    _, hook, seen = _setup(client, make_client, monkeypatch, [500])
    status, _ = asyncio.run(accounts.deliver(uuid.UUID(hook["id"]), "call.completed", {}, retries=True))
    assert status == 500 and len(seen) == 4  # first try + 3 retries, then it gives up


def test_test_send_goes_once_to_own_url(client, make_client, monkeypatch):
    c, hook, seen = _setup(client, make_client, monkeypatch, [500])
    out = c.post(f"/api/integrations/webhooks/{hook['id']}/test?event=contact.qualified").json()
    assert out["ok"] is False and out["status"] == 500 and out["event"] == "contact.qualified"
    assert len(seen) == 1 and str(seen[0].url) == "https://hooks.example.com/blacksync"
    assert json.loads(seen[0].content)["data"]["test"] is True
    # Only events the webhook is subscribed to.
    assert c.post(f"/api/integrations/webhooks/{hook['id']}/test?event=meeting.booked").status_code == 400
    assert "contact.qualified" in [e["id"] if isinstance(e, dict) else e for e in c.get("/api/integrations").json()["events"]]
