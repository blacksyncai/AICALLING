"""Per-account caller IDs: SignalWire purchases by default, with explicit Twilio backup.

SignalWire purchases use the shared outbound LiveKit trunk; inbound routing is
not provisioned here. Purchased numbers are released through their own carrier.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import httpx
import structlog
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.agent import Agent
from app.models.billing import PhoneNumber

log = structlog.get_logger(__name__)

_API = "https://api.twilio.com/2010-04-01"
_TRUNKING = "https://trunking.twilio.com/v1"


class TelephonyError(RuntimeError):
    """A provider or configuration problem, with a message safe to show an admin."""


def _client() -> httpx.AsyncClient:
    if not settings.twilio_ready:
        raise TelephonyError("Twilio isn't configured — set TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN.")
    return httpx.AsyncClient(auth=(settings.twilio_account_sid, settings.twilio_auth_token), timeout=20.0)


def _account_url(path: str) -> str:
    return f"{_API}/Accounts/{settings.twilio_account_sid}/{path}"


async def _request(method: str, url: str, **kwargs) -> dict:
    async with _client() as client:
        try:
            resp = await client.request(method, url, **kwargs)
        except httpx.HTTPError as exc:
            raise TelephonyError(f"Couldn't reach Twilio: {exc.__class__.__name__}") from exc
    if resp.status_code == 204:
        return {}
    try:
        data = resp.json()
    except ValueError:
        data = {}
    if resp.status_code >= 400:
        msg = data.get("message") or resp.text[:200] or f"HTTP {resp.status_code}"
        log.warning("twilio_error", status=resp.status_code, code=data.get("code"), message=msg, url=url.split("?")[0])
        if resp.status_code == 401:
            raise TelephonyError("Twilio rejected the credentials — check TWILIO_ACCOUNT_SID / TWILIO_AUTH_TOKEN.")
        raise TelephonyError(f"Twilio: {msg}")
    return data


def normalize(number: str) -> str:
    from app.services.outbound_call import validate_e164

    return validate_e164(number)


# ── Twilio ────────────────────────────────────────────────────────────────────

_trunk_cache: dict[str, str] = {}


async def livekit_trunk_address() -> str:
    """The SIP host the LiveKit outbound trunk dials (e.g. xyz.pstn.twilio.com)."""
    from livekit import api

    from app.services.outbound_call import _lk

    if not settings.livekit_sip_outbound_trunk_id:
        return ""
    lk = _lk()
    try:
        resp = await lk.sip.list_outbound_trunk(api.ListSIPOutboundTrunkRequest(
            trunk_ids=[settings.livekit_sip_outbound_trunk_id]))
        return resp.items[0].address if resp.items else ""
    finally:
        await lk.aclose()


async def trunk_sid() -> str:
    """The Twilio Elastic SIP trunk behind the LiveKit outbound trunk."""
    if settings.twilio_trunk_sid:
        return settings.twilio_trunk_sid
    if "sid" in _trunk_cache:
        return _trunk_cache["sid"]
    address = (await livekit_trunk_address()).lower()
    data = await _request("GET", f"{_TRUNKING}/Trunks", params={"PageSize": 100})
    trunks = data.get("trunks") or []
    match = next((t for t in trunks if address and (t.get("domain_name") or "").lower() == address), None)
    if match is None and len(trunks) == 1:
        match = trunks[0]
    if match is None:
        raise TelephonyError("Couldn't find the Twilio SIP trunk — set TWILIO_TRUNK_SID.")
    _trunk_cache["sid"] = match["sid"]
    return match["sid"]


def purchase_carriers() -> list[str]:
    """Number providers in order: 1 Plivo (default), 2 SignalWire, 3 Twilio (backup)."""
    from app.services import plivo, signalwire
    return ((["plivo"] if plivo.ready() else []) + (["signalwire"] if signalwire.ready() else [])
            + (["twilio"] if settings.twilio_ready else []))


def purchase_carrier(carrier: str | None = None) -> str:
    available = purchase_carriers()
    selected = carrier or (available[0] if available else "")
    if selected not in available:
        raise TelephonyError("The selected number provider is not configured.")
    return selected


async def search_available(area_code: str = "", contains: str = "", country: str = "US", limit: int = 20, carrier: str | None = None) -> list[dict]:
    selected = purchase_carrier(carrier)
    if selected == "plivo":
        from app.services import plivo
        if country.upper() != "US":
            raise TelephonyError("Only US local numbers are supported here.")
        try:
            return await plivo.search_available(area_code, contains, limit)
        except plivo.PlivoError as exc:
            raise TelephonyError(str(exc)) from exc
    if selected == "signalwire":
        from app.services import signalwire
        if country.upper() != "US":
            raise TelephonyError("Only US local numbers are supported here.")
        try:
            return await signalwire.search_available(area_code, contains, limit)
        except signalwire.SignalWireError as exc:
            raise TelephonyError(str(exc)) from exc
    params: dict = {"VoiceEnabled": "true", "PageSize": max(1, min(limit, 50))}
    if area_code:
        if not area_code.isdigit() or len(area_code) != 3:
            raise TelephonyError("Area code must be 3 digits.")
        params["AreaCode"] = area_code
    if contains:
        params["Contains"] = contains
    country = (country or "US").upper()[:2]
    data = await _request("GET", _account_url(f"AvailablePhoneNumbers/{country}/Local.json"), params=params)
    return [
        {"number": n["phone_number"], "friendly": n.get("friendly_name") or n["phone_number"],
         "locality": n.get("locality") or "", "region": n.get("region") or "", "carrier": "twilio"}
        for n in data.get("available_phone_numbers") or []
    ]


async def list_owned(warnings: list[str] | None = None) -> list[dict]:
    """Every number in the Twilio account (first 1000), plus the Bandwidth account's numbers."""
    out = []
    if settings.twilio_ready:
        # One carrier failing must not hide the others' numbers.
        try:
            data = await _request("GET", _account_url("IncomingPhoneNumbers.json"), params={"PageSize": 1000})
            out = [
                {"sid": n["sid"], "number": n["phone_number"], "friendly": n.get("friendly_name") or "",
                 "trunk_sid": n.get("trunk_sid") or "", "carrier": "twilio"}
                for n in data.get("incoming_phone_numbers") or []
            ]
        except Exception as exc:
            log.warning("twilio_numbers_failed", error=str(exc)[:200])
            if warnings is None:
                raise
            warnings.append("Couldn't load Twilio numbers.")
    if settings.bandwidth_ready:
        from app.services import bandwidth

        try:
            out += [{"sid": f"bw:{n}", "number": n, "friendly": "Bandwidth", "trunk_sid": "", "carrier": "bandwidth"}
                    for n in await bandwidth.list_numbers()]
        except bandwidth.BandwidthError as exc:
            log.warning("bandwidth_numbers_failed", error=str(exc))
    from app.services import signalwire
    if signalwire.ready():
        try:
            out += await signalwire.list_numbers()
        except signalwire.SignalWireError as exc:
            warning = str(exc)
            try:
                configured = await signalwire.configured_numbers()
                out += configured
                if configured:
                    warning += " Showing caller IDs already configured on the SignalWire SIP trunk. Other purchased numbers may be missing."
            except signalwire.SignalWireError as fallback_exc:
                warning += " " + str(fallback_exc)
            if warnings is not None:
                warnings.append(warning)
            elif not out:
                raise TelephonyError(warning) from exc
    from app.services import plivo
    if plivo.ready():
        try:
            out += await plivo.list_numbers()
        except plivo.PlivoError as exc:
            if warnings is not None:
                warnings.append(str(exc))
    return out


async def _buy(number: str) -> dict:
    return await _request("POST", _account_url("IncomingPhoneNumbers.json"), data={
        "PhoneNumber": number, "TrunkSid": await trunk_sid(), "FriendlyName": "BlackSync",
    })


async def _release_twilio(sid: str) -> None:
    await _request("DELETE", _account_url(f"IncomingPhoneNumbers/{sid}.json"))


# ── LiveKit trunk caller IDs ──────────────────────────────────────────────────


async def _livekit_numbers(add: list[str] | None = None, remove: list[str] | None = None,
                           trunk_id: str | None = None, strict: bool = False) -> None:
    """Keep a LiveKit outbound trunk's number list in step (it's the allowed caller-ID list)."""
    from livekit import api

    from app.services.outbound_call import _lk

    trunk_id = trunk_id or settings.livekit_sip_outbound_trunk_id
    if not trunk_id or not settings.livekit_ready:
        if strict:
            raise TelephonyError("Media cleanup is not configured.")
        return
    lk = _lk()
    try:
        await lk.sip.update_outbound_trunk_fields(
            trunk_id, numbers=api.ListUpdate(add=add or [], remove=remove or []),
        )
    except Exception as exc:  # caller ID still works when the trunk doesn't restrict numbers
        log.warning("livekit_trunk_numbers_update_failed", error=str(exc), add=add, remove=remove)
        if strict:
            raise TelephonyError("Media cleanup failed; retry required.") from exc
    finally:
        await lk.aclose()


async def allow_caller_ids(add: list[str] | None = None, remove: list[str] | None = None) -> None:
    """Put caller IDs on the outbound trunk's allowed list, or take them off (best effort)."""
    await _livekit_numbers(add=add, remove=remove)


# ── Account numbers ───────────────────────────────────────────────────────────


async def _inbound_ready(number: str) -> None:
    """Accept inbound calls to this number in LiveKit right away (best effort; Go live re-checks)."""
    try:
        from app.services.inbound import ensure_routing

        await ensure_routing(number)
    except Exception as exc:
        log.warning("inbound_routing_setup_failed", number=number, error=str(exc)[:200])


async def sync_inbound_numbers() -> int:
    """Startup: make sure every active account number is on the LiveKit inbound trunk."""
    from app.database import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        nums = (await db.execute(select(PhoneNumber.number).where(
            PhoneNumber.status == "active",
            (PhoneNumber.carrier.is_(None)) | (PhoneNumber.carrier == "twilio")))).scalars().all()  # Bandwidth: own trunk
    for n in nums:
        await _inbound_ready(n)
    return len(nums)


async def ensure_callback_routing(org_id: uuid.UUID | None = None) -> int:
    """Make the account's numbers (or every account's, with no org_id) able to take callbacks: Twilio numbers on the
    LiveKit inbound trunk, and Plivo numbers routed to BlackSync once the platform turns that on (it replaces the
    Plivo app those numbers used before). SignalWire numbers keep their own provisioning."""
    from app.database import AsyncSessionLocal
    from app.services.billing import settings_store

    async with AsyncSessionLocal() as db:
        q = select(PhoneNumber.number, PhoneNumber.carrier).where(PhoneNumber.status == "active")
        if org_id is not None:
            q = q.where(PhoneNumber.org_id == org_id)
        rows = (await db.execute(q)).all()
        plivo_on = bool(await settings_store.get(db, "plivo_inbound_routing"))
    done = 0
    for number, carrier in rows:
        try:
            if carrier in (None, "twilio"):
                await _inbound_ready(number)
                done += 1
            elif carrier == "plivo" and plivo_on:
                from app.services import plivo

                await plivo.route_inbound(number)
                done += 1
        except Exception as exc:
            log.warning("callback_routing_failed", number=number, carrier=carrier, error=str(exc)[:200])
    return done


async def active_numbers(db: AsyncSession, org_id: uuid.UUID) -> list[PhoneNumber]:
    return list((await db.execute(
        select(PhoneNumber).where(PhoneNumber.org_id == org_id, PhoneNumber.status == "active")
        .order_by(PhoneNumber.created_at)
    )).scalars().all())


async def _claim_row(db: AsyncSession, org_id: uuid.UUID, number: str) -> PhoneNumber:
    """A fresh row for the number, reusing a released one (numbers are unique)."""
    row = (await db.execute(select(PhoneNumber).where(PhoneNumber.number == number))).scalar_one_or_none()
    if row is not None:
        if row.status == "active":
            raise TelephonyError("That number is already assigned to an account.")
        from app.services.number_registration import retire_number
        await retire_number(db, row)
        row.org_id, row.status, row.released_at = org_id, "active", None
        row.created_at = datetime.now(timezone.utc)
        row.label, row.is_default = "", None
        row.provider_missing_since, row.provider_check_account, row.provider_cleanup_pending = None, None, False
        return row
    row = PhoneNumber(id=uuid.uuid4(), org_id=org_id, number=number)
    db.add(row)
    return row


async def _make_default_if_first(db: AsyncSession, row: PhoneNumber) -> None:
    others = [n for n in await active_numbers(db, row.org_id) if n.id != row.id]
    if not any(n.is_default for n in others):
        row.is_default = True


async def purchase(db: AsyncSession, org_id: uuid.UUID, number: str, label: str = "", *, carrier: str | None = None) -> PhoneNumber:
    number = normalize(number)
    existing = (await db.execute(select(PhoneNumber).where(PhoneNumber.number == number,
                                                           PhoneNumber.status == "active"))).scalar_one_or_none()
    if existing:
        raise TelephonyError("That number is already assigned to an account.")
    selected = purchase_carrier(carrier)
    from app.services import plivo, signalwire
    try:
        if selected == "plivo":
            bought = await plivo.buy(number)
        else:
            bought = await signalwire.buy(number) if selected == "signalwire" else await _buy(number)
    except (signalwire.SignalWireError, plivo.PlivoError) as exc:
        raise TelephonyError(str(exc)) from exc
    try:
        if selected == "signalwire":
            await signalwire.allow_number(number)
        row = await _claim_row(db, org_id, number)
        row.provider_sid, row.source, row.label = bought["sid"], "purchased", label.strip()[:100]
        row.carrier = selected if selected in ("signalwire", "plivo") else None
        row.provider_check_account = settings.plivo_auth_id if row.carrier == "plivo" else None
        await db.flush()
        await _make_default_if_first(db, row)
        from app.services.number_registration import enqueue_number
        await enqueue_number(db, row)
        await db.commit()
    except Exception as exc:
        log.error("phone_number_save_failed_releasing", number=number)
        await db.rollback()
        try:
            if selected == "plivo":
                await plivo.release(bought["sid"])
            else:
                await signalwire.release(bought["sid"]) if selected == "signalwire" else await _release_twilio(bought["sid"])
        except Exception:
            log.error("phone_number_release_after_failure_failed", number=number, sid=bought.get("sid"))
        if isinstance(exc, signalwire.SignalWireError):
            raise TelephonyError(str(exc)) from exc
        raise
    if selected == "plivo":
        await _livekit_numbers(add=[number], trunk_id=settings.livekit_sip_plivo_trunk_id)
        from app.services.caller_reputation import register_soon
        register_soon(row.id)  # AT&T / T-Mobile spam-label registration under the account's business profile
    elif selected != "signalwire":
        await _livekit_numbers(add=[number])
        await _inbound_ready(number)
    log.info("phone_number_purchased", org_id=str(org_id), number=number)
    return row


async def import_owned(db: AsyncSession, org_id: uuid.UUID, number: str, label: str = "") -> PhoneNumber:
    """Assign a number that's already in the Twilio (or Bandwidth) account."""
    number = normalize(number)
    # One carrier failing (e.g. Twilio credentials rejected) must not block a number owned in another one.
    problems: list[str] = []
    owned = {n["number"]: n for n in await list_owned(problems)}
    if number not in owned:
        raise TelephonyError("That number isn't in a configured carrier account."
                             + (f" ({' '.join(problems)})" if problems else ""))
    carrier = owned[number].get("carrier")
    if carrier == "signalwire":
        from app.services import signalwire
        try:
            await signalwire.allow_number(number)
        except signalwire.SignalWireError as exc:
            raise TelephonyError(str(exc)) from exc
    row = await _claim_row(db, org_id, number)
    row.provider_sid, row.source, row.label = owned[number]["sid"], "imported", label.strip()[:100]
    row.carrier = carrier if carrier in ("bandwidth", "signalwire", "plivo") else None
    row.provider_check_account = settings.plivo_auth_id if row.carrier == "plivo" else None
    await db.flush()
    await _make_default_if_first(db, row)
    from app.services.number_registration import enqueue_number
    await enqueue_number(db, row)
    await db.commit()
    if row.carrier == "bandwidth":
        from app.services import bandwidth

        await bandwidth.ensure_bridge_trunk([number])
    elif row.carrier == "plivo":
        await _livekit_numbers(add=[number], trunk_id=settings.livekit_sip_plivo_trunk_id)
        from app.services.caller_reputation import register_soon
        register_soon(row.id)
    elif row.carrier != "signalwire":
        await _livekit_numbers(add=[number])
        await _inbound_ready(number)
    log.info("phone_number_imported", org_id=str(org_id), number=number)
    return row


async def add_plivo_number(db: AsyncSession, org_id: uuid.UUID, number: str, label: str = "") -> PhoneNumber:
    """Assign a number bought in the Plivo account; its calls go out through the Plivo trunk."""
    if not settings.livekit_sip_plivo_trunk_id:
        raise ValueError("Plivo calling isn't set up on the server (LIVEKIT_SIP_PLIVO_TRUNK_ID).")
    number = normalize(number)
    row = await _claim_row(db, org_id, number)
    row.provider_sid, row.source, row.label, row.carrier = None, "imported", label.strip()[:100], "plivo"
    row.provider_check_account = settings.plivo_auth_id
    await db.flush()
    await _make_default_if_first(db, row)
    await db.commit()
    await _livekit_numbers(add=[number], trunk_id=settings.livekit_sip_plivo_trunk_id)
    log.info("phone_number_plivo_added", org_id=str(org_id), number=number)
    return row


async def release(db: AsyncSession, row: PhoneNumber, *, return_to_twilio: bool, sync_media: bool = True) -> None:
    """Remove a number from its account; purchased numbers can also be released back to Twilio."""
    if row.status != "active":
        return
    if return_to_twilio and row.source == "purchased" and row.provider_sid:
        if row.carrier == "signalwire":
            from app.services import signalwire
            try:
                await signalwire.release(row.provider_sid)
            except signalwire.SignalWireError as exc:
                raise TelephonyError(str(exc)) from exc
        elif row.carrier == "plivo":
            from app.services import plivo
            try:
                await plivo.release(row.provider_sid)
            except plivo.PlivoError as exc:
                raise TelephonyError(str(exc)) from exc
        else:
            await _release_twilio(row.provider_sid)
    from app.services.number_registration import retire_number
    await retire_number(db, row)
    was_default = bool(row.is_default)
    row.status, row.released_at, row.is_default = "released", datetime.now(timezone.utc), None
    await db.execute(update(Agent).where(Agent.org_id == row.org_id, Agent.caller_number == row.number)
                     .values(caller_number=None))
    await db.flush()
    if was_default:
        rest = await active_numbers(db, row.org_id)
        if rest:
            rest[0].is_default = True
    await db.commit()
    if sync_media and row.carrier not in ("signalwire", "bandwidth"):
        await _livekit_numbers(remove=[row.number],
                               trunk_id=settings.livekit_sip_plivo_trunk_id if row.carrier == "plivo" else None)
    log.info("phone_number_released", org_id=str(row.org_id), number=row.number, returned=return_to_twilio)


async def set_default(db: AsyncSession, row: PhoneNumber) -> None:
    await db.execute(update(PhoneNumber).where(PhoneNumber.org_id == row.org_id).values(is_default=None))
    row.is_default = True
    await db.commit()


async def caller_id_for(db: AsyncSession, org_id: uuid.UUID, agent: Agent | None) -> str:
    """The number a call goes out from: the agent's pick, else the account default, else the trunk's."""
    numbers = await active_numbers(db, org_id)
    if agent is not None and agent.caller_number:
        if any(n.number == agent.caller_number for n in await outbound_numbers(db, org_id)):
            return agent.caller_number
        raise TelephonyError("Select an active caller ID on this account.")
    if not numbers:
        from app.services.voice_connection import own_numbers
        own = await own_numbers(db, org_id)
        return own[0].number if own else ""
    default = next((n for n in numbers if n.is_default), numbers[0])
    return default.number


async def campaign_caller_id_for(db, org_id, agent, campaign_id, lead_id=None, target=None):
    """Transactional per-campaign round robin; never rotates across another tenant's numbers."""
    from app.models.campaign import Campaign
    from app.models.call_log import CallLog
    if not campaign_id:
        return await caller_id_for(db, org_id, agent)
    campaign = (await db.execute(select(Campaign).where(Campaign.id == campaign_id, Campaign.org_id == org_id)
                               .with_for_update().execution_options(populate_existing=True))).scalar_one_or_none()
    if campaign is None:
        raise TelephonyError("The campaign is not on this account.")
    if not campaign.number_rotation_enabled:
        return await caller_id_for(db, org_id, agent)
    pool = list(campaign.caller_number_pool or [])
    owned = {number.number for number in await outbound_numbers(db, org_id)}
    if len(pool) < 2 or len(set(pool)) != len(pool) or any(number not in owned for number in pool):
        raise TelephonyError("Update the campaign's rotation pool: select at least two distinct active numbers owned by this account.")
    previous = None
    if lead_id:
        previous = (await db.execute(select(CallLog.from_phone).where(
            CallLog.org_id == org_id, CallLog.campaign_id == campaign_id, CallLog.lead_id == lead_id,
            CallLog.call_type == "outbound", CallLog.from_phone.is_not(None),
        ).order_by(CallLog.started_at.desc(), CallLog.id.desc()).limit(1))).scalar_one_or_none()
    policy = campaign.retry_caller_policy or "same"
    if policy not in ("same", "different"):
        raise TelephonyError("Choose a valid campaign retry caller-number policy.")
    if previous and policy == "same":
        if previous not in pool:
            raise TelephonyError("The previous caller number is no longer in this campaign's active pool. Update the retry policy before redialing.")
        from app.services import number_health

        if previous not in number_health.pacing_blocked.get():
            return previous
        previous = None  # that number is mid warm-up rest: redial from the next free one instead of stalling
    # Cursor updates and the eventual call record commit together. Failed preparation rolls both back.
    # Skips numbers over their daily cap, resting for low pickups, or still in their warm-up rest.
    from app.services import number_health

    return await number_health.pick_caller(db, campaign, org_id, pool, previous, target=target)


async def carrier_of(db: AsyncSession, org_id: uuid.UUID, number: str) -> str:
    """The carrier the account's number lives with ("bandwidth", "signalwire" or "plivo"), else "twilio"."""
    if not number:
        return "twilio"
    row = (await db.execute(select(PhoneNumber).where(PhoneNumber.org_id == org_id, PhoneNumber.number == number,
                                                      PhoneNumber.status == "active"))).scalar_one_or_none()
    return row.carrier if row is not None and row.carrier in ("bandwidth", "signalwire", "plivo") else "twilio"


async def move_number(db: AsyncSession, row: PhoneNumber, to_org_id: uuid.UUID) -> PhoneNumber:
    """Move a number to another account (it was assigned to the wrong one). Nothing changes at the carrier: the
    number keeps working, it just belongs to the other account. In the old account it comes out of every campaign
    rotation, campaign, agent caller ID and inbound route; nothing in the new account uses it until it's picked
    there (it becomes that account's default if it's its first number). Caller commits."""
    from app.models.campaign import Campaign

    if row.status != "active":
        raise TelephonyError("That number isn't active.")
    if row.org_id == to_org_id:
        raise TelephonyError("That number is already on this account.")
    if row.stripe_subscription_id:
        raise TelephonyError("This number is billed on the old account's own subscription. Release it there and "
                             "buy or assign a number on the right account instead.")
    old_org = row.org_id
    was_default = bool(row.is_default)
    for c in (await db.execute(select(Campaign).where(Campaign.org_id == old_org))).scalars().all():
        if row.number in (c.caller_number_pool or []):
            c.caller_number_pool = [n for n in c.caller_number_pool if n != row.number]
            c.caller_rotation_cursor = 0
        if c.phone_number_id == row.id:
            c.phone_number_id = None
            if (c.direction or "outbound") == "inbound" and c.status == "running":
                c.status = "paused"  # its number moved away: nothing left to answer
    await db.execute(update(Agent).where(Agent.org_id == old_org, Agent.caller_number == row.number)
                     .values(caller_number=None))
    row.org_id, row.is_default = to_org_id, None
    row.inbound_agent_id = row.inbound_campaign_id = None
    row.pack_refresh_at = row.pack_area_code = None      # a Fresh Number Pack belongs to the old account's plan
    row.rest_until = row.rest_reason = None
    await db.flush()
    if was_default:
        rest = await active_numbers(db, old_org)
        if rest and not any(n.is_default for n in rest):
            rest[0].is_default = True
    await _make_default_if_first(db, row)
    await db.flush()
    log.info("phone_number_moved", number=row.number, from_org=str(old_org), to_org=str(to_org_id))
    return row


def number_to_dict(n: PhoneNumber) -> dict:
    return {
        "id": str(n.id), "number": n.number, "label": n.label, "source": n.source or "assigned",
        "carrier": n.carrier or "twilio",
        "is_default": bool(n.is_default), "status": n.status,
        # Fresh Number Pack numbers are swapped for new ones on this date.
        "pack_refresh_at": n.pack_refresh_at.isoformat() if getattr(n, "pack_refresh_at", None) else None,
        # Fresh number every month: swapped for a new number on this date, before the carrier renews it.
        "auto_refresh": bool(getattr(n, "auto_refresh", None)),
        "auto_refresh_at": n.auto_refresh_at.isoformat() if getattr(n, "auto_refresh_at", None) else None,
        # Plivo numbers: AT&T / T-Mobile spam-label registration progress (None for other carriers).
        "spam_protection": ({"status": getattr(n, "reputation_status", None) or "PENDING",
                             "carriers": getattr(n, "reputation_detail", None) or {}}
                            if n.carrier == "plivo" else None),
        "created_at": n.created_at.isoformat() if n.created_at else None,
    }


async def outbound_numbers(db, org_id):
    from app.services.external_numbers import active
    from app.services.voice_connection import own_numbers
    return [*await active_numbers(db, org_id), *await active(db, org_id), *await own_numbers(db, org_id)]


def local_choices(pool, target):
    """Prefer NANP geography, retaining pool order and ignoring unknown states."""
    import phonenumbers
    from phonenumbers import geocoder
    from app.services.lead_finder import clean_state

    def area(number):
        return number[2:5] if number and number.startswith("+1") and len(number) == 12 else None

    def state(number):
        if not area(number):
            return None
        try:
            parsed = phonenumbers.parse(number)
            description = geocoder.description_for_number(parsed, "en")
            return clean_state(description.split(",")[-1].strip())
        except phonenumbers.NumberParseException:
            return None

    if not area(target):
        return pool
    same = [n for n in pool if area(n) == area(target)]
    if same:
        return same
    region = state(target)
    return [n for n in pool if region and state(n) == region] or pool
