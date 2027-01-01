"""
Calendar slot lookup + booking (Cal.com or Calendly), shared by the API playground and the voice worker.
Mock slots/receipts require an explicit playground-only allow_mock flag.
Voice calls fail closed if a real calendar is not configured.
"""

from __future__ import annotations

import datetime as dt
import asyncio

from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
import structlog


log = structlog.get_logger(__name__)


class CalendarUnavailable(RuntimeError):
    """No authoritative availability/booking result; distinct from zero openings."""


class BookingRejected(CalendarUnavailable):
    """The calendar answered and refused the booking (nothing was created). `slot_taken`: the time is no longer
    open; otherwise `reason` is the calendar's own message (e.g. a required field)."""

    def __init__(self, reason: str, *, slot_taken: bool = False, status: int | None = None):
        super().__init__(reason)
        self.reason, self.slot_taken, self.status = reason, slot_taken, status



# ── GoHighLevel (through the API server, which holds the account's GHL connection) ─────────────────────────────

GHL_KEY_PREFIX = "ghl-agent:"


def ghl_key(agent_id) -> str:
    """The "key" a GHL-calendar agent's runtime carries: which agent's calendar to use. The GHL credentials never
    leave the API server; it looks up that agent's own account's GoHighLevel connection."""
    return f"{GHL_KEY_PREFIX}{agent_id}"


def _ghl_agent(key: str | None) -> str:
    k = (key or "").strip()
    if not k.startswith(GHL_KEY_PREFIX):
        raise CalendarUnavailable("Calendar is not connected")
    return k[len(GHL_KEY_PREFIX):]


async def _ghl_transport(agent_id: str, op: str, payload: dict) -> dict:
    from app.config import settings as _s

    async with asyncio.timeout(20.0), httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.post(f"{_s.api_base_url}/internal/ghl-calendar/{agent_id}/{op}",
                                 headers=_s.internal_headers, json=payload)
    try:
        return resp.json() or {}
    except Exception:
        return {"error": "unavailable", "message": f"HTTP {resp.status_code}"}


async def _ghl(op: str, key: str | None, payload: dict) -> dict:
    agent_id = _ghl_agent(key)
    try:
        out = await _ghl_transport(agent_id, op, payload)
    except Exception as exc:
        log.warning("ghl_calendar_unreachable", op=op, error=type(exc).__name__)
        raise CalendarUnavailable(f"{op} result unavailable; do not retry automatically") from exc
    err = out.get("error")
    if err == "rejected":
        raise BookingRejected(out.get("message") or "Refused", slot_taken=bool(out.get("slot_taken")),
                              status=out.get("status"))
    if err:
        raise CalendarUnavailable(out.get("message") or "Calendar unavailable")
    return out


# ── Apps through Nango (Google Calendar, Outlook, Calendly OAuth): also done on the API server ──────────────────

APP_KEY_PREFIX = "app-agent:"


def app_key(agent_id) -> str:
    return f"{APP_KEY_PREFIX}{agent_id}"


async def _app(op: str, key: str | None, payload: dict) -> dict:
    from app.config import settings as _s

    agent_id = (key or "")[len(APP_KEY_PREFIX):]
    try:
        async with asyncio.timeout(25.0), httpx.AsyncClient(timeout=25.0) as client:
            resp = await client.post(f"{_s.api_base_url}/internal/app-calendar/{agent_id}/{op}",
                                     headers=_s.internal_headers, json=payload)
        out = resp.json() or {}
    except Exception as exc:
        log.warning("app_calendar_unreachable", op=op, error=type(exc).__name__)
        raise CalendarUnavailable(f"{op} result unavailable; do not retry automatically") from exc
    err = out.get("error")
    if err == "rejected":
        raise BookingRejected(out.get("message") or "Refused", slot_taken=bool(out.get("slot_taken")),
                              status=out.get("status"))
    if err:
        raise CalendarUnavailable(out.get("message") or "Calendar unavailable")
    return out


def _event_type(event_type_id: str | None) -> str:
    return (event_type_id or "").strip()


def _key(api_key: str | None) -> str:
    """The agent's own key only. There is no server-wide fallback: an agent without its own key must never read
    or book another calendar (it used to fall back to the platform's Cal.com account)."""
    return (api_key or "").strip()


def local_date(start: str, tz: str | None) -> str:
    """The slot's day in the calendar's zone, YYYY-MM-DD."""
    try:
        d = dt.datetime.fromisoformat(start.replace("Z", "+00:00"))
    except ValueError:
        return start[:10]
    return (d.astimezone(_zone(tz)) if d.tzinfo else d).date().isoformat()


def _utc_start(start: str) -> str:
    """Cal.com's booking API takes the start in UTC ("2026-11-13T21:30:00Z"); slots come back in the calendar's
    zone ("2026-11-13T16:30:00.000-05:00")."""
    try:
        d = dt.datetime.fromisoformat(start.replace("Z", "+00:00"))
    except ValueError:
        return start
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    return d.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


_TAKEN = ("no available users", "not available", "already booked", "already has booking", "booking limit",
          "slot", "busy", "unavailable", "is in the past", "outside", "minimum booking notice", "conflict")


def calcom_error(resp) -> str:
    """Cal.com's own explanation from an error response (no secrets in it), trimmed for logs and the agent."""
    try:
        body = resp.json()
    except Exception:
        return (getattr(resp, "text", "") or "")[:300]
    err = body.get("error") if isinstance(body, dict) else None
    if isinstance(err, dict):
        msg = err.get("message") or err.get("code") or ""
        details = err.get("details")
        if isinstance(details, dict) and isinstance(details.get("message"), (str, list)):
            msg = f"{msg}: {details['message']}"
        return str(msg)[:300]
    return str((body or {}).get("message") or body)[:300] if isinstance(body, dict) else str(body)[:300]


def _rejection(resp) -> BookingRejected:
    reason = calcom_error(resp)
    low = reason.lower()
    taken = resp.status_code == 409 or any(k in low for k in _TAKEN)
    return BookingRejected(reason or f"HTTP {resp.status_code}", slot_taken=taken, status=resp.status_code)


def _e164(phone: str) -> str:
    p = "".join(c for c in (phone or "") if c.isdigit() or c == "+")
    return p if p.startswith("+") and 8 <= len(p) <= 16 else ""


def _zone(tz: str | None) -> ZoneInfo:
    try:
        return ZoneInfo((tz or "").strip() or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def valid_timezone(tz: str) -> bool:
    try:
        ZoneInfo(tz)
        return True
    except (ZoneInfoNotFoundError, ValueError):
        return False


def _label(start_iso: str, tz: str | None = None) -> str:
    try:
        d = dt.datetime.fromisoformat(start_iso.replace("Z", "+00:00")).astimezone(_zone(tz))
        name = d.tzname() or "UTC"
        return d.strftime(f"%A, %B %-d at %-I:%M %p {name}")
    except Exception:
        return start_iso


_NUM = ["twelve", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven"]
_MIN = {15: "fifteen", 30: "thirty", 45: "forty-five"}


def _say_time(d: dt.datetime) -> str:
    """10:00 → "10", 14:15 → "two fifteen", 19:00 → "7 in the evening": how a person says it on the phone."""
    h12 = d.hour % 12
    clock = str(h12 or 12) if not d.minute else f"{_NUM[h12]} {_MIN.get(d.minute) or f'{d.minute:02d}'}"
    if d.hour < 8:
        return clock + " in the morning"
    if d.hour >= 18:
        return clock + " in the evening"
    return clock


def say_day(d: dt.date, today: dt.date) -> str:
    gap = (d - today).days
    if gap == 0:
        return "today"
    if gap == 1:
        return "tomorrow"
    if 1 < gap < 7:
        return d.strftime("%A")
    n = d.day
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{d.strftime('%A')} the {n}{suffix}"


def spoken_offer(slots: list[dict], tz: str | None = None, now: dt.datetime | None = None) -> str:
    """The offered times the way a person says them: "tomorrow at 10, 11 or 1, or Thursday at two fifteen".
    No month, no year, no time zone."""
    zone = _zone(tz)
    today = (now or dt.datetime.now(dt.timezone.utc)).astimezone(zone).date()
    days: dict[str, list[str]] = {}
    for s in slots:
        try:
            d = dt.datetime.fromisoformat(s["start"].replace("Z", "+00:00")).astimezone(zone)
        except (ValueError, KeyError):
            continue
        days.setdefault(say_day(d.date(), today), []).append(_say_time(d))

    def join(xs: list[str]) -> str:
        return xs[0] if len(xs) == 1 else ", ".join(xs[:-1]) + " or " + xs[-1]

    return ", or ".join(f"{day} at {join(times)}" for day, times in days.items())


def mock_slots(preferred_date: str = "", tz: str | None = None) -> list[dict]:
    """Two stable slots (3 PM and 6 PM UTC) on the requested day, or the next weekday."""
    today = dt.datetime.now(dt.timezone.utc).date()
    day = today + dt.timedelta(days=1)
    try:
        if preferred_date:
            d = dt.date.fromisoformat(preferred_date.strip()[:10])
            if d > today:
                day = d
    except ValueError:
        pass
    while day.weekday() >= 5:
        day += dt.timedelta(days=1)
    out = []
    for hour in (15, 18):
        start = dt.datetime.combine(day, dt.time(hour), tzinfo=dt.timezone.utc).isoformat()
        out.append({"start": start, "label": _label(start, tz)})
    return out


PARTS = {"morning": (0, 12), "afternoon": (12, 17), "evening": (17, 24)}


def _all_mock(start: dt.date, tz: str | None) -> list[str]:
    """Without Cal.com: hourly weekday openings 9 AM–5 PM (in the calendar's zone) for 10 days."""
    zone, out = _zone(tz), []
    for i in range(10):
        day = start + dt.timedelta(days=i)
        if day.weekday() >= 5:
            continue
        for hour in range(9, 17):
            out.append(dt.datetime.combine(day, dt.time(hour), tzinfo=zone).astimezone(dt.timezone.utc).isoformat())
    return out


def _spread(items: list, n: int) -> list:
    """n items evenly across the list (first, middle, last …) so options cover the day."""
    if len(items) <= n:
        return items
    if n == 1:
        return [items[len(items) // 2]]
    return [items[round(i * (len(items) - 1) / (n - 1))] for i in range(n)]


def choose_slots(starts: list[str], tz: str | None, preferred_date: str = "", time_of_day: str = "",
                 time: str = "", exclude: set[str] | None = None, count: int = 3) -> list[str]:
    """Pick what to offer from every open start time:
    - a preferred day → up to `count` times spread across that day (else the next days that have room)
    - time_of_day (morning/afternoon/evening) or an exact time ("15:00") narrows it
    - times already offered on this call are skipped, so asking again gives new options."""
    zone, exclude = _zone(tz), exclude or set()
    local = []
    for st in starts:
        try:
            d = dt.datetime.fromisoformat(st.replace("Z", "+00:00")).astimezone(zone)
        except ValueError:
            continue
        if st in exclude:
            continue
        local.append((d, st))
    local.sort()
    part = PARTS.get((time_of_day or "").strip().lower())
    if part:
        local = [x for x in local if part[0] <= x[0].hour < part[1]]
    want_day = None
    try:
        if preferred_date:
            want_day = dt.date.fromisoformat(preferred_date.strip()[:10])
    except ValueError:
        pass
    target = None
    m = __import__("re").match(r"^\s*(\d{1,2})(?::(\d{2}))?", time or "")
    if m:
        target = int(m.group(1)) * 60 + int(m.group(2) or 0)
    by_day: dict[dt.date, list] = {}
    for d, st in local:
        by_day.setdefault(d.date(), []).append((d, st))
    days = sorted(by_day)
    if want_day:
        days = [x for x in days if x >= want_day]
    if not days:
        return []
    first = days[0]
    todays = by_day[first]
    if target is not None:
        todays = sorted(todays, key=lambda x: abs(x[0].hour * 60 + x[0].minute - target))[:count]
        todays.sort()
        picks = todays
    else:
        picks = _spread(todays, count)
    out = [st for _, st in picks]
    # Not much room that day: add the next day's options so there's still a choice.
    for nxt in days[1:]:
        if len(out) >= 2:
            break
        out += [st for _, st in _spread(by_day[nxt], count - len(out))]
    return out[:count]


# ── Calendly ──────────────────────────────────────────────────────────────────
# Personal access token + event type (stored as its UUID). Booking needs a paid Calendly plan (Scheduling API).
CALENDLY = "https://api.calendly.com"


def calendly_event_uri(event_type_id: str) -> str:
    etype = (event_type_id or "").strip()
    return etype if etype.startswith("http") else f"{CALENDLY}/event_types/{etype}"


def _utc(d: dt.datetime) -> str:
    return d.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


async def calendly_event_types(api_key: str) -> list[dict]:
    """The token owner's active event types, for picking one in the agent editor."""
    async with asyncio.timeout(10.0), httpx.AsyncClient(timeout=10.0) as client:
        headers = {"Authorization": f"Bearer {api_key.strip()}"}
        me = await client.get(f"{CALENDLY}/users/me", headers=headers)
        me.raise_for_status()
        user = (me.json().get("resource") or {}).get("uri")
        resp = await client.get(f"{CALENDLY}/event_types", headers=headers,
                                params={"user": user, "active": "true", "count": 100})
        resp.raise_for_status()
    out = []
    for e in resp.json().get("collection") or []:
        uri = e.get("uri") or ""
        out.append({"id": uri.rsplit("/", 1)[-1], "name": e.get("name") or "Meeting", "duration": e.get("duration"),
                    "scheduling_url": e.get("scheduling_url") or "",
                    "locations": [x.get("kind") for x in e.get("locations") or [] if x.get("kind")]})
    return out


async def _calendly_starts(key: str, etype: str, start: dt.date) -> list[str]:
    """Open start times for 14 days from `start` (Calendly answers at most 7 days per request)."""
    now = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=1)
    begin = max(dt.datetime.combine(start, dt.time(), dt.timezone.utc), now)
    starts: list[str] = []
    async with asyncio.timeout(8.0), httpx.AsyncClient(timeout=8.0) as client:
        for week in range(2):
            lo = begin + dt.timedelta(days=7 * week)
            resp = await client.get(f"{CALENDLY}/event_type_available_times",
                                    headers={"Authorization": f"Bearer {key}"},
                                    params={"event_type": calendly_event_uri(etype), "start_time": _utc(lo),
                                            "end_time": _utc(lo + dt.timedelta(days=7) - dt.timedelta(seconds=1))})
            resp.raise_for_status()
            starts += [x["start_time"] for x in resp.json().get("collection") or []
                       if x.get("status") == "available" and x.get("start_time")]
    return starts


async def _calendly_book(key: str, etype: str, start: str, email: str, name: str, tz: str | None, phone: str) -> str:
    """Book through Calendly's Scheduling API; returns the invitee's reschedule link as the receipt."""
    headers = {"Authorization": f"Bearer {key}"}
    async with asyncio.timeout(12.0), httpx.AsyncClient(timeout=10.0) as client:
        et = await client.get(calendly_event_uri(etype), headers=headers)
        et.raise_for_status()
        locations = (et.json().get("resource") or {}).get("locations") or []
        body: dict = {"event_type": calendly_event_uri(etype), "start_time": start,
                      "invitee": {"name": name or "Guest", "email": email, "timezone": _zone(tz).key}}
        if locations:
            kind = locations[0].get("kind")
            body["location"] = {"kind": kind}
            if kind == "outbound_call":  # the host calls the invitee: Calendly needs their number
                if not phone:
                    raise CalendarUnavailable("This Calendly event needs the contact's phone number")
                body["location"]["location"] = phone
            elif kind == "ask_invitee":
                body["location"]["location"] = phone or "Phone call"
        resp = await client.post(f"{CALENDLY}/invitees", headers=headers, json=body)
        resp.raise_for_status()
        data = resp.json().get("resource") or {}
    return data.get("reschedule_url") or data.get("event") or data.get("uri") or ""


async def fetch_slots(preferred_date: str = "", event_type_id: str | None = None,
                      api_key: str | None = None, tz: str | None = None, *, time_of_day: str = "",
                      time: str = "", exclude: set[str] | None = None, count: int = 3,
                      allow_mock: bool = False, provider: str | None = None) -> list[dict]:
    """Open slots ({start, label}) to offer, from the calendar's full availability (see choose_slots)."""
    etype, key = _event_type(event_type_id), _key(api_key)
    if key.startswith(APP_KEY_PREFIX):
        out = await _app("slots", key, {"preferred_date": preferred_date, "time_of_day": time_of_day, "time": time,
                                        "exclude": sorted(exclude or []), "count": count})
        return out.get("slots") or []
    if provider == "ghl":
        if not etype or not (key or "").startswith(GHL_KEY_PREFIX):
            if not allow_mock:
                raise CalendarUnavailable("Calendar is not connected")
        else:
            out = await _ghl("slots", key, {"preferred_date": preferred_date, "time_of_day": time_of_day,
                                            "time": time, "exclude": sorted(exclude or []), "count": count})
            return out.get("slots") or []
    if provider == "calendly":  # never falls back to the server's Cal.com account
        etype, key = (event_type_id or "").strip(), (api_key or "").strip()
    today = dt.datetime.now(dt.timezone.utc).date()
    start = today
    try:
        if preferred_date:
            pd = dt.date.fromisoformat(preferred_date.strip()[:10])
            start = pd if pd >= today else today
    except ValueError:
        pass

    if not key or not etype:
        if not allow_mock:
            raise CalendarUnavailable("Calendar is not connected")
        starts = _all_mock(start if start > today else today + dt.timedelta(days=1), tz)
    elif provider == "calendly":
        try:
            starts = await _calendly_starts(key, etype, start)
        except Exception as exc:
            log.warning("calendly_fetch_failed", error=type(exc).__name__)
            if allow_mock:
                return []
            raise CalendarUnavailable("Availability could not be verified") from exc
    else:
        try:
            async with asyncio.timeout(8.0), httpx.AsyncClient(timeout=8.0) as client:
                resp = await client.get(
                    "https://api.cal.com/v2/slots",
                    headers={"Authorization": f"Bearer {key}", "cal-api-version": "2024-09-04"},
                    params={
                        "eventTypeId": etype,
                        "start": start.isoformat(),
                        "end": (start + dt.timedelta(days=14)).isoformat(),
                        "timeZone": _zone(tz).key,
                    },
                )
                resp.raise_for_status()
                data = (resp.json() or {}).get("data") or {}
            starts = [(x.get("start") if isinstance(x, dict) else x) for day in data.values() for x in day]
            starts = [x for x in starts if x]
        except Exception as exc:
            log.warning("calcom_fetch_failed", error=type(exc).__name__)
            if allow_mock:
                return []
            raise CalendarUnavailable("Availability could not be verified") from exc
    picks = choose_slots(starts, tz, preferred_date, time_of_day, time, exclude, count)
    return [{"start": x, "label": _label(x, tz)} for x in picks]


async def _event_locations(key: str, etype: str) -> list[str]:
    """The location types an event type offers (e.g. attendeeAddress, attendeePhone, integrations:google:meet)."""
    try:
        async with asyncio.timeout(8.0), httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.get(f"https://api.cal.com/v2/event-types/{etype}",
                                    headers={"Authorization": f"Bearer {key}", "cal-api-version": "2024-06-14"})
        if resp.status_code >= 400:
            return []
        data = (resp.json() or {}).get("data") or {}
        return [(x.get("type") if isinstance(x, dict) else str(x)) for x in data.get("locations") or []]
    except Exception:
        return []


def _attendee_location(types: list[str], address: str, phone: str) -> dict | None:
    """The location to send when the event type asks the attendee for one, from what we know about them."""
    if "attendeeAddress" in types and address:
        return {"type": "attendeeAddress", "address": address}
    if any(t in ("attendeePhone", "phone") for t in types) and _e164(phone):
        return {"type": "attendeePhone", "phone": _e164(phone)}
    return None


async def create_booking(start: str, email: str, name: str, event_type_id: str | None = None,
                         api_key: str | None = None, tz: str | None = None, *, allow_mock: bool = False,
                         provider: str | None = None, phone: str = "", address: str = "") -> str:
    """Return a provider booking receipt; raise on unverified real results.

    The playground may explicitly request simulated receipts and legacy empty
    failure results. Production voice never opts into that behavior.
    """
    etype, key = _event_type(event_type_id), _key(api_key)
    if key.startswith(APP_KEY_PREFIX):
        out = await _app("book", key, {"start": start, "email": email, "name": name, "phone": phone})
        if not out.get("receipt"):
            raise CalendarUnavailable("Booking result unavailable; do not retry automatically")
        return out["receipt"]
    if provider == "ghl" and etype and key.startswith(GHL_KEY_PREFIX):
        out = await _ghl("book", key, {"start": start, "email": email, "name": name, "phone": phone})
        if not out.get("receipt"):
            raise CalendarUnavailable("Booking result unavailable; do not retry automatically")
        return out["receipt"]
    if provider == "calendly":
        etype, key = (event_type_id or "").strip(), (api_key or "").strip()
    if not key or not etype:
        if not allow_mock:
            raise CalendarUnavailable("Calendar is not connected")
        return f"https://cal.com/mock-booking?start={start}&attendee={email}"
    if provider == "calendly":
        try:
            return await _calendly_book(key, etype, start, email, name, tz, phone)
        except CalendarUnavailable:
            raise
        except Exception as exc:
            log.warning("calendly_booking_failed", error=type(exc).__name__,
                        status=getattr(getattr(exc, "response", None), "status_code", None))
            if allow_mock:
                return ""
            raise CalendarUnavailable("Booking result unavailable; do not retry automatically") from exc
    attendee = {"name": name or "Guest", "email": email, "timeZone": _zone(tz).key, "language": "en"}
    if _e164(phone):
        attendee["phoneNumber"] = _e164(phone)
    try:
        etype_id = int(etype)
    except ValueError as exc:
        raise BookingRejected(f"The Cal.com event type id isn't a number: {etype!r}") from exc
    body = {"start": _utc_start(start), "eventTypeId": etype_id, "attendee": attendee,
            "metadata": {"source": "blacksync"}}

    async def post(payload):
        async with asyncio.timeout(10.0), httpx.AsyncClient(timeout=10.0) as client:
            return await client.post(
                "https://api.cal.com/v2/bookings",
                headers={"Authorization": f"Bearer {key}", "cal-api-version": "2024-08-13"},
                json=payload,
            )

    try:
        resp = await post(body)
        if 400 <= resp.status_code < 500 and not _rejection(resp).slot_taken:
            # Refused, so nothing exists yet. An event held "at the attendee's address" (or by phone) needs that
            # from us: send it and try once more.
            types = await _event_locations(key, str(etype_id))
            location = _attendee_location(types, address, phone)
            if location:
                resp = await post({**body, "location": location})
            elif "attendeeAddress" in types:
                raise BookingRejected("needs_address: the calendar holds this meeting at the contact's address")
    except BookingRejected:
        raise
    except Exception as exc:
        # No answer at all (timeout, network): a booking may or may not exist. Never retry blindly.
        log.warning("calcom_booking_failed", error=type(exc).__name__)
        if allow_mock:
            return ""
        raise CalendarUnavailable("Booking result unavailable; do not retry automatically") from exc
    if 400 <= resp.status_code < 500:
        rejected = _rejection(resp)
        # Cal.com refused it, so nothing was created: safe to tell the contact and offer another time.
        log.warning("calcom_booking_rejected", status=resp.status_code, reason=rejected.reason,
                    slot_taken=rejected.slot_taken, event_type=etype_id)
        if allow_mock:
            return ""
        raise rejected
    if resp.status_code >= 300:
        log.warning("calcom_booking_failed", status=resp.status_code, reason=calcom_error(resp))
        if allow_mock:
            return ""
        raise CalendarUnavailable("Booking result unavailable; do not retry automatically")
    try:
        data = (resp.json() or {}).get("data") or {}
    except Exception:
        data = {}
    if isinstance(data, list):  # recurring events answer with one booking per occurrence
        data = data[0] if data else {}
    uid = data.get("uid") or data.get("id")
    if not uid:
        log.warning("calcom_booking_no_receipt", status=resp.status_code)
        if allow_mock:
            return ""
        raise CalendarUnavailable("Booking result unavailable; do not retry automatically")
    return f"https://cal.com/booking/{uid}"


async def event_type_check(api_key: str | None, event_type_id: str | None) -> dict:
    """What an agent's Cal.com event type needs to be booked (read only, nothing is created): whether the key
    works, the event's title and length, its locations, and the booking questions an attendee must answer."""
    key, etype = _key(api_key), _event_type(event_type_id)
    if not key or not etype:
        return {"ok": False, "problem": "No Cal.com API key or event type id is saved on this agent."}
    try:
        async with asyncio.timeout(10.0), httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(f"https://api.cal.com/v2/event-types/{etype}",
                                    headers={"Authorization": f"Bearer {key}", "cal-api-version": "2024-06-14"})
    except Exception as exc:
        return {"ok": False, "problem": f"Couldn't reach Cal.com ({type(exc).__name__})."}
    if resp.status_code >= 400:
        return {"ok": False, "status": resp.status_code, "problem": calcom_error(resp)}
    data = (resp.json() or {}).get("data") or {}
    fields = []
    for f in data.get("bookingFields") or []:
        if not isinstance(f, dict):
            continue
        name = f.get("slug") or f.get("name") or f.get("type")
        fields.append({"name": name, "type": f.get("type"), "required": bool(f.get("required")),
                       "hidden": bool(f.get("hidden"))})
    standard = {"name", "email", "rescheduleReason", "guests", "notes", "title", "attendeePhoneNumber"}
    extra_required = [f["name"] for f in fields if f["required"] and not f["hidden"] and f["name"] not in standard]
    locations = [(x.get("type") if isinstance(x, dict) else x) for x in data.get("locations") or []]
    return {
        "ok": True, "title": data.get("title"), "length_minutes": data.get("lengthInMinutes") or data.get("length"),
        "requires_confirmation": bool((data.get("confirmationPolicy") or {}).get("disabled") is False
                                      or data.get("requiresConfirmation")),
        "locations": locations, "booking_fields": fields,
        "required_questions_agent_cannot_answer": extra_required,
        "needs_attendee_phone": any(f["name"] == "attendeePhoneNumber" and f["required"] for f in fields)
        or "attendeePhone" in locations or "phone" in locations,
    }


_WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def _choice_hour(c: str) -> int | None:
    import re
    # Prefer an explicit time ("at 6", "6pm", "6:30"), not a day of the month ("October 13").
    cands = list(re.finditer(r"(?:\bat\s+)?\b(\d{1,2})(?::(\d{2}))?\s*(am|pm|a\.m\.|p\.m\.|o'?clock)?\b", c))
    timed = [m for m in cands if m.group(0).strip().startswith("at") or m.group(2) or m.group(3)]
    pool = timed or [m for m in cands if int(m.group(1)) <= 12]
    if not pool:
        return None
    m = pool[-1]
    hour = int(m.group(1))
    suffix = (m.group(3) or "").replace(".", "")
    if suffix == "pm" or (suffix != "am" and ("afternoon" in c or "evening" in c or "night" in c)):
        hour = hour % 12 + 12
    elif suffix == "am" and hour == 12:
        hour = 0
    elif suffix != "am" and 1 <= hour <= 7:
        hour += 12  # "at 3" / "at 6" on a business call means afternoon/evening
    return hour


def pick_slot(slots: list[dict], choice: str, tz: str | None = None, recent: list[dict] | None = None) -> dict | None:
    """
    Resolve 'first' / 'B' / 'Tuesday at 6 in the evening' / an ISO time to one of
    the offered slots. Returns None when the choice is ambiguous — never guesses.
    """
    if not slots:
        return None
    c = (choice or "").strip().lower()
    ordered = recent or slots  # "the first one" means the first of the times just offered
    recognized, selected = spoken_selection(c, ordered, tz)
    if recognized:
        return selected
    if c in ("a", "first", "option a", "the first one", "the first"):
        return ordered[0]
    if c in ("b", "second", "option b", "the second one", "the second") and len(ordered) > 1:
        return ordered[1]
    exact = [s for s in slots if c and (c == s["start"].lower() or c == s["label"].lower())]
    if exact:
        return exact[0] if len(exact) == 1 else None

    import re
    day = next((d for d in _WEEKDAYS if d in c), None)
    if not day and ("today" in c or "tomorrow" in c):
        base = dt.datetime.now(dt.timezone.utc).astimezone(_zone(tz)).date()
        day = _WEEKDAYS[(base + dt.timedelta(days=1 if "tomorrow" in c else 0)).weekday()]
    iso = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", c)
    hour = _choice_hour(re.sub(r"\b\d{4}-\d{2}-\d{2}\b", " ", c))
    minute = re.search(r"\b\d{1,2}:(\d{2})\b", c)
    scored = []
    for s in slots:
        try:
            when = dt.datetime.fromisoformat(s["start"].replace("Z", "+00:00"))
        except ValueError:
            continue
        if tz and when.tzinfo is not None:
            when = when.astimezone(_zone(tz))  # the contact picks by the calendar's local day and hour
        if day and _WEEKDAYS[when.weekday()] != day:
            continue
        if iso and when.date().isoformat() != iso.group(1):
            continue
        if minute and when.minute != int(minute[1]):
            continue
        if hour is not None and when.hour != hour:
            continue
        if day or iso or hour is not None:
            scored.append(s)
    if len(scored) == 1:
        return scored[0]
    if len(slots) == 1 and not c:
        return slots[0]
    return None


def remember_slots(known: list[dict], new: list[dict]) -> list[dict]:
    """Keep every slot offered during the call bookable (deduped by start time)."""
    seen = {s["start"] for s in known}
    return known + [s for s in new if s["start"] not in seen]


# ── Cal.com: pick an event type, and read / change the contact's own bookings ─────────────────────────────

_CAL = "https://api.cal.com/v2"


def _cal_headers(key: str, version: str) -> dict:
    return {"Authorization": f"Bearer {key}", "cal-api-version": version}


async def calcom_event_types(api_key: str) -> list[dict]:
    """The key owner's event types, for picking one in the agent editor (no ids to copy by hand)."""
    async with asyncio.timeout(10.0), httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(f"{_CAL}/event-types", headers=_cal_headers(api_key.strip(), "2024-06-14"))
    resp.raise_for_status()
    data = (resp.json() or {}).get("data") or []
    if isinstance(data, dict):  # older shape: grouped by owner/team
        data = [e for g in data.get("eventTypeGroups") or [] for e in g.get("eventTypes") or []]
    out = []
    for e in data:
        if not isinstance(e, dict) or e.get("hidden"):
            continue
        out.append({"id": str(e.get("id")), "name": e.get("title") or e.get("slug") or "Meeting",
                    "duration": e.get("lengthInMinutes") or e.get("length"), "slug": e.get("slug") or "",
                    "locations": [(x.get("type") if isinstance(x, dict) else str(x)) for x in e.get("locations") or []]})
    return out


def _booking_summary(b: dict, tz: str | None) -> dict:
    start = b.get("start") or b.get("startTime") or ""
    return {"uid": b.get("uid") or str(b.get("id") or ""), "start": start, "label": _label(start, tz) if start else "",
            "title": b.get("title") or "", "status": (b.get("status") or "").lower(),
            "event_type_id": str((b.get("eventType") or {}).get("id") or b.get("eventTypeId") or "")}


async def find_bookings(api_key: str | None, *, email: str = "", name: str = "", tz: str | None = None,
                        phone: str = "", contact_id: str = "") -> list[dict]:
    """The contact's upcoming bookings (Cal.com: matched by attendee email, else name; GoHighLevel: the contact
    found by their GHL id, phone or email). Read only."""
    key = _key(api_key)
    if key.startswith(GHL_KEY_PREFIX):
        return (await _ghl("find", key, {"email": email, "phone": phone, "contact_id": contact_id})).get("bookings") or []
    if key.startswith(APP_KEY_PREFIX):
        return []  # Google / Outlook / Calendly bookings aren't looked up on calls yet
    if not key or not (email or name):
        return []
    params = {"status": "upcoming", "take": 10}
    if email:
        params["attendeeEmail"] = email.strip().lower()
    else:
        params["attendeeName"] = name.strip()
    try:
        async with asyncio.timeout(8.0), httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.get(f"{_CAL}/bookings", headers=_cal_headers(key, "2024-08-13"), params=params)
        resp.raise_for_status()
        data = (resp.json() or {}).get("data") or []
    except Exception as exc:
        log.warning("calcom_find_bookings_failed", error=type(exc).__name__)
        raise CalendarUnavailable("Bookings could not be read") from exc
    if isinstance(data, dict):
        data = data.get("bookings") or []
    rows = [_booking_summary(b, tz) for b in data if isinstance(b, dict)]
    return sorted([r for r in rows if r["status"] not in ("cancelled", "rejected")], key=lambda r: r["start"])


async def reschedule_booking(api_key: str | None, uid: str, start: str, reason: str = "") -> str:
    """Move a booking to a new start. Returns the new booking's link; raises BookingRejected if Cal.com refuses."""
    key = _key(api_key)
    if key.startswith(GHL_KEY_PREFIX):
        return (await _ghl("reschedule", key, {"uid": uid, "start": start})).get("receipt") or ""
    if key.startswith(APP_KEY_PREFIX):
        raise CalendarUnavailable("Changing bookings on calls isn't available for this calendar; offer a team follow-up")
    if not key or not uid:
        raise CalendarUnavailable("Calendar is not connected")
    body = {"start": _utc_start(start), "reschedulingReason": (reason or "Rescheduled on a call")[:200]}
    try:
        async with asyncio.timeout(10.0), httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(f"{_CAL}/bookings/{uid}/reschedule", headers=_cal_headers(key, "2024-08-13"), json=body)
    except Exception as exc:
        raise CalendarUnavailable("Reschedule result unavailable; do not retry automatically") from exc
    if 400 <= resp.status_code < 500:
        raise _rejection(resp)
    if resp.status_code >= 300:
        raise CalendarUnavailable("Reschedule result unavailable; do not retry automatically")
    data = (resp.json() or {}).get("data") or {}
    new_uid = data.get("uid") or data.get("id") or uid
    return f"https://cal.com/booking/{new_uid}"


async def cancel_booking(api_key: str | None, uid: str, reason: str = "") -> None:
    key = _key(api_key)
    if key.startswith(GHL_KEY_PREFIX):
        await _ghl("cancel", key, {"uid": uid, "reason": reason})
        return
    if key.startswith(APP_KEY_PREFIX):
        raise CalendarUnavailable("Changing bookings on calls isn't available for this calendar; offer a team follow-up")
    if not key or not uid:
        raise CalendarUnavailable("Calendar is not connected")
    try:
        async with asyncio.timeout(10.0), httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(f"{_CAL}/bookings/{uid}/cancel", headers=_cal_headers(key, "2024-08-13"),
                                     json={"cancellationReason": (reason or "Cancelled on a call")[:200]})
    except Exception as exc:
        raise CalendarUnavailable("Cancel result unavailable; do not retry automatically") from exc
    if 400 <= resp.status_code < 500:
        raise _rejection(resp)
    if resp.status_code >= 300:
        raise CalendarUnavailable("Cancel result unavailable; do not retry automatically")


async def confirm_booking(api_key: str | None, uid: str) -> None:
    """Mark an existing appointment confirmed (GoHighLevel only; Cal.com bookings are confirmed when made)."""
    key = _key(api_key)
    if not key.startswith(GHL_KEY_PREFIX):
        raise CalendarUnavailable("Confirming is only available for GoHighLevel calendars")
    await _ghl("confirm", key, {"uid": uid})


def spoken_selection(choice, recent, tz):
    """Return (recognized, unique slot). No guessing a meridiem, date or minutes."""
    import re
    text = re.sub(r"[,!?.]", "", choice.lower().replace("’", "'")).strip()
    text = re.sub(r"^(?:let'?s do|i'?ll take|i'?ll do|how about|actually)\s+", "", text)
    text = re.sub(r"^(?:uh|um)\s+", "", text)
    ordinal = re.fullmatch(r"(?:the )?(first|second|third)(?: one| option)?", text)
    if ordinal:
        index = ("first", "second", "third").index(ordinal[1])
        return True, recent[index] if index < len(recent) else None
    words = "one two three four five six seven eight nine ten eleven twelve".split()
    match = re.fullmatch(r"(?:at )?(\w+)(?::00| o'?clock)?(?: (am|pm))?(?: please| works)?", text)
    if not match or match[1] not in words + [str(i) for i in range(1, 13)]:
        return False, None
    hour = words.index(match[1]) + 1 if match[1] in words else int(match[1])
    hits = []
    for slot in recent:
        when = dt.datetime.fromisoformat(slot["start"].replace("Z", "+00:00")).astimezone(_zone(tz))
        if when.minute == 0 and when.hour % 12 == hour % 12 and (
                not match[2] or match[2] == when.strftime("%p").lower()):
            hits.append(slot)
    return True, hits[0] if len(hits) == 1 else None
