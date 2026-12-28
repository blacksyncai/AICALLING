"""Bring your own carrier.

An account connects its own SIP trunk (a Twilio account, or any provider's host and credentials) and its calls
leave over that trunk with one of its own numbers as the caller ID, instead of BlackSync's Twilio trunk. LiveKit
still carries the audio; the account's carrier terminates the public phone call.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import structlog
from sqlalchemy import select

from app.config import settings
from app.models.voice import VoiceConnection
from app.services import secret_store

log = structlog.get_logger(__name__)

PROVIDERS = ("twilio", "sip")
TWILIO_API = "https://api.twilio.com/2010-04-01"
TWILIO_TRUNKS = "https://voice.twilio.com/v1/Trunks"
_HOST = re.compile(r"^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$", re.I)


class VoiceError(Exception):
    pass


async def get(db, org_id) -> VoiceConnection | None:
    return await db.scalar(select(VoiceConnection).filter_by(org_id=org_id))


def ready() -> bool:
    return bool(settings.livekit_ready and secret_store.available())


def numbers_of(conn) -> list[str]:
    return [str(n) for n in (conn.numbers or []) if n]


async def dial_trunk(db, org_id, from_number) -> str:
    """The account's own trunk when this caller ID is one of its own numbers, else "" for BlackSync's."""
    if not from_number or not ready():
        return ""
    conn = await get(db, org_id)
    if not conn or not conn.trunk_id or from_number not in numbers_of(conn):
        return ""
    return conn.trunk_id


async def own_numbers(db, org_id) -> list:
    """The account's own numbers, as caller IDs it can pick anywhere a phone number is chosen."""
    if not ready():
        return []
    conn = await get(db, org_id)
    return [SimpleNamespace(number=n) for n in numbers_of(conn)] if conn and conn.trunk_id else []


async def phone_fee_waived(db, org_id) -> bool:
    """Calls on the account's own carrier are not a BlackSync phone line, so no per-minute line fee."""
    conn = await get(db, org_id)
    return bool(conn and conn.trunk_id)


def _host(value: str) -> str:
    host = (value or "").strip().lower()
    for prefix in ("sip:", "sips:", "https://", "http://"):
        if host.startswith(prefix):
            host = host[len(prefix):]
    host = host.split("/")[0].split(";")[0]
    if ":" in host and host.count(":") == 1:
        host = host.split(":")[0]
    if not host or len(host) > 255 or not _HOST.match(host):
        raise VoiceError("Enter the SIP address your carrier gave you, e.g. acme.pstn.twilio.com.")
    return host


async def _twilio_json(url: str, sid: str, token: str, params: dict | None = None) -> dict:
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.get(url, auth=(sid, token), params=params or {})
    except httpx.HTTPError as exc:
        raise VoiceError("We couldn't reach Twilio. Try again in a moment.") from exc
    if resp.status_code in (401, 403):
        raise VoiceError("Twilio rejected these credentials — check the Account SID and Auth Token.")
    if resp.status_code >= 400:
        raise VoiceError("Twilio answered with an error. Try again in a moment.")
    return resp.json()


async def twilio_label(sid: str, token: str) -> str:
    data = await _twilio_json(f"{TWILIO_API}/Accounts/{sid}.json", sid, token)
    return str(data.get("friendly_name") or "Twilio account").strip()[:255]


async def twilio_numbers(sid: str, token: str) -> list[str]:
    from app.services.outbound_call import validate_e164

    data = await _twilio_json(f"{TWILIO_API}/Accounts/{sid}/IncomingPhoneNumbers.json", sid, token,
                              {"PageSize": 1000})
    out = set()
    for row in data.get("incoming_phone_numbers") or []:
        try:
            out.add(validate_e164(row.get("phone_number") or ""))
        except ValueError:
            continue
    return sorted(out)


async def twilio_address(sid: str, token: str) -> str:
    """The termination address of the account's Elastic SIP trunk."""
    data = await _twilio_json(TWILIO_TRUNKS, sid, token, {"PageSize": 50})
    domain = next((t.get("domain_name") for t in data.get("trunks") or [] if t.get("domain_name")), None)
    if not domain:
        raise VoiceError("Create an Elastic SIP trunk in your Twilio account first, then connect again.")
    return _host(f"{domain}.pstn.twilio.com")


def _transport(provider: str):
    from livekit import api

    return api.SIP_TRANSPORT_TLS if provider == "twilio" else api.SIP_TRANSPORT_AUTO


async def write_trunk(conn: VoiceConnection, password: str) -> str:
    """Create or replace the LiveKit outbound trunk this account dials through."""
    from livekit import api

    from app.services.outbound_call import _lk

    lk = _lk()
    info = api.SIPOutboundTrunkInfo(
        name=f"byoc-{conn.org_id}"[:64], address=conn.address, numbers=numbers_of(conn),
        auth_username=conn.auth_username or "", auth_password=password or "",
        transport=_transport(conn.provider),
    )
    try:
        if conn.trunk_id:
            await lk.sip.update_outbound_trunk(conn.trunk_id, info)
            return conn.trunk_id
        created = await lk.sip.create_outbound_trunk(api.CreateSIPOutboundTrunkRequest(trunk=info))
        return created.sip_trunk_id
    except Exception as exc:
        log.warning("voice_trunk_failed", org_id=str(conn.org_id), error=str(exc)[:200])
        raise VoiceError("We couldn't set up your calling trunk just now. Try again in a moment.") from exc
    finally:
        await lk.aclose()


async def connect(db, org, body, user_id=None) -> VoiceConnection:
    """Save the account's own carrier and point its trunk at it. Credentials are checked first."""
    from app.services.outbound_call import validate_e164

    provider = (body.provider or "").strip().lower()
    if provider not in PROVIDERS:
        raise VoiceError("Pick Twilio or another SIP provider.")
    conn = await get(db, org.id)
    secret = (body.secret or "").strip()
    if not secret and conn is not None and conn.provider == provider:
        secret = secret_store.decrypt_value(conn.secret_enc) if conn.secret_enc else ""
    sid = (body.account_sid or "").strip()
    if not sid and conn is not None and conn.provider == "twilio":
        sid = conn.account_sid
    address = (body.address or "").strip()
    auth_username = (body.auth_username or "").strip()[:128]
    label = ""
    if provider == "twilio":
        if not sid or not secret:
            raise VoiceError("Enter your Twilio Account SID and Auth Token.")
        label = await twilio_label(sid, secret)
        if not address:
            address = await twilio_address(sid, secret)
    elif not address:
        raise VoiceError("Enter the SIP address your carrier gave you.")
    numbers = []
    for raw in body.numbers or []:
        try:
            number = validate_e164(raw)
        except ValueError as exc:
            raise VoiceError(f"{raw!r} is not a valid phone number, e.g. +14155550123.") from exc
        if number not in numbers:
            numbers.append(number)
    address = _host(address)
    candidate = conn or VoiceConnection(org_id=org.id, provider=provider)
    previous = (candidate.provider, candidate.account_sid, candidate.address, candidate.auth_username,
                numbers_of(candidate))
    candidate.provider, candidate.account_sid, candidate.address = provider, sid, address
    candidate.auth_username, candidate.numbers = auth_username, numbers
    try:
        candidate.trunk_id = await write_trunk(candidate, secret)
    except VoiceError:
        candidate.provider, candidate.account_sid, candidate.address = previous[0], previous[1], previous[2]
        candidate.auth_username, candidate.numbers = previous[3], previous[4]
        raise
    candidate.secret_enc = secret_store.encrypt_value(secret)
    candidate.account_label, candidate.last_error = label, None
    candidate.verified_at = datetime.now(timezone.utc)
    if conn is None:
        db.add(candidate)
    await db.commit()
    return candidate


async def set_numbers(db, org_id, numbers: list[str]) -> VoiceConnection:
    from app.services.outbound_call import validate_e164

    conn = await get(db, org_id)
    if conn is None:
        raise VoiceError("Connect your carrier first.")
    clean = []
    for raw in numbers:
        try:
            number = validate_e164(raw)
        except ValueError as exc:
            raise VoiceError(f"{raw!r} is not a valid phone number, e.g. +14155550123.") from exc
        if number not in clean:
            clean.append(number)
    conn.numbers = clean
    conn.trunk_id = await write_trunk(conn, secret_store.decrypt_value(conn.secret_enc) if conn.secret_enc else "")
    await db.commit()
    return conn


async def disconnect(db, org) -> None:
    """Stop using the account's own carrier: remove the trunk, keep nothing of the credentials."""
    from livekit import api

    from app.services.outbound_call import _lk

    conn = await get(db, org.id)
    if conn is None:
        return
    if conn.trunk_id and settings.livekit_ready:
        lk = _lk()
        try:
            await lk.sip.delete_trunk(api.DeleteSIPTrunkRequest(sip_trunk_id=conn.trunk_id))
        except Exception as exc:  # the trunk may already be gone; the row must still be removed
            log.warning("voice_trunk_delete_failed", org_id=str(org.id), error=str(exc)[:200])
        finally:
            await lk.aclose()
    await db.delete(conn)
    await db.commit()


def to_dict(conn: VoiceConnection | None) -> dict:
    if conn is None:
        return {"connected": False, "provider": "", "numbers": []}
    sid = conn.account_sid or ""
    return {
        "connected": True,
        "provider": conn.provider,
        "account_sid": f"{sid[:6]}…{sid[-4:]}" if sid else "",
        "address": conn.address,
        "auth_username": conn.auth_username,
        "numbers": numbers_of(conn),
        "account_label": conn.account_label,
        "last_error": conn.last_error,
        "verified_at": conn.verified_at.isoformat() if conn.verified_at else None,
    }
