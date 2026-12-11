"""Maxwell's audit: do-not-call is per number across the account, a per-contact call cap, Radar sees BlackSync calls."""
import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.database import AsyncSessionLocal
from app.models.account import Organization
from app.models.call_log import CallLog
from app.models.lead import Lead
from app.services import suppression
from app.services.crm import radar_history
from app.services.crm.radar import Signals
from tests.test_phone_numbers import _account

NOW = datetime.now(timezone.utc)


def _run(c):
    return asyncio.run(c)


async def _setup(org_id):
    async with AsyncSessionLocal() as db:
        a = Lead(id=uuid.uuid4(), org_id=org_id, name="Armm Asset A", phone="+12055550101", status="no_answer")
        b = Lead(id=uuid.uuid4(), org_id=org_id, name="Armm Asset (other campaign)", phone="+12055550199",
                 phones=[{"number": "+12055550199", "status": "untried"}, {"number": "+12055550101", "status": "untried"}],
                 status="new")
        db.add_all([a, b])
        db.add(CallLog(id=uuid.uuid4(), org_id=org_id, lead_id=a.id, call_type="outbound", to_phone="+12055550101",
                       livekit_room_name=f"r-{uuid.uuid4().hex[:6]}", status="completed", outcome="do_not_call",
                       started_at=NOW - timedelta(days=2), duration_seconds=20))
        await db.commit()
        return a.id, b.id


def test_do_not_call_blocks_the_number_on_every_contact(client, make_client):
    org, _ = _account(client, make_client, "DNC Co")
    org_id = uuid.UUID(org["id"])
    a_id, b_id = _run(_setup(org_id))

    async def check():
        async with AsyncSessionLocal() as db:
            assert await suppression.suppressed(db, org_id, ["(205) 555-0101", "+12055550199"]) == {"+12055550101"}
            o = await db.get(Organization, org_id)
            b = await db.get(Lead, b_id)
            # Contact B carries the number as its second line, in another campaign: still blocked.
            assert await suppression.dial_block(db, o, b, "+12055550101") == "dnc" and b.do_not_call
            assert await suppression.suppress_number(db, org_id, "+12055550101") >= 1
            await db.commit()
            imported = Lead(id=uuid.uuid4(), org_id=org_id, name="Re-imported", phone="+12055550101", status="new")
            db.add(imported)
            assert await suppression.mark_imported(db, org_id, [imported]) == 1 and imported.do_not_call
    _run(check())


def test_manual_and_radar_calls_refuse_a_do_not_call_number(client, make_client, monkeypatch):
    from app.services.outbound_call import CallSetupError, call_service

    org, owner = _account(client, make_client, "DNC Dispatch Co")
    org_id = uuid.UUID(org["id"])
    _run(_setup(org_id))
    agent_id = owner.get("/api/agents/").json()[0]["id"]

    from app.config import settings

    monkeypatch.setattr(settings, "livekit_sip_outbound_trunk_id", "trunk-test")

    async def dial():
        from app.models.agent import Agent

        async with AsyncSessionLocal() as db:
            agent = await db.get(Agent, uuid.UUID(agent_id))
            with pytest.raises(CallSetupError, match="do-not-call"):
                await call_service.dispatch_call(None, db, agent=agent, to_phone="+12055550101")
    _run(dial())


def test_per_contact_cap_counts_every_campaign_and_number(client, make_client):
    org, owner = _account(client, make_client, "Cap Co")
    org_id = uuid.UUID(org["id"])
    assert owner.patch("/api/account/org", json={"max_dials_per_contact": 3}).json()["max_dials_per_contact"] == 3

    async def run():
        async with AsyncSessionLocal() as db:
            lead = Lead(id=uuid.uuid4(), org_id=org_id, name="Busy", phone="+12055550300",
                        phones=[{"number": "+12055550300"}, {"number": "+12055550301"}], status="no_answer")
            db.add(lead)
            for i, (n, status) in enumerate([("+12055550300", "no_answer"), ("+12055550301", "no_answer"),
                                              ("+12055550300", "failed"), ("+12055550301", "no_answer")]):
                db.add(CallLog(id=uuid.uuid4(), org_id=org_id, lead_id=lead.id, call_type="outbound", to_phone=n,
                               livekit_room_name=f"c{i}-{uuid.uuid4().hex[:6]}", status=status,
                               started_at=NOW - timedelta(hours=i)))
            await db.commit()
            o = await db.get(Organization, org_id)
            # 3 dials reached the carrier (the failed one didn't): at the cap.
            assert await suppression.dials_to_contact(db, lead.id) == 3
            assert await suppression.dial_block(db, o, lead, "+12055550300") == "cap"
            o.max_dials_per_contact = None
            assert await suppression.dial_block(db, o, lead, "+12055550300") is None
    _run(run())
    assert owner.patch("/api/account/org", json={"max_dials_per_contact": 0}).json()["max_dials_per_contact"] is None


def test_radar_counts_blacksync_calls_by_phone_without_a_crm_link(client, make_client):
    org, _ = _account(client, make_client, "Radar Co")
    org_id = uuid.UUID(org["id"])

    async def run():
        async with AsyncSessionLocal() as db:
            # Called from a CSV contact that was never linked to the Lofty lead.
            db.add(CallLog(id=uuid.uuid4(), org_id=org_id, call_type="outbound", to_phone="+12055550400",
                           livekit_room_name=f"r-{uuid.uuid4().hex[:6]}", status="no_answer", outcome="voicemail",
                           started_at=NOW - timedelta(days=3)))
            db.add(CallLog(id=uuid.uuid4(), org_id=org_id, call_type="outbound", to_phone="+12055550401",
                           livekit_room_name=f"r-{uuid.uuid4().hex[:6]}", status="completed", outcome="interested",
                           started_at=NOW - timedelta(days=1), duration_seconds=90))
            await db.commit()
            lofty_new = Signals(external_id="1", name="Never?", phone="(205) 555-0400", created_at=NOW - timedelta(days=9),
                                calls=0, calls_known=True)
            second_line = Signals(external_id="2", name="Second line", phone="+12055550499",
                                  created_at=NOW - timedelta(days=9), calls=0, calls_known=True,
                                  extra={"phones": ["+12055550499", "+12055550401"]})
            logged_too = Signals(external_id="3", name="Logged both places", phone="+12055550400",
                                 created_at=NOW - timedelta(days=9), calls=1, calls_known=True)
            await radar_history.enrich(db, org_id, "lofty", [lofty_new, second_line, logged_too])
            return lofty_new, second_line, logged_too
    a, b, c = _run(run())
    assert a.calls == 1 and a.extra["blacksync_history"]  # not "never contacted" any more
    assert b.connected_calls == 1 and b.contacted is True  # matched on the contact's other number
    assert c.calls == 1  # the same call logged in Lofty and BlackSync isn't counted twice
    groups = {p["key"]: [i["name"] for i in p["items"]] for p in radar_history.build([a, b, c])["plays"]}
    assert "Never?" not in groups["never_called"]


def test_lofty_reads_logged_calls_and_logs_direction():
    from app.services.crm.providers import PROVIDERS, _LOFTY_OUTCOME

    lofty = PROVIDERS["lofty"]
    s = Signals(external_id="9", name="x", phone="+12055550500")
    lofty._apply_activities(s, [
        {"logType": "logCall", "callingOutcome": "NoAnswer", "activityTime": "2026-11-20T10:00:00Z"},
        {"type": "Call", "direction": "outbound", "callingOutcome": "Talked", "activityTime": "2026-11-21T10:00:00Z"},
        {"communicationType": "Text", "direction": "inbound", "activityTime": "2026-11-22T10:00:00Z"}])
    assert s.calls == 2 and s.connected_calls == 1 and s.inbound_kind == "Texted you"
    assert _LOFTY_OUTCOME["failed"] == "BadNumber"  # a carrier failure isn't logged as "no answer"


def test_test_call_to_a_do_not_call_number_needs_an_override_that_is_logged(client, make_client, monkeypatch):
    """Your own number got marked do-not-call: the test call asks first, then goes out as the business's decision."""
    from app.config import settings
    from app.services import outbound_call
    from tests.test_phone_numbers import _FakeLK

    org, owner = _account(client, make_client, "DNC Override Co", credits=50)
    org_id = uuid.UUID(org["id"])
    _run(_setup(org_id))
    monkeypatch.setattr(outbound_call, "_lk", lambda: _FakeLK([]))
    monkeypatch.setattr(settings, "livekit_sip_outbound_trunk_id", "ST_test")
    agent = owner.post("/api/agents/", json={"template": "sales_sdr"}).json()

    r = owner.post(f"/api/agents/{agent['id']}/phone-call", json={"to_phone": "+12055550101"})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "do_not_call"
    assert "your business's decision" in r.json()["detail"]["override"]

    r = owner.post(f"/api/agents/{agent['id']}/phone-call", json={"to_phone": "+12055550101", "override_dnc": True})
    assert r.status_code == 200, r.text
    record = owner.get(f"/api/calls/{r.json()['call_id']}").json()["dnc_override"]
    assert record["decision"] == "business" and record["number"] == "+12055550101" and record["user_id"]

    async def still_blocked():
        async with AsyncSessionLocal() as db:  # the number stays do-not-call for everything else
            assert await suppression.suppressed(db, org_id, ["+12055550101"]) == {"+12055550101"}
    _run(still_blocked())
