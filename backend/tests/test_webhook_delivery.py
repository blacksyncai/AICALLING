"""Outbound webhooks: signed payloads, a stored retry queue that survives restarts, and test-send."""

import asyncio
import hashlib
import hmac
import json
import uuid
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import update

from app.database import AsyncSessionLocal
from app.models.account import WebhookDelivery
from app.services import accounts
from tests.test_accounts import _login, _new_account


def _setup(client, make_client, monkeypatch, replies, events=("call.completed", "contact.qualified")):
    """A webhook on a (mocked) public URL; `replies` are the status codes the receiver answers with, in order
    (0 = network error)."""
    org, email = _new_account(client, name="Hook Co")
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
    hook = c.post("/api/integrations/webhooks", json={"url": "https://hooks.example.com/blacksync", "events": list(events)}).json()
    return uuid.UUID(org["id"]), c, hook, seen


async def _make_due(did):
    """Pretend the retry wait has passed (as after a restart, the sweeper picks it up)."""
    async with AsyncSessionLocal() as db:
        await db.execute(update(WebhookDelivery).where(WebhookDelivery.id == did)
                         .values(next_attempt_at=datetime.now(timezone.utc) - timedelta(seconds=1)))
        await db.commit()


async def _row(did):
    async with AsyncSessionLocal() as db:
        return await db.get(WebhookDelivery, did)


def test_queued_retries_until_delivered_with_same_event_id(client, make_client, monkeypatch):
    org_id, _, hook, seen = _setup(client, make_client, monkeypatch, [503, 0, 200])

    async def run():
        [did] = await accounts.queue_event(org_id, "contact.qualified", {"call_id": "x"})
        assert await accounts.queue_event(org_id, "meeting.booked", {}) == []  # not subscribed
        assert await accounts.attempt_delivery(did) == "pending"  # 503 → retry later
        assert await accounts.attempt_delivery(did) is None  # not due yet
        row = await _row(did)
        wait = (row.next_attempt_at.replace(tzinfo=timezone.utc) - datetime.now(timezone.utc)).total_seconds()
        assert row.attempts == 1 and row.last_status == 503 and 5 < wait <= accounts.RETRY_DELAYS[0]
        await _make_due(did)
        assert await accounts.run_due_deliveries() == 1  # network error → pending again
        await _make_due(did)
        assert await accounts.run_due_deliveries() == 1
        row = await _row(did)
        assert row.status == "delivered" and row.attempts == 3

    asyncio.run(run())
    assert len(seen) == 3
    ids = {r.headers["X-BlackSync-Delivery"] for r in seen}
    assert len(ids) == 1 and [r.headers["X-BlackSync-Attempt"] for r in seen] == ["1", "2", "3"]
    body = seen[-1].content
    assert body == seen[0].content  # the exact same signed payload every time
    expected = "sha256=" + hmac.new(hook["secret"].encode(), body, hashlib.sha256).hexdigest()
    assert seen[-1].headers["X-BlackSync-Signature"] == expected
    payload = json.loads(body)
    assert payload["event"] == "contact.qualified" and payload["id"] == ids.pop()


def test_client_errors_fail_without_retry(client, make_client, monkeypatch):
    org_id, _, _, seen = _setup(client, make_client, monkeypatch, [400])

    async def run():
        [did] = await accounts.queue_event(org_id, "call.completed", {})
        assert await accounts.attempt_delivery(did) == "failed"
        await _make_due(did)
        assert await accounts.run_due_deliveries() == 0

    asyncio.run(run())
    assert len(seen) == 1


def test_retries_give_up_after_the_last_delay(client, make_client, monkeypatch):
    org_id, _, _, seen = _setup(client, make_client, monkeypatch, [500])

    async def run():
        [did] = await accounts.queue_event(org_id, "call.completed", {})
        results = []
        for _ in range(len(accounts.RETRY_DELAYS) + 2):
            await _make_due(did)
            results.append(await accounts.attempt_delivery(did))
        return results

    results = asyncio.run(run())
    assert results == ["pending", "pending", "pending", "failed", None]
    assert len(seen) == 4  # first try + 3 retries


def test_turned_off_webhook_stops_retries(client, make_client, monkeypatch):
    org_id, c, hook, seen = _setup(client, make_client, monkeypatch, [500])

    async def first():
        [did] = await accounts.queue_event(org_id, "call.completed", {})
        assert await accounts.attempt_delivery(did) == "pending"
        return did

    did = asyncio.run(first())
    assert c.patch(f"/api/integrations/webhooks/{hook['id']}", json={"active": False}).status_code == 200

    async def again():
        await _make_due(did)
        assert await accounts.attempt_delivery(did) == "failed"

    asyncio.run(again())
    assert len(seen) == 1


def test_test_send_goes_once_to_own_url(client, make_client, monkeypatch):
    _, c, hook, seen = _setup(client, make_client, monkeypatch, [500])
    out = c.post(f"/api/integrations/webhooks/{hook['id']}/test?event=contact.qualified").json()
    assert out["ok"] is False and out["status"] == 500 and out["event"] == "contact.qualified"
    assert len(seen) == 1 and str(seen[0].url) == "https://hooks.example.com/blacksync"
    assert json.loads(seen[0].content)["data"]["test"] is True
    # Only events the webhook is subscribed to.
    assert c.post(f"/api/integrations/webhooks/{hook['id']}/test?event=meeting.booked").status_code == 400


def test_delivery_log_and_resend(client, make_client, monkeypatch):
    org_id, c, hook, seen = _setup(client, make_client, monkeypatch, [400, 200])

    async def run():
        [did] = await accounts.queue_event(org_id, "call.completed", {"contact": {"name": "Dana Lee"}, "outcome": "interested"})
        assert await accounts.attempt_delivery(did) == "failed"
        return did

    did = asyncio.run(run())
    log = c.get(f"/api/integrations/webhooks/{hook['id']}/deliveries").json()["deliveries"]
    assert len(log) == 1 and log[0]["status"] == "failed" and log[0]["last_status"] == 400 and log[0]["about"] == "Dana Lee"

    again = c.post(f"/api/integrations/webhooks/{hook['id']}/deliveries/{did}/resend").json()
    assert again["status"] == "delivered" and again["attempts"] == 1
    assert seen[0].headers["X-BlackSync-Delivery"] == seen[1].headers["X-BlackSync-Delivery"]  # same event

    # Another account can't read or resend it.
    _, other_email = _new_account(client, name="Nosy Co")
    other = _login(make_client, other_email)
    assert other.get(f"/api/integrations/webhooks/{hook['id']}/deliveries").status_code == 404
    assert other.post(f"/api/integrations/webhooks/{hook['id']}/deliveries/{did}/resend").status_code == 404


def test_call_completed_event_has_the_caller_number_and_transcript_for_inbound_calls(client, monkeypatch):
    import asyncio
    import uuid as _uuid
    from datetime import datetime, timezone

    from app.database import AsyncSessionLocal
    from app.models.call_log import CallLog
    from app.services import accounts, outbound_call

    org_id = _uuid.UUID(client.get("/api/auth/me").json()["org"]["id"])
    sent = []

    async def fake_emit(org, event, data):
        sent.append((event, data))
    monkeypatch.setattr(accounts, "emit_event", fake_emit)
    monkeypatch.setattr(outbound_call, "emit_event", fake_emit, raising=False)

    async def go():
        async with AsyncSessionLocal() as db:
            call = CallLog(org_id=org_id, livekit_room_name=f"r-{_uuid.uuid4().hex}", call_type="inbound",
                           status="completed", outcome="interested", summary="Asked about pricing.",
                           from_phone="+15125550199", to_phone="+17373654598",
                           transcript=[{"role": "user", "text": "Hi, how much is it?"},
                                       {"role": "assistant", "text": "<emotion value=\"happy\"/>Happy to help."}],
                           started_at=datetime.now(timezone.utc), ended_at=datetime.now(timezone.utc))
            db.add(call)
            await db.commit()
            return call.id
    call_id = asyncio.run(go())
    asyncio.run(outbound_call.emit_call_events(call_id))
    data = next(d for e, d in sent if e == "call.completed")
    assert data["direction"] == "inbound" and data["caller_phone"] == "+15125550199"
    assert data["contact_phone"] == "+15125550199" and data["our_number"] == "+17373654598"
    assert data["to_phone"] == "+17373654598"  # unchanged for existing integrations
    assert data["call_id"] == str(call_id) and data["summary"]
    assert data["transcript"] == [{"role": "user", "text": "Hi, how much is it?"}, {"role": "assistant", "text": "Happy to help."}]


def test_crm_sync_uses_the_caller_not_our_number_for_inbound_calls():
    from app.services.crm.sync import call_info

    info = call_info({"call_id": "x", "direction": "inbound", "to_phone": "+17373654598", "contact_phone": "+15125550199",
                      "transcript": [{"role": "user", "text": "Hi"}, {"role": "assistant", "text": "Hello!"}]})
    assert info.phone == "+15125550199" and info.direction == "inbound"
    assert info.transcript == ""  # CRM notes keep their old contents
    old = call_info({"call_id": "y", "to_phone": "+15125550100", "transcript": "Agent: hey"})
    assert old.phone == "+15125550100" and old.transcript == "Agent: hey" and old.direction == "outbound"
