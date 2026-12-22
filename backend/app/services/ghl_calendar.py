"""
GoHighLevel calendars: availability, booking, confirming, rescheduling and cancelling appointments in the
account's own GHL sub-account, through its GoHighLevel connection (private integration token or OAuth, both
stored encrypted on the CRM connection; OAuth tokens are refreshed by Nango).

Used live on calls: the voice worker reaches it through /internal/ghl-calendar (app/routers/internal.py), keyed by
the agent, so an agent can only ever read or book the calendar of its own account's GHL connection.

Results are authoritative: a booking is only "booked" when GHL answered with the new appointment's id. No answer
(timeout, network, 5xx) raises CalendarUnavailable ("don't retry, don't claim it's booked"); a refusal (4xx)
raises BookingRejected, so nothing was created and the agent can offer another time.
"""

from __future__ import annotations

import datetime as dt
import time
import uuid

import httpx
import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent import Agent
from app.models.crm import CrmConnection
from app.services import secret_store
from app.services.calendar import BookingRejected, CalendarUnavailable, _label, _zone, choose_slots
from app.services.crm.http import CrmError, NangoHttp, NativeHttp

log = structlog.get_logger(__name__)

BASE = "https://services.leadconnectorhq.com"
CAL_VERSION = "2021-04-15"
CONTACT_VERSION = "2021-07-28"
PROVIDER = "ghl"
_DEAD = ("cancelled", "canceled", "invalid", "noshow", "no_show")
_TAKEN = ("slot", "not available", "unavailable", "already booked", "conflict", "busy", "outside")

# calendarId → (fetched_at, info). Calendar settings rarely change; keep them for a few minutes.
_INFO: dict[str, tuple[float, dict]] = {}


class _LiveHttp:
    """GHL calls made while someone is on the phone: short timeouts."""

    @staticmethod
    def client_factory():
        return httpx.AsyncClient(timeout=8.0)


class _Native(_LiveHttp, NativeHttp):
    pass


class _Nango(_LiveHttp, NangoHttp):
    pass


def http(conn: CrmConnection, version: str = CAL_VERSION):
    cfg = conn.config or {}
    if cfg.get("nango_connection_id"):
        return _Nango(cfg["nango_integration"], cfg["nango_connection_id"], headers={"Version": version})
    secret = secret_store.decrypt_value(conn.secret_enc) if conn.secret_enc else ""
    if not secret:
        raise CalendarUnavailable("The GoHighLevel key can't be read. Reconnect GoHighLevel.")
    return _Native(BASE, headers={"Authorization": f"Bearer {secret}", "Version": version})


def location_id(conn: CrmConnection) -> str:
    loc = ((conn.config or {}).get("location_id") or "").strip()
    if not loc:
        raise CalendarUnavailable("The GoHighLevel connection has no location (sub-account) ID.")
    return loc


def settings_of(conn: CrmConnection) -> dict:
    return dict(((conn.settings or {}).get("ghl") or {}))


async def connection_for(db: AsyncSession, org_id: uuid.UUID) -> CrmConnection:
    """The account's GoHighLevel connection. Only ever this account's own."""
    conn = (await db.execute(select(CrmConnection).where(CrmConnection.org_id == org_id,
                                                         CrmConnection.provider == "highlevel")
                             .order_by(CrmConnection.created_at.desc()))).scalars().first()
    if not conn:
        raise CalendarUnavailable("GoHighLevel isn't connected on this account.")
    return conn


def _write_error(exc: CrmError, what: str) -> Exception:
    """A GHL error on a write. 4xx: GHL refused, nothing changed. Otherwise the result is unknown."""
    status = exc.status or 0
    if 400 <= status < 500 and status != 429:
        low = str(exc).lower()
        if status in (401, 403):
            return CalendarUnavailable(f"GoHighLevel rejected the connection ({status}). Reconnect GoHighLevel.")
        return BookingRejected(str(exc)[:300], slot_taken=status == 409 or any(k in low for k in _TAKEN), status=status)
    return CalendarUnavailable(f"{what} result unavailable; do not retry automatically")


# ── Reading ───────────────────────────────────────────────────────────────────


def _minutes(value, unit) -> int:
    try:
        n = int(float(value or 0))
    except (TypeError, ValueError):
        return 0
    return n * 60 if str(unit or "").lower().startswith("hour") else n


def _info(c: dict) -> dict:
    return {"id": str(c.get("id") or ""), "name": c.get("name") or "Calendar",
            "duration": _minutes(c.get("slotDuration"), c.get("slotDurationUnit")) or 30,
            "buffer": _minutes(c.get("slotBuffer"), c.get("slotBufferUnit")),
            "active": c.get("isActive") is not False, "type": c.get("calendarType") or "",
            "location_id": str(c.get("locationId") or ""),
            "team": [str(m.get("userId")) for m in c.get("teamMembers") or [] if isinstance(m, dict) and m.get("userId")]}


async def list_calendars(conn: CrmConnection) -> list[dict]:
    try:
        res = await http(conn).request("GET", "/calendars/", params={"locationId": location_id(conn)})
    except CrmError as exc:
        raise CalendarUnavailable(f"Couldn't read GoHighLevel calendars: {exc}") from exc
    return [_info(c) for c in res.get("calendars") or [] if isinstance(c, dict)]


async def list_users(conn: CrmConnection) -> list[dict]:
    try:
        res = await http(conn, CONTACT_VERSION).request("GET", "/users/", params={"locationId": location_id(conn)})
    except CrmError:
        return []
    return [{"id": str(u.get("id")), "name": u.get("name") or " ".join(x for x in (u.get("firstName"), u.get("lastName")) if x)
             or u.get("email") or "User"} for u in res.get("users") or [] if isinstance(u, dict) and u.get("id")]


async def list_custom_fields(conn: CrmConnection) -> list[dict]:
    """The sub-account's contact custom fields, for mapping call results into them."""
    try:
        res = await http(conn, CONTACT_VERSION).request("GET", f"/locations/{location_id(conn)}/customFields",
                                                        params={"model": "contact"})
    except CrmError:
        return []
    return [{"id": str(f["id"]), "name": f.get("name") or f.get("fieldKey") or f["id"], "key": f.get("fieldKey") or "",
             "type": f.get("dataType") or ""}
            for f in res.get("customFields") or [] if isinstance(f, dict) and f.get("id")
            and (f.get("model") in (None, "contact"))]


async def list_tags(conn: CrmConnection) -> list[str]:
    try:
        res = await http(conn, CONTACT_VERSION).request("GET", f"/locations/{location_id(conn)}/tags")
    except CrmError:
        return []
    return sorted({t["name"] for t in res.get("tags") or [] if isinstance(t, dict) and t.get("name")}, key=str.lower)


async def calendar_info(conn: CrmConnection, calendar_id: str) -> dict:
    hit = _INFO.get(calendar_id)
    if hit and time.monotonic() - hit[0] < 300:
        return hit[1]
    try:
        res = await http(conn).request("GET", f"/calendars/{calendar_id}")
    except CrmError as exc:
        raise CalendarUnavailable(f"Couldn't read the GoHighLevel calendar: {exc}") from exc
    info = _info(res.get("calendar") or res)
    loc = location_id(conn)
    if info["location_id"] and info["location_id"] != loc:
        # Never book a calendar that belongs to a different sub-account than the one connected.
        raise CalendarUnavailable("That calendar belongs to a different GoHighLevel sub-account.")
    _INFO[calendar_id] = (time.monotonic(), info)
    return info


def _ms(d: dt.datetime) -> int:
    return int(d.timestamp() * 1000)


async def free_slot_starts(conn: CrmConnection, calendar_id: str, start: dt.date, tz: str | None,
                           days: int = 14, user_id: str = "") -> list[str]:
    """Every open start (ISO with offset) on the calendar from `start`, as GHL computes it: working hours, slot
    length, buffers, minimum notice, per-day limits and existing appointments are all applied by GHL."""
    zone = _zone(tz)
    begin = dt.datetime.combine(start, dt.time.min, zone)
    end = begin + dt.timedelta(days=min(max(days, 1), 30))
    params = {"startDate": _ms(begin), "endDate": _ms(end), "timezone": zone.key}
    if user_id:
        params["userId"] = user_id
    try:
        res = await http(conn).request("GET", f"/calendars/{calendar_id}/free-slots", params=params)
    except CrmError as exc:
        raise CalendarUnavailable(f"Availability could not be verified: {exc}") from exc
    out: list[str] = []
    for day, v in (res or {}).items():
        if not isinstance(v, dict):
            continue
        for s in v.get("slots") or []:
            if isinstance(s, str):
                out.append(s)
            elif isinstance(s, dict) and s.get("slot"):
                out.append(s["slot"])
    return sorted(set(out))


async def fetch_slots(conn: CrmConnection, calendar_id: str, preferred_date: str = "", tz: str | None = None, *,
                      time_of_day: str = "", time_: str = "", exclude: set[str] | None = None, count: int = 3,
                      user_id: str = "") -> list[dict]:
    today = dt.datetime.now(_zone(tz)).date()
    start = today
    try:
        if preferred_date:
            pd = dt.date.fromisoformat(preferred_date.strip()[:10])
            start = pd if pd >= today else today
    except ValueError:
        pass
    starts = await free_slot_starts(conn, calendar_id, start, tz, user_id=user_id)
    picks = choose_slots(starts, tz, preferred_date, time_of_day, time_, exclude, count)
    return [{"start": x, "label": _label(x, tz)} for x in picks]


# ── Contacts ──────────────────────────────────────────────────────────────────


async def find_contact(conn: CrmConnection, *, contact_id: str = "", phone: str = "", email: str = "") -> str | None:
    if contact_id:
        return contact_id
    q = phone or email
    if not q:
        return None
    try:
        res = await http(conn, CONTACT_VERSION).request("GET", "/contacts/", params={"locationId": location_id(conn),
                                                                                     "query": q, "limit": 1})
    except CrmError as exc:
        raise CalendarUnavailable(f"Couldn't look up the contact: {exc}") from exc
    rows = res.get("contacts") or []
    return str(rows[0]["id"]) if rows else None


async def upsert_contact(conn: CrmConnection, *, name: str = "", phone: str = "", email: str = "") -> str:
    """The GHL contact for this person (GHL de-duplicates on phone/email, so no duplicate records)."""
    first, _, last = (name or "").strip().partition(" ")
    body = {k: v for k, v in {"locationId": location_id(conn), "firstName": first, "lastName": last.strip(),
                              "phone": phone, "email": email, "source": "BlackSync AI"}.items() if v}
    if not (phone or email):
        raise BookingRejected("needs_contact: a phone number or email is needed to book in GoHighLevel")
    try:
        res = await http(conn, CONTACT_VERSION).request("POST", "/contacts/upsert", json=body)
    except CrmError as exc:
        raise _write_error(exc, "Contact") from exc
    cid = (res.get("contact") or {}).get("id")
    if not cid:
        raise CalendarUnavailable("GoHighLevel didn't return the contact.")
    return str(cid)


# ── Appointments ──────────────────────────────────────────────────────────────


def _status(e: dict) -> str:
    return str(e.get("appointmentStatus") or e.get("appoinmentStatus") or e.get("status") or "").lower()


def _appt(e: dict, tz: str | None) -> dict:
    start = e.get("startTime") or ""
    return {"uid": str(e.get("id") or ""), "start": start, "end": e.get("endTime") or "",
            "label": _label(start, tz) if start else "", "title": e.get("title") or "",
            "status": _status(e), "calendar_id": str(e.get("calendarId") or ""),
            "contact_id": str(e.get("contactId") or "")}


def _parse(s: str) -> dt.datetime | None:
    try:
        d = dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)


async def contact_appointments(conn: CrmConnection, contact_id: str, tz: str | None = None,
                               upcoming_only: bool = True) -> list[dict]:
    try:
        res = await http(conn).request("GET", f"/contacts/{contact_id}/appointments")
    except CrmError as exc:
        raise CalendarUnavailable(f"Appointments could not be read: {exc}") from exc
    now = dt.datetime.now(dt.timezone.utc)
    rows = [_appt(e, tz) for e in res.get("events") or res.get("appointments") or [] if isinstance(e, dict)]
    rows = [r for r in rows if r["status"] not in _DEAD]
    if upcoming_only:
        rows = [r for r in rows if (_parse(r["start"]) or now) >= now]
    return sorted(rows, key=lambda r: r["start"])


async def get_appointment(conn: CrmConnection, event_id: str, tz: str | None = None) -> dict:
    try:
        res = await http(conn).request("GET", f"/calendars/events/appointments/{event_id}")
    except CrmError as exc:
        raise CalendarUnavailable(f"The appointment could not be read: {exc}") from exc
    return _appt(res.get("appointment") or res.get("event") or res, tz)


def _same_start(a: str, b: str) -> bool:
    x, y = _parse(a), _parse(b)
    return bool(x and y and x == y)


def _end(start: str, minutes: int) -> str:
    d = _parse(start)
    return (d + dt.timedelta(minutes=minutes)).isoformat() if d else ""


def receipt(conn: CrmConnection, event_id: str) -> str:
    return f"https://app.gohighlevel.com/v2/location/{location_id(conn)}/calendars/view?appointment={event_id}"


def event_id_from(receipt_or_id: str) -> str:
    s = (receipt_or_id or "").strip()
    return s.split("appointment=", 1)[1].split("&", 1)[0] if "appointment=" in s else s


async def book(conn: CrmConnection, calendar_id: str, start: str, *, name: str = "", phone: str = "",
               email: str = "", contact_id: str = "", tz: str | None = None, title: str = "",
               notes: str = "", user_id: str = "") -> dict:
    """Book `start` on the calendar for this person. Re-checks the slot is open first and never creates a second
    appointment for the same contact, calendar and start. Returns {id, receipt, contact_id, start, label, duplicate}."""
    info = await calendar_info(conn, calendar_id)
    if not info["active"]:
        raise BookingRejected("That GoHighLevel calendar is turned off.")
    cid = contact_id or await upsert_contact(conn, name=name, phone=phone, email=email)
    for a in await contact_appointments(conn, cid, tz):
        if a["calendar_id"] in ("", calendar_id) and _same_start(a["start"], start):
            return {"id": a["uid"], "receipt": receipt(conn, a["uid"]), "contact_id": cid, "start": a["start"],
                    "label": _label(a["start"], tz), "duplicate": True}
    local = _parse(start)
    if not local:
        raise BookingRejected(f"Not a valid time: {start!r}")
    day = local.astimezone(_zone(tz)).date()
    open_starts = await free_slot_starts(conn, calendar_id, day, tz, days=1, user_id=user_id)
    if not any(_same_start(s, start) for s in open_starts):
        raise BookingRejected("That time is no longer open.", slot_taken=True, status=409)
    loc = location_id(conn)
    body = {"calendarId": calendar_id, "locationId": loc, "contactId": cid, "startTime": local.isoformat(),
            "endTime": _end(start, info["duration"]), "title": (title or f"{name or 'Appointment'} (BlackSync AI)")[:120],
            "appointmentStatus": "confirmed", "toNotify": True}
    if user_id:
        body["assignedUserId"] = user_id
    if notes:
        body["description"] = notes[:2000]
    try:
        res = await http(conn).request("POST", "/calendars/events/appointments", json=body)
    except CrmError as exc:
        log.warning("ghl_booking_failed", status=exc.status, error=str(exc)[:200])
        raise _write_error(exc, "Booking") from exc
    event_id = str((res.get("appointment") or res).get("id") or "")
    if not event_id:
        raise CalendarUnavailable("Booking result unavailable; do not retry automatically")
    return {"id": event_id, "receipt": receipt(conn, event_id), "contact_id": cid, "start": local.isoformat(),
            "label": _label(start, tz), "duplicate": False}


async def _update(conn: CrmConnection, event_id: str, body: dict, what: str) -> dict:
    try:
        res = await http(conn).request("PUT", f"/calendars/events/appointments/{event_id}", json=body)
    except CrmError as exc:
        raise _write_error(exc, what) from exc
    out = res.get("appointment") or res.get("event") or res if isinstance(res, dict) else {}
    return out if isinstance(out, dict) else {}  # a 2xx answer: GHL applied the change


async def reschedule(conn: CrmConnection, event_id: str, start: str, *, calendar_id: str = "",
                     tz: str | None = None) -> dict:
    current = await get_appointment(conn, event_id, tz)
    cal = calendar_id or current["calendar_id"]
    if not cal:
        raise CalendarUnavailable("The appointment's calendar is unknown.")
    info = await calendar_info(conn, cal)
    local = _parse(start)
    if not local:
        raise BookingRejected(f"Not a valid time: {start!r}")
    open_starts = await free_slot_starts(conn, cal, local.astimezone(_zone(tz)).date(), tz, days=1)
    if not any(_same_start(s, start) for s in open_starts):
        raise BookingRejected("That time is no longer open.", slot_taken=True, status=409)
    await _update(conn, event_id, {"calendarId": cal, "startTime": local.isoformat(),
                                   "endTime": _end(start, info["duration"]), "appointmentStatus": "confirmed"},
                  "Reschedule")
    return {"id": event_id, "receipt": receipt(conn, event_id), "start": local.isoformat(), "label": _label(start, tz)}


async def set_status(conn: CrmConnection, event_id: str, status: str) -> None:
    """confirmed | cancelled | showed | noshow."""
    if status not in ("confirmed", "cancelled", "showed", "noshow"):
        raise ValueError(status)
    await _update(conn, event_id, {"appointmentStatus": status},
                  {"cancelled": "Cancel", "confirmed": "Confirm"}.get(status, "Update"))


# ── For a given agent (the voice worker, the playground, the public API) ──────


async def for_agent(db: AsyncSession, agent: Agent) -> tuple[CrmConnection, str, str, str]:
    """(connection, calendar_id, timezone, assigned user) for an agent whose calendar is GoHighLevel."""
    if (agent.calendar_provider or "") != PROVIDER:
        raise CalendarUnavailable("This agent's calendar isn't GoHighLevel.")
    calendar_id = (agent.calcom_event_type_id or "").strip()
    if not calendar_id:
        raise CalendarUnavailable("No GoHighLevel calendar is picked for this agent.")
    conn = await connection_for(db, agent.org_id)
    gs = settings_of(conn)
    return conn, calendar_id, agent.calendar_timezone or gs.get("timezone") or "", gs.get("assigned_user_id") or ""
