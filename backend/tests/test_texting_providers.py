"""Texting end to end through the real Twilio / Telnyx request code, against a fake provider (no stubbed sms.send)."""

import asyncio
import json
import urllib.parse
import uuid

import httpx
import pytest

from tests.test_billing import _account
from tests.test_texting import _finish, _lead, _send_due


class FakeProvider:
    def __init__(self):
        self.calls = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        url, body = str(request.url), request.content.decode()
        self.calls.append((request.method, url, body, dict(request.headers)))
        if "api.twilio.com" in url:
            if url.endswith("/Messages.json"):
                return httpx.Response(201, json={"sid": f"SM{len(self.calls)}"})
            if "IncomingPhoneNumbers.json" in url and request.method == "GET":
                return httpx.Response(200, json={"incoming_phone_numbers": [{"sid": "PN1"}]})
            if "IncomingPhoneNumbers/PN1.json" in url:
                return httpx.Response(200, json={"sid": "PN1"})
            return httpx.Response(200, json={"status": "active", "friendly_name": "Acme Twilio"})
        if "api.telnyx.com" in url:
            if url.endswith("/messages"):
                return httpx.Response(200, json={"data": {"id": "tx-1"}})
            if "/phone_numbers" in url:
                return httpx.Response(200, json={"data": [{"id": "n1"}]})
            return httpx.Response(200, json={"data": {}})
        return httpx.Response(404)

    def sent(self):
        out = []
        for m, url, body, headers in self.calls:
            if url.endswith("/Messages.json"):
                f = dict(urllib.parse.parse_qsl(body))
                out.append((f["To"], f["Body"]))
            elif url.endswith("/v2/messages"):
                j = json.loads(body)
                out.append((j["to"], j["text"]))
        return out


@pytest.fixture
def provider(monkeypatch):
    from cryptography.fernet import Fernet

    from app.config import settings
    from app.services import sms

    monkeypatch.setattr(settings, "secrets_encryption_key", Fernet.generate_key().decode())
    monkeypatch.setattr("app.services.quiet_hours.ok_to_call", lambda phone, at: True)
    fake = FakeProvider()
    real = httpx.AsyncClient

    def client(*a, **kw):
        kw["transport"] = httpx.MockTransport(fake.handler)
        return real(*a, **kw)

    monkeypatch.setattr(sms.httpx, "AsyncClient", client)
    return fake


def test_twilio_full_flow_with_inbox(client, make_client, provider):
    org, c = _account(client, make_client, "Twilio Flow Co")
    r = c.put("/api/phone-numbers/messaging", json={"provider": "twilio", "account_sid": "AC" + "a" * 32,
                                                     "secret": "authtok", "from_number": "+15125550100"})
    assert r.status_code == 200, r.text
    agent = c.get("/api/agents/").json()[0]
    assert c.post("/api/texting/automations", json={
        "trigger": "no_answer", "steps": [{"body": "Hi {{first_name}}, sorry I missed you."},
                                          {"delay_minutes": 1440, "body": "Still there?"}]}).status_code == 201
    phone = "+15125550111"
    lead = _lead(org["id"], phone, "Rita Moss")
    assert _finish(org["id"], lead, phone, "no_answer", agent["id"]) == 2
    assert _send_due() == 1
    # The real Twilio request: right account, basic auth with the token, From/To/Body.
    m, url, body, headers = next(x for x in provider.calls if x[1].endswith("/Messages.json"))
    assert url == f"https://api.twilio.com/2010-04-01/Accounts/AC{'a' * 32}/Messages.json" and m == "POST"
    assert headers["authorization"].startswith("Basic ")
    assert dict(urllib.parse.parse_qsl(body)) == {"From": "+15125550100", "To": phone,
                                                   "Body": "Hi Rita, sorry I missed you."}

    # Replies: hook the number up, then Rita texts back.
    assert c.post("/api/texting/replies/connect").status_code == 200
    hook = next(x for x in provider.calls if x[1].endswith("IncomingPhoneNumbers/PN1.json"))
    reply_url = dict(urllib.parse.parse_qsl(hook[2]))["SmsUrl"]
    path = urllib.parse.urlparse(reply_url).path
    assert client.post(path, data={"From": phone, "Body": "Call me tomorrow", "MessageSid": "SMin"}).status_code == 200
    assert c.get("/api/texting").json()["unread"] == 1
    convs = c.get("/api/texting/conversations").json()["conversations"]
    assert convs[0]["phone"] == phone and convs[0]["name"] == "Rita Moss" and convs[0]["unread"] == 1
    thread = c.get(f"/api/texting/conversations/{urllib.parse.quote(phone)}").json()
    assert [m["direction"] for m in thread["messages"]] == ["out", "in"] and thread["blocked"] is None
    assert thread["messages"][-1]["status"] == "received"  # the follow-up was cancelled by her reply, so not shown
    assert c.get("/api/texting").json()["unread"] == 0
    assert _send_due(minutes=60 * 25) == 0

    # Answer her from the inbox.
    r = c.post(f"/api/texting/conversations/{urllib.parse.quote(phone)}/reply", json={"body": "Sure, 10am?"})
    assert r.status_code == 200, r.text
    assert provider.sent()[-1] == (phone, "Sure, 10am?")
    thread = c.get(f"/api/texting/conversations/{urllib.parse.quote(phone)}").json()
    assert thread["messages"][-1]["source"] == "You"

    # STOP: no more texts, from the inbox either.
    client.post(path, data={"From": phone, "Body": "Stop", "MessageSid": "SMin2"})
    r = c.post(f"/api/texting/conversations/{urllib.parse.quote(phone)}/reply", json={"body": "?"})
    assert r.status_code == 409 and "STOP" in r.json()["detail"]
    assert len(provider.sent()) == 2


def test_telnyx_send_and_inbound_webhook(client, make_client, provider):
    org, c = _account(client, make_client, "Telnyx Flow Co")
    r = c.put("/api/phone-numbers/messaging", json={"provider": "telnyx", "secret": "KEYabc",
                                                     "from_number": "+15125550200", "messaging_profile_id": "mp-1"})
    assert r.status_code == 200, r.text
    agent = c.get("/api/agents/").json()[0]
    c.post("/api/texting/automations", json={"trigger": "after_call", "outcomes": ["interested"],
                                              "steps": [{"body": "Thanks {{first_name}}!"}]})
    phone = "+15125550222"
    lead = _lead(org["id"], phone, "Sam Ortiz")
    assert _finish(org["id"], lead, phone, "interested", agent["id"]) == 1
    assert _send_due() == 1
    m, url, body, headers = next(x for x in provider.calls if x[1].endswith("/v2/messages"))
    assert headers["authorization"] == "Bearer KEYabc"
    assert json.loads(body) == {"from": "+15125550200", "to": phone, "text": "Thanks Sam!", "messaging_profile_id": "mp-1"}
    assert c.post("/api/texting/replies/connect").status_code == 200
    path = urllib.parse.urlparse(c.get("/api/texting").json()["reply_url"]).path
    evt = {"data": {"event_type": "message.received",
                    "payload": {"id": "in-1", "from": {"phone_number": phone}, "text": "yes"}}}
    assert client.post(path, json=evt).status_code == 200
    assert client.post(path, json={"data": {"event_type": "message.finalized"}}).status_code == 200
    convs = c.get("/api/texting/conversations").json()["conversations"]
    assert convs[0]["unread"] == 1 and convs[0]["last_body"] == "yes"


def test_provider_error_marks_text_failed_not_resent(client, make_client, provider, monkeypatch):
    org, c = _account(client, make_client, "Twilio Fail Co")
    c.put("/api/phone-numbers/messaging", json={"provider": "twilio", "account_sid": "AC" + "b" * 32,
                                                 "secret": "t", "from_number": "+15125550300"})
    orig = provider.handler

    def failing(request):
        if str(request.url).endswith("/Messages.json"):
            provider.calls.append(("POST", str(request.url), "", {}))
            return httpx.Response(400, json={"message": "Attempt to send to unsubscribed recipient"})
        return orig(request)

    provider.handler = failing
    phone = "+15125550333"
    _lead(org["id"], phone)
    r = c.post(f"/api/texting/conversations/{urllib.parse.quote(phone)}/reply", json={"body": "hi"})
    assert r.status_code == 400 and "unsubscribed" in r.json()["detail"]
    assert _send_due(minutes=5) == 0  # failed stays failed: never sent twice
    log = c.get("/api/texting/messages").json()["messages"]
    assert log[0]["status"] == "failed"
