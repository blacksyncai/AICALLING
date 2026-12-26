"""Apps through Nango (Google Calendar, Outlook, Calendly, Gmail, Zoom): connect, book on calls, email, Sparky."""
import datetime as dt
import json

import pytest

from app.services import apps


@pytest.fixture
def nango_apps(monkeypatch):
    """Every app switched on in Nango; Nango and the apps' APIs answered in memory."""
    from app.config import settings
    from app.routers import apps as apps_router

    monkeypatch.setattr(settings, "nango_secret_key", "nango-test")

    async def enabled():
        return {k: k.replace("_", "-") for k in apps.APPS}

    async def fake_nango(method, path, json=None, params=None):
        if path == "/connect/sessions":
            return {"data": {"token": "sess"}}
        if path.startswith("/connection/"):
            return {"end_user": {"id": "", "organization_id": ""}, "credentials": {"access_token": "tok"}}
        return {}

    calls = []
    state = {"busy": [], "fail": False}

    async def fake_call(conn, method, url, *, json=None, params=None, headers=None):
        calls.append((conn.app, method, url, json, params))
        if state["fail"]:
            raise apps.AppError("down")
        if url.endswith("/freeBusy"):
            return {"calendars": {"primary": {"busy": state["busy"]}}}
        if url.endswith("/calendarView"):
            return {"value": [{"start": {"dateTime": b["start"][:19]}, "end": {"dateTime": b["end"][:19]},
                               "showAs": "busy"} for b in state["busy"]]}
        if url.endswith("/calendars/primary"):
            return {"id": "owner@acme.com"}
        if url.endswith("/me"):
            return {"mail": "owner@acme.com"}
        if "/events" in url:
            return {"htmlLink": "https://calendar.google.com/event?eid=1", "webLink": "https://outlook.office.com/e/1"}
        if url.endswith("/meetings"):
            return {"join_url": "https://zoom.us/j/123"}
        return {"emailAddress": "owner@acme.com"}

    monkeypatch.setattr(apps, "enabled_integrations", enabled)
    monkeypatch.setattr(apps_router, "nango", fake_nango)
    monkeypatch.setattr(apps, "call", fake_call)
    return calls, state


def _connect(client, key):
    assert client.post(f"/api/apps/{key}/session").json()["token"] == "sess"
    r = client.post(f"/api/apps/{key}/complete", json={"connection_id": f"conn-{key}"})
    assert r.status_code == 200, r.text
    return r.json()


def test_open_times_skip_busy_blocks_weekends_and_short_notice():
    s = {**apps.DEFAULT_CAL, "minutes": 30, "start_hour": 9, "end_hour": 11, "notice_hours": 2}
    monday = dt.date(2027, 1, 4)
    tz = "America/New_York"
    z = apps._zone(tz)
    busy = [(dt.datetime(2027, 1, 4, 9, 30, tzinfo=z), dt.datetime(2027, 1, 4, 10, 15, tzinfo=z))]
    now = dt.datetime(2027, 1, 4, 6, 0, tzinfo=z)
    starts = apps.open_starts(s, busy, tz, monday, days=6, now=now)
    first_day = [x for x in starts if x.startswith("2027-01-04")]
    assert first_day == ["2027-01-04T09:00:00-05:00", "2027-01-04T10:30:00-05:00"]
    assert not any(x.startswith(("2027-01-09", "2027-01-10")) for x in starts)  # Sat / Sun
    late = apps.open_starts(s, [], tz, monday, days=1, now=dt.datetime(2027, 1, 4, 8, 0, tzinfo=z))
    assert late == ["2027-01-04T10:00:00-05:00", "2027-01-04T10:30:00-05:00"]  # 2 h notice


def test_connect_google_and_book_live_with_zoom_link(client, agent_id, nango_apps):
    calls, state = nango_apps
    listed = {a["key"]: a for a in client.get("/api/apps").json()["apps"]}
    assert listed["google_calendar"]["enabled"] and listed["google_calendar"]["connection"] is None
    assert _connect(client, "google_calendar")["label"] == "owner@acme.com"
    _connect(client, "zoom")
    r = client.patch("/api/apps/google_calendar/settings", json={"start_hour": 10, "end_hour": 9})
    assert r.status_code == 400
    assert client.patch("/api/apps/google_calendar/settings",
                        json={"minutes": 45, "days": [0, 1, 2, 3, 4, 5, 6]}).json()["settings"]["minutes"] == 45

    assert client.patch(f"/api/agents/{agent_id}", json={"calendar_provider": "google", "enable_booking": True,
                                                         "calendar_timezone": "America/New_York"}).status_code == 200
    from app.agent.runtime import agent_to_runtime
    from app.database import AsyncSessionLocal
    from app.models.agent import Agent
    import asyncio
    import uuid

    async def cfg():
        async with AsyncSessionLocal() as db:
            return agent_to_runtime(await db.get(Agent, uuid.UUID(agent_id)), secrets=True)
    c = asyncio.run(cfg())
    assert c["calcom_api_key"] == f"app-agent:{agent_id}" and c["calcom_key_set"] and c["calcom_event_type_id"]

    slots = client.post(f"/internal/app-calendar/{agent_id}/slots", json={"count": 3}).json()
    assert len(slots["slots"]) == 3 and all(s["label"] for s in slots["slots"])
    start = slots["slots"][0]["start"]
    out = client.post(f"/internal/app-calendar/{agent_id}/book",
                      json={"start": start, "name": "Ana Ruiz", "email": "ana@x.com", "phone": "+15125550181"}).json()
    assert out["receipt"].startswith("https://calendar.google.com")
    event = [c for c in calls if c[2].endswith("/events")][-1]
    assert event[3]["location"] == "https://zoom.us/j/123" and event[3]["attendees"][0]["email"] == "ana@x.com"
    assert event[4]["sendUpdates"] == "all"
    s0 = dt.datetime.fromisoformat(start)
    assert dt.datetime.fromisoformat(event[3]["end"]["dateTime"]) - s0 == dt.timedelta(minutes=45)

    # Taken in the meantime → refused, nothing created; calendar down → "unavailable", never a fake success.
    state["busy"] = [{"start": start, "end": (s0 + dt.timedelta(minutes=30)).isoformat()}]
    n = len(calls)
    out = client.post(f"/internal/app-calendar/{agent_id}/book", json={"start": start, "name": "Bo"}).json()
    assert out["error"] == "rejected" and out["slot_taken"]
    assert not any(c[2].endswith("/events") for c in calls[n:])
    state["fail"] = True
    assert client.post(f"/internal/app-calendar/{agent_id}/slots", json={}).json()["error"] == "unavailable"
    state["fail"], state["busy"] = False, []
    assert client.delete("/api/apps/zoom").json() == {"ok": True}
    assert client.delete("/api/apps/google_calendar").json() == {"ok": True}
    assert client.post(f"/internal/app-calendar/{agent_id}/slots", json={}).json()["error"] == "unavailable"


def test_app_calendar_never_reaches_calcom_for_changes():
    import asyncio

    from app.services import calendar as cal

    assert asyncio.run(cal.find_bookings("app-agent:x", email="a@b.com")) == []
    with pytest.raises(cal.CalendarUnavailable):
        asyncio.run(cal.cancel_booking("app-agent:x", "uid"))
    with pytest.raises(cal.CalendarUnavailable):
        asyncio.run(cal.reschedule_booking("app-agent:x", "uid", "2027-01-04T10:00:00Z"))


def test_unknown_or_switched_off_apps(client, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "nango_secret_key", "")
    assert all(not a["enabled"] for a in client.get("/api/apps").json()["apps"])
    assert client.post("/api/apps/nope/session").status_code == 404


def test_follow_up_emails_go_from_the_connected_inbox(client, nango_apps, monkeypatch):
    from app.routers import sparky

    _connect(client, "gmail")
    lead = client.post("/api/contacts/", json={"name": "Ana Ruiz", "phone": "+15125550199",
                                                "email": "ana.inbox@example.com"})
    assert lead.status_code in (200, 201), lead.text
    lead_id = lead.json()["id"]
    sent = []

    async def fake_send(conn, to, subject, html, *, text="", reply_to=""):
        sent.append((conn.app, to, subject))

    monkeypatch.setattr(apps, "send_email", fake_send)

    async def run():
        from app.connector.tools import Session
        from app.database import AsyncSessionLocal
        from app.models.account import Organization, User
        from app.services.auth import Context
        import uuid

        me = client.get("/api/auth/me").json()
        async with AsyncSessionLocal() as db:
            org = await db.get(Organization, uuid.UUID(me["org"]["id"]))
            user = await db.get(User, uuid.UUID(me["user"]["id"]))
            s = Session(db=db, user=user, ctx=Context(user=user, org=org, role="owner"))
            return await sparky.send_follow_up_emails(s, {"emails": [
                {"contact_id": lead_id, "subject": "Following up", "body": "Hi Ana, thanks for the chat."}]})

    import asyncio
    out = asyncio.run(run())
    assert sent == [("gmail", "ana.inbox@example.com", "Following up")]
    assert out["sent_from"] == "owner@acme.com" and out["replies_go_to"] == "owner@acme.com"
    client.delete("/api/apps/gmail")


def test_sparky_sets_up_booking_only_on_connected_calendars(client, agent_id, nango_apps):
    from app.routers import sparky

    assert "list_apps" in sparky.SPARKY_TOOLS and sparky.needs_approval("set_agent_calendar")
    card = sparky.describe("set_agent_calendar", {"calendar": "outlook", "all_agents": True})
    assert "Outlook" in card and "every agent" in card
    assert "9:00-17:00" in sparky.describe("set_booking_hours", {"start_hour": 9, "end_hour": 17})


def test_clerk_emails_put_details_first_and_logo_small_at_the_bottom():
    from app.services.clerk_emails import drop_logo, to_send

    html = ('<html><body><td><img src="https://img.clerk.com/logo.png" width="160" style="width:160px"></td>'
            '<h1>New sign in</h1><p>Google, Chrome, Amman</p></body></html>')
    out = drop_logo(html)
    assert out.index("New sign in") < out.index("logo.png")  # details come before the logo
    assert 'width="160"' not in out and "height:22px" in out and "BlackSync AI" in out
    assert out.count("<img") == 1 and out.endswith("</body></html>")
    assert drop_logo("123456") == "123456"
    assert "New sign in" in drop_logo("<td><img src=x></td><h1>New sign in</h1>")
    ev = {"type": "email.created", "data": {"to_email_address": "a@b.com", "subject": "New sign in",
                                            "body": html, "delivered_by_clerk": False}}
    sent = to_send(ev)[2]
    assert sent.index("New sign in") < sent.index("<img")


def test_half_set_up_nango_integrations_stay_hidden(monkeypatch):
    import asyncio

    from app.config import settings
    from app.routers import crm

    async def fake(method, path, json=None, params=None):
        return {"data": [{"unique_key": "z", "provider": "zoom", "missing_fields": ["oauth_client_id"]},
                         {"unique_key": "g", "provider": "google-calendar", "missing_fields": []}]}

    monkeypatch.setattr(settings, "nango_secret_key", "nango-test")
    monkeypatch.setattr(crm, "nango", fake)
    monkeypatch.setitem(crm._nango_cache, "at", 0.0)
    items = asyncio.run(crm.nango_integrations())
    monkeypatch.setitem(crm._nango_cache, "at", 0.0)
    assert [i["provider"] for i in items] == ["google-calendar"]


def test_meetings_page_connects_google_through_nango(client, nango_apps, monkeypatch):
    import asyncio

    from app.config import settings
    from app.services import google_calendar as gcal

    monkeypatch.setattr(settings, "google_client_id", "")
    monkeypatch.setattr(settings, "google_client_secret", "")
    st = client.get("/api/calendar/google").json()
    assert st["configured"] and not st["connected"]
    assert client.post("/api/calendar/google/connect").json() == {"nango": "google_calendar"}
    _connect(client, "google_calendar")
    st = client.get("/api/calendar/google").json()
    assert st["connected"] and st["email"] == "owner@acme.com"

    seen = []

    async def fake_token(conn):
        return "nango-token"

    async def fake_call(conn, method, path, **kw):
        seen.append(await gcal._access_token(conn))
        return {"items": [{"id": "e1", "summary": "Dentist", "start": {"dateTime": "2027-01-04T10:00:00Z"},
                           "end": {"dateTime": "2027-01-04T11:00:00Z"}}]}

    monkeypatch.setattr(apps, "token", fake_token)
    monkeypatch.setattr(gcal, "_call", fake_call)
    ev = client.get("/api/calendar/events", params={"start": "2027-01-04T00:00:00Z", "end": "2027-01-05T00:00:00Z"}).json()
    assert ev["connected"] and ev["events"][0]["title"] == "Dentist" and seen == ["nango-token"]

    assert client.delete("/api/calendar/google").status_code == 204
    assert not client.get("/api/calendar/google").json()["connected"]
    assert all(a["connection"] is None for a in client.get("/api/apps").json()["apps"] if a["key"] == "google_calendar")
    assert asyncio.run(gcal.revoke(gcal.NangoCalendar(type("C", (), {"org_id": None, "account_label": "", "settings": {},
                                                                     "created_at": None})()))) is None


def test_oauth_callback_passes_straight_on_to_nango(client):
    r = client.get("/api/apps/oauth/callback?code=abc&state=xyz", follow_redirects=False)
    assert r.status_code == 308 and r.headers["location"] == "https://api.nango.dev/oauth/callback?code=abc&state=xyz"
