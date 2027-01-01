import asyncio
import time
import uuid
from types import SimpleNamespace as NS
from urllib.parse import urlsplit

from cryptography.fernet import Fernet
from twilio.request_validator import RequestValidator
from sqlalchemy import update
from app.config import settings
from app.connector import tools
from app.database import AsyncSessionLocal
from app.models.billing import ExternalNumber
from app.models.crm import CrmConnection
from app.services import outbound_call, telephony, external_numbers as lc, call_triggers, inbound
from tests.test_phone_numbers import _account, _FakeLK


def test_local_presence():
    pool = ["+12125550123", "+15105550123", "+14155550123"]
    assert telephony.local_choices(pool, "+14155550101") == pool[2:]
    assert telephony.local_choices(pool, "+16505550101") == pool[1:]
    assert telephony.local_choices(pool, "+13055550101") == pool


def test_bulk_challenge_tenant_dial_and_retry(client, make_client, monkeypatch):
    org, owner = _account(client, make_client, "LC one", credits=100)
    other, second = _account(client, make_client, "LC two", credits=100)
    path = "/api/lc-numbers"
    assert owner.get(path).json() == {"enabled": False, "connected": False, "ready": False}
    for k, v in dict(lc_number_orgs=org["id"] + "," + other["id"], webhook_base_url="https://unit.test",
                     secrets_encryption_key=Fernet.generate_key().decode(), livekit_sip_outbound_trunk_id="ST_fake",
                     twilio_account_sid="AC_test", twilio_auth_token="test").items():
        monkeypatch.setattr(settings, k, v)

    async def seed():
        async with AsyncSessionLocal() as db:
            for o in [org, other]:
                db.add(CrmConnection(org_id=uuid.UUID(o["id"]), provider="highlevel", method="nango",
                                     config={"location_id": "loc" + o["id"]}))
            await db.commit()
    asyncio.run(seed())
    numbers = [f"+141555501{i:02}" for i in range(38)]
    assert owner.post(path, json={"numbers": numbers + ["bad"]}).json() == {"added": 38, "invalid": ["bad"]}
    assert owner.post(path, json={"numbers": numbers}).json()["added"] == 0
    rows = owner.get(path).json()["numbers"]
    ids = [r["id"] for r in rows]
    verify = path + "/verify"
    assert owner.post(verify, json={"ids": ids}).json()["queued"] == 38
    assert owner.post(verify, json={"ids": ids}).json()["queued"] == 0
    assert second.delete(path + "/" + ids[0]).status_code == 404
    calls = []

    async def carrier(method, url, data):
        assert method == "POST" and url.endswith("/OutgoingCallerIds.json")
        calls.append(data)
        if len(calls) == 1:
            raise telephony.TelephonyError("provider unavailable")
        if len(calls) == 3:
            return {"sid": "PN_already_verified"}
        return {"call_sid": "CA" + str(len(calls)), "validation_code": "123456",
                "account_sid": "AC_test", "phone_number": data["PhoneNumber"]}

    monkeypatch.setattr(telephony, "_request", carrier)

    async def tick(advance=True):
        async with AsyncSessionLocal() as db:
            if advance:
                await db.execute(update(ExternalNumber).values(requested_at=None))
                await db.commit()
            await lc.tick(db)
    asyncio.run(tick())
    asyncio.run(tick(False))
    assert len(calls) == 1
    asyncio.run(tick())
    rows = owner.get(path).json()["numbers"]
    failed = next(r for r in rows if r["status"] == "failed")
    assert owner.post(verify, json={"ids": [failed["id"]]}).json()["queued"] == 1
    current = next(r for r in rows if r["status"] == "calling")
    assert current["code"] == "123456"
    number = current["number"]
    url = calls[-1]["StatusCallback"]
    form = dict(VerificationStatus="success", OutgoingCallerIdSid="PN123", CallSid="CA2", AccountSid="AC_test")
    callback = urlsplit(url).path
    assert client.post(callback, data=form).status_code == 403
    headers = {"X-Twilio-Signature": RequestValidator("test").compute_signature(url, form)}
    assert client.post(callback, data=form, headers=headers).json()["accepted"]
    assert not client.post(callback, data=form, headers=headers).json()["accepted"]
    assert second.post(path, json={"numbers": [number]}).json()["added"] == 1
    assert second.get(path).json()["numbers"][0]["status"] == "pending"
    asyncio.run(tick())
    assert any("fresh challenge" in r["error"] for r in owner.get(path).json()["numbers"])
    log = []
    monkeypatch.setattr(outbound_call, "_lk", lambda: _FakeLK(log))
    for account, expected in [(second, 400), (owner, 200)]:
        agent = account.post("/api/agents/", json={"template": "blank"}).json()
        endpoint = "/api/agents/" + agent["id"]
        assert account.patch(endpoint, json={"caller_number": number}).status_code == expected
        dial = account.post(endpoint + "/phone-call", json={"to_phone": "+14155550199", "from_number": number})
        assert dial.status_code == expected, dial.text
    assert [req.sip_number for kind, req in log if kind == "sip"] == [number]

    async def attribution():
        async with AsyncSessionLocal() as db:
            dest = NS(number="+14155550199", org_id=uuid.UUID(org["id"]))
            assert await telephony.caller_id_for(db, dest.org_id, NS(caller_number=number)) == number
            row = await db.get(ExternalNumber, uuid.UUID(current["id"]))
            row.destination = dest.number
            await db.commit()
            assert await inbound.original_called(db, dest, "trusted", number) == number
            assert not await inbound.original_called(db, dest, "other", number)
            assert not await inbound.original_called(db, dest, "trusted", "")
    monkeypatch.setattr(settings, "lc_trusted_trunks", "trusted")
    asyncio.run(attribution())
    assert owner.delete(path + "/" + current["id"]).status_code == 200
    assert owner.post(endpoint + "/phone-call", json={"to_phone": "+14155550199", "from_number": number}).status_code == 400


def test_public_call_mcp_and_trigger(client, make_client, monkeypatch):
    from tests.test_public_contacts import _api
    owner, api, headers = _api(client, make_client, "LC API")
    agent = owner.post("/api/agents/", json={"template": "blank"}).json()
    payload = dict(agent_id=agent["id"], name="Jane", email="jane@example.com", phone="+14155550133",
                   from_number="+14155550122", variables={"city": "Oakland"}, ghl_contact_id="ct1")
    seen = []

    async def dispatch(lead, db, **kw):
        seen.append((lead.name, lead.crm_refs["highlevel"], kw["from_number"], kw["variables"]["city"]))
        return NS(id=uuid.uuid4(), status="calling", to_phone=lead.phone)

    async def pool(db, org):
        return [NS(number=payload["from_number"]), NS(number="+14155550123")]
    monkeypatch.setattr(telephony, "outbound_numbers", pool)
    monkeypatch.setattr(outbound_call.call_service, "dispatch_call", dispatch)
    monkeypatch.setattr(call_triggers.quiet_hours, "ok_to_call", lambda *_: True)
    r = api.post("/api/v1/calls", headers=headers, json={**payload, "to_phone": payload["phone"]})
    assert r.status_code == 201, r.text
    r = api.post("/api/v1/triggers", headers=headers, json={**payload, "event": "new_lead"})
    assert r.status_code == 201, r.text
    assert seen == [("Jane", "ct1", payload["from_number"], "Oakland")] * 2
    r = api.post("/api/v1/campaigns", headers=headers, json={"name": "Local", "caller_number_pool": [n.number for n in asyncio.run(pool(None,None))],
                                            "local_presence": True})
    assert r.json()["local_presence"] and r.json()["number_rotation_enabled"]
    assert "local_presence" in tools.TOOLS["create_campaign"].descriptor()["inputSchema"]["properties"]

    async def submit(db, org, raw, source):
        assert source == "mcp"
        t = call_triggers.normalize(raw)
        assert t["contact_id"] == "ct1" and t["variables"] == payload["variables"]
        assert t["from_number"] == payload["from_number"]
        return 202, {}
    monkeypatch.setattr(call_triggers, "submit", submit)
    asyncio.run(tools.trigger_call_tool(tools.Session(None, None, NS(org=None)), {**payload, "event": "new_lead"}))


def _seed_location(org, location="loc"):
    async def seed():
        async with AsyncSessionLocal() as db:
            db.add(CrmConnection(org_id=uuid.UUID(org["id"]), provider="highlevel", method="nango",
                                 config={"location_id": location}))
            await db.commit()
    asyncio.run(seed())


def test_account_turns_on_its_own_numbers_without_operator_opt_in(client, make_client, monkeypatch):
    """A connected account imports, verifies and dials from its LC line with no LC_NUMBER_ORGS entry."""
    org, owner = _account(client, make_client, "LC self serve", credits=100)
    path = "/api/lc-numbers"
    for k, v in dict(lc_number_orgs="", webhook_base_url="https://unit.test",
                     secrets_encryption_key=Fernet.generate_key().decode(), livekit_sip_outbound_trunk_id="ST_fake",
                     twilio_account_sid="AC_test", twilio_auth_token="test").items():
        monkeypatch.setattr(settings, k, v)
    assert owner.get(path).json()["connected"] is False
    assert owner.post(path + "/enable").status_code == 409

    _seed_location(org, "loc" + org["id"])
    off = owner.get(path).json()
    assert off == {"enabled": False, "connected": True, "ready": True, "location": "loc" + org["id"]}
    assert owner.post(path, json={"numbers": ["+14155550150"]}).status_code == 409

    assert owner.post(path + "/enable").json() == {"enabled": True}
    on = owner.get(path).json()
    assert on["enabled"] and on["numbers"] == []
    number = "+14155550150"
    assert owner.post(path, json={"numbers": [number, "bad"]}).json() == {"added": 1, "invalid": ["bad"]}
    row = owner.get(path).json()["numbers"][0]
    assert row["status"] == "pending"

    async def clear_queue():
        async with AsyncSessionLocal() as db:
            await db.execute(update(ExternalNumber).where(ExternalNumber.status == "queued").values(status="cancelled"))
            await db.commit()
    asyncio.run(clear_queue())
    assert owner.post(path + "/verify", json={"ids": [row["id"]]}).json()["queued"] == 1

    trunk = []

    async def allow(add=None, remove=None):
        trunk.append((add or [], remove or []))
    monkeypatch.setattr(telephony, "allow_caller_ids", allow)

    async def carrier(method, url, data):
        return {"call_sid": "CA1", "validation_code": "123456", "account_sid": "AC_test",
                "phone_number": data["PhoneNumber"]}
    monkeypatch.setattr(telephony, "_request", carrier)

    async def tick():
        async with AsyncSessionLocal() as db:
            await db.execute(update(ExternalNumber).values(requested_at=None))
            await db.commit()
            await lc.tick(db)
    asyncio.run(tick())
    calling = owner.get(path).json()["numbers"][0]
    assert calling["status"] == "calling" and calling["code"] == "123456"

    async def callback_url():
        async with AsyncSessionLocal() as db:
            return lc.callback((await db.get(ExternalNumber, uuid.UUID(row["id"]))).attempt)
    url = asyncio.run(callback_url())
    form = dict(VerificationStatus="success", OutgoingCallerIdSid="PN123", CallSid="CA1", AccountSid="AC_test")
    headers = {"X-Twilio-Signature": RequestValidator("test").compute_signature(url, form)}
    assert client.post(urlsplit(url).path, data=form, headers=headers).json()["accepted"]
    assert trunk == [([number], [])]
    assert owner.get("/api/phone-numbers").json()["external"] == [
        {"id": row["id"], "number": number, "label": "LC Phone", "status": "active"}]

    log = []
    monkeypatch.setattr(outbound_call, "_lk", lambda: _FakeLK(log))
    agent = owner.post("/api/agents/", json={"template": "blank"}).json()
    endpoint = "/api/agents/" + agent["id"]
    assert owner.patch(endpoint, json={"caller_number": number}).status_code == 200
    assert owner.post(endpoint + "/phone-call", json={"to_phone": "+14155550199", "from_number": number}).status_code == 200
    for _ in range(100):
        if any(kind == "sip" for kind, _ in log):
            break
        time.sleep(0.02)
    assert [req.sip_number for kind, req in log if kind == "sip"] == [number]

    assert owner.delete(path + "/enable").json() == {"enabled": False}
    assert trunk[-1] == ([], [number])
    assert owner.get("/api/phone-numbers").json()["external"] == []
    off_again = owner.get(path).json()
    assert off_again["enabled"] is False and off_again["connected"] is True

    async def cleared():
        async with AsyncSessionLocal() as db:
            from app.models.agent import Agent
            return (await db.get(Agent, uuid.UUID(agent["id"]))).caller_number
    assert asyncio.run(cleared()) is None


def test_lc_inventory(monkeypatch):
    from app.services.crm.http import NangoHttp
    monkeypatch.setattr(settings, "nango_secret_key", "mock")
    http = NangoHttp("highlevel", "connection")
    async def request(method, path, params):
        assert path.endswith("/location/loc") and http.extra_headers["Version"] == "v3"
        return {"data": {"isUnderLc": True, "numbers": [{"phoneNumber": "+14155550122", "friendlyName": "Oakland"}]}}
    monkeypatch.setattr(http, "request", request)
    monkeypatch.setattr(lc, "http_for", lambda _: (None, http))
    assert asyncio.run(lc.inventory(NS(config={"location_id": "loc"}))) == {"+14155550122": "Oakland"}


async def _header_case(monkeypatch):
    import agent_worker
    from unittest.mock import AsyncMock
    monkeypatch.setattr(settings, "lc_trusted_trunks", "ST_1")
    rpc = AsyncMock(return_value='{"headers":{"x-original-called-number":"+14155550199"}}')
    ctx = NS(room=NS(local_participant=NS(perform_rpc=rpc)))
    caller = NS(identity="sip_test", attributes={})
    assert await agent_worker._original_called(ctx, caller, {"sip.trunkID": "ST_2"}) == ""
    rpc.assert_not_called()
    attrs = {"sip.trunkID": "ST_1"}
    assert await agent_worker._original_called(ctx, caller, attrs) == "+14155550199"
    rpc.return_value = '{"headers":{}}'
    assert await agent_worker._original_called(ctx, caller, attrs) == ""


def test_trusted_header(monkeypatch):
    asyncio.run(_header_case(monkeypatch))


def test_local_pool_respects_health_and_falls_back_in_rotation(client, monkeypatch):
    from app.services import number_health
    from app.models.billing import PhoneNumber
    org = uuid.UUID(client.get("/api/auth/me").json()["org"]["id"])
    pool = ["+12125550193", "+15105550193", "+14155550193"]

    async def seed():
        async with AsyncSessionLocal() as db:
            db.add_all([PhoneNumber(org_id=org, number=n, status="active") for n in pool])
            await db.commit()
    asyncio.run(seed())
    body = {"name": "Area test", "local_presence": True, "caller_number_pool": pool}
    campaign = client.post("/api/campaigns/", json=body).json()
    cid = uuid.UUID(campaign["id"])

    async def pick(target, resting=()):
        token = number_health.pacing_blocked.set(set(resting))
        try:
            async with AsyncSessionLocal() as db:
                result = await telephony.campaign_caller_id_for(db, org, None, cid, target=target)
                await db.commit()
                return result
        finally:
            number_health.pacing_blocked.reset(token)
    assert asyncio.run(pick("+14155550198")) == pool[2]
    assert asyncio.run(pick("+14155550198", [pool[2]])) == pool[1]
    assert asyncio.run(pick("+14155550198", pool[1:])) == pool[0]
    assert asyncio.run(pick("+13055550198")) == pool[1]
    assert asyncio.run(pick("+13055550198")) == pool[2]
