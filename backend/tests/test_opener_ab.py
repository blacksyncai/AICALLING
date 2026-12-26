"""Opener A/B tests: each outbound call opens with one of the agent's openers and remembers which."""

import asyncio
import json
import uuid
from datetime import datetime, timezone

from app.database import AsyncSessionLocal
from app.models.call_log import CallLog
from app.services import outbound_call


def test_openers_are_saved_cleaned_and_capped(client, agent_id):
    r = client.patch(f"/api/agents/{agent_id}", json={"first_message": "Hey, is this {{first_name}}?",
                                                      "opener_variants": ["  Hi {{first_name}},  quick one ", ""]})
    assert r.status_code == 200, r.text
    assert r.json()["opener_variants"] == ["Hi {{first_name}}, quick one"]
    too_many = client.patch(f"/api/agents/{agent_id}", json={"opener_variants": ["a", "b", "c", "d"]})
    assert too_many.status_code == 422
    assert client.patch(f"/api/agents/{agent_id}", json={"opener_variants": []}).json()["opener_variants"] == []


def test_dispatch_picks_an_opener_and_records_it(monkeypatch):
    from types import SimpleNamespace

    agent = SimpleNamespace(id=uuid.uuid4(), first_message="A", opener_variants=["B", "C"])
    monkeypatch.setattr(outbound_call, "agent_to_runtime", lambda a: {"first_message": a.first_message})
    import app.agent.runtime as rt
    monkeypatch.setattr(rt, "with_pronunciations", lambda cfg, p: cfg)
    seen = set()
    for _ in range(60):
        log = SimpleNamespace(id=uuid.uuid4(), opener_variant=None)
        meta = json.loads(outbound_call._build_metadata(log, agent, {}, "outbound", None))
        assert meta["agent"]["first_message"] == ["A", "B", "C"][log.opener_variant]
        assert meta["agent"]["opener_variant"] == log.opener_variant
        seen.add(log.opener_variant)
    assert seen == {0, 1, 2}
    # Inbound calls and agents without variants are untouched.
    log = SimpleNamespace(id=uuid.uuid4(), opener_variant=None)
    meta = json.loads(outbound_call._build_metadata(log, agent, {}, "inbound", None))
    assert log.opener_variant is None and meta["agent"]["first_message"] == "A"


def test_results_per_opener(client, agent_id):
    client.patch(f"/api/agents/{agent_id}", json={"first_message": "A", "opener_variants": ["B"]})
    org_id = client.get("/api/auth/me").json()["org"]["id"]

    async def seed():
        async with AsyncSessionLocal() as db:
            for variant, outcome, secs in [(0, "not_interested", 10), (0, "meeting_booked", 120), (0, "voicemail", 8),
                                           (1, "interested", 45), (1, "no_answer", 0), (5, "callback", 60)]:
                db.add(CallLog(id=uuid.uuid4(), org_id=uuid.UUID(org_id), agent_id=uuid.UUID(agent_id),
                               call_type="outbound", to_phone="+14155550100", livekit_room_name=f"ab-{uuid.uuid4().hex[:6]}",
                               status="completed", outcome=outcome, duration_seconds=secs, opener_variant=variant,
                               started_at=datetime.now(timezone.utc)))
            await db.commit()
    asyncio.run(seed())
    r = client.get(f"/api/agents/{agent_id}/openers").json()
    a, b = r["variants"]
    assert (a["line"], a["placed"], a["reached"], a["hung_up_early"], a["conversations"], a["meetings"]) == ("A", 3, 2, 1, 1, 1)
    assert (b["line"], b["placed"], b["reached"], b["conversations"]) == ("B", 2, 1, 1)
    assert a["conversation_rate"] == 0.5 and r["leader"] is None


def test_live_agent_cant_be_saved_without_a_script_or_voice(client, agent_id):
    client.patch(f"/api/agents/{agent_id}", json={"system_prompt": "You are Sam.", "status": "active"})
    r = client.patch(f"/api/agents/{agent_id}", json={"system_prompt": "   "})
    assert client.get(f"/api/agents/{agent_id}").json()["status"] == "active"
    assert r.status_code == 422 and "script" in r.json()["detail"]
    assert client.patch(f"/api/agents/{agent_id}", json={"voice_id": ""}).status_code == 422
    # Paused agents can be cleared while they're rewritten.
    client.patch(f"/api/agents/{agent_id}", json={"status": "paused"})
    assert client.patch(f"/api/agents/{agent_id}", json={"system_prompt": ""}).status_code == 200
