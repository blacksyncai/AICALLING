"""LC inventory and Twilio OutgoingCallerIds. Only a signed, attempt-specific callback grants use."""
import asyncio
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, text, update

from app.config import settings
from app.database import AsyncSessionLocal
from app.models.billing import ExternalNumber as Number
from app.models.crm import CrmConnection
from app.services import secret_store
from app.services.crm.http import CrmError, NangoHttp
from app.services.crm.sync import http_for


def enabled(org):
    """An operator listed this org, which turns the feature on without the account opting in."""
    return str(org) in settings.lc_number_orgs.replace(" ", "").split(",")


def opted_in(conn):
    """The account turned its own numbers on from Phone numbers → Your own numbers."""
    return bool(conn and ((conn.settings or {}).get("lc_numbers") or {}).get("enabled"))


def set_opted_in(conn, on, user_id=None):
    conn.settings = {**(conn.settings or {}), "lc_numbers": {
        "enabled": bool(on), "at": datetime.now(timezone.utc).isoformat(), "by": str(user_id or "")}}


def callback_origin():
    if settings.api_base_url.startswith("https://"):
        return settings.api_base_url
    return settings.app_url.strip().rstrip("/")


def ready():
    return bool(settings.twilio_ready and settings.livekit_sip_outbound_trunk_id
                and callback_origin().startswith("https://") and secret_store.available())


async def connection(db, org):
    return await db.scalar(select(CrmConnection).filter_by(org_id=org, provider="highlevel", status="connected"))


async def location(db, org):
    """The account's HighLevel location, which is where its LC Phone numbers live."""
    conn = await connection(db, org)
    return conn if conn and (conn.config or {}).get("location_id") else None


async def available(db, org):
    """The connection to read own numbers from: the account opted in, or an operator enabled it."""
    conn = await location(db, org)
    return conn if conn and (enabled(org) or opted_in(conn)) else None


async def publish(number):
    """Allow this caller ID on the outbound trunk, so calls can go out from it."""
    from app.services import telephony
    await telephony.allow_caller_ids(add=[number])


async def retract(number):
    from app.services import telephony
    await telephony.allow_caller_ids(remove=[number])


async def inventory(conn):
    location = conn.config["location_id"]
    if not re.fullmatch(r"[\w-]+", location):
        raise CrmError("Invalid location")
    _, http = http_for(conn)
    headers = http.extra_headers if isinstance(http, NangoHttp) else http.headers
    headers["Version"] = "v3"
    response = await http.request("GET", f"/phone-system/numbers/location/{location}",
                                  params={"pageSize": 1000, "page": 0, "skipNumberPool": "false"})
    data = response.get("data") or {}
    if data.get("isUnderLc") is not True:
        raise CrmError("LC Phone required")
    return {n["phoneNumber"]: n.get("friendlyName") or "" for n in data["numbers"]
            if (n.get("capabilities") or {}).get("voice") is not False}


def scope(conn):
    return (Number.org_id == conn.org_id, Number.connection_id == conn.id,
            Number.location == (conn.config or {}).get("location_id"))


async def active(db, org):
    if not ready():
        return []
    conn = await available(db, org)
    if not conn:
        return []
    return list(await db.scalars(select(Number).where(*scope(conn), Number.status == "active",
        Number.verified_at.is_not(None), Number.caller_sid.is_not(None), Number.call_sid.is_not(None),
        Number.account_sid == settings.twilio_account_sid)))


def callback(attempt):
    return f"{callback_origin()}/api/lc-numbers/result/{attempt}"


def fail(row, reason):
    row.status, row.error, row.code_enc = "failed", reason, None


async def tick(db):
    from app.services import telephony
    now = datetime.now(timezone.utc)
    if db.get_bind().dialect.name == "postgresql":
        if not await db.scalar(text("SELECT pg_try_advisory_xact_lock(71903851)")):
            return
    await db.execute(update(Number).where(Number.status.in_(("calling", "requesting")),
        Number.requested_at < now - timedelta(minutes=10)).values(
            status="failed", code_enc=None, error="Verification timed out. Retry when ready."))
    recent = await db.scalar(select(Number.id).where(
        Number.requested_at > now - timedelta(seconds=max(30, settings.lc_verification_interval))).limit(1))
    if recent:
        await db.commit()
        return
    row = await db.scalar(select(Number).filter_by(status="queued").order_by(Number.id).limit(1).with_for_update())
    if not row:
        await db.commit()
        return
    conn = await connection(db, row.org_id)
    if not conn or conn.id != row.connection_id or (conn.config or {}).get("location_id") != row.location:
        fail(row, "Reconnect the original location.")
        await db.commit()
        return
    if not (enabled(row.org_id) or opted_in(conn)):
        fail(row, "Turn your own numbers on to verify this line.")
        await db.commit()
        return
    row.attempt, row.requested_at = uuid.uuid4(), now
    row.account_sid, row.call_sid = settings.twilio_account_sid, None
    # Commit the claim before the external side effect. A crash or lost response
    # must expire to manual retry, never automatically place a second call.
    row.status = "requesting"
    await db.commit()
    try:
        result = await telephony._request("POST", telephony._account_url("OutgoingCallerIds.json"),
            data={"PhoneNumber": row.number, "StatusCallback": callback(row.attempt),
                  "StatusCallbackMethod": "POST", "CallDelay": "10"})
        if (not result.get("call_sid") or not result.get("validation_code")
                or result.get("account_sid") != row.account_sid or result.get("phone_number") != row.number):
            fail(row, "No fresh challenge. Ask support to check carrier registration.")
        else:
            row.call_sid, row.status = result["call_sid"], "calling"
            row.code_enc = secret_store.encrypt_value(str(result["validation_code"]))
    except telephony.TelephonyError:
        fail(row, "Carrier refused or did not return a challenge. Check registration before retrying.")
    await db.commit()


async def worker():
    while True:
        if ready():
            try:
                async with AsyncSessionLocal() as db:
                    await tick(db)
            except Exception:
                logging.exception("LC verification worker failed")
        await asyncio.sleep(4)
