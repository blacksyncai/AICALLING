"""Call data carries `recording_url`: a signed, expiring link that plays one call's audio (CRM, API, MCP, webhooks)."""

import asyncio
import time
import uuid
from datetime import datetime, timezone

from app.config import settings
from app.database import AsyncSessionLocal
from app.models.call_log import CallLog
from app.services import recordings
from app.services.crm import sync
from app.services.crm.blacksync_delivery import completed_call_data
from tests.test_phone_numbers import _account


def _recordings_on(monkeypatch):
    for k in ("recordings_s3_bucket", "recordings_s3_access_key", "recordings_s3_secret_key"):
        monkeypatch.setattr(settings, k, "x")
    played = []

    async def fake_stream(key):
        played.append(key)
        return f"https://bucket.example/{key}?X-Amz-Signature=abc" if key != "processing" else None
    monkeypatch.setattr(recordings, "stream_url", fake_stream)
    return played


def _seed(org_id, key):
    call_id = uuid.uuid4()

    async def go():
        async with AsyncSessionLocal() as db:
            db.add(CallLog(id=call_id, org_id=uuid.UUID(org_id), call_type="outbound", to_phone="+16505550111",
                           livekit_room_name="r-" + uuid.uuid4().hex[:6], status="completed", outcome="interested",
                           started_at=datetime.now(timezone.utc), duration_seconds=90, recording_key=key))
            await db.commit()
    asyncio.run(go())
    return str(call_id)


def _path(url):
    return url.split("blacksync.si", 1)[-1] if "blacksync.si" in url else url[url.index("/api/recordings/"):]


def test_api_and_mcp_reads_carry_a_playable_link(client, make_client, monkeypatch):
    played = _recordings_on(monkeypatch)
    org, owner = _account(client, make_client, "Recording Link Co")
    call_id = _seed(org["id"], f"recordings/{org['id']}/a.ogg")
    bare = _seed(org["id"], None)

    key = owner.post("/api/integrations/api-keys", json={"name": "crm"}).json()["key"]
    api = make_client()
    h = {"Authorization": f"Bearer {key}"}
    url = api.get(f"/api/v1/calls/{call_id}", headers=h).json()["recording_url"]
    assert url and f"/api/recordings/{call_id}?exp=" in url and "&sig=" in url
    assert api.get(f"/api/v1/calls/{bare}", headers=h).json()["recording_url"] is None
    listed = {c["id"]: c["recording_url"] for c in api.get("/api/v1/calls", headers=h).json()["calls"]}
    assert listed[call_id] and listed[bare] is None
    assert owner.get(f"/api/calls/{call_id}").json()["recording_url"]

    # Anyone holding the link can play it (no sign-in): a redirect to a fresh short-lived bucket URL.
    anon = make_client()
    r = anon.get(_path(url), follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"].startswith("https://bucket.example/recordings/")
    assert played == [f"recordings/{org['id']}/a.ogg"]

    # The signature binds this call: tampering, another call, or an expired link don't play.
    exp = url.split("exp=")[1].split("&")[0]
    sig = url.split("sig=")[1]
    assert anon.get(f"/api/recordings/{call_id}?exp={exp}&sig={sig[:-2]}xx", follow_redirects=False).status_code == 404
    assert anon.get(f"/api/recordings/{bare}?exp={exp}&sig={sig}", follow_redirects=False).status_code == 404
    assert anon.get(f"/api/recordings/{call_id}?exp={int(exp) + 3600}&sig={sig}", follow_redirects=False).status_code == 404
    assert anon.get(f"/api/recordings/{call_id}?exp=1&sig={sig}", follow_redirects=False).status_code == 404
    assert len(played) == 1


def test_crm_payload_carries_a_long_lived_link(client, make_client, monkeypatch):
    _recordings_on(monkeypatch)
    org, _ = _account(client, make_client, "Recording CRM Co")
    call_id = _seed(org["id"], "processing")

    async def load():
        async with AsyncSessionLocal() as db:
            return await db.get(CallLog, uuid.UUID(call_id))
    call = asyncio.run(load())
    data = completed_call_data(call)
    link = data["recording_url"]
    exp = int(link.split("exp=")[1].split("&")[0])
    assert exp > time.time() + 300 * 86400  # stored once in the CRM, so it lasts
    info = sync.call_info(data)
    assert info.recording_url == link

    # Still processing: the link answers 404 with Retry-After rather than a broken redirect.
    r = make_client().get(_path(link), follow_redirects=False)
    assert r.status_code == 404 and r.json()["error"] == "processing" and r.headers.get("retry-after")

    # No recording storage configured: no link at all.
    monkeypatch.setattr(settings, "recordings_s3_bucket", "")
    assert completed_call_data(call)["recording_url"] is None


def test_blacksync_crm_activity_includes_recording_url():
    from app.services.crm.blacksync_crm import BlackSyncCrm
    from app.services.crm.providers import CallInfo

    sent = []

    class Http:
        async def request(self, method, path, *, params=None, json=None):
            sent.append((method, path, json))
            return {"data": []}

    call = CallInfo(call_id="c1", outcome="interested", duration_seconds=60, recording_url="https://blacksync.si/api/recordings/c1?exp=1&sig=s")
    asyncio.run(BlackSyncCrm().log_call(Http(), {}, "42", call))
    act = [j for m, p, j in sent if p == "/activities"][0]
    assert act["additional"]["recording_url"] == "https://blacksync.si/api/recordings/c1?exp=1&sig=s"
