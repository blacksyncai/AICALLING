"""Campaign calling rules: calling hours, automatic retries and Do-Not-Call."""

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.routers.campaigns import dial_eligibility, next_window_start, within_calling_hours

UTC = timezone.utc


def _camp(**kw):
    base = dict(call_window_start=None, call_window_end=None, call_days=None, timezone=None,
                max_attempts=None, retry_delay_minutes=None, retry_schedule=None)
    base.update(kw)
    return SimpleNamespace(**base)


def _lead(**kw):
    base = dict(status="new", attempts=None, next_attempt_at=None, do_not_call=None)
    base.update(kw)
    return SimpleNamespace(**base)


# ── Calling-hours helpers ─────────────────────────────────────────────────────


def test_defaults_are_weekday_business_hours_new_york():
    c = _camp()
    # Wed 2026-10-14 14:00 UTC = 10:00 EDT → inside.
    assert within_calling_hours(c, datetime(2026, 10, 14, 14, 0, tzinfo=UTC))
    # Wed 12:00 UTC = 08:00 EDT → before the window.
    assert not within_calling_hours(c, datetime(2026, 10, 14, 12, 0, tzinfo=UTC))
    # Wed 21:00 UTC = 17:00 EDT → the end is exclusive.
    assert not within_calling_hours(c, datetime(2026, 10, 14, 21, 0, tzinfo=UTC))
    # Sat 2026-10-17 15:00 UTC = 11:00 EDT → weekend.
    assert not within_calling_hours(c, datetime(2026, 10, 17, 15, 0, tzinfo=UTC))


def test_timezone_is_respected():
    c = _camp(timezone="Europe/London", call_window_start="09:00", call_window_end="12:00")
    # Wed 08:30 UTC = 09:30 BST → inside London's window, but before New York's.
    now = datetime(2026, 10, 14, 8, 30, tzinfo=UTC)
    assert within_calling_hours(c, now)
    assert not within_calling_hours(_camp(), now)
    # Naive datetimes are treated as UTC.
    assert within_calling_hours(c, now.replace(tzinfo=None))


def test_next_window_start():
    c = _camp()
    inside = datetime(2026, 10, 14, 14, 0, tzinfo=UTC)
    assert next_window_start(c, inside) == inside
    # Wed 06:00 EDT → same day 09:00 EDT (13:00 UTC).
    assert next_window_start(c, datetime(2026, 10, 14, 10, 0, tzinfo=UTC)) == datetime(2026, 10, 14, 13, 0, tzinfo=UTC)
    # Fri 18:00 EDT → Mon 09:00 EDT.
    assert next_window_start(c, datetime(2026, 10, 16, 22, 0, tzinfo=UTC)) == datetime(2026, 10, 19, 13, 0, tzinfo=UTC)
    # Across the DST change: Fri 2026-10-30 evening → Mon 2026-11-02 09:00 EST (14:00 UTC).
    assert next_window_start(c, datetime(2026, 10, 30, 22, 0, tzinfo=UTC)) == datetime(2026, 11, 2, 14, 0, tzinfo=UTC)
    # Weekend-only campaign, asked on a Monday.
    weekend = _camp(call_days=[5, 6], timezone="UTC", call_window_start="10:00", call_window_end="11:00")
    assert next_window_start(weekend, datetime(2026, 10, 12, 9, 0, tzinfo=UTC)) == datetime(2026, 10, 17, 10, 0, tzinfo=UTC)


# ── Retry eligibility ─────────────────────────────────────────────────────────


def test_dial_eligibility():
    now = datetime(2026, 10, 14, 14, 0, tzinfo=UTC)
    no_retry, retry3 = _camp(), _camp(max_attempts=3)

    assert dial_eligibility(_lead(), no_retry, now) == "now"
    assert dial_eligibility(_lead(do_not_call=True), no_retry, now) is None
    # Default is a single try: an unanswered contact is done.
    assert dial_eligibility(_lead(status="no_answer", attempts=1), no_retry, now) is None
    # With retries: due, not yet due, and out of tries.
    assert dial_eligibility(_lead(status="voicemail", attempts=1, next_attempt_at=now - timedelta(minutes=1)), retry3, now) == "now"
    assert dial_eligibility(_lead(status="no_answer", attempts=2, next_attempt_at=now + timedelta(hours=1)), retry3, now) == "later"
    assert dial_eligibility(_lead(status="failed", attempts=3, next_attempt_at=now - timedelta(hours=1)), retry3, now) is None
    # Answered outcomes are never retried; DNC beats everything.
    assert dial_eligibility(_lead(status="meeting_booked", attempts=1), retry3, now) is None
    assert dial_eligibility(_lead(status="no_answer", attempts=1, do_not_call=True), retry3, now) is None
    # Naive (SQLite) timestamps compare fine.
    naive_due = (now - timedelta(minutes=5)).replace(tzinfo=None)
    assert dial_eligibility(_lead(status="no_answer", attempts=1, next_attempt_at=naive_due), retry3, now) == "now"


# ── API ───────────────────────────────────────────────────────────────────────


def test_campaign_rules_create_update_and_validation(client):
    r = client.post("/api/campaigns/", json={"name": "Rules"})
    assert r.status_code == 201
    c = r.json()
    assert c["call_window_start"] == "09:00" and c["call_window_end"] == "17:00"
    assert c["call_days"] == [0, 1, 2, 3, 4] and c["timezone"] == "America/New_York"
    assert c["max_attempts"] == 1 and c["retry_delay_minutes"] == 60 and c["pending_retries"] == 0
    assert "within_calling_hours" in c and "next_window_at" in c

    r = client.post("/api/campaigns/", json={
        "name": "London", "call_window_start": "08:30", "call_window_end": "18:00", "call_days": [5, 0, 0],
        "timezone": "Europe/London", "max_attempts": 3, "retry_delay_minutes": 120})
    assert r.status_code == 201, r.text
    c2 = r.json()
    assert c2["call_days"] == [0, 5] and c2["timezone"] == "Europe/London" and c2["max_attempts"] == 3

    cid = c["id"]
    for bad in ({"call_window_start": "9am"}, {"call_window_start": "25:00"},
                {"call_window_start": "18:00"},  # after the default 17:00 end
                {"call_window_start": "10:00", "call_window_end": "10:00"},
                {"call_days": []}, {"call_days": [7]}, {"timezone": "Mars/Base"},
                {"max_attempts": 6}, {"max_attempts": 0}, {"retry_delay_minutes": 1}):
        r = client.patch(f"/api/campaigns/{cid}", json=bad)
        assert r.status_code == 400, (bad, r.text)
    assert client.post("/api/campaigns/", json={"name": "x", "timezone": "Nope/Nope"}).status_code == 400

    r = client.patch(f"/api/campaigns/{cid}", json={"call_window_end": "20:00", "call_days": [6],
                                                    "max_attempts": 5, "retry_delay_minutes": 1440})
    assert r.status_code == 200, r.text
    c = r.json()
    assert c["call_window_end"] == "20:00" and c["call_days"] == [6] and c["max_attempts"] == 5
    assert client.get(f"/api/campaigns/{cid}").json()["retry_delay_minutes"] == 1440
    assert c["retry_schedule"] == [1440] * 4

    # A custom schedule: 15 min, 20 min, next day, then every other day.
    r = client.patch(f"/api/campaigns/{cid}", json={"retry_schedule": [15, 20, 1440, 2880, 2880]})
    assert r.status_code == 200, r.text
    c = r.json()
    assert c["retry_schedule"] == [15, 20, 1440, 2880, 2880] and c["max_attempts"] == 6
    for bad in ({"retry_schedule": [1]}, {"retry_schedule": [60] * 11}, {"retry_schedule": [15 * 24 * 60]}):
        assert client.patch(f"/api/campaigns/{cid}", json=bad).status_code == 400, bad
    c = client.patch(f"/api/campaigns/{cid}", json={"retry_schedule": []}).json()
    assert c["max_attempts"] == 1 and c["retry_schedule"] == []
    # Going back to the simple fields drops the schedule.
    c = client.patch(f"/api/campaigns/{cid}", json={"max_attempts": 3, "retry_delay_minutes": 30}).json()
    assert c["retry_schedule"] == [30, 30]


def test_retry_schedule_spaces_each_try():
    from app.routers.campaigns import _record_attempt

    camp = _camp(max_attempts=4, retry_schedule=[15, 1440, 2880])
    lead = SimpleNamespace(attempts=0, last_called_at=None, next_attempt_at=None)
    now = datetime(2026, 1, 5, 15, tzinfo=UTC)
    waits = []
    for _ in range(3):
        _record_attempt(lead, camp, now)
        waits.append(lead.next_attempt_at - now)
    assert waits == [timedelta(minutes=15), timedelta(days=1), timedelta(days=2)]


@pytest.fixture
def dialing(monkeypatch):
    """Pretend phone calling is set up and capture dials instead of placing them."""
    from app.config import Settings, settings
    from app.services.outbound_call import call_service
    from app.routers import campaigns
    # Dial/DNC behavior must not depend on the weekday the test runner is started.
    class BusinessTime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = datetime(2026, 10, 14, 15, 0, tzinfo=UTC)
            return value.astimezone(tz) if tz else value.replace(tzinfo=None)
    monkeypatch.setattr(campaigns, "datetime", BusinessTime)

    monkeypatch.setattr(settings, "livekit_sip_outbound_trunk_id", "ST_test")
    monkeypatch.setattr(Settings, "phone_ready", property(lambda self: True))
    dialed: list[str] = []

    async def fake_dispatch(lead, db, **kw):
        dialed.append(str(lead.id))
        return SimpleNamespace(id=uuid.uuid4(), status="initiated")

    monkeypatch.setattr(call_service, "dispatch_call", fake_dispatch)
    return dialed


def test_do_not_call_contacts(client, agent_id, dialing):
    camp = client.post("/api/campaigns/", json={"name": "DNC", "agent_id": agent_id}).json()
    ok = client.post("/api/contacts", json={"name": "Ok", "phone": "+14155550101", "campaign_id": camp["id"]}).json()
    dnc = client.post("/api/contacts", json={"name": "Nope", "phone": "+14155550102", "campaign_id": camp["id"]}).json()
    assert ok["do_not_call"] is False

    r = client.patch(f"/api/contacts/{dnc['id']}", json={"do_not_call": True})
    assert r.status_code == 200 and r.json()["do_not_call"] is True

    # The contacts list can filter on it.
    ids = {c["id"] for c in client.get("/api/contacts", params={"dnc": "true"}).json()["items"]}
    assert dnc["id"] in ids and ok["id"] not in ids
    ids = {c["id"] for c in client.get("/api/contacts", params={"dnc": "false", "campaign_id": camp["id"]}).json()["items"]}
    assert ids == {ok["id"]}

    # A direct call is refused.
    r = client.post(f"/api/contacts/{dnc['id']}/call", json={"agent_id": agent_id})
    assert r.status_code == 400 and r.json()["detail"] == "This contact is on your Do-Not-Call list."

    # Calling a selection skips them.
    r = client.post(f"/api/campaigns/{camp['id']}/call", json={"lead_ids": [ok["id"], dnc["id"]]})
    assert r.status_code == 200, r.text
    assert r.json()["lead_ids"] == [ok["id"]] and r.json()["skipped_dnc"] == 1
    assert dialing == [ok["id"]]
    r = client.post(f"/api/campaigns/{camp['id']}/call", json={"lead_ids": [dnc["id"]]})
    assert r.status_code == 400

    # The campaign's lead list shows the flag and the try count.
    leads = {l["id"]: l for l in client.get(f"/api/campaigns/{camp['id']}/leads").json()["leads"]}
    assert leads[dnc["id"]]["do_not_call"] is True and leads[ok["id"]]["attempts"] == 1

    # Bulk on/off.
    r = client.post("/api/contacts/bulk", json={"ids": [ok["id"], dnc["id"]], "action": "dnc_on"})
    assert r.status_code == 200 and r.json()["updated"] == 2
    assert client.get(f"/api/contacts/{ok['id']}").json()["do_not_call"] is True
    client.post("/api/contacts/bulk", json={"ids": [ok["id"], dnc["id"]], "action": "dnc_off"})
    assert client.get(f"/api/contacts/{dnc['id']}").json()["do_not_call"] is False


def test_queue_picks_due_retries_and_skips_dnc(client, agent_id):
    """The queue's lead picker: new first-come, due retries, and waits on pending ones."""
    import asyncio

    from app.database import AsyncSessionLocal
    from app.models.campaign import Campaign
    from app.models.lead import Lead
    from app.routers.campaigns import _next_lead

    camp = client.post("/api/campaigns/", json={"name": "Retry", "agent_id": agent_id, "max_attempts": 3}).json()
    org_id = uuid.UUID(client.get("/api/auth/me").json()["org"]["id"])
    cid = uuid.UUID(camp["id"])
    now = datetime.now(UTC)

    async def run():
        async with AsyncSessionLocal() as db:
            def add(name, **kw):
                lead = Lead(id=uuid.uuid4(), org_id=org_id, campaign_id=cid, name=name, phone="+14155550199",
                            created_at=now - timedelta(minutes=10 - len(name)), **kw)
                db.add(lead)
                return lead
            add("dnc", status="new", do_not_call=True)
            later = add("later", status="no_answer", attempts=1, next_attempt_at=now + timedelta(hours=1))
            add("done", status="no_answer", attempts=3)
            add("booked", status="meeting_booked", attempts=1)
            await db.commit()
            campaign = await db.get(Campaign, cid)

            lead, waiting, earliest = await _next_lead(db, campaign, now)
            assert lead is None and waiting == 1
            assert abs((earliest - later.next_attempt_at.replace(tzinfo=UTC)).total_seconds()) < 1

            due = add("due", status="voicemail", attempts=1, next_attempt_at=now - timedelta(minutes=1))
            await db.commit()
            lead, _, _ = await _next_lead(db, campaign, now)
            assert lead.id == due.id

    asyncio.run(run())
    assert client.get(f"/api/campaigns/{camp['id']}").json()["pending_retries"] == 2


def test_new_contacts_go_before_due_retries(client, agent_id):
    """River Crossing (Nov 2026): due retries were picked in import order ahead of new contacts, so each day's
    retries used up the numbers' daily caps and 446 of 550 contacts were never dialed."""
    import asyncio

    from app.database import AsyncSessionLocal
    from app.models.campaign import Campaign
    from app.models.lead import Lead
    from app.routers.campaigns import _next_lead, _record_attempt

    camp = client.post("/api/campaigns/", json={"name": "Mixed", "agent_id": agent_id,
                                                "retry_schedule": [1440, 1440, 60, 1440]}).json()
    org_id = uuid.UUID(client.get("/api/auth/me").json()["org"]["id"])
    cid = uuid.UUID(camp["id"])
    now = datetime.now(UTC)

    async def run():
        async with AsyncSessionLocal() as db:
            def add(name, minutes_ago, **kw):
                lead = Lead(id=uuid.uuid4(), org_id=org_id, campaign_id=cid, name=name, phone="+1415555%04d" % minutes_ago,
                            created_at=now - timedelta(minutes=minutes_ago), **kw)
                db.add(lead)
                return lead
            # Imported first and due for a retry: these used to win.
            old_due = [add(f"retry{i}", 500 - i, status="no_answer", attempts=1, last_called_at=now - timedelta(days=1),
                           next_attempt_at=now - timedelta(minutes=5)) for i in range(3)]
            waiting = add("waiting", 400, status="voicemail", attempts=2, last_called_at=now - timedelta(hours=2),
                          next_attempt_at=now + timedelta(hours=20))
            fresh = [add(f"new{i}", 100 - i, status="new") for i in range(2)]
            await db.commit()
            campaign = await db.get(Campaign, cid)

            # Every never-dialed contact goes first, oldest first; a retry waiting for later blocks nothing.
            seen = []
            for _ in fresh:
                lead, pending, _ = await _next_lead(db, campaign, now)
                assert lead.status == "new" and pending >= 1, (lead.name, pending)
                seen.append(lead.id)
                _record_attempt(lead, campaign, now)
                lead.status = "no_answer"
                await db.commit()
            assert seen == [f.id for f in fresh]
            # Then the due retries, oldest first; the one not due yet still waits.
            lead, pending, _ = await _next_lead(db, campaign, now)
            assert lead.id == old_due[0].id and pending == 3  # "waiting" plus the two just dialed
            assert waiting.status == "voicemail"

    asyncio.run(run())


def test_a_pass_over_other_numbers_finishes_before_new_contacts(client, agent_id):
    """With "try other numbers", the next number in a contact's pass (minutes after the last dial) is part of the
    same try, so it keeps its spacing; new contacts still go before that contact's next day's retry."""
    import asyncio

    from app.database import AsyncSessionLocal
    from app.models.campaign import Campaign
    from app.models.lead import Lead
    from app.routers.campaigns import _next_lead, _record_attempt

    camp = client.post("/api/campaigns/", json={"name": "Pass", "agent_id": agent_id,
                                                "retry_schedule": [1440, 1440]}).json()
    org_id = uuid.UUID(client.get("/api/auth/me").json()["org"]["id"])
    cid = uuid.UUID(camp["id"])
    now = datetime.now(UTC)

    async def run():
        async with AsyncSessionLocal() as db:
            campaign = await db.get(Campaign, cid)
            campaign.try_other_numbers, campaign.rounds_per_number, campaign.number_gap_minutes = True, 1, 10
            two = Lead(id=uuid.uuid4(), org_id=org_id, campaign_id=cid, name="two numbers", phone="+14155550301",
                       phones=[{"number": "+14155550301", "status": "untried", "attempts": 0, "round": 0},
                               {"number": "+14155550302", "status": "untried", "attempts": 0, "round": 0}],
                       status="new", created_at=now - timedelta(hours=3))
            later = Lead(id=uuid.uuid4(), org_id=org_id, campaign_id=cid, name="new", phone="+14155550303",
                         status="new", created_at=now - timedelta(hours=1))
            db.add_all([two, later])
            await db.commit()

            lead, _, _ = await _next_lead(db, campaign, now)
            assert lead.id == two.id
            _record_attempt(lead, campaign, now, "+14155550301")
            lead.status = "no_answer"
            await db.commit()
            # Its second number isn't due for 10 minutes: the new contact goes meanwhile.
            lead, pending, _ = await _next_lead(db, campaign, now)
            assert lead.id == later.id and pending == 1
            _record_attempt(lead, campaign, now)
            lead.status = "no_answer"
            await db.commit()
            # Ten minutes on, the pass picks up its second number.
            at = now + timedelta(minutes=11)
            lead, _, _ = await _next_lead(db, campaign, at)
            assert lead.id == two.id
            _record_attempt(lead, campaign, at, "+14155550302")
            await db.commit()
            # The pass is done: its next try waits for the 1440-minute retry.
            assert abs((two.next_attempt_at.replace(tzinfo=UTC) - at - timedelta(minutes=1440)).total_seconds()) < 2

    asyncio.run(run())


def test_unfinished_retry_passes_never_starve_new_contacts(client, agent_id):
    """River Crossing, Nov 13: contacts with 3-4 numbers each, mid-way through a retry pass, came due every 10
    minutes and took all 53 of the morning's dials. A retry pass waits behind never-dialed contacts."""
    import asyncio

    from app.database import AsyncSessionLocal
    from app.models.campaign import Campaign
    from app.models.lead import Lead
    from app.routers.campaigns import _next_lead

    camp = client.post("/api/campaigns/", json={"name": "Starve", "agent_id": agent_id,
                                                "retry_schedule": [1440, 1440, 60, 1440]}).json()
    org_id = uuid.UUID(client.get("/api/auth/me").json()["org"]["id"])
    cid = uuid.UUID(camp["id"])
    now = datetime.now(UTC)

    def phones(*rounds):
        return [{"number": "+1415555%04d" % (900 + i), "status": "no_answer", "attempts": r, "round": r}
                for i, r in enumerate(rounds)]

    async def run():
        async with AsyncSessionLocal() as db:
            campaign = await db.get(Campaign, cid)
            campaign.try_other_numbers, campaign.rounds_per_number, campaign.number_gap_minutes = True, 2, 10
            retry_mid = Lead(id=uuid.uuid4(), org_id=org_id, campaign_id=cid, name="retry mid-pass",
                             phone="+14155550900", phones=phones(2, 1, 0, 0), status="no_answer", attempts=3,
                             last_called_at=now - timedelta(minutes=15), next_attempt_at=now - timedelta(minutes=5),
                             created_at=now - timedelta(days=4))
            first_mid = Lead(id=uuid.uuid4(), org_id=org_id, campaign_id=cid, name="first pass", phone="+14155550950",
                             phones=[{"number": "+14155550950", "status": "no_answer", "attempts": 1, "round": 1},
                                     {"number": "+14155550951", "status": "untried", "attempts": 0, "round": 0}],
                             status="no_answer", attempts=1, last_called_at=now - timedelta(minutes=12),
                             next_attempt_at=now - timedelta(minutes=2), created_at=now - timedelta(days=1))
            new = Lead(id=uuid.uuid4(), org_id=org_id, campaign_id=cid, name="new", phone="+14155550960",
                       status="new", created_at=now - timedelta(hours=1))
            db.add_all([retry_mid, first_mid, new])
            await db.commit()
            order = []
            for _ in range(3):
                lead, _, _ = await _next_lead(db, campaign, now)
                order.append(lead.name)
                lead.status, lead.attempts = "calling", (lead.attempts or 0) + 1
                lead.last_called_at = now  # on a call now: not picked again
                await db.commit()
            # Everyone is called once first, then the rest of a first pass, then retries (Nov 18).
            assert order == ["new", "first pass", "retry mid-pass"]

    asyncio.run(run())


def test_stuck_calling_contacts_get_their_retry(client, agent_id):
    """A contact left "calling" by a restart (its call never reported back) is redialed, not skipped forever."""
    import asyncio

    from app.database import AsyncSessionLocal
    from app.models.campaign import Campaign
    from app.models.call_log import CallLog
    from app.models.lead import Lead
    from app.routers.campaigns import _next_lead

    camp = client.post("/api/campaigns/", json={"name": "Stuck", "agent_id": agent_id, "max_attempts": 3}).json()
    org_id = uuid.UUID(client.get("/api/auth/me").json()["org"]["id"])
    cid = uuid.UUID(camp["id"])
    now = datetime.now(UTC)

    async def run():
        async with AsyncSessionLocal() as db:
            live = Lead(id=uuid.uuid4(), org_id=org_id, campaign_id=cid, name="live", phone="+14155550111",
                        status="calling", attempts=1, last_called_at=now - timedelta(minutes=2), created_at=now - timedelta(hours=2))
            stuck = Lead(id=uuid.uuid4(), org_id=org_id, campaign_id=cid, name="stuck", phone="+14155550112",
                         status="calling", attempts=1, last_called_at=now - timedelta(hours=1),
                         next_attempt_at=now - timedelta(minutes=30), created_at=now - timedelta(hours=1))
            talked = Lead(id=uuid.uuid4(), org_id=org_id, campaign_id=cid, name="talked", phone="+14155550113",
                          status="calling", attempts=1, last_called_at=now - timedelta(hours=1),
                          created_at=now - timedelta(hours=3))
            db.add_all([live, stuck, talked])
            db.add(CallLog(id=uuid.uuid4(), org_id=org_id, lead_id=talked.id, campaign_id=cid, call_type="outbound",
                           to_phone=talked.phone, livekit_room_name="call-talked", status="completed", started_at=now - timedelta(hours=1), ended_at=now - timedelta(minutes=55),
                           answered_at=now - timedelta(hours=1)))
            await db.commit()
            campaign = await db.get(Campaign, cid)
            lead, waiting, _ = await _next_lead(db, campaign, now)
            # The one who picked up is never redialed; the one who didn't gets their retry.
            assert talked.status == "completed"
            assert lead.id == stuck.id and lead.status == "no_answer" and waiting == 1  # live call still in progress

    asyncio.run(run())


def test_running_campaigns_resume_after_restart(client, agent_id, monkeypatch):
    import asyncio

    from app.database import AsyncSessionLocal
    from app.models.campaign import Campaign
    from app.routers import campaigns as c

    started: list[str] = []

    async def fake_queue(cid):
        started.append(cid)
        await asyncio.sleep(0.2)

    monkeypatch.setattr(c, "_process_call_queue", fake_queue)
    run_id = client.post("/api/campaigns/", json={"name": "Was running", "agent_id": agent_id}).json()["id"]
    idle_id = client.post("/api/campaigns/", json={"name": "Paused", "agent_id": agent_id}).json()["id"]

    async def go():
        async with AsyncSessionLocal() as db:
            (await db.get(Campaign, uuid.UUID(run_id))).status = "running"
            (await db.get(Campaign, uuid.UUID(idle_id))).status = "paused"
            await db.commit()
        await c.resume_running_campaigns()
        assert c.ensure_queue(run_id) is False  # already has a dialer — never two at once
        await asyncio.sleep(0.05)

    asyncio.run(go())
    assert run_id in started and idle_id not in started and started.count(run_id) == 1


def test_call_selected_leaves_the_campaign_status_alone(client, agent_id, dialing, monkeypatch):
    from app.routers import campaigns as cr
    monkeypatch.setattr(cr, "within_calling_hours", lambda c, now: True)
    camp = client.post("/api/campaigns/", json={"name": "Pick", "agent_id": agent_id}).json()
    a = client.post("/api/contacts", json={"name": "A", "phone": "+14155550111", "campaign_id": camp["id"]}).json()
    r = client.post(f"/api/campaigns/{camp['id']}/call", json={"lead_ids": [a["id"]]})
    assert r.status_code == 200 and dialing == [a["id"]]
    # A draft stays a draft — otherwise a restart would dial the whole list.
    assert client.get(f"/api/campaigns/{camp['id']}").json()["status"] == "draft"


def test_a_contact_already_on_a_call_is_never_dialed_again():
    import asyncio

    from app.services.outbound_call import LeadBusy, _IN_DIAL, call_service

    on_call = SimpleNamespace(id=uuid.uuid4(), status="calling", last_called_at=datetime.now(UTC))
    with pytest.raises(LeadBusy):
        asyncio.run(call_service.dispatch_call(on_call, None))
    dialing_now = SimpleNamespace(id=uuid.uuid4(), status="new", last_called_at=None)
    _IN_DIAL.add(dialing_now.id)
    try:
        with pytest.raises(LeadBusy):
            asyncio.run(call_service.dispatch_call(dialing_now, None))
    finally:
        _IN_DIAL.discard(dialing_now.id)


def test_queue_pauses_instead_of_burning_the_list_when_calls_cannot_be_placed(client, agent_id, monkeypatch):
    import asyncio

    from app.config import Settings
    from app.routers import campaigns as cr
    from app.services.outbound_call import outbound_call_service

    monkeypatch.setattr(Settings, "phone_ready", property(lambda self: True))
    monkeypatch.setattr(cr, "within_calling_hours", lambda c, now: True)
    tried: list[str] = []

    async def broken(lead, db, **kw):
        tried.append(str(lead.id))
        raise RuntimeError("room service unavailable")

    async def no_sleep(_s):
        return None

    monkeypatch.setattr(outbound_call_service, "dispatch_call", broken)
    monkeypatch.setattr(cr.asyncio, "sleep", no_sleep)
    camp = client.post("/api/campaigns/", json={"name": "Outage", "agent_id": agent_id}).json()
    for i in range(6):
        client.post("/api/contacts", json={"name": f"L{i}", "phone": f"+1415555013{i}", "campaign_id": camp["id"]})

    async def run():
        from app.database import AsyncSessionLocal
        from app.models.campaign import Campaign

        async with AsyncSessionLocal() as db:
            c = await db.get(Campaign, uuid.UUID(camp["id"]))
            c.status = "running"
            await db.commit()
        await cr._process_call_queue(camp["id"])

    asyncio.run(run())
    assert len(tried) == 3
    got = client.get(f"/api/campaigns/{camp['id']}").json()
    assert got["status"] == "paused" and got["pause_reason"] == "setup"
    statuses = [l["status"] for l in client.get(f"/api/campaigns/{camp['id']}/leads").json()["leads"]]
    assert statuses.count("new") >= 4


def test_a_greeting_ended_as_a_conversation_still_gets_its_retry(client, agent_id, monkeypatch):
    import asyncio

    from app.database import AsyncSessionLocal
    from app.models.call_log import CallLog
    from app.models.lead import Lead
    from app.services import llm, outbound_call

    camp = client.post("/api/campaigns/", json={"name": "VM", "agent_id": agent_id}).json()
    lead = client.post("/api/contacts", json={"name": "Vm", "phone": "+14155550191", "campaign_id": camp["id"]}).json()
    org_id = uuid.UUID(client.get("/api/auth/me").json()["org"]["id"])
    call_id = uuid.uuid4()
    greeting = [{"role": "assistant", "text": "Hey, is this Sam?"},
                {"role": "user", "text": "Hi, you've reached Sam. I can't take your call, please leave a message."}]

    async def fake_analyze(*a, **k):
        return {"summary": "Reached voicemail.", "outcome": "voicemail", "sentiment": "neutral", "extracted": {}}

    monkeypatch.setattr(llm, "analyze_call", fake_analyze)

    async def run():
        async with AsyncSessionLocal() as db:
            db.add(CallLog(id=call_id, org_id=org_id, agent_id=uuid.UUID(agent_id), lead_id=uuid.UUID(lead["id"]),
                           campaign_id=uuid.UUID(camp["id"]), call_type="outbound", livekit_room_name="r",
                           status="completed", outcome="completed", transcript=greeting, duration_seconds=20))
            row = await db.get(Lead, uuid.UUID(lead["id"]))
            row.status = "completed"
            await db.commit()
        await outbound_call._analyze(str(call_id))
        async with AsyncSessionLocal() as db:
            return (await db.get(Lead, uuid.UUID(lead["id"]))).status

    assert asyncio.run(run()) == "voicemail"


@pytest.mark.parametrize('before,opening', [
    ('2026-01-07T16:59:59+00:00', '2026-01-07T17:00:00+00:00'),
    ('2026-07-08T15:59:59+00:00', '2026-07-08T16:00:00+00:00'),
    ('2026-03-09T15:59:59+00:00', '2026-03-09T16:00:00+00:00'),
    ('2026-11-02T16:59:59+00:00', '2026-11-02T17:00:00+00:00'),
])
def test_pacific_nine_am_boundary_and_dst(before, opening):
    campaign = _camp(timezone='America/Los_Angeles')
    before, opening = datetime.fromisoformat(before), datetime.fromisoformat(opening)
    assert not within_calling_hours(campaign, before)
    assert next_window_start(campaign, before) == opening
    assert within_calling_hours(campaign, opening)
    # Wall-clock values sent by a browser are never used to determine opening.
    assert not within_calling_hours(campaign, before.replace(tzinfo=None))


def test_invalid_saved_timezone_is_closed_instead_of_eastern_fallback():
    campaign = _camp(timezone='Invalid/Timezone')
    now = datetime(2026, 7, 8, 14, tzinfo=UTC)  # Would be inside the old Eastern fallback.
    assert not within_calling_hours(campaign, now)
    assert next_window_start(campaign, now) is None


def test_shared_dispatch_schedule_guard_reloads_saved_timezone(monkeypatch):
    import asyncio
    from app.services import outbound_call as oc
    campaign = _camp(timezone='America/New_York')
    now = datetime(2026, 7, 8, 13, tzinfo=UTC)  # 9 AM Eastern, 6 AM Pacific.
    monkeypatch.setattr(oc, 'datetime', SimpleNamespace(now=lambda tz: now))
    class DB:
        async def get(self, model, ident): return campaign
        async def refresh(self, obj, fields): obj.timezone = 'America/Los_Angeles'
    with pytest.raises(oc.CampaignScheduleClosed, match='America/Los_Angeles'):
        asyncio.run(oc._check_campaign_schedule(DB(), uuid.uuid4()))
    # Calls with no campaign retain their existing immediate-test behavior.
    asyncio.run(oc._check_campaign_schedule(None, None))


def test_selected_contacts_cannot_bypass_saved_pacific_window(client, agent_id, monkeypatch, dialing):
    from app.routers import campaigns as cr
    from app.services.outbound_call import outbound_call_service
    now = datetime(2026, 7, 8, 13, tzinfo=UTC)
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None): return now if tz else now.replace(tzinfo=None)
    monkeypatch.setattr(cr, 'datetime', Clock)
    camp = client.post('/api/campaigns/', json={'name':'Pacific boundary', 'agent_id':agent_id, 'timezone':'America/Los_Angeles'}).json()
    contact = client.post('/api/contacts', json={'name':'Pacific test', 'phone':'+14155550993','campaign_id':camp['id']}).json()
    called=[]
    async def dispatch(*args, **kwargs): called.append(True)
    monkeypatch.setattr(outbound_call_service,'dispatch_call',dispatch)
    result=client.post(f"/api/campaigns/{camp['id']}/call",json={'lead_ids':[contact['id']]})
    assert result.status_code==409, result.text
    assert 'America/Los_Angeles' in result.json()['detail']
    assert not called
    saved=client.get(f"/api/campaigns/{camp['id']}").json()
    assert saved['timezone']=='America/Los_Angeles' and saved['total_dialed']==0


def test_dispatcher_blocks_campaign_before_context_credits_or_provider(monkeypatch):
    import asyncio
    from app.services import outbound_call as oc
    monkeypatch.setattr(oc.settings, 'signalwire_sip_outbound_trunk_id', 'test-trunk')
    monkeypatch.setattr(oc, 'datetime', SimpleNamespace(now=lambda tz: datetime(2026, 7, 8, 13, tzinfo=UTC)))
    campaign = _camp(timezone='America/Los_Angeles')
    lookups=[]
    class DB:
        async def get(self, model, ident):
            lookups.append(model.__name__)
            assert model.__name__ == 'Campaign', 'Must not reach credit/account preparation'
            return campaign
        async def refresh(self, obj, fields): pass
    lead=SimpleNamespace(do_not_call=False, campaign_id=uuid.uuid4(), crm_refs={'apollo':'id'})
    with pytest.raises(oc.CampaignScheduleClosed, match='America/Los_Angeles'):
        asyncio.run(oc.outbound_call_service._dispatch(lead, DB()))
    assert lookups == ['Campaign']


def test_warmup_pacing_create_update_and_validation(client):
    r = client.post("/api/campaigns/", json={"name": "Warmup", "warmup_enabled": True})
    assert r.status_code == 201, r.text
    c = r.json()
    # Defaults visible in the response: 180-300s gap, batch of 10, 900s rest.
    assert c["warmup_enabled"] is True
    assert c["warmup_min_gap_seconds"] == 180 and c["warmup_max_gap_seconds"] == 300
    assert c["warmup_batch_size"] == 10 and c["warmup_rest_seconds"] == 900
    cid = c["id"]
    # Warm-up is single-line: it can't run with concurrency > 1.
    r = client.patch(f"/api/campaigns/{cid}", json={"warmup_enabled": True, "max_concurrent_calls": 3})
    assert r.status_code == 400
    # min > max is rejected.
    r = client.patch(f"/api/campaigns/{cid}", json={"warmup_min_gap_seconds": 400, "warmup_max_gap_seconds": 200})
    assert r.status_code == 400
    # A valid custom pace saves.
    r = client.patch(f"/api/campaigns/{cid}", json={"warmup_min_gap_seconds": 120, "warmup_max_gap_seconds": 240,
                                                   "warmup_batch_size": 5, "warmup_rest_seconds": 600})
    assert r.status_code == 200, r.text
    c = r.json()
    assert c["warmup_min_gap_seconds"] == 120 and c["warmup_max_gap_seconds"] == 240
    assert c["warmup_batch_size"] == 5 and c["warmup_rest_seconds"] == 600
    # Turning it off keeps campaigns dialing exactly as before.
    r = client.patch(f"/api/campaigns/{cid}", json={"warmup_enabled": False})
    assert r.status_code == 200 and r.json()["warmup_enabled"] is False


def test_whole_list_is_called_once_before_other_numbers_or_retries(client, agent_id):
    """River Crossing, Nov 18: 558 of 807 contacts never called while each new contact's other numbers (2 rounds,
    10 minutes apart) took the next dials. Every never-dialed contact goes first."""
    import asyncio

    from app.database import AsyncSessionLocal
    from app.models.campaign import Campaign
    from app.models.lead import Lead
    from app.routers.campaigns import _next_lead, _record_attempt

    camp = client.post("/api/campaigns/", json={"name": "Whole list", "agent_id": agent_id,
                                                "retry_schedule": [1440, 1440]}).json()
    org_id = uuid.UUID(client.get("/api/auth/me").json()["org"]["id"])
    cid = uuid.UUID(camp["id"])
    now = datetime.now(UTC)

    async def run():
        async with AsyncSessionLocal() as db:
            campaign = await db.get(Campaign, cid)
            campaign.try_other_numbers, campaign.rounds_per_number, campaign.number_gap_minutes = True, 2, 10
            leads = [Lead(id=uuid.uuid4(), org_id=org_id, campaign_id=cid, name=f"c{i}", phone=f"+1415555{i:04d}",
                          phones=[{"number": f"+1415555{i:04d}", "status": "untried", "attempts": 0, "round": 0},
                                  {"number": f"+1415666{i:04d}", "status": "untried", "attempts": 0, "round": 0}],
                          status="new", created_at=now - timedelta(minutes=100 - i)) for i in range(5)]
            db.add_all(leads)
            await db.commit()
            order = []
            t = now
            for _ in range(5):
                lead, _, _ = await _next_lead(db, campaign, t)
                order.append(lead.name)
                _record_attempt(lead, campaign, t)
                lead.status = "no_answer"
                await db.commit()
                t += timedelta(minutes=12)  # each contact's second number is due by the next pick
            assert order == ["c0", "c1", "c2", "c3", "c4"]  # all five once before anyone's second number
            lead, _, _ = await _next_lead(db, campaign, t)
            assert lead.name == "c0"  # then the rest of the first passes, oldest first

    asyncio.run(run())


def test_thanksgiving_pause_stops_outbound_for_listed_accounts_and_resumes():
    import uuid
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from app.routers.campaigns import next_window_start, within_calling_hours

    def camp(org):
        return SimpleNamespace(org_id=uuid.UUID(org), timezone="America/Chicago", call_window_start="09:00",
                               call_window_end="17:00", call_days=[0, 1, 2, 3, 4, 5, 6], max_attempts=3,
                               retry_delay_minutes=60, retry_schedule=None)

    maxwell = camp("c001622a-1c9c-45a2-a9fc-2fedbd0fc921")
    compass = camp("5a76a8d9-c679-415a-8af9-7534b918089a")  # May Group: not on the list, keeps calling
    before = datetime(2026, 11, 25, 15, 59, tzinfo=timezone.utc)   # 9:59 AM Central
    during = datetime(2026, 11, 27, 18, 0, tzinfo=timezone.utc)    # Friday noon Central
    after = datetime(2026, 11, 30, 16, 0, tzinfo=timezone.utc)     # Monday 10:00 AM Central
    assert within_calling_hours(maxwell, before)
    assert not within_calling_hours(maxwell, datetime(2026, 11, 25, 16, 0, tzinfo=timezone.utc))
    assert not within_calling_hours(maxwell, during) and within_calling_hours(compass, during)
    assert next_window_start(maxwell, during) == after
    assert within_calling_hours(maxwell, after)
