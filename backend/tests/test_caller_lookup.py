"""Caller lookup: inbound callers looked up in a CRM (GoHighLevel) or the account's URL before the agent speaks."""

import asyncio
import json

from app.services import caller_lookup, inbound
import pytest

from tests.test_phone_numbers import _account, _num, twilio  # noqa: F401  (fixture)


@pytest.fixture(autouse=True)
def _secret_key(monkeypatch):
    from cryptography.fernet import Fernet

    from app.config import settings
    monkeypatch.setattr(settings, "secrets_encryption_key", Fernet.generate_key().decode())


def _inbound_number(client, make_client, monkeypatch, name):
    async def fake_routing(number):
        return None
    monkeypatch.setattr(inbound, "ensure_routing", fake_routing)
    org, owner = _account(client, make_client, name, credits=50)
    agent_id = owner.get("/api/agents/").json()[0]["id"]
    n = _num()
    client.post(f"/api/admin/orgs/{org['id']}/phone-numbers", json={"number": n, "mode": "purchase"})
    number_id = owner.get("/api/phone-numbers").json()["numbers"][0]["id"]
    owner.post("/api/campaigns/", json={"name": "Front desk", "direction": "inbound", "agent_id": agent_id,
                                        "phone_number_id": number_id})
    return owner, n


def test_url_lookup_fills_the_opening_and_tells_the_agent(client, make_client, twilio, monkeypatch):  # noqa: F811
    owner, n = _inbound_number(client, make_client, monkeypatch, "Lookup Co")
    monkeypatch.setattr(caller_lookup, "is_public_url", lambda url: True, raising=False)
    import app.services.accounts as accounts
    monkeypatch.setattr(accounts, "is_public_url", lambda url: True)

    r = owner.put("/api/settings/caller-lookup", json={"url": "https://lookup.example.com/who"})
    assert r.status_code == 200, r.text
    secret = r.json()["secret"]
    assert secret.startswith("lkp_") and r.json()["enabled"]

    seen = []

    class Resp:
        status_code = 200

        def json(self):
            return {"found": True, "full_name": "Jordan Ellis", "email": "jordan@example.com",
                    "fields": {"Lead Source": "Zillow", "nested": {"x": 1}}, "notes": "Wants a Thursday showing"}

    class Client:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, content, headers):
            seen.append((url, json.loads(content), headers))
            return Resp()

    monkeypatch.setattr(caller_lookup.httpx, "AsyncClient", Client)
    r = client.post("/internal/inbound-call", json={"to": n, "from_number": "+14155550123", "room": "lk-1"})
    assert r.status_code == 200, r.text
    body = r.json()
    v = body["variables"]
    assert v["first_name"] == "Jordan" and v["full_name"] == "Jordan Ellis" and v["lead_source"] == "Zillow"
    assert "nested" not in v and "lookup_pending" not in body
    assert "WHO IS CALLING" in body["agent"]["caller_lookup_brief"] and "Thursday showing" in body["agent"]["caller_lookup_brief"]
    url, payload, headers = seen[0]
    assert payload["caller_phone"] == "+14155550123" and payload["our_number"] == n
    assert headers["X-BlackSync-Signature"] == accounts.sign(secret, json.dumps(payload).encode())

    # The prompt carries the brief.
    from app.agent.runtime import build_instructions
    assert "WHO IS CALLING" in build_instructions(body["agent"], v, channel="phone", call_type="inbound")

    # Test button.
    t = owner.post("/api/settings/caller-lookup/test", json={"phone": "+1 415 555 0123"}).json()
    assert t["found"] and t["fields"]["first_name"] == "Jordan"

    # Saving Smart Callback settings keeps the lookup settings.
    owner.put("/api/settings/callbacks", json={"use_summary": False})
    assert owner.get("/api/settings/caller-lookup").json()["url"] == "https://lookup.example.com/who"


def test_slow_lookup_says_the_hold_line_then_hands_over_the_answer(client, make_client, twilio, monkeypatch):  # noqa: F811
    owner, n = _inbound_number(client, make_client, monkeypatch, "Slow Lookup Co")
    import app.services.accounts as accounts
    monkeypatch.setattr(accounts, "is_public_url", lambda url: True)
    owner.put("/api/settings/caller-lookup", json={"url": "https://lookup.example.com/who", "hold": True})
    monkeypatch.setattr(caller_lookup, "LOOKUP_SECONDS", 0.1)

    async def slow(url, secret, caller, our_number):
        await asyncio.sleep(0.4)
        return {"source": "your lookup URL", "variables": {"first_name": "Sam", "name": "Sam"}, "notes": ""}
    monkeypatch.setattr(caller_lookup, "_from_url", slow)

    body = client.post("/internal/inbound-call", json={"to": n, "from_number": "+14155550124", "room": "lk-2"}).json()
    assert body["lookup_pending"] is True
    assert body["agent"]["first_message"] == caller_lookup.DEFAULT_HOLD_LINE
    # The background task stores the answer for the worker; poll the internal endpoint like the worker does.
    import time
    state = {}
    for _ in range(30):
        state = client.get(f"/internal/calls/{body['call_log_id']}/caller-lookup").json()
        if state["status"] != "pending":
            break
        time.sleep(0.1)
    assert state["status"] == "found" and state["variables"]["first_name"] == "Sam" and "WHO IS CALLING" in state["brief"]


def test_lookup_gives_up_quietly_without_hold(client, make_client, twilio, monkeypatch):  # noqa: F811
    owner, n = _inbound_number(client, make_client, monkeypatch, "Quiet Lookup Co")
    import app.services.accounts as accounts
    monkeypatch.setattr(accounts, "is_public_url", lambda url: True)
    owner.put("/api/settings/caller-lookup", json={"url": "https://lookup.example.com/who"})
    monkeypatch.setattr(caller_lookup, "LOOKUP_SECONDS", 0.1)

    async def slow(url, secret, caller, our_number):
        await asyncio.sleep(2)
        return None
    monkeypatch.setattr(caller_lookup, "_from_url", slow)
    body = client.post("/internal/inbound-call", json={"to": n, "from_number": "+14155550125", "room": "lk-3"}).json()
    assert "lookup_pending" not in body and "caller_lookup_brief" not in body["agent"]
    assert body["agent"]["first_message"] != caller_lookup.DEFAULT_HOLD_LINE


def test_crm_lookup_uses_the_connected_crm(monkeypatch):
    class P:
        name = "HighLevel"

        async def find_or_create(self, http, config, c, create):
            assert not create and c.phone == "+14155550126"
            return "ghl-1"

        async def person_fields(self, http, config, ref):
            return {"first_name": "Ana", "full_name": "Ana Ruiz", "stage": "Hot lead", "pipeline": "Buyers"}

    class Conn:
        config = {}

    class Db:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def execute(self, q):
            class R:
                def scalars(self):
                    class S:
                        def first(self):
                            return Conn()
                    return S()
            return R()

    import app.database
    import app.services.crm.sync as sync
    monkeypatch.setattr(app.database, "AsyncSessionLocal", lambda: Db())
    monkeypatch.setattr(sync, "http_for", lambda conn: (P(), object()))
    found = asyncio.run(caller_lookup.lookup("org", {"crm": "highlevel", "url": ""}, "+14155550126", "+1"))
    assert found["sources"] == ["HighLevel"] and found["variables"]["stage"] == "Hot lead" and found["variables"]["name"] == "Ana"


def test_settings_validation(client, make_client, twilio, monkeypatch):  # noqa: F811
    org, owner = _account(client, make_client, "Lookup Rules Co", credits=5)
    assert owner.put("/api/settings/caller-lookup", json={"url": "http://insecure.example.com"}).status_code == 400
    assert owner.put("/api/settings/caller-lookup", json={"crm": "highlevel"}).status_code == 400  # not connected
    assert owner.put("/api/settings/caller-lookup", json={"hold_line": "Hi {{name}}"}).status_code == 400
    assert owner.post("/api/settings/caller-lookup/test", json={"phone": "+14155550100"}).status_code == 400
