"""
Apps through Nango that aren't CRMs: Google Calendar, Outlook (calendar + mail), Calendly, Gmail and Zoom.

Nango holds the OAuth tokens and refreshes them; we ask it for a fresh access token per use and call the app's API
directly. Each app needs an integration set up once in the Nango dashboard (its OAuth app); until then the app shows
as "not enabled yet" and nothing here is reachable.

Calendars book live on calls: the voice worker carries only "app-agent:<agent id>" and the API server does the work
(/internal/app-calendar), so tokens never reach the worker.
"""

from __future__ import annotations

import base64
import datetime as dt
import time
import uuid
from email.message import EmailMessage
from zoneinfo import ZoneInfo

import httpx
import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.apps import AppConnection
from app.services.calendar import BookingRejected, CalendarUnavailable, _label, _zone, choose_slots
from app.services.crm.http import CrmError, nango

log = structlog.get_logger(__name__)

# key → what it is. `nango`: Nango provider names that can drive it (the first enabled one is used).
APPS: dict[str, dict] = {
    "google_calendar": {"name": "Google Calendar", "category": "calendar", "nango": ("google-calendar",),
                        "description": "Agents book meetings straight onto your Google Calendar, only in open time."},
    "outlook": {"name": "Outlook / Microsoft 365", "category": "calendar", "nango": ("outlook", "microsoft"),
                "description": "Agents book onto your Outlook calendar, and follow-up emails can go from your inbox."},
    "calendly": {"name": "Calendly", "category": "calendar", "nango": ("calendly",),
                 "description": "Agents book your Calendly event types without an API token."},
    "gmail": {"name": "Gmail", "category": "email", "nango": ("google-mail",),
              "description": "Follow-up emails go from your own Gmail, so replies land in your inbox."},
    "zoom": {"name": "Zoom", "category": "meetings", "nango": ("zoom",),
             "description": "Meetings your agents book get a Zoom link automatically."},
}
CALENDAR_PROVIDERS = {"google": "google_calendar", "outlook": "outlook"}  # agent.calendar_provider → app
APP_KEY_PREFIX = "app-agent:"
EMAIL_APPS = ("gmail", "outlook")

GOOGLE = "https://www.googleapis.com"
GRAPH = "https://graph.microsoft.com/v1.0"
CALENDLY = "https://api.calendly.com"
ZOOM = "https://api.zoom.us/v2"

DEFAULT_CAL = {"calendar_id": "primary", "minutes": 30, "start_hour": 9, "end_hour": 17, "days": [0, 1, 2, 3, 4],
               "video": "auto", "notice_hours": 2}


class AppError(RuntimeError):
    pass


# ── Nango plumbing ────────────────────────────────────────────────────────────


async def enabled_integrations() -> dict[str, str]:
    """app → the Nango integration key set up for it (only apps whose integration exists)."""
    from app.routers.crm import nango_integrations

    items = await nango_integrations()
    out: dict[str, str] = {}
    for app, meta in APPS.items():
        for prov in meta["nango"]:
            hit = next((it for it in items if it.get("provider") == prov), None)
            if hit:
                out[app] = hit.get("unique_key") or hit.get("id") or prov
                break
    return out


_tok: dict[str, tuple[str, float]] = {}


async def token(conn: AppConnection) -> str:
    """A fresh access token for the connection (Nango refreshes it). Cached a few minutes per process."""
    hit = _tok.get(conn.nango_connection_id)
    if hit and hit[1] > time.monotonic():
        return hit[0]
    try:
        info = await nango("GET", f"/connection/{conn.nango_connection_id}",
                           params={"provider_config_key": conn.nango_integration})
    except CrmError as exc:
        raise AppError(f"{APPS.get(conn.app, {}).get('name', conn.app)} isn't reachable: {exc}") from exc
    t = ((info.get("credentials") or {}).get("access_token")) or ""
    if not t:
        raise AppError(f"{APPS.get(conn.app, {}).get('name', conn.app)} needs to be connected again.")
    _tok[conn.nango_connection_id] = (t, time.monotonic() + 240)
    return t


async def call(conn: AppConnection, method: str, url: str, *, json=None, params=None, headers=None) -> dict:
    t = await token(conn)
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.request(method, url, json=json, params=params,
                                    headers={"Authorization": f"Bearer {t}", "Accept": "application/json", **(headers or {})})
    if resp.status_code == 401:
        _tok.pop(conn.nango_connection_id, None)
    if resp.status_code >= 400:
        raise AppError(f"{APPS.get(conn.app, {}).get('name', conn.app)} answered {resp.status_code}: {resp.text[:200]}")
    return resp.json() if resp.content else {}


async def get(db: AsyncSession, org_id: uuid.UUID, app: str) -> AppConnection | None:
    return (await db.execute(select(AppConnection).where(AppConnection.org_id == org_id, AppConnection.app == app,
                                                         AppConnection.status == "connected"))).scalar_one_or_none()


async def who(conn: AppConnection) -> str:
    """The signed-in account's email, for the label."""
    try:
        if conn.app == "google_calendar":
            return (await call(conn, "GET", f"{GOOGLE}/calendar/v3/calendars/primary")).get("id") or ""
        if conn.app == "gmail":
            return (await call(conn, "GET", f"{GOOGLE}/gmail/v1/users/me/profile")).get("emailAddress") or ""
        if conn.app == "outlook":
            me = await call(conn, "GET", f"{GRAPH}/me")
            return me.get("mail") or me.get("userPrincipalName") or ""
        if conn.app == "calendly":
            return ((await call(conn, "GET", f"{CALENDLY}/users/me")).get("resource") or {}).get("email") or ""
        if conn.app == "zoom":
            return (await call(conn, "GET", f"{ZOOM}/users/me")).get("email") or ""
    except AppError as exc:
        log.warning("app_who_failed", app=conn.app, error=str(exc)[:200])
    return ""


def cal_settings(conn: AppConnection | None) -> dict:
    return {**DEFAULT_CAL, **((conn.settings or {}) if conn else {})}


# ── Calendars: Google and Outlook (open time from busy time + working hours) ───


async def _busy(conn: AppConnection, start: dt.datetime, end: dt.datetime) -> list[tuple[dt.datetime, dt.datetime]]:
    s = cal_settings(conn)
    out: list[tuple[dt.datetime, dt.datetime]] = []

    def parse(v: str) -> dt.datetime:
        d = dt.datetime.fromisoformat(v.replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)

    if conn.app == "google_calendar":
        cal = s.get("calendar_id") or "primary"
        data = await call(conn, "POST", f"{GOOGLE}/calendar/v3/freeBusy", json={
            "timeMin": start.isoformat(), "timeMax": end.isoformat(), "items": [{"id": cal}]})
        for b in ((data.get("calendars") or {}).get(cal) or {}).get("busy") or []:
            out.append((parse(b["start"]), parse(b["end"])))
    else:
        data = await call(conn, "GET", f"{GRAPH}/me/calendarView", params={
            "startDateTime": start.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "endDateTime": end.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "$select": "start,end,showAs,isCancelled", "$top": "500"}, headers={"Prefer": 'outlook.timezone="UTC"'})
        for e in data.get("value") or []:
            if e.get("isCancelled") or (e.get("showAs") or "busy") in ("free", "workingElsewhere"):
                continue
            out.append((parse(e["start"]["dateTime"][:19]), parse(e["end"]["dateTime"][:19])))
    return out


def open_starts(s: dict, busy: list[tuple[dt.datetime, dt.datetime]], tz: str | None, first: dt.date, days: int = 14,
                now: dt.datetime | None = None) -> list[str]:
    """Every start in working hours that doesn't touch a busy block, on the half hour, from `first` for `days`."""
    zone: ZoneInfo = _zone(tz)
    now = now or dt.datetime.now(dt.timezone.utc)
    earliest = now + dt.timedelta(hours=float(s.get("notice_hours") or 0))
    minutes = int(s.get("minutes") or 30)
    out = []
    for i in range(days):
        day = first + dt.timedelta(days=i)
        if day.weekday() not in (s.get("days") or [0, 1, 2, 3, 4]):
            continue
        t = dt.datetime.combine(day, dt.time(int(s.get("start_hour") or 9)), zone)
        stop = dt.datetime.combine(day, dt.time(), zone) + dt.timedelta(hours=min(int(s.get("end_hour") or 17), 24))
        while t + dt.timedelta(minutes=minutes) <= stop:
            end = t + dt.timedelta(minutes=minutes)
            if t >= earliest and not any(b0 < end and t < b1 for b0, b1 in busy):
                out.append(t.isoformat())
            t += dt.timedelta(minutes=30)
    return out


async def slots(conn: AppConnection, tz: str | None, *, preferred_date: str = "", time_of_day: str = "", time_: str = "",
                exclude: set[str] | None = None, count: int = 3) -> list[dict]:
    today = dt.datetime.now(dt.timezone.utc).date()
    first = today
    try:
        if preferred_date:
            pd = dt.date.fromisoformat(preferred_date.strip()[:10])
            first = max(pd, today)
    except ValueError:
        pass
    zone = _zone(tz)
    lo = dt.datetime.combine(first, dt.time(), zone)
    try:
        busy = await _busy(conn, lo, lo + dt.timedelta(days=14))
    except AppError as exc:
        raise CalendarUnavailable("Availability could not be verified") from exc
    picks = choose_slots(open_starts(cal_settings(conn), busy, tz, first), tz, preferred_date, time_of_day, time_,
                         exclude, count)
    return [{"start": x, "label": _label(x, tz)} for x in picks]


async def zoom_link(db: AsyncSession, org_id: uuid.UUID, topic: str, start: dt.datetime, minutes: int, tz: str) -> str:
    z = await get(db, org_id, "zoom")
    if not z:
        return ""
    try:
        m = await call(z, "POST", f"{ZOOM}/users/me/meetings", json={
            "topic": topic[:200], "type": 2, "start_time": start.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "duration": minutes, "timezone": tz, "settings": {"join_before_host": True, "waiting_room": False}})
        return m.get("join_url") or ""
    except AppError as exc:
        log.warning("zoom_meeting_failed", error=str(exc)[:200])
        return ""


async def book(db: AsyncSession, conn: AppConnection, start: str, *, tz: str | None, name: str = "", email: str = "",
               phone: str = "", business: str = "") -> str:
    """Create the event if the time is still open. Returns a link to it (the receipt)."""
    s = cal_settings(conn)
    minutes = int(s.get("minutes") or 30)
    try:
        st = dt.datetime.fromisoformat(start.replace("Z", "+00:00"))
    except ValueError as exc:
        raise BookingRejected(f"That start time isn't valid: {start!r}") from exc
    if not st.tzinfo:
        st = st.replace(tzinfo=_zone(tz))
    end = st + dt.timedelta(minutes=minutes)
    try:
        busy = await _busy(conn, st - dt.timedelta(minutes=1), end + dt.timedelta(minutes=1))
    except AppError as exc:
        raise CalendarUnavailable("Booking result unavailable; do not retry automatically") from exc
    if any(b0 < end and st < b1 for b0, b1 in busy):
        raise BookingRejected("That time was just taken.", slot_taken=True)
    who_ = name or email or phone or "a contact"
    title = f"{business + ' · ' if business else ''}Call with {who_}"[:200]
    notes = "\n".join(x for x in [f"Phone: {phone}" if phone else "", f"Email: {email}" if email else "",
                                  "Booked by your BlackSync AI agent."] if x)
    video = s.get("video") or "auto"
    join = ""
    if video in ("auto", "zoom"):
        join = await zoom_link(db, conn.org_id, title, st, minutes, _zone(tz).key)
    if join:
        notes = f"Zoom: {join}\n" + notes
    try:
        if conn.app == "google_calendar":
            body: dict = {"summary": title, "description": notes,
                          "start": {"dateTime": st.isoformat(), "timeZone": _zone(tz).key},
                          "end": {"dateTime": end.isoformat(), "timeZone": _zone(tz).key},
                          "attendees": [{"email": email, "displayName": name or None}] if email else [],
                          "extendedProperties": {"private": {"source": "blacksync"}}}
            params = {"sendUpdates": "all" if email else "none"}
            if join:
                body["location"] = join
            elif video == "meet":
                body["conferenceData"] = {"createRequest": {"requestId": uuid.uuid4().hex,
                                                            "conferenceSolutionKey": {"type": "hangoutsMeet"}}}
                params["conferenceDataVersion"] = "1"
            cal = s.get("calendar_id") or "primary"
            ev = await call(conn, "POST", f"{GOOGLE}/calendar/v3/calendars/{cal}/events", json=body, params=params)
            return ev.get("htmlLink") or ev.get("id") or "booked"
        body = {"subject": title, "body": {"contentType": "text", "content": notes},
                "start": {"dateTime": st.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": "UTC"},
                "end": {"dateTime": end.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": "UTC"},
                "attendees": [{"emailAddress": {"address": email, "name": name or email}, "type": "required"}] if email else []}
        if join:
            body["location"] = {"displayName": join}
        elif video == "teams":
            body.update(isOnlineMeeting=True, onlineMeetingProvider="teamsForBusiness")
        ev = await call(conn, "POST", f"{GRAPH}/me/events", json=body)
        return ev.get("webLink") or ev.get("id") or "booked"
    except AppError as exc:
        log.warning("app_booking_failed", app=conn.app, error=str(exc)[:200])
        raise CalendarUnavailable("Booking result unavailable; do not retry automatically") from exc


# ── Calendly over OAuth: same calls as the token version, with Nango's token ──


async def calendly_token(db: AsyncSession, org_id: uuid.UUID) -> str:
    conn = await get(db, org_id, "calendly")
    if not conn:
        raise CalendarUnavailable("Calendly isn't connected")
    try:
        return await token(conn)
    except AppError as exc:
        raise CalendarUnavailable(str(exc)) from exc


# ── Email from the account's own inbox ────────────────────────────────────────


async def email_sender(db: AsyncSession, org_id: uuid.UUID) -> AppConnection | None:
    """The connected inbox follow-up emails go from (Gmail first, then Outlook), if it's turned on."""
    for app in EMAIL_APPS:
        c = await get(db, org_id, app)
        if c and (c.settings or {}).get("send_followups", True):
            return c
    return None


async def send_email(conn: AppConnection, to: str, subject: str, html: str, *, text: str = "",
                     reply_to: str = "") -> None:
    if conn.app == "gmail":
        msg = EmailMessage()
        msg["To"], msg["Subject"] = to, subject
        if conn.account_label:
            msg["From"] = conn.account_label
        if reply_to:
            msg["Reply-To"] = reply_to
        msg.set_content(text or "This email needs an HTML viewer.")
        msg.add_alternative(html, subtype="html")
        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
        await call(conn, "POST", f"{GOOGLE}/gmail/v1/users/me/messages/send", json={"raw": raw})
        return
    if conn.app == "outlook":
        message: dict = {"subject": subject, "body": {"contentType": "HTML", "content": html},
                         "toRecipients": [{"emailAddress": {"address": to}}]}
        if reply_to:
            message["replyTo"] = [{"emailAddress": {"address": reply_to}}]
        await call(conn, "POST", f"{GRAPH}/me/sendMail", json={"message": message, "saveToSentItems": True})
        return
    raise AppError(f"{conn.app} can't send email")
