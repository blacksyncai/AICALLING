import asyncio
import time
import uuid
from types import SimpleNamespace as NS

from cryptography.fernet import Fernet

from app.config import settings
from app.database import AsyncSessionLocal
from app.services import outbound_call, voice_connection as voice
from tests.test_phone_numbers import _account, _FakeLK


def _settings(monkeypatch):
    for key, value in dict(livekit_url="wss://unit.test", livekit_api_key="key", livekit_api_secret="secret",
                           secrets_encryption_key=Fernet.generate_key().decode()).items():
        monkeypatch.setattr(settings, key, value)


def _fake_trunk_writer(monkeypatch, calls):
    async def write(conn, password):
        calls.append((conn.org_id, conn.provider, conn.address, voice.numbers_of(conn), password))
        return "ST_byoc"
    monkeypatch.setattr(voice, "write_trunk", write)


def test_twilio_account_owns_the_calls(client, make_client, monkeypatch):
    org, owner = _account(client, make_client, "Own carrier twilio", credits=100)
    _settings(monkeypatch)
    monkeypatch.setattr(settings, "sip_authorizations", {org["id"]: {"sip.telnyx.com": [
        "+14155550141", "+14155550142", "+14155550143"]}})
    trunks = []
    _fake_trunk_writer(monkeypatch, trunks)

    own_sid = "AC" + "0123456789abcdef" * 2

    async def label(sid, token):
        assert (sid, token) == (own_sid, "token")
        return "Acme on Twilio"
    monkeypatch.setattr(voice, "twilio_label", label)

    async def address(sid, token, requested):
        assert (sid, token) == (own_sid, "token")
        return "acme.pstn.twilio.com"
    monkeypatch.setattr(voice, "twilio_address", address)

    async def inventory(sid, token):
        return ["+14155550140"]
    monkeypatch.setattr(voice, "twilio_numbers", inventory)
    assert owner.get("/api/voice-connection").json()["connected"] is False
    r = owner.put("/api/voice-connection", json={"provider": "twilio", "account_sid": own_sid, "secret": "token", "auth_username": "alice", "sip_password": "separate",
                                                 "numbers": ["+1 415 555 0140"]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["connected"] and body["provider"] == "twilio"
    assert body["address"] == "acme.pstn.twilio.com"
    assert body["numbers"] == ["+14155550140"] and body["account_label"] == "Acme on Twilio"
    assert "token" not in str(body) and own_sid not in str(body)
    assert body["account_sid"] == "AC0123…cdef"
    assert trunks == [(uuid.UUID(org["id"]), "twilio", "acme.pstn.twilio.com", ["+14155550140"], "separate")]
    assert owner.post("/api/voice-connection/numbers", json={"numbers": ["+14155550142"]}).status_code == 422
    assert len(trunks) == 1

    own = [e for e in owner.get("/api/phone-numbers").json()["external"] if e["label"] == "Your carrier"]
    assert own == [{"id": "own:+14155550140", "number": "+14155550140", "label": "Your carrier",
                    "status": "active"}]

    log = []
    monkeypatch.setattr(outbound_call, "_lk", lambda: _FakeLK(log))
    agent = owner.post("/api/agents/", json={"template": "blank"}).json()
    endpoint = "/api/agents/" + agent["id"]
    assert owner.patch(endpoint, json={"caller_number": "+14155550140"}).status_code == 200
    dial = owner.post(endpoint + "/phone-call", json={"to_phone": "+14155550199", "from_number": "+14155550140"})
    assert dial.status_code == 200, dial.text
    for _ in range(100):
        if any(kind == "sip" for kind, _ in log):
            break
        time.sleep(0.02)
    sip = next(req for kind, req in log if kind == "sip")
    assert sip.sip_trunk_id == "ST_byoc" and sip.sip_number == "+14155550140"

    async def waived():
        async with AsyncSessionLocal() as db:
            from sqlalchemy import select
            from app.models.call_log import CallLog
            assert await db.scalar(select(CallLog.customer_carrier).filter_by(org_id=uuid.UUID(org["id"])))
    asyncio.run(waived())


def test_other_sip_provider_is_saved_and_normalized(client, make_client, monkeypatch):
    org, owner = _account(client, make_client, "Own carrier sip", credits=10)
    _settings(monkeypatch)
    monkeypatch.setattr(settings, "sip_authorizations", {org["id"]: {"sip.telnyx.com": [
        "+14155550141", "+14155550142", "+14155550143"]}})
    trunks = []
    _fake_trunk_writer(monkeypatch, trunks)
    path = "/api/voice-connection"
    assert owner.put(path, json={"provider": "sip"}).status_code == 422
    assert owner.put(path, json={"provider": "sip", "address": "not a host"}).status_code == 422
    assert owner.put(path, json={"provider": "nope", "address": "sip.telnyx.com"}).status_code == 422
    assert owner.put(path, json={"provider": "sip", "address": "sip.telnyx.com", "numbers": ["123"]}).status_code == 422

    r = owner.put(path, json={"provider": "sip", "address": "sip:sip.telnyx.com:5060", "auth_username": "acme",
                              "secret": "hunter2", "numbers": ["+14155550141"]})
    assert r.status_code == 200, r.text
    assert r.json()["address"] == "sip.telnyx.com" and r.json()["auth_username"] == "acme"
    assert trunks[-1][1:] == ("sip", "sip.telnyx.com", ["+14155550141"], "hunter2")

    r = owner.post(path + "/numbers", json={"numbers": ["+14155550142"]})
    assert r.json()["numbers"] == ["+14155550142"]
    assert trunks[-1][3] == ["+14155550142"]

    deleted = []

    async def delete_trunk(req):
        deleted.append(req.sip_trunk_id)
        return NS(sip_trunk_id=req.sip_trunk_id)

    class TrunkLK(_FakeLK):
        def __init__(self):
            super().__init__([])
            self.sip = NS(delete_trunk=delete_trunk)

    monkeypatch.setattr(outbound_call, "_lk", lambda: TrunkLK())
    assert owner.delete(path).json() == {"connected": False}
    assert deleted == ["ST_byoc"]
    assert owner.get(path).json()["connected"] is False
    assert [e for e in owner.get("/api/phone-numbers").json()["external"]
            if e["label"] == "Your carrier"] == []


def test_caller_id_from_another_account_is_refused(client, make_client, monkeypatch):
    org, owner = _account(client, make_client, "Own carrier isolation", credits=10)
    other_org, other = _account(client, make_client, "Own carrier other", credits=10)
    _settings(monkeypatch)
    monkeypatch.setattr(settings, "sip_authorizations", {org["id"]: {"sip.telnyx.com": [
        "+14155550141", "+14155550142", "+14155550143"]}})
    _fake_trunk_writer(monkeypatch, [])
    assert owner.put("/api/voice-connection", json={"provider": "sip", "address": "sip.telnyx.com",
                                                    "numbers": ["+14155550143"]}).status_code == 200
    agent = other.post("/api/agents/", json={"template": "blank"}).json()
    endpoint = "/api/agents/" + agent["id"]
    assert other.patch(endpoint, json={"caller_number": "+14155550143"}).status_code == 400
    assert other.get("/api/voice-connection").json()["connected"] is False

    async def trunk():
        async with AsyncSessionLocal() as db:
            assert await voice.dial_trunk(db, uuid.UUID(other_org["id"]), "+14155550143") == ""
            assert await voice.dial_trunk(db, uuid.UUID(org["id"]), "+14155550143") == "ST_byoc"
            assert await voice.dial_trunk(db, uuid.UUID(org["id"]), "+14155550144") == ""
    asyncio.run(trunk())


def test_twilio_inventory_and_destination(monkeypatch):
    import pytest

    async def response(url, sid, token, params):
        if url.endswith("/Trunks"):
            assert url == "https://trunking.twilio.com/v1/Trunks"
            return {"trunks": [{"domain_name": "acme.pstn.twilio.com"}]}
        return {"incoming_phone_numbers": [
            {"phone_number": "+14155550140", "capabilities": {"voice": True}},
            {"phone_number": "+14155550141", "capabilities": {"voice": False}},
        ]}

    monkeypatch.setattr(voice, "_twilio_json", response)
    assert asyncio.run(voice.twilio_address("sid", "token")) == "acme.pstn.twilio.com"
    with pytest.raises(voice.VoiceError):
        asyncio.run(voice.twilio_address("sid", "token", "unrelated.pstn.twilio.com"))
    assert asyncio.run(voice.twilio_numbers("sid", "token")) == ["+14155550140"]
