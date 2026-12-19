"""Texting automations: no-answer sequences, after-call texts by result, during-call texts, blasts, STOP and replies."""

import asyncio
import datetime as dt
import uuid

import pytest

from tests.test_billing import _account

UTC = dt.timezone.utc


@pytest.fixture
def texts(monkeypatch):
    from cryptography.fernet import Fernet

    from app.config import settings
    from app.services import sms

    monkeypatch.setattr(settings, "secrets_encryption_key", Fernet.generate_key().decode())
    sent = []

    async def send(provider, sid, secret, frm, to, body, profile=""):
        sent.append((to, body))
        return f"SM{len(sent)}"

    async def verify(provider, sid, secret, frm):
        return "Twilio · Test"

    monkeypatch.setattr(sms, "send", send)
    monkeypatch.setattr(sms, "verify", verify)
    monkeypatch.setattr("app.services.quiet_hours.ok_to_call", lambda phone, at: True)
    return sent


def _setup(client, make_client, name):
    org, c = _account(client, make_client, name)
    r = c.put("/api/phone-numbers/messaging", json={"provider": "twilio", "account_sid": "AC" + "1" * 32,
                                                     "secret": "tok", "from_number": "+15125550000"})
    assert r.status_code == 200, r.text
    agent = c.get("/api/agents/").json()[0]
    return org, c, agent


def _lead(org_id, phone, name="Dana Price"):
    from app.database import AsyncSessionLocal
    from app.models.lead import Lead

    async def go():
        async with AsyncSessionLocal() as db:
            lead = Lead(org_id=uuid.UUID(org_id), name=name, phone=phone)
            db.add(lead)
            await db.commit()
            return lead.id
    return asyncio.run(go())


def _finish(org_id, lead_id, phone, outcome, agent_id, call_id=None):
    from app.services import texting

    data = {"call_id": call_id or str(uuid.uuid4()), "outcome": outcome, "to_phone": phone, "agent_id": agent_id,
            "agent_name": "Acme · Sofia", "contact": {"id": str(lead_id), "phone": phone}, "direction": "outbound"}
    return asyncio.run(texting.after_call(data, uuid.UUID(org_id)))


def _send_due(minutes=0):
    from app.database import AsyncSessionLocal
    from app.services import texting

    async def go():
        async with AsyncSessionLocal() as db:
            return await texting.send_due(db, dt.datetime.now(UTC) + dt.timedelta(minutes=minutes))
    return asyncio.run(go())


def test_no_answer_sequence_runs_then_stops_when_they_talk(client, make_client, texts):
    org, c, agent = _setup(client, make_client, "Text Seq Co")
    r = c.post("/api/texting/automations", json={
        "trigger": "no_answer", "agent_id": agent["id"], "name": "Missed you",
        "steps": [{"delay_minutes": 0, "body": "Hi {{first_name}}, it's {{agent_name}} with {{business_name}}. Tried calling."},
                  {"delay_minutes": 60 * 24, "body": "Still around, {{first_name}}?"}]})
    assert r.status_code == 201, r.text
    phone = "+15125551201"
    lead = _lead(org["id"], phone)
    assert _finish(org["id"], lead, phone, "no_answer", agent["id"]) == 2
    assert _finish(org["id"], lead, phone, "voicemail", agent["id"]) == 0  # already running: not restarted
    assert _send_due() == 1
    assert texts[0] == (phone, "Hi Dana, it's Sofia with Text Seq Co. Tried calling.")
    # They pick up next time: the rest of the "couldn't reach you" sequence is dropped.
    _finish(org["id"], lead, phone, "not_interested", agent["id"])
    assert _send_due(minutes=60 * 25) == 0
    log = c.get("/api/texting/messages").json()["messages"]
    assert {m["status"] for m in log} == {"sent", "cancelled"}


def test_after_call_texts_only_for_chosen_results_and_never_to_dnc(client, make_client, texts):
    org, c, agent = _setup(client, make_client, "Text After Co")
    c.post("/api/texting/automations", json={"trigger": "after_call", "outcomes": ["meeting_booked"],
                                              "steps": [{"body": "See you {{meeting_time}}!"}]})
    phone = "+15125551202"
    lead = _lead(org["id"], phone)
    assert _finish(org["id"], lead, phone, "not_interested", agent["id"]) == 0
    from app.services import texting
    data = {"call_id": str(uuid.uuid4()), "outcome": "meeting_booked", "to_phone": phone, "agent_id": agent["id"],
            "meeting_time": "Tuesday at 2 PM", "contact": {"id": str(lead)}, "direction": "outbound"}
    assert asyncio.run(texting.after_call(data, uuid.UUID(org["id"]))) == 1
    assert _send_due() == 1 and texts[-1] == (phone, "See you Tuesday at 2 PM!")
    # do-not-call: nothing, ever.
    other = _lead(org["id"], "+15125551203")
    assert _finish(org["id"], other, "+15125551203", "do_not_call", agent["id"]) == 0


def test_stop_reply_opts_out_and_blast_skips_them(client, make_client, texts):
    org, c, agent = _setup(client, make_client, "Text Stop Co")
    a, b = "+15125551204", "+15125551205"
    _lead(org["id"], a, "Ann Lee")
    _lead(org["id"], b, "Bo Kim")
    url = c.get("/api/texting").json()["reply_url"]
    token = url.rsplit("/", 1)[-1]
    r = client.post(f"/api/texting/inbound/{token}", data={"From": a, "Body": "STOP", "MessageSid": "SMx"})
    assert r.status_code == 200 and "<Response>" in r.text
    preview = c.post("/api/texting/blasts", json={"body": "Hi {{first_name}}, open house Sunday."}).json()
    assert preview["recipients"] == 1 and preview["preview"].endswith("Reply STOP to opt out.")
    out = c.post("/api/texting/blasts", json={"body": "Hi {{first_name}}, open house Sunday.", "confirm": True}).json()
    assert out["recipients"] == 1
    assert _send_due(minutes=1) == 1
    assert texts == [(b, "Hi Bo, open house Sunday.\nReply STOP to opt out.")]
    assert client.post("/api/texting/inbound/not-a-real-token-xxxxxxxx", data={"From": a}).status_code == 404


def test_during_call_text_is_offered_to_the_agent_and_sent_once(client, make_client, texts):
    org, c, agent = _setup(client, make_client, "Text Live Co")
    r = c.post("/api/texting/automations", json={"trigger": "during_call", "name": "Listing link",
                                                  "when": "When they ask for the listing",
                                                  "steps": [{"body": "Here's the listing, {{first_name}}: https://x.co/1"}]})
    assert r.status_code == 201
    from app.database import AsyncSessionLocal
    from app.models.agent import Agent
    from app.models.call_log import CallLog
    from app.services import texting

    phone = "+15125551206"
    lead = _lead(org["id"], phone)

    async def go():
        async with AsyncSessionLocal() as db:
            ag = await db.get(Agent, uuid.UUID(agent["id"]))
            tools = await texting.tools_for(db, ag)
            call = CallLog(org_id=uuid.UUID(org["id"]), agent_id=ag.id, lead_id=lead, call_type="outbound",
                           to_phone=phone, status="in_progress", livekit_room_name="room-text-test")
            db.add(call)
            await db.commit()
            first = await texting.send_during_call(db, call, tools[0]["id"])
            again = await texting.send_during_call(db, call, tools[0]["id"])
            return tools, first, again

    tools, first, again = asyncio.run(go())
    assert tools == [{"id": r.json()["id"], "name": "Listing link", "when": "When they ask for the listing"}]
    assert first.startswith("Sent") and again.startswith("Already sent")
    assert texts == [(phone, "Here's the listing, Dana: https://x.co/1")]


def test_render_drops_missing_placeholders_cleanly():
    from app.services.texting import render

    assert render("Hi {{first_name}}, it's {{agent_name}}.", {"agent_name": "Sofia"}) == "Hi, it's Sofia."
