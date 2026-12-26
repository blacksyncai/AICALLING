"""Always-on campaigns: never finish, call new leads as they're added; plain-words follow-up plans."""

import asyncio
import json
import uuid


def _set_status(cid, status):
    from app.database import AsyncSessionLocal
    from app.models.campaign import Campaign

    async def go():
        async with AsyncSessionLocal() as db:
            (await db.get(Campaign, uuid.UUID(cid))).status = status
            await db.commit()
    asyncio.run(go())


def test_always_on_campaign_waits_for_new_leads_instead_of_finishing(client, agent_id, monkeypatch):
    from app.config import Settings
    from app.routers import campaigns as cr

    monkeypatch.setattr(Settings, "phone_ready", property(lambda self: True))
    monkeypatch.setattr(cr, "within_calling_hours", lambda c, now: True)
    waits: list[float] = []

    async def stop_after_first_wait(_cid, seconds):
        waits.append(seconds)
        return False  # as if paused: ends the test loop

    monkeypatch.setattr(cr, "_idle", stop_after_first_wait)
    camp = client.post("/api/campaigns/", json={"name": "Expireds", "agent_id": agent_id, "always_on": True}).json()
    assert camp["always_on"] is True
    _set_status(camp["id"], "running")
    asyncio.run(cr._process_call_queue(camp["id"]))
    assert waits and waits[0] <= 60
    assert client.get(f"/api/campaigns/{camp['id']}").json()["status"] == "running"

    std = client.post("/api/campaigns/", json={"name": "One-off", "agent_id": agent_id}).json()
    _set_status(std["id"], "running")
    asyncio.run(cr._process_call_queue(std["id"]))
    assert client.get(f"/api/campaigns/{std['id']}").json()["status"] == "completed"


def test_adding_leads_picks_a_finished_campaign_back_up(client, agent_id, monkeypatch):
    from app.routers import campaigns as cr

    started: list[str] = []

    async def fake_queue(cid):
        started.append(cid)

    monkeypatch.setattr(cr, "_process_call_queue", fake_queue)
    camp = client.post("/api/campaigns/", json={"name": "Done list", "agent_id": agent_id}).json()
    _set_status(camp["id"], "completed")
    r = client.post("/api/contacts", json={"name": "New Lead", "phone": "+14155550177", "campaign_id": camp["id"]})
    assert r.status_code in (200, 201), r.text
    assert client.get(f"/api/campaigns/{camp['id']}").json()["status"] == "running"

    paused = client.post("/api/campaigns/", json={"name": "On hold", "agent_id": agent_id}).json()
    _set_status(paused["id"], "paused")
    client.post("/api/contacts", json={"name": "Other", "phone": "+14155550178", "campaign_id": paused["id"]})
    assert client.get(f"/api/campaigns/{paused['id']}").json()["status"] == "paused"  # never restarts a pause


def test_follow_up_plan_from_plain_words(client, monkeypatch):
    from app.services import llm

    async def fake_chat(payload, timeout=0):
        assert payload["response_format"] == {"type": "json_object"}
        return {"choices": [{"message": {"content": json.dumps({
            "retry_schedule": [240, 1200, 1440, 99999999, -5], "call_days": [0, 1, 2, 3, 4, 9],
            "call_window_start": "10:00", "call_window_end": "18:00"})}}]}

    monkeypatch.setattr(llm, "_chat", fake_chat)
    out = client.post("/api/campaigns/plan", json={"text": "call right away, 4h later, then daily, weekdays 10-6"}).json()
    assert out["retry_schedule"] == [240, 1200, 1440, 43200] and out["call_days"] == [0, 1, 2, 3, 4]
    assert out["call_window_start"] == "10:00" and out["understood"]
    assert out["summary"][0].startswith("Call 1") and any("Mon–Fri" in s for s in out["summary"])

    async def down(payload, timeout=0):
        raise RuntimeError("no key")

    monkeypatch.setattr(llm, "_chat", down)
    out = client.post("/api/campaigns/plan", json={"text": "whatever"}).json()
    assert out["retry_schedule"] and out["understood"] is False  # the default plan still comes back
