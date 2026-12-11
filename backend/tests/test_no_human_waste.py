"""Credits spent on calls where no person spoke (PorchLight, Dec 7-9: 1,532 dials, ~90% of credits on no-human calls).

AI time only when a person talked; phone trees and looping recordings count as machines; dead numbers are
never redialed; the same number isn't redialed minutes later; a carrier over capacity backs every dialer off.
"""
import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from tests.test_billing import _account, _balance

IVR = [
    {"role": "assistant", "text": "Hi, this is Zane calling from RCI. Is"},
    {"role": "user", "text": "What Please four digit extension, you may enter it now."},
    {"role": "assistant", "text": "This is Zane with RCI."},
    {"role": "user", "text": "Visit our website at w w w dot s j c c dot e d u for campus numbers and hours of operation."},
    {"role": "user", "text": "To dial by name, press one. Student services such as admissions press two."},
    {"role": "user", "text": "To dial by name, press one. Student services such as admissions press two."},
]
SCREENED = [
    {"role": "assistant", "text": "Hi, this is Zane calling from RCI. Is this Alfons?"},
    {"role": "user", "text": "I'm an AI assistant recording this call for the person you're trying to reach."},
    {"role": "tool", "tool": "call_screener", "args": {"action": "answer"}},
    {"role": "assistant", "text": "This is Zane with RCI."},
]
PERSON = [
    {"role": "assistant", "text": "Hi, this is Zane calling from RCI. Is this Dana?"},
    {"role": "user", "text": "Yeah, this is Dana. What's this about?"},
    {"role": "assistant", "text": "I'm reaching out about the property over on Elm Street."},
    {"role": "user", "text": "Not interested, thanks."},
]


def _call(client, org_id, agent_id, seconds, outcome, transcript):
    from app.database import AsyncSessionLocal
    from app.models.call_log import CallLog

    call_id = uuid.uuid4()
    now = datetime.now(timezone.utc)

    async def make():
        async with AsyncSessionLocal() as db:
            db.add(CallLog(id=call_id, org_id=uuid.UUID(org_id), agent_id=uuid.UUID(agent_id), call_type="outbound",
                           to_phone="+14155550123", livekit_room_name=f"call-{call_id}", status="connected",
                           started_at=now - timedelta(seconds=seconds + 5), answered_at=now - timedelta(seconds=seconds)))
            await db.commit()

    asyncio.run(make())
    client.post(f"/internal/calls/{call_id}/outcome", json={"outcome": outcome, "transcript": transcript})
    return call_id


def test_ai_time_billed_only_when_a_person_spoke(client, make_client):
    org, c = _account(client, make_client, "No Human Co", credits=10)
    agent = c.get("/api/agents/").json()[0]
    # A 105 s phone tree the model labeled "no_decision", a 37 s screener, a 49 s silent pickup: line fee only.
    for seconds, outcome, transcript in ((105, "no_decision", IVR), (37, "screened", SCREENED),
                                         (49, "completed", [{"role": "assistant", "text": "Hi, is this Nawang?"}])):
        cid = _call(client, org["id"], agent["id"], seconds, outcome, transcript)
        line = -(-seconds // 60) * 0.053
        assert c.get(f"/api/calls/{cid}").json()["credits_used"] == pytest.approx(line), outcome
    # A person who talked: AI time too (60 s at 1.0 + one line minute).
    cid = _call(client, org["id"], agent["id"], 60, "not_interested", PERSON)
    assert c.get(f"/api/calls/{cid}").json()["credits_used"] == pytest.approx(1.053)


def test_phone_trees_and_loops_are_machines():
    from app.agent.runtime import carrier_intercept, ivr_menu_match, person_answered, repeated_recording

    assert ivr_menu_match("To dial by name, press one.") and ivr_menu_match("Please enter your party's extension now")
    assert not ivr_menu_match("Hello? Who is this?") and not ivr_menu_match("I'd press the realtor on that one")
    assert repeated_recording(["Our office is closed for the holiday weekend.", "Our office is closed for the holiday weekend."])
    assert not repeated_recording(["Hello?", "Hello?"])  # short repeats are people
    assert not person_answered(IVR) and person_answered(PERSON)
    assert carrier_intercept([{"role": "user", "text": "The number you have dialed is not in service."}])
    assert not carrier_intercept(PERSON)


def test_same_number_never_redialed_within_minutes():
    from app.routers.campaigns import SAME_NUMBER_MIN_GAP_MINUTES, _record_attempt

    now = datetime(2026, 12, 9, 18, 0, tzinfo=timezone.utc)
    # "Try other numbers", 2 rounds per number, 10 minutes apart: the second round on the same number waits 30+.
    campaign = SimpleNamespace(try_other_numbers=True, rounds_per_number=2, number_gap_minutes=10,
                               retry_schedule=None, retry_delay_minutes=5, max_attempts=3)
    lead = SimpleNamespace(phone="+14155550001", attempts=0, last_called_at=None, next_attempt_at=None,
                           phones=[{"number": "+14155550001", "status": "untried", "attempts": 0, "round": 0}])
    _record_attempt(lead, campaign, now, "+14155550001")
    assert lead.next_attempt_at - now >= timedelta(minutes=SAME_NUMBER_MIN_GAP_MINUTES) > timedelta(minutes=10)
    # A short retry schedule on a one-number contact is held to the same floor.
    single = SimpleNamespace(try_other_numbers=False, rounds_per_number=None, number_gap_minutes=None,
                             retry_schedule=[5], retry_delay_minutes=5, max_attempts=2)
    lead2 = SimpleNamespace(phone="+14155550002", attempts=0, last_called_at=None, next_attempt_at=None, phones=None)
    _record_attempt(lead2, single, now, "+14155550002")
    assert lead2.next_attempt_at - now >= timedelta(minutes=SAME_NUMBER_MIN_GAP_MINUTES)


def test_intercepted_number_is_ruled_out(client):
    from app.database import AsyncSessionLocal
    from app.models.call_log import CallLog
    from app.models.lead import Lead
    from app.services import lead_phones

    org_id = uuid.UUID(client.get("/api/auth/me").json()["org"]["id"])
    lead_id, call_id = uuid.uuid4(), uuid.uuid4()

    async def make():
        async with AsyncSessionLocal() as db:
            db.add(Lead(id=lead_id, org_id=org_id, name="Gone", phone="+14155550901", status="calling",
                        phones=[{"number": "+14155550901", "status": "untried", "attempts": 1, "round": 1}]))
            db.add(CallLog(id=call_id, org_id=org_id, lead_id=lead_id, call_type="outbound", to_phone="+14155550901",
                           livekit_room_name=f"call-{call_id}", status="connected",
                           started_at=datetime.now(timezone.utc), answered_at=datetime.now(timezone.utc)))
            await db.commit()

    asyncio.run(make())
    client.post(f"/internal/calls/{call_id}/outcome", json={"outcome": "voicemail", "transcript": [
        {"role": "user", "text": "We're sorry. The number you have dialed is not in service. Please check the number and dial again."}]})

    async def check():
        async with AsyncSessionLocal() as db:
            return lead_phones.numbers(await db.get(Lead, lead_id))[0]["status"]

    assert asyncio.run(check()) == "disconnected"


def test_paused_agent_status_still_dials_running_campaign(client):
    """"paused" is an agent's default until launched; running campaigns on it keep dialing (Maxwell, Dec 9)."""
    from app.database import AsyncSessionLocal
    from app.models.agent import Agent
    from app.models.campaign import Campaign
    from app.routers.campaigns import _wait_for_capacity

    me = client.get("/api/auth/me").json()
    agent_id = client.get("/api/agents/").json()[0]["id"]
    org_id = uuid.UUID(me["org"]["id"])
    camp_id = uuid.uuid4()

    async def run():
        async with AsyncSessionLocal() as db:
            agent = await db.get(Agent, uuid.UUID(agent_id))
            agent.status = "paused"
            db.add(Campaign(id=camp_id, org_id=org_id, agent_id=agent.id, name="Paused agent", status="running"))
            await db.commit()
        assert await asyncio.wait_for(_wait_for_capacity(camp_id), timeout=5.0) is True
        async with AsyncSessionLocal() as db:
            (await db.get(Agent, uuid.UUID(agent_id))).status = "active"
            (await db.get(Campaign, camp_id)).status = "completed"
            await db.commit()

    asyncio.run(run())


def test_carrier_over_capacity_backs_off_and_gives_the_try_back(client, monkeypatch):
    from app.config import settings
    from app.database import AsyncSessionLocal
    from app.models.lead import Lead
    from app.services import outbound_call as oc

    monkeypatch.setattr(settings, "livekit_sip_plivo_trunk_id", "ST_plivo", raising=False)
    monkeypatch.setitem(oc._BACKOFF, "until", 0.0)
    monkeypatch.setitem(oc._BACKOFF, "step", 0.0)
    assert oc._carrier_over_capacity(503, "ST_twilio") and oc._carrier_over_capacity(403, "ST_plivo")
    assert not oc._carrier_over_capacity(403, "ST_twilio") and not oc._carrier_over_capacity(404, "ST_plivo")
    assert oc._back_off() == 5 and oc.carrier_backoff_seconds() > 3
    assert oc._back_off() == 10  # keeps refusing: longer

    org_id = uuid.UUID(client.get("/api/auth/me").json()["org"]["id"])
    lead_id = uuid.uuid4()

    async def run():
        async with AsyncSessionLocal() as db:
            db.add(Lead(id=lead_id, org_id=org_id, name="Cap", phone="+14155550931", status="failed", attempts=1,
                        phones=[{"number": "+14155550931", "status": "no_answer", "attempts": 1, "round": 1}]))
            await db.commit()
        gave = await oc._give_back_try(lead_id, "+14155550931")
        async with AsyncSessionLocal() as db:
            lead = await db.get(Lead, lead_id)
            return gave, lead.status, lead.attempts, lead.phones[0]["round"]

    assert asyncio.run(run()) == (True, "new", 0, 0)
    monkeypatch.setitem(oc._BACKOFF, "until", 0.0)


def test_number_the_carrier_keeps_refusing_stops_being_redialed(client, monkeypatch):
    """Dec 10: Plivo refused two numbers ~50 times each, redialed every minute, each leaving a Failed row."""
    import types
    from sqlalchemy import select
    from app.config import settings
    from app.database import AsyncSessionLocal
    from app.models.call_log import CallLog
    from app.models.lead import Lead
    from app.services import outbound_call as oc

    monkeypatch.setattr(settings, "livekit_sip_plivo_trunk_id", "ST_plivo", raising=False)
    monkeypatch.setattr(oc, "DIAL_SPACING_SECONDS", 0)
    org_id = uuid.UUID(client.get("/api/auth/me").json()["org"]["id"])
    lead_id = uuid.uuid4()
    number = "+14155550932"

    class FakeSip:
        async def create_sip_participant(self, req, timeout=60):
            raise oc.api.SipCallError("unavailable", "refused", status=503, metadata={"sip_status_code": "403", "sip_status": "Forbidden"})

    class FakeRoom:
        async def delete_room(self, req):
            return None

    class FakeLK:
        sip, room = FakeSip(), FakeRoom()

        async def aclose(self):
            return None

    monkeypatch.setattr(oc, "_lk", lambda: FakeLK())
    req = types.SimpleNamespace(sip_call_to=number, sip_trunk_id="ST_plivo", sip_number="+14155550000")

    async def dial_once():
        monkeypatch.setitem(oc._BACKOFF, "until", 0.0)
        call_id = uuid.uuid4()
        async with AsyncSessionLocal() as db:
            lead = await db.get(Lead, lead_id)
            lead.attempts = (lead.attempts or 0) + 1  # what campaigns._record_attempt does for a pass-starting dial
            lead.phones = [{**lead.phones[0], "round": 1, "attempts": (lead.phones[0].get("attempts") or 0) + 1}]
            await db.flush()
            db.add(CallLog(id=call_id, org_id=org_id, lead_id=lead_id, call_type="outbound", status="initiated",
                           to_phone=number, livekit_room_name=f"room-{call_id}"))
            await db.commit()
        await oc._dial_and_watch(req, call_id, lead_id, "room-x")
        async with AsyncSessionLocal() as db:
            return await db.get(CallLog, call_id)

    async def run():
        async with AsyncSessionLocal() as db:
            db.add(Lead(id=lead_id, org_id=org_id, name="Refused", phone=number, status="new", attempts=0,
                        phones=[{"number": number, "status": "new", "attempts": 0, "round": 0}]))
            await db.commit()
        first, second, third = await dial_once(), await dial_once(), await dial_once()
        async with AsyncSessionLocal() as db:
            lead = await db.get(Lead, lead_id)
            rows = (await db.execute(select(CallLog).where(CallLog.lead_id == lead_id))).scalars().all()
            return first, second, third, lead.attempts, rows

    first, second, third, attempts, rows = asyncio.run(run())
    assert first is None and second is None  # refused before ringing: no row, try given back
    assert third is not None and third.status == "failed" and "refused this number" in third.summary
    assert attempts == 1 and len(rows) == 1  # the third refusal counts as one real try


def test_refused_second_dial_in_a_pass_does_not_give_back_a_try(client):
    """Dec 11, Maxwell: with "Try other numbers" (2 rounds) the second dial of a pass never used a try, but a refusal
    gave one back anyway. The contact sat at 0 tries after 6 refusals and would be redialed forever."""
    from app.database import AsyncSessionLocal
    from app.models.lead import Lead
    from app.services import outbound_call as oc

    org_id = uuid.UUID(client.get("/api/auth/me").json()["org"]["id"])
    lead_id = uuid.uuid4()

    async def run():
        async with AsyncSessionLocal() as db:
            db.add(Lead(id=lead_id, org_id=org_id, name="Round two", phone="+14155550933", status="failed", attempts=1,
                        phones=[{"number": "+14155550933", "status": "no_answer", "attempts": 2, "round": 2}]))
            await db.commit()
        gave = await oc._give_back_try(lead_id, "+14155550933")
        async with AsyncSessionLocal() as db:
            lead = await db.get(Lead, lead_id)
            return gave, lead.attempts, lead.phones[0]["round"]

    assert asyncio.run(run()) == (True, 1, 1)  # the dial is undone, the pass's try stays counted
