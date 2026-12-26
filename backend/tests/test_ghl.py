"""GoHighLevel: calendar booking on live calls, call triggers and the public API, against a simulated GHL API."""

import asyncio
import datetime as dt
import json
import uuid
from zoneinfo import ZoneInfo

import httpx
import pytest

from app.services.crm.http import BaseHttp
from tests.test_accounts import _login, _new_account

TZ = ZoneInfo("America/New_York")


class FakeGhl:
    """Enough of services.leadconnectorhq.com: contacts, calendars, free slots and appointments."""

    def __init__(self, location="loc1"):
        self.location = location
        self.contacts: dict[str, dict] = {}
        self.appts: dict[str, dict] = {}
        self.calls: list[tuple[str, str, dict]] = []
        self.fail_booking: int | None = None
        self.fail_writes = False
        self.events: list[dict] = []
        self.tasks: list[dict] = []
        self.writes: list[tuple[str, str, dict]] = []
        self.opps: list[dict] = []
        self.calendars = {"cal1": {"id": "cal1", "name": "Policy Review", "locationId": location, "slotDuration": 30,
                                   "slotDurationUnit": "mins", "isActive": True},
                          "calX": {"id": "calX", "name": "Other sub-account", "locationId": "someone-else",
                                   "slotDuration": 30, "isActive": True}}

    def open_starts(self, day: dt.date) -> list[str]:
        taken = {a["startTime"] for a in self.appts.values() if a["appointmentStatus"] != "cancelled"}
        out = []
        for h in (10, 11, 14):
            s = dt.datetime(day.year, day.month, day.day, h, tzinfo=TZ).isoformat()
            if s not in taken:
                out.append(s)
        return out

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path, m = request.url.path, request.method
        body = json.loads(request.content or b"{}") if request.content else {}
        self.calls.append((m, path, body))
        assert request.headers.get("Authorization") == "Bearer pit-secret"
        if path == f"/locations/{self.location}":
            return httpx.Response(200, json={"location": {"name": "Triumphant Test"}})
        if path == "/contacts/upsert" and m == "POST":
            found = next((c for c in self.contacts.values() if c["phone"] == body.get("phone")), None)
            if not found:
                found = {"id": f"ct{len(self.contacts) + 1}", **body}
                self.contacts[found["id"]] = found
            return httpx.Response(200, json={"contact": found})
        if path == "/contacts/" and m == "GET":
            q = request.url.params.get("query")
            return httpx.Response(200, json={"contacts": [c for c in self.contacts.values() if q in (c.get("phone"), c.get("email"))]})
        if path.startswith("/contacts/") and path.rsplit("/", 1)[-1] in ("notes", "tags", "tasks") and m == "POST":
            if self.fail_writes:
                return httpx.Response(503, json={"message": "GHL is down"})
            self.writes.append((path.rsplit("/", 1)[-1], path.split("/")[2], body))
            return httpx.Response(201, json={"id": f"w{len(self.writes)}"})
        if path.startswith("/contacts/ct") and m == "PUT":
            self.writes.append(("update", path.split("/")[2], body))
            return httpx.Response(200, json={"contact": {"id": path.split("/")[2]}})
        if path.startswith("/contacts/") and path.endswith("/appointments"):
            cid = path.split("/")[2]
            return httpx.Response(200, json={"events": [a for a in self.appts.values() if a["contactId"] == cid]})
        if path == "/calendars/events":
            return httpx.Response(200, json={"events": self.events if request.url.params.get("calendarId") == "cal1" else []})
        if path == f"/locations/{self.location}/tasks/search":
            return httpx.Response(200, json={"tasks": self.tasks})
        if path == "/calendars/":
            return httpx.Response(200, json={"calendars": list(self.calendars.values())})
        if path.startswith("/calendars/") and path.endswith("/free-slots"):
            start = dt.datetime.fromtimestamp(int(request.url.params["startDate"]) / 1000, TZ).date()
            end = dt.datetime.fromtimestamp(int(request.url.params["endDate"]) / 1000, TZ).date()
            out, d = {}, start
            while d < end:
                out[d.isoformat()] = {"slots": self.open_starts(d)}
                d += dt.timedelta(days=1)
            return httpx.Response(200, json=out)
        if path.startswith("/calendars/events/appointments"):
            parts = path.split("/")
            if m == "POST":
                if self.fail_booking:
                    return httpx.Response(self.fail_booking, json={"message": "The slot you have selected is no longer available"})
                if body["startTime"] not in self.open_starts(dt.datetime.fromisoformat(body["startTime"]).astimezone(TZ).date()):
                    return httpx.Response(400, json={"message": "The slot you have selected is no longer available"})
                a = {"id": f"ap{len(self.appts) + 1}", **body}
                self.appts[a["id"]] = a
                return httpx.Response(201, json=a)
            a = self.appts.get(parts[-1])
            if not a:
                return httpx.Response(404, json={"message": "Not found"})
            if m == "PUT":
                a.update(body)
            return httpx.Response(200, json={"appointment": a})
        if path.startswith("/calendars/"):
            c = self.calendars.get(path.split("/")[2])
            return httpx.Response(200, json={"calendar": c}) if c else httpx.Response(404, json={"message": "nope"})
        if path == f"/locations/{self.location}/customFields":
            return httpx.Response(200, json={"customFields": [
                {"id": "cf1", "name": "Coverage interest", "fieldKey": "contact.coverage_interest", "dataType": "TEXT", "model": "contact"},
                {"id": "cf2", "name": "AI call summary", "fieldKey": "contact.ai_call_summary", "dataType": "LARGE_TEXT", "model": "contact"},
                {"id": "cfo", "name": "Deal field", "fieldKey": "opportunity.x", "model": "opportunity"}]})
        if path == f"/locations/{self.location}/tags":
            return httpx.Response(200, json={"tags": [{"id": "t1", "name": "hot lead"}, {"id": "t2", "name": "Consent - Voice"}]})
        if path == "/opportunities/pipelines":
            return httpx.Response(200, json={"pipelines": [{"id": "p1", "name": "Life Sales", "stages": [
                {"id": "s1", "name": "New Lead", "position": 0}, {"id": "s2", "name": "Appointment No-Show", "position": 1},
                {"id": "s3", "name": "Closed", "position": 2}]}]})
        if path == "/opportunities/search":
            stage = request.url.params.get("pipeline_stage_id")
            return httpx.Response(200, json={"opportunities": [o for o in self.opps if o["pipelineStageId"] == stage]})
        if path == "/users/":
            return httpx.Response(200, json={"users": [{"id": "u1", "name": "Chris B"}]})
        return httpx.Response(404, json={"message": f"unhandled {m} {path}"})


@pytest.fixture
def ghl(monkeypatch, client):
    from app.services import calendar as cal
    from app.services import ghl_calendar

    from cryptography.fernet import Fernet

    from app.config import settings

    monkeypatch.setattr(settings, "secrets_encryption_key", Fernet.generate_key().decode())
    fake = FakeGhl()
    factory = staticmethod(lambda: httpx.AsyncClient(transport=httpx.MockTransport(fake)))
    monkeypatch.setattr(BaseHttp, "client_factory", factory)
    monkeypatch.setattr(ghl_calendar._LiveHttp, "client_factory", factory)
    ghl_calendar._INFO.clear()

    async def through_api(agent_id, op, payload):  # the worker's hop to the API server
        return client.post(f"/internal/ghl-calendar/{agent_id}/{op}", json=payload).json()

    monkeypatch.setattr(cal, "_ghl_transport", through_api)
    return fake


def _setup(client, make_client, ghl, name="GHL Co"):
    _, email = _new_account(client, name=name, credits=100)
    c = _login(make_client, email)
    r = c.post("/api/integrations/crm/highlevel/connect", json={"fields": {"api_key": "pit-secret", "location_id": "loc1"}})
    assert r.status_code == 200, r.text
    assert "pit-secret" not in r.text
    agent = c.post("/api/agents/", json={"template": "blank"}).json()
    r = c.patch(f"/api/agents/{agent['id']}", json={"calendar_provider": "ghl", "calcom_event_type_id": "cal1",
                                                   "calendar_timezone": "America/New_York", "enable_booking": True})
    assert r.status_code == 200, r.text
    return c, agent


def _tomorrow() -> str:
    return (dt.datetime.now(TZ).date() + dt.timedelta(days=1)).isoformat()


def test_live_call_books_confirms_moves_and_cancels_in_ghl(client, make_client, ghl):
    from app.services import calendar as cal

    c, agent = _setup(client, make_client, ghl)
    key = cal.ghl_key(agent["id"])
    run = asyncio.run
    slots = run(cal.fetch_slots(_tomorrow(), "cal1", key, "America/New_York", provider="ghl", count=3))
    assert len(slots) == 3 and "AM" in slots[0]["label"]

    # Book: contact upserted in GHL, appointment created confirmed, 30 minutes long.
    receipt = run(cal.create_booking(slots[0]["start"], "pat@example.com", "Pat Lee", "cal1", key, "America/New_York",
                                     provider="ghl", phone="+14155550111"))
    assert "appointment=ap1" in receipt
    appt = ghl.appts["ap1"]
    assert appt["appointmentStatus"] == "confirmed" and appt["calendarId"] == "cal1" and appt["locationId"] == "loc1"
    assert dt.datetime.fromisoformat(appt["endTime"]) - dt.datetime.fromisoformat(appt["startTime"]) == dt.timedelta(minutes=30)

    # The same booking again (a retried webhook, a double tool call) returns the same appointment.
    again = run(cal.create_booking(slots[0]["start"], "pat@example.com", "Pat Lee", "cal1", key, "America/New_York",
                                   provider="ghl", phone="+14155550111"))
    assert again == receipt and len(ghl.appts) == 1

    # A time that's no longer open is refused before anything is written.
    with pytest.raises(cal.BookingRejected) as exc:
        run(cal.create_booking(slots[0]["start"], "", "Sam", "cal1", key, "America/New_York", provider="ghl",
                               phone="+14155550122"))
    assert exc.value.slot_taken and len(ghl.appts) == 1

    # Found by the caller's own number, confirmed, moved, then cancelled.
    found = run(cal.find_bookings(key, phone="+14155550111", tz="America/New_York"))
    assert [b["uid"] for b in found] == ["ap1"]
    run(cal.confirm_booking(key, "ap1"))
    moved = run(cal.reschedule_booking(key, "ap1", slots[1]["start"]))
    assert "ap1" in moved and ghl.appts["ap1"]["startTime"] == slots[1]["start"]
    run(cal.cancel_booking(key, "ap1"))
    assert ghl.appts["ap1"]["appointmentStatus"] == "cancelled"
    assert run(cal.find_bookings(key, phone="+14155550111", tz="America/New_York")) == []


def test_ghl_error_without_answer_is_never_called_booked(client, make_client, ghl):
    from app.services import calendar as cal

    _, agent = _setup(client, make_client, ghl, name="GHL Down Co")
    key = cal.ghl_key(agent["id"])
    start = asyncio.run(cal.fetch_slots(_tomorrow(), "cal1", key, "America/New_York", provider="ghl"))[0]["start"]
    ghl.fail_booking = 502
    with pytest.raises(cal.CalendarUnavailable) as exc:
        asyncio.run(cal.create_booking(start, "", "Pat", "cal1", key, "America/New_York", provider="ghl", phone="+14155550133"))
    assert not isinstance(exc.value, cal.BookingRejected)  # unknown result: the agent must not say it's booked


def test_agent_can_only_use_its_own_accounts_ghl(client, make_client, ghl):
    from app.services import calendar as cal

    c, agent = _setup(client, make_client, ghl, name="Owner Co")
    # Another account with no GHL connection: its agent can't reach Owner Co's calendar.
    _, email = _new_account(client, name="Other Co")
    other = _login(make_client, email)
    theirs = other.post("/api/agents/", json={"template": "blank"}).json()
    other.patch(f"/api/agents/{theirs['id']}", json={"calendar_provider": "ghl", "calcom_event_type_id": "cal1"})
    with pytest.raises(cal.CalendarUnavailable):
        asyncio.run(cal.fetch_slots(_tomorrow(), "cal1", cal.ghl_key(theirs["id"]), None, provider="ghl"))
    # A calendar id from a different GHL sub-account is refused too.
    c.patch(f"/api/agents/{agent['id']}", json={"calcom_event_type_id": "calX"})
    with pytest.raises(cal.CalendarUnavailable):
        asyncio.run(cal.create_booking(_tomorrow() + "T10:00:00-05:00", "", "Pat", "calX", cal.ghl_key(agent["id"]),
                                       None, provider="ghl", phone="+14155550144"))


def _api(c, make_client):
    key = c.post("/api/integrations/api-keys", json={"name": "GHL"}).json()["key"]
    return make_client(), {"Authorization": f"Bearer {key}"}


def test_triggers_dedupe_consent_dnd_location_and_paused_agents(client, make_client, ghl, monkeypatch):
    from app.services import call_triggers, quiet_hours
    from app.services.outbound_call import call_service

    c, agent = _setup(client, make_client, ghl, name="Trigger Co")
    api, h = _api(c, make_client)
    dialed = []

    async def fake_dispatch(lead, db, **kw):
        dialed.append((lead.phone, (lead.custom_fields or {}).get("appointment_time")))

        class Call:
            id = uuid.uuid4()
        return Call()

    monkeypatch.setattr(call_service, "dispatch_call", fake_dispatch)
    monkeypatch.setattr(quiet_hours, "ok_to_call", lambda phone, now: True)

    # A GoHighLevel workflow webhook (its standard body + customData).
    hook = {"contact_id": "ct9", "first_name": "Dana", "last_name": "Cruz", "phone": "+1 (415) 555-0177",
            "email": "dana@example.com", "location": {"id": "loc1"},
            "calendar": {"appointmentId": "apX", "startTime": "2026-12-30T10:00:00-05:00", "title": "Policy review"},
            "customData": {"event": "appointment_confirmation", "agent_id": agent["id"], "policy_type": "Term life"}}
    r = api.post("/api/v1/triggers", headers=h, json=hook)
    assert r.status_code == 201, r.text
    assert r.json()["status"] == "calling" and dialed == [("+14155550177", "2026-12-30T10:00:00-05:00")]
    contact = c.get(f"/api/contacts/{r.json()['contact_id']}").json()
    assert contact["custom_fields"]["policy_type"] == "Term life"
    # The same webhook again is a duplicate: no second call.
    again = api.post("/api/v1/triggers", headers=h, json=hook)
    assert again.status_code == 200 and again.json()["duplicate"] is True and len(dialed) == 1

    # Reactivation needs documented consent.
    base = {"event": "reactivation", "agent_id": agent["id"], "phone": "+14155550188", "name": "Old Lead"}
    r = api.post("/api/v1/triggers", headers=h, json=base)
    assert r.status_code == 422 and r.json()["error"] == "consent_required"
    r = api.post("/api/v1/triggers", headers=h, json={**base, "consent": {"granted": True, "source": "Web form 2024-03"}})
    assert r.status_code == 201, r.text

    # DND contacts, the wrong sub-account and unknown events are refused with clear codes.
    r = api.post("/api/v1/triggers", headers=h, json={"event": "new_lead", "agent_id": agent["id"], "phone": "+14155550199", "dnd": True})
    assert r.status_code == 422 and r.json()["error"] == "suppressed"
    r = api.post("/api/v1/triggers", headers=h, json={**hook, "location": {"id": "loc-other"}, "contact_id": "ct10"})
    assert r.status_code == 403 and r.json()["error"] == "wrong_location"
    r = api.post("/api/v1/triggers", headers=h, json={"event": "launch_rockets", "phone": "+14155550100"})
    assert r.status_code == 400 and r.json()["error"] == "invalid_event"
    assert api.post("/api/v1/triggers", json=hook).status_code == 401

    # A future callback waits, and is placed by the sweeper once due; a paused agent never calls.
    later = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=2)).isoformat()
    r = api.post("/api/v1/triggers", headers=h, json={"event": "callback_request", "agent_id": agent["id"],
                                                      "phone": "+14155550166", "scheduled_for": later})
    assert r.status_code == 202 and r.json()["status"] == "scheduled"
    tid = r.json()["id"]
    c.patch(f"/api/agents/{agent['id']}", json={"status": "paused"})
    asyncio.run(call_triggers.run_due(dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=3)))
    got = api.get(f"/api/v1/triggers/{tid}", headers=h).json()
    assert got["status"] == "failed" and "paused" in got["error"] and len(dialed) == 2


def test_trigger_outside_calling_hours_waits(client, make_client, ghl, monkeypatch):
    from app.services import quiet_hours

    c, agent = _setup(client, make_client, ghl, name="Night Co")
    api, h = _api(c, make_client)
    monkeypatch.setattr(quiet_hours, "ok_to_call", lambda phone, now: False)
    r = api.post("/api/v1/triggers", headers=h, json={"event": "new_lead", "agent_id": agent["id"], "phone": "+14155550155"})
    assert r.status_code == 202 and r.json()["status"] == "scheduled" and "calling hours" in r.json()["error"]
    assert api.delete(f"/api/v1/triggers/{r.json()['id']}", headers=h).json()["status"] == "cancelled"


def test_public_api_availability_and_appointments(client, make_client, ghl):
    c, agent = _setup(client, make_client, ghl, name="API Cal Co")
    api, h = _api(c, make_client)
    slots = api.get(f"/api/v1/agents/{agent['id']}/availability?date={_tomorrow()}", headers=h).json()["slots"]
    assert len(slots) == 3
    r = api.post("/api/v1/appointments", headers=h, json={"agent_id": agent["id"], "start": slots[0]["start"],
                                                          "name": "Lee Park", "phone": "+14155550101"})
    assert r.status_code == 201, r.text
    appt_id = r.json()["id"]
    r = api.post("/api/v1/appointments", headers=h, json={"agent_id": agent["id"], "start": slots[0]["start"],
                                                          "name": "Someone Else", "phone": "+14155550102"})
    assert r.status_code == 409 and r.json()["detail"]["error"] == "slot_unavailable"
    found = api.get(f"/api/v1/appointments?agent_id={agent['id']}&phone=%2B14155550101", headers=h).json()
    assert [a["uid"] for a in found["appointments"]] == [appt_id]
    r = api.patch(f"/api/v1/appointments/{appt_id}", headers=h, json={"agent_id": agent["id"], "status": "cancelled"})
    assert r.status_code == 200 and ghl.appts[appt_id]["appointmentStatus"] == "cancelled"


def test_after_call_sync_transcript_tags_task_fields_and_retry(client, make_client, ghl):
    from app.database import AsyncSessionLocal
    from app.models.call_log import CallLog
    from app.models.crm import CrmConnection, CrmSyncRetry
    from app.services.crm import sync
    from sqlalchemy import select

    c, agent = _setup(client, make_client, ghl, name="Sync Co")
    c.patch("/api/integrations/crm/highlevel", json={"create_contacts": True})
    r = c.put("/api/integrations/crm/highlevel/ghl", json={
        "tags": {"callback": ["sophia-callback"]}, "task_assignee": "u1",
        "field_map": {"coverage_interest": "contact.coverage_interest", "summary": "contact.ai_summary"}})
    assert r.status_code == 200, r.text
    lead = c.post("/api/contacts", json={"name": "Robin Hale", "phone": "+14155550160"}).json()
    org_id = c.get("/api/auth/me").json()["org"]["id"]

    async def make_call():
        async with AsyncSessionLocal() as db:
            call = CallLog(org_id=uuid.UUID(org_id), lead_id=uuid.UUID(lead["id"]), to_phone="+14155550160", livekit_room_name="r1",
                           status="completed", outcome="callback", call_type="outbound",
                           transcript=[{"role": "assistant", "text": "Hi Robin, it's Sophia."},
                                       {"role": "user", "text": "Call me back Friday."},
                                       {"role": "tool", "tool": "transfer_call", "result": {"success": False}}])
            db.add(call)
            await db.commit()
            return str(call.id)

    call_id = asyncio.run(make_call())
    data = {"call_id": call_id, "outcome": "callback", "summary": "Wants a callback Friday.", "duration_seconds": 75,
            "to_phone": "+14155550160", "extracted_data": {"coverage_interest": "Final expense"},
            "contact": {"id": lead["id"], "name": "Robin Hale", "phone": "+14155550160"}}
    asyncio.run(sync.push_call(uuid.UUID(org_id), data))
    kinds = [w[0] for w in ghl.writes]
    assert kinds.count("notes") == 2  # the call note and the transcript
    transcript = [w[2]["body"] for w in ghl.writes if w[0] == "notes"][1]
    assert "Contact: Call me back Friday." in transcript
    tags = [w[2]["tags"] for w in ghl.writes if w[0] == "tags"]
    assert ["ai-callback"] in tags and any("sophia-callback" in t and "ai-transfer-failed" in t for t in tags)
    task = next(w[2] for w in ghl.writes if w[0] == "tasks")
    assert task["assignedTo"] == "u1" and "Robin Hale" in task["title"]
    fields = next(w[2] for w in ghl.writes if w[0] == "update")["customFields"]
    assert {"key": "contact.coverage_interest", "field_value": "Final expense"} in fields

    # GHL down: the update is queued and retried, then lands; the activity log says so.
    ghl.writes.clear()
    ghl.fail_writes = True
    asyncio.run(sync.push_call(uuid.UUID(org_id), {**data, "call_id": str(uuid.uuid4())}))
    log = c.get("/api/integrations/crm/highlevel/activity").json()
    assert "Will retry automatically" in str(log)
    ghl.fail_writes = False
    later = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=10)
    assert asyncio.run(sync.run_retries(later)) == 1
    assert [w[0] for w in ghl.writes].count("notes") >= 1

    async def retries():
        async with AsyncSessionLocal() as db:
            return [r.status for r in (await db.execute(select(CrmSyncRetry))).scalars().all()]
    assert "done" in asyncio.run(retries())


def test_tag_trigger_right_after_our_call_is_ignored(client, make_client, ghl, monkeypatch):
    from app.database import AsyncSessionLocal
    from app.models.call_log import CallLog

    c, agent = _setup(client, make_client, ghl, name="Loop Co")
    api, h = _api(c, make_client)
    org_id = c.get("/api/auth/me").json()["org"]["id"]

    async def recent_call():
        async with AsyncSessionLocal() as db:
            db.add(CallLog(org_id=uuid.UUID(org_id), to_phone="+14155550170", livekit_room_name="r2", status="completed", call_type="outbound"))
            await db.commit()
    asyncio.run(recent_call())
    r = api.post("/api/v1/triggers", headers=h, json={"event": "tag_added", "agent_id": agent["id"], "phone": "+14155550170"})
    assert r.status_code == 409 and r.json()["error"] == "loop_guard"


def test_ghl_settings_page_lists_calendars_and_tests_connection(client, make_client, ghl):
    c, agent = _setup(client, make_client, ghl, name="Settings Co")
    got = c.get("/api/integrations/crm/highlevel/ghl").json()
    assert [x["id"] for x in got["calendars"]] == ["cal1", "calX"] and got["users"][0]["name"] == "Chris B"
    r = c.put("/api/integrations/crm/highlevel/ghl", json={"triggers": {"new_lead": agent["id"]}, "timezone": "America/Chicago"})
    assert r.json()["settings"]["triggers"]["new_lead"] == agent["id"]
    assert c.put("/api/integrations/crm/highlevel/ghl", json={"triggers": {"new_lead": str(uuid.uuid4())}}).status_code == 400
    t = c.post("/api/integrations/crm/highlevel/ghl/test?calendar_id=cal1").json()
    assert t["ok"] and "30 min" in t["checks"][1]["detail"]


def test_radar_sees_no_shows_callbacks_overdue_tasks_interest_and_consent(ghl):
    from app.services.crm.providers import HighLevel
    from app.services.crm.radar import Signals, classify
    from app.services.crm.http import NativeHttp

    now = dt.datetime.now(dt.timezone.utc)
    ago = lambda d: (now - dt.timedelta(days=d)).isoformat()  # noqa: E731
    ghl.events = [{"contactId": "a", "startTime": ago(3), "appointmentStatus": "noshow"},
                  {"contactId": "b", "startTime": ago(5), "appointmentStatus": "noshow"},
                  {"contactId": "b", "startTime": (now + dt.timedelta(days=2)).isoformat(), "appointmentStatus": "confirmed"}]
    ghl.tasks = [{"contactId": "c", "title": "Call back Robin (asked on an AI call)", "dueDate": ago(1), "completed": False},
                 {"contactId": "d", "title": "Send quote", "dueDate": ago(2), "completed": False}]
    old = now - dt.timedelta(days=400)
    sigs = {k: Signals(k, k.upper(), "+1415555010" + str(i), created_at=old, tags=t, contacted=True,
                       last_activity_at=now - dt.timedelta(days=200))
            for i, (k, t) in enumerate([("a", []), ("b", []), ("c", []), ("d", []), ("e", ["ai-interested"]),
                                         ("f", []), ("g", ["TCPA-Consent"])])}
    warnings: list = []
    http = NativeHttp("https://services.leadconnectorhq.com", headers={"Authorization": "Bearer pit-secret", "Version": "2021-07-28"})
    asyncio.run(HighLevel()._appointments_and_tasks(http, {"location_id": "loc1"}, sigs, warnings))
    assert not warnings
    plays = {k: (classify(s, now) or ("none",))[0] for k, s in sigs.items()}
    assert plays == {"a": "missed_appointment", "b": "none", "c": "callback_due", "d": "followup_overdue",
                     "e": "interested_no_appt", "f": "none", "g": "revive"}  # f: old but no recorded consent


def test_account_mistral_key_is_checked_encrypted_and_only_reaches_the_worker(client, make_client, ghl, monkeypatch):
    from app.services import llm_keys

    async def fake_check(key):
        return (key == "mk-good-1234", "Key works." if key == "mk-good-1234" else "Mistral didn't accept that key.")

    monkeypatch.setattr(llm_keys, "check_mistral_key", fake_check)
    c, agent = _setup(client, make_client, ghl, name="BYO Model Co")
    assert c.put("/api/settings/llm", json={"mistral_api_key": "mk-bad"}).status_code == 400
    r = c.put("/api/settings/llm", json={"mistral_api_key": "mk-good-1234", "fallback_model": "gpt-4.1-mini"})
    assert r.status_code == 200 and r.json()["mistral_key_set"] and "mk-good" not in r.text
    assert c.put("/api/settings/llm", json={"fallback_model": "gpt-9"}).status_code == 400
    c.patch(f"/api/agents/{agent['id']}", json={"llm_model": "mistral-small-latest"})
    runtime = client.get(f"/internal/agents/{agent['id']}/runtime").json()
    assert runtime["llm_api_key"] == "mk-good-1234" and runtime["llm_fallback_model"] == "gpt-4.1-mini"
    assert runtime["calcom_api_key"] == f"ghl-agent:{agent['id']}"
    # A non-Mistral agent never gets it.
    c.patch(f"/api/agents/{agent['id']}", json={"llm_model": "gpt-4.1-mini"})
    assert "llm_api_key" not in client.get(f"/internal/agents/{agent['id']}/runtime").json()
    assert c.delete("/api/settings/llm").json()["mistral_key_set"] is False


def test_admin_can_switch_off_api_access_and_grant_complimentary_entitlements(client, make_client, ghl):
    org, email = _new_account(client, name="Comp Co")
    c = _login(make_client, email)
    # Complimentary: API keys need advanced_workflows, granted by an admin with no subscription or charge.
    r = client.post(f"/api/admin/billing/orgs/{org['id']}/overrides",
                    json={"key": "advanced_workflows", "value": True, "reason": "Comp for launch", "expires_at": None})
    assert r.status_code == 201, r.text
    key = c.post("/api/integrations/api-keys", json={"name": "x"}).json()["key"]
    api, h = make_client(), {"Authorization": f"Bearer {key}"}
    assert api.get("/api/v1/me", headers=h).status_code == 200
    off = client.post(f"/api/admin/billing/orgs/{org['id']}/overrides",
                      json={"key": "api", "value": False, "reason": "Paused API", "expires_at": None}).json()
    assert api.get("/api/v1/me", headers=h).status_code == 403
    client.delete(f"/api/admin/billing/orgs/{org['id']}/overrides/{off['id']}")
    assert api.get("/api/v1/me", headers=h).status_code == 200
    assert client.get(f"/api/admin/billing/orgs/{org['id']}").status_code == 200


def test_native_setup_pick_calendar_pipeline_stage_fields_and_stage_calls(client, make_client, ghl, monkeypatch):
    from app.services import quiet_hours
    from app.services.crm import sync
    from app.services.outbound_call import call_service

    c, agent = _setup(client, make_client, ghl, name="Native Co")
    other = c.post("/api/agents/", json={"template": "blank"}).json()
    # Everything to pick from, read from the connected sub-account.
    o = c.get("/api/integrations/crm/highlevel/ghl").json()
    assert [x["id"] for x in o["calendars"]] == ["cal1", "calX"]
    assert [f["id"] for f in o["custom_fields"]] == ["cf1", "cf2"] and "hot lead" in o["tags"]
    assert o["pipelines"][0]["name"] == "Life Sales" and len(o["pipelines"][0]["stages"]) == 3
    assert {a["id"] for a in o["agents"]} >= {agent["id"], other["id"]} and "summary" in o["result_fields"]

    # One click: both agents book into the calendar; a foreign sub-account's calendar is refused.
    assert c.post("/api/integrations/crm/highlevel/ghl/calendar", json={"calendar_id": "calX", "agent_ids": [agent["id"]]}).status_code == 400
    r = c.post("/api/integrations/crm/highlevel/ghl/calendar",
               json={"calendar_id": "cal1", "agent_ids": [other["id"]], "timezone": "America/Detroit"})
    assert r.status_code == 200, r.text
    got = {a["id"]: a for a in c.get("/api/integrations/crm/highlevel/ghl").json()["agents"]}
    assert got[other["id"]]["ghl_calendar_id"] == "cal1" and got[agent["id"]]["ghl_calendar_id"] is None
    assert c.get(f"/api/agents/{other['id']}").json()["calendar_timezone"] == "America/Detroit"

    # Field map by picked custom field id is written as {id: ...}.
    c.put("/api/integrations/crm/highlevel/ghl", json={"field_map": {"summary": "cf2"}})

    # Stage rule: only deals that move into the stage after it's turned on get called, once.
    client.post(f"/api/admin/billing/orgs/{_org_id(c)}/overrides",
                json={"key": "workflows", "value": True, "reason": "test", "expires_at": None})
    r = c.post("/api/integrations/crm/highlevel/ghl/stage-rules",
               json={"pipeline_id": "p1", "stage_id": "s2", "agent_id": agent["id"], "event": "no_show"})
    assert r.status_code == 201, r.text
    assert c.post("/api/integrations/crm/highlevel/ghl/stage-rules",
                  json={"pipeline_id": "p1", "stage_id": "s2", "agent_id": agent["id"], "event": "reactivation"}).status_code == 400
    rule = r.json()["rule"]
    assert rule["stage_name"] == "Appointment No-Show"
    old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=3)).isoformat()
    new = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=5)).isoformat()
    ghl.opps = [
        {"id": "o1", "name": "Old deal", "pipelineStageId": "s2", "lastStageChangeAt": old,
         "contact": {"id": "ct50", "name": "Already There", "phone": "+14155550100"}},
        {"id": "o2", "name": "New no-show", "pipelineStageId": "s2", "lastStageChangeAt": new, "contactId": "ct51",
         "contact": {"id": "ct51", "name": "Pat Lee", "phone": "+14155550101"}},
        {"id": "o3", "name": "No phone", "pipelineStageId": "s2", "lastStageChangeAt": new, "contact": {"id": "ct52"}},
    ]
    dialed = []

    async def fake_dispatch(lead, db, **kw):
        dialed.append((lead.phone, (lead.custom_fields or {}).get("variables", {}).get("stage")))

        class Call:
            id = uuid.uuid4()
        return Call()

    monkeypatch.setattr(call_service, "dispatch_call", fake_dispatch)
    monkeypatch.setattr(quiet_hours, "ok_to_call", lambda phone, now: True)
    asyncio.run(sync.poll_once())
    asyncio.run(sync.poll_once())
    assert [d[0] for d in dialed] == ["+14155550101"]
    rules = c.get("/api/integrations/crm/highlevel/ghl").json()["stage_rules"]
    assert rules[0]["called"] == 1
    # Off, then on again: deals that moved while it was off aren't called.
    c.patch(f"/api/integrations/crm/highlevel/ghl/stage-rules/{rule['id']}", json={"enabled": False})
    ghl.opps.append({"id": "o4", "pipelineStageId": "s2", "lastStageChangeAt": dt.datetime.now(dt.timezone.utc).isoformat(),
                     "contact": {"id": "ct53", "phone": "+14155550102"}})
    asyncio.run(sync.poll_once())
    c.patch(f"/api/integrations/crm/highlevel/ghl/stage-rules/{rule['id']}", json={"enabled": True})
    asyncio.run(sync.poll_once())
    assert len(dialed) == 1
    assert c.delete(f"/api/integrations/crm/highlevel/ghl/stage-rules/{rule['id']}").json()["stage_rules"] == []


def _org_id(c):
    me = c.get("/api/auth/me").json()
    return me["org"]["id"]
