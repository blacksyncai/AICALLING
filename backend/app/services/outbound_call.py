"""
CallService — starts LiveKit-backed calls for configurable agents.

Three entry points share one flow:
  • web call    — browser test call: room + agent dispatch + a join token for the browser
  • phone call  — LiveKit SIP outbound through the configured trunk
  • campaign    — phone call for a campaign lead (uses the campaign's agent)

Call flow (phone):
1. Create the LiveKit room carrying call metadata (read by the agent worker).
2. Explicitly dispatch the agent worker (agent_name=closer) to that room —
   agent_name workers do NOT auto-join rooms.
3. `create_sip_participant` dials the number via the outbound trunk. The worker
   waits for sip.callStatus="active" before speaking so the opener isn't lost.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from datetime import datetime, timedelta, timezone

import structlog
from livekit import api
from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.runtime import agent_to_runtime, lead_variables
from app.services.public_errors import public_summary
from app.config import settings
from app.models.account import Organization
from app.models.agent import Agent
from app.models.call_log import CallLog
from app.models.campaign import Campaign
from app.models.lead import Lead
from app.services.accounts import charge_call, emit_event, ensure_can_call

log = structlog.get_logger(__name__)

# Keep room metadata comfortably small; big knowledge bases are fetched by the worker.
_MAX_INLINE_METADATA = 48_000


class CallSetupError(RuntimeError):
    """Raised when a call can't be placed because something isn't configured."""


class DoNotCallBlocked(CallSetupError):
    """The number is do-not-call. A one-off manual call can still go out when the business overrides it."""


class CampaignScheduleClosed(CallSetupError):
    """Campaign-linked calls must obey the saved campaign timezone and window."""


class CallersResting(CallSetupError):
    """Every number in the campaign's rotation is capped or resting right now; try again at `retry_at`."""

    def __init__(self, message: str, retry_at):
        super().__init__(message)
        self.retry_at = retry_at


class LeadBusy(CallSetupError):
    """The contact is already being dialed or is on a call — never ring someone twice at once."""


async def _check_campaign_schedule(db, campaign_id):
    if not campaign_id:
        return
    # Lazy import avoids the router/service import cycle. The same rules are used by the queue and API.
    from app.routers.campaigns import calling_rules, within_calling_hours
    campaign = await db.get(Campaign, campaign_id)
    if not campaign:
        raise CampaignScheduleClosed("This campaign no longer exists; the call was not placed.")
    await db.refresh(campaign, ["timezone", "call_window_start", "call_window_end", "call_days"])
    if not within_calling_hours(campaign, datetime.now(timezone.utc)):
        raise CampaignScheduleClosed(f"This campaign is outside its calling hours in {calling_rules(campaign)['timezone']}. The call was not placed.")


# Contacts being dialed right now in this process (one API process runs every dialer).
_IN_DIAL: set = set()


def _lk() -> api.LiveKitAPI:
    if not settings.livekit_ready:
        raise CallSetupError("LiveKit is not configured (LIVEKIT_URL / LIVEKIT_API_KEY / LIVEKIT_API_SECRET).")
    return api.LiveKitAPI(
        url=settings.livekit_http_url,
        api_key=settings.livekit_api_key,
        api_secret=settings.livekit_api_secret,
    )


def validate_e164(phone: str) -> str:
    """Normalize to E.164: strips formatting, and assumes US/Canada (+1) for bare 10-digit numbers."""
    raw = (phone or "").strip()
    has_plus = raw.startswith("+") or raw.startswith("00")
    digits = "".join(ch for ch in raw if ch.isdigit())
    if raw.startswith("00"):
        digits = digits[2:]
    if not has_plus:
        if len(digits) == 10:
            digits = "1" + digits
        elif not (len(digits) == 11 and digits.startswith("1")):
            digits = ""
    if not (10 <= len(digits) <= 15) or set(digits) == {"0"} or digits.startswith("0"):
        raise ValueError(f"{phone!r} is not a valid E.164 phone number (e.g. +14155550123).")
    if has_plus and len(digits) == 10 and _us_number_missing_1(digits):
        digits = "1" + digits  # "+4157075948": a US number typed with + but no 1 (would dial Switzerland)
    return "+" + digits


def _us_number_missing_1(digits: str) -> bool:
    """True when +<digits> isn't a real number anywhere but +1<digits> is a valid US/Canada number."""
    import phonenumbers

    try:
        as_typed = phonenumbers.parse("+" + digits)
        as_us = phonenumbers.parse("+1" + digits)
    except phonenumbers.NumberParseException:
        return False
    return not phonenumbers.is_valid_number(as_typed) and phonenumbers.is_valid_number(as_us)


def _build_metadata(call_log: CallLog, agent: Agent | None, variables: dict, call_type: str,
                    lead: Lead | None, max_seconds: int | None = None, pronunciations: list | None = None,
                    text_tools: list | None = None, fact_card: dict | None = None,
                    redact_sensitive: bool = True) -> str:
    meta: dict = {
        "call_log_id": str(call_log.id),
        "call_type": call_type,
        "lead_id": str(lead.id) if lead else "",
        "variables": variables,
        "phone_number": variables.get("phone", "") or (lead.phone if lead else ""),
        # Legacy fields read by the original Paul agent.
        "name": (lead.name if lead else variables.get("name", "")) or "there",
        "company": (lead.company if lead else variables.get("company", "")) or "",
        "phone": (lead.phone if lead else variables.get("phone", "")) or "",
        "role": (lead.role if lead else "") or "",
        "email": (lead.email if lead else "") or "",
    }
    if agent is not None:
        meta["agent_id"] = str(agent.id)
        from app.agent.runtime import with_pronunciations
        meta["agent"] = with_pronunciations(agent_to_runtime(agent), pronunciations)
        if text_tools:
            meta["agent"]["text_tools"] = text_tools
        if fact_card:
            meta["agent"]["fact_card"] = fact_card
        meta["agent"]["redact_sensitive"] = redact_sensitive
        variants = [v for v in (agent.opener_variants or []) if isinstance(v, str) and v.strip()]
        if variants and call_type == "outbound" and (agent.first_message or "").strip():
            # Opener A/B test: this call opens with one line picked at random; the call remembers which.
            import random

            pick = random.randrange(len(variants) + 1)
            call_log.opener_variant = pick
            meta["agent"]["first_message"] = ([agent.first_message] + variants)[pick]
            meta["agent"]["opener_variant"] = pick
        if max_seconds:
            meta["agent"]["max_duration_seconds"] = min(meta["agent"].get("max_duration_seconds") or 600, max_seconds)
    raw = json.dumps(meta)
    if len(raw) > _MAX_INLINE_METADATA and agent is not None:
        meta["agent"]["knowledge_base"] = ""
        meta["fetch_config"] = True
        raw = json.dumps(meta)
    return raw


def outbound_trunk(carrier: str) -> str:
    """The LiveKit outbound trunk that dials out through this carrier ("" for Bandwidth, which bridges in)."""
    if carrier == "bandwidth":
        return ""
    return {"signalwire": settings.signalwire_sip_outbound_trunk_id,
            "plivo": settings.livekit_sip_plivo_trunk_id}.get(carrier, settings.livekit_sip_outbound_trunk_id)


_BACKGROUND: set = set()

# SIP codes that mean "nobody picked up" rather than a setup problem.
_NO_ANSWER_CODES = {408, 480, 486, 487, 600, 603}

_SIP_HINTS = {
    401: "the phone carrier refused the call. If this keeps happening, message us in the chat",
    403: "the phone carrier refused the call. If this keeps happening, message us in the chat",
    404: "the number was not found",
    484: "the number looks incomplete",
}


# SIP answers meaning the dialed number itself doesn't exist (not a trunk or network problem).
_DEAD_NUMBER_CODES = {404, 410, 484, 604}
# The carrier is over capacity (Plivo answers 403 on a concurrency breach, 503 when overloaded): not this contact's
# fault, so the contact keeps its try, and every dialer in this process backs off before placing more calls.
_CAPACITY_CODES = {429, 503}
_BACKOFF = {"until": 0.0, "step": 0.0}


def carrier_backoff_seconds() -> float:
    """Seconds left before dialers may place calls again after the carrier said it was over capacity."""
    return max(0.0, _BACKOFF["until"] - time.monotonic())


def _carrier_over_capacity(code: int, trunk_id: str | None) -> bool:
    if code in _CAPACITY_CODES:
        return True
    plivo = settings.livekit_sip_plivo_trunk_id
    return code == 403 and bool(plivo) and trunk_id == plivo


def _back_off() -> float:
    """Start or lengthen the backoff: 5 s, doubling to 60 s while the carrier keeps refusing.

    Short on purpose: Plivo refuses calls started in the same second (calls-per-second limit), and a long backoff
    made every campaign wake together and collide again (Dec 9: one call per 5 minutes platform-wide)."""
    now = time.monotonic()
    step = 5.0 if now > _BACKOFF["until"] + 60 else min(60.0, max(5.0, _BACKOFF["step"] * 2))
    _BACKOFF.update(until=now + step, step=step)
    return step


def _calm_down() -> None:
    if time.monotonic() > _BACKOFF["until"] + 60:
        _BACKOFF["step"] = 0.0


# Dial starts are spaced across the whole process so campaigns never start calls in the same second.
DIAL_SPACING_SECONDS = 1.5
_DIAL_GATE = {"lock": None, "last": 0.0}


async def _space_dial() -> None:
    if _DIAL_GATE["lock"] is None:
        _DIAL_GATE["lock"] = asyncio.Lock()
    async with _DIAL_GATE["lock"]:
        wait = _DIAL_GATE["last"] + DIAL_SPACING_SECONDS - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        _DIAL_GATE["last"] = time.monotonic()


# A number the carrier refuses this many times in a row is not a capacity problem: Plivo answers 403 for a blocked
# destination too. After that the refusal counts as a normal failed try, so the contact isn't redialed every minute.
CARRIER_REFUSALS_BEFORE_FAILING = 3
_REFUSAL_RETRY_MINUTES = (1, 5, 15)


async def _give_back_try(lead_id: uuid.UUID | None, number: str | None) -> bool:
    """A dial the carrier refused for capacity: undo the try it used and dial the contact again soon.

    Returns False (try not given back) once this number has been refused CARRIER_REFUSALS_BEFORE_FAILING times
    in a row: then it's the number, not capacity (Dec 10: two contacts redialed ~50 times each)."""
    if not lead_id:
        return False
    from app.database import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        lead = await db.get(Lead, lead_id)
        if lead is None:
            return False
        rows = [dict(p) for p in (lead.phones or []) if isinstance(p, dict)]
        hit = [p for p in rows if number and p.get("number") and p["number"] in number]
        refusals = max([(p.get("carrier_refusals") or 0) for p in hit] or [0]) + 1
        for p in hit:
            p["carrier_refusals"] = refusals
        if refusals >= CARRIER_REFUSALS_BEFORE_FAILING:
            for p in hit:
                p["carrier_refusals"] = 0  # the next round starts fresh
            if rows:
                lead.phones = rows
            await db.commit()
            return False
        # Only a dial that started a pass used up one of the contact's tries (campaigns._record_attempt): with
        # "Try other numbers" the later dials in a pass don't, and giving one back anyway left refused contacts
        # stuck at 0 tries, redialed forever (Dec 11, Maxwell: David Thompson, 6 refusals, 0 tries).
        from app.services.lead_phones import SKIP
        others = [p for p in rows if all(p is not h for h in hit) and p.get("status") not in SKIP]
        started_pass = any((p.get("round") or 0) == 1 for p in hit) and not any((p.get("round") or 0) for p in others)
        if started_pass:
            lead.attempts = max(0, (lead.attempts or 0) - 1)
        if not lead.attempts and lead.status == "failed":
            lead.status = "new"  # its first dial never really happened
        for p in hit:
            p["round"] = max(0, (p.get("round") or 0) - 1)
            p["attempts"] = max(0, (p.get("attempts") or 0) - 1)
        if rows:
            lead.phones = rows
        minutes = _REFUSAL_RETRY_MINUTES[min(refusals, len(_REFUSAL_RETRY_MINUTES)) - 1]
        lead.next_attempt_at = datetime.now(timezone.utc) + timedelta(minutes=minutes)
        await db.commit()
    return True


async def _drop_refused_call(call_id: uuid.UUID) -> None:
    """The carrier refused the dial before it rang: no call happened, so it leaves no row in the call log."""
    from app.database import AsyncSessionLocal
    from sqlalchemy import delete

    async with AsyncSessionLocal() as db:
        await db.execute(delete(CallLog).where(CallLog.id == call_id))
        await db.commit()


async def _mark_call_failed(call_id: uuid.UUID, lead_id: uuid.UUID | None, outcome: str, reason: str,
                            number: str | None = None, sip_code: int | None = None, detail: str | None = None) -> None:
    from app.database import AsyncSessionLocal

    now = datetime.now(timezone.utc)
    if lead_id and number and sip_code in _DEAD_NUMBER_CODES:
        # "Number not found": it's dead. Rule it out so no campaign redials it (it used to take two strikes,
        # which redialed every invalid number 10 minutes later).
        from app.services import lead_phones

        async with AsyncSessionLocal() as db:
            lead = await db.get(Lead, lead_id)
            if lead is not None:
                rows = lead_phones.numbers(lead)
                for p in rows:
                    if p["number"] in (number, lead_phones.normalize_phone(str(number).replace("sip:", "").split("@")[0])):
                        p["not_found"] = (p.get("not_found") or 0) + 1
                        if p.get("status") not in ("reached",):
                            p["status"] = "disconnected"
                            log.info("number_ruled_out", lead_id=str(lead_id), code=sip_code)
                lead.phones = rows
                await db.commit()
    async with AsyncSessionLocal() as db:
        await db.execute(update(CallLog).where(CallLog.id == call_id).values(
            status="no_answer" if outcome == "no_answer" else "failed",
            outcome=outcome, summary=reason, duration_seconds=0, ended_at=now,
            # The carrier's own reason, for admins (Call review); the customer sees `reason`.
            **({"extracted_data": {"_dial_error": str(detail)[:300]}} if detail else {}),
        ))
        await db.execute(update(CallLog).where(CallLog.id == call_id,
                                               CallLog.recording_status == "worker_pending")
                         .values(recording_key=None, recording_status="worker_failed"))
        if lead_id:
            await db.execute(update(Lead).where(Lead.id == lead_id).values(status=outcome, updated_at=now))
        await db.commit()
    await emit_call_events(call_id)


async def _start_recording(call_id: uuid.UUID, room_name: str, key: str) -> None:
    from app.database import AsyncSessionLocal
    from app.services import recordings

    try:
        egress_id = await recordings.start(room_name, key)
    except Exception as exc:  # a recording problem must never drop the call
        log.error("recording_start_failed", room=room_name, error=str(exc))
        return
    async with AsyncSessionLocal() as db:
        await db.execute(update(CallLog).where(CallLog.id == call_id)
                         .values(recording_key=key, egress_id=egress_id))
        await db.commit()


async def _dial_and_watch(req, call_id: uuid.UUID, lead_id: uuid.UUID | None, room_name: str,
                          recording_key: str | None = None) -> None:
    lk = _lk()
    try:
        await _space_dial()
        resp = await lk.sip.create_sip_participant(req, timeout=60)
        _calm_down()
        log.info("livekit_sip_answered", room=room_name, to=req.sip_call_to, from_number=req.sip_number,
                 sip_call_id=getattr(resp, "sip_call_id", ""))
        from app.database import AsyncSessionLocal
        async with AsyncSessionLocal() as db:
            await db.execute(update(CallLog).where(CallLog.id == call_id, CallLog.answered_at.is_(None))
                             .values(answered_at=datetime.now(timezone.utc), status="connected"))
            await db.commit()
        if recording_key:
            await _start_recording(call_id, room_name, recording_key)
    except api.SipCallError as exc:
        code = exc.sip_status_code or 0
        status = exc.metadata.get("sip_status", "") if exc.metadata else ""
        outcome = "no_answer" if code in _NO_ANSWER_CODES else "failed"
        hint = _SIP_HINTS.get(code, "")
        refused = _carrier_over_capacity(code, getattr(req, "sip_trunk_id", None))
        log.error("livekit_sip_failed", room=room_name, to=req.sip_call_to, trunk=req.sip_trunk_id,
                  sip_code=code, sip_status=status, error=str(exc),
                  metadata=dict(exc.metadata) if exc.metadata else {})
        if refused:
            wait = _back_off()
            log.warning("carrier_over_capacity", sip_code=code, backoff_s=wait, trunk=req.sip_trunk_id)
            if await _give_back_try(lead_id, req.sip_call_to):
                await _drop_refused_call(call_id)
                try:
                    await lk.room.delete_room(api.DeleteRoomRequest(room=room_name))
                except Exception:
                    pass
                return
            hint = "the phone carrier refused this number"
        reason = (f"Not answered ({code} {status})." if outcome == "no_answer"
                  else "Call failed" + (f" — {hint}." if hint else f" ({code} {status})."))
        await _mark_call_failed(call_id, lead_id, outcome, reason, number=req.sip_call_to, sip_code=code)
        try:
            await lk.room.delete_room(api.DeleteRoomRequest(room=room_name))
        except Exception:
            pass
    except Exception as exc:
        if "timed out" in str(exc).lower():
            # Rang out (ringing_timeout) — nobody picked up. That's a no-answer, not a failure.
            log.info("livekit_sip_no_answer", room=room_name, to=req.sip_call_to, error=str(exc)[:120])
            await _mark_call_failed(call_id, lead_id, "no_answer", "Not answered.")
        else:
            log.exception("livekit_sip_error", room=room_name, to=req.sip_call_to, trunk=req.sip_trunk_id,
                          error=str(exc), error_type=exc.__class__.__name__)
            await _mark_call_failed(call_id, lead_id, "failed", "Call failed — the call couldn't be connected.")
        try:
            await lk.room.delete_room(api.DeleteRoomRequest(room=room_name))
        except Exception:
            pass
    finally:
        await lk.aclose()


class CallService:

    async def _create_room_and_dispatch(self, lk: api.LiveKitAPI, room_name: str, metadata: str) -> None:
        await lk.room.create_room(api.CreateRoomRequest(
            name=room_name, metadata=metadata, empty_timeout=120, max_participants=5,
        ))
        agent_name = settings.livekit_agent_name or "closer"
        dispatch = await lk.agent_dispatch.create_dispatch(api.CreateAgentDispatchRequest(
            agent_name=agent_name, room=room_name, metadata=metadata,
        ))
        log.info("agent_dispatched", room=room_name, agent_name=agent_name,
                 dispatch_id=getattr(dispatch, "id", ""))

    async def start_web_call(self, agent: Agent, db: AsyncSession, variables: dict | None = None,
                             record: bool = False) -> dict:
        """Browser voice test: returns {url, token, room, call_id, recording} for livekit-client.

        record=True: the voice worker records the conversation itself (both sides, mixed after the call) and
        uploads it to the recordings bucket — no LiveKit egress involved."""
        if not settings.voice_ready:
            raise CallSetupError(
                "Voice isn't configured. Set LIVEKIT_URL/API_KEY/API_SECRET, OPENAI_API_KEY, "
                "DEEPGRAM_API_KEY and CARTESIA_API_KEY on the backend, and run the agent worker."
            )
        room_name = f"web-{agent.id.hex[:8]}-{int(time.time())}"
        call_log = CallLog(
            id=uuid.uuid4(), org_id=agent.org_id, agent_id=agent.id, call_type="web", livekit_room_name=room_name,
            status="connected", started_at=datetime.now(timezone.utc),
        )
        db.add(call_log)
        await db.flush()
        variables = {"name": "there", **(variables or {})}
        from app.agent.runtime import account_pronunciations, account_redacts
        from app.services.fact_card import card_for
        metadata = _build_metadata(call_log, agent, variables, "web", None,
                                   pronunciations=await account_pronunciations(db, agent.org_id if agent else None),
                                   fact_card=await card_for(db, agent),
                                   redact_sensitive=await account_redacts(db, agent.org_id if agent else None))
        if record and settings.recordings_ready:
            from app.services import recordings

            call_log.recording_key = recordings.key_for(agent.org_id, call_log.id)
            metadata = json.dumps({**json.loads(metadata), "record_key": call_log.recording_key})
        await db.commit()

        lk = _lk()
        try:
            await self._create_room_and_dispatch(lk, room_name, metadata)
        except Exception:
            call_log.status, call_log.outcome = "failed", "failed"
            call_log.ended_at = datetime.now(timezone.utc)
            await db.commit()
            raise
        finally:
            await lk.aclose()

        identity = f"web-user-{uuid.uuid4().hex[:6]}"
        token = (
            api.AccessToken(settings.livekit_api_key, settings.livekit_api_secret)
            .with_identity(identity)
            .with_name("Tester")
            .with_grants(api.VideoGrants(room_join=True, room=room_name))
            .with_ttl(timedelta(hours=1))
            .to_jwt()
        )
        return {"url": settings.livekit_url, "token": token, "room": room_name, "call_id": str(call_log.id),
                "recording": bool(call_log.recording_key)}

    async def dispatch_call(self, lead: Lead | None, db: AsyncSession, *, agent: Agent | None = None,
                            to_phone: str | None = None, campaign_id: uuid.UUID | None = None,
                            from_number: str | None = None, variables: dict | None = None,
                            dnc_override: dict | None = None) -> CallLog:
        """Dial a phone number with the given agent — refusing a contact that's already being called.

        variables: extra {{template}} values for a call with no contact (e.g. a Track Desk load's details).
        dnc_override: {user_id, email} when a person on the account chose to call a do-not-call number anyway
        (a one-off manual call; recorded on the call as the business's decision).
        """
        if lead is None:
            return await self._dispatch(lead, db, agent=agent, to_phone=to_phone, campaign_id=campaign_id,
                                        from_number=from_number, variables=variables, dnc_override=dnc_override)
        recent = datetime.now(timezone.utc) - timedelta(minutes=20)
        last = lead.last_called_at
        if last is not None and last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        if lead.id in _IN_DIAL or (lead.status == "calling" and last is not None and last >= recent):
            raise LeadBusy("This contact is already on a call.")
        _IN_DIAL.add(lead.id)
        try:
            return await self._dispatch(lead, db, agent=agent, to_phone=to_phone, campaign_id=campaign_id,
                                        from_number=from_number, variables=variables)
        finally:
            _IN_DIAL.discard(lead.id)

    async def _dispatch(self, lead: Lead | None, db: AsyncSession, *, agent: Agent | None = None,
                        to_phone: str | None = None, campaign_id: uuid.UUID | None = None,
                        from_number: str | None = None, variables: dict | None = None,
                        dnc_override: dict | None = None) -> CallLog:
        """Dial a phone number via LiveKit SIP outbound with the given agent."""
        from app.services import voice_connection

        account = agent.org_id if agent is not None else (lead.org_id if lead is not None else None)
        own_carrier = bool(account and await voice_connection.get(db, account))
        if not own_carrier and not (settings.livekit_sip_outbound_trunk_id or settings.signalwire_sip_outbound_trunk_id):
            raise CallSetupError(
                "Phone calling isn't configured — set LIVEKIT_SIP_OUTBOUND_TRUNK_ID "
                "(a LiveKit outbound SIP trunk, e.g. via Twilio Elastic SIP)."
            )
        if lead is not None and agent is not None and lead.org_id != agent.org_id:
            raise CallSetupError("Contact and agent must belong to the same account.")
        if lead is not None and lead.do_not_call:
            raise CallSetupError("This contact is on the do-not-call list.")
        effective_campaign_id = campaign_id or (lead.campaign_id if lead else None)
        await _check_campaign_schedule(db, effective_campaign_id)
        if lead is not None and lead.crm_refs:
            from app.services.crm.sync import ensure_context
            try:
                await ensure_context(db, lead)  # the agent knows the CRM's notes and history
            except Exception as exc:
                log.info("crm_context_failed", error=str(exc))
        phone = validate_e164(to_phone or (lead.phone if lead else ""))
        from app.services import suppression

        dnc_org = (agent.org_id if agent else None) or (lead.org_id if lead else None)
        dnc_overridden = None
        if dnc_org and await suppression.suppressed(db, dnc_org, [phone]):
            if dnc_override is None or lead is not None or campaign_id:
                if lead is not None:
                    lead.do_not_call = True
                    await db.commit()
                raise DoNotCallBlocked("This number asked not to be called (do-not-call), so it isn't dialed from any campaign.")
            dnc_overridden = {**dnc_override, "number": phone, "at": datetime.now(timezone.utc).isoformat(),
                              "decision": "business"}
            log.warning("dnc_override", org_id=str(dnc_org), number=phone, user_id=dnc_override.get("user_id"))
        campaign_id = campaign_id or (lead.campaign_id if lead else None)

        if agent is None and campaign_id:
            campaign = await db.get(Campaign, campaign_id)
            if campaign and campaign.agent_id:
                agent = await db.get(Agent, campaign.agent_id)

        org_id = (agent.org_id if agent else None) or (lead.org_id if lead else None)
        org = await db.get(Organization, org_id) if org_id else None
        if org is None:
            raise CallSetupError("This call isn't attached to an account.")
        await db.refresh(org, ["credits_balance", "status", "unlimited_credits"])
        ensure_can_call(org)  # raises InsufficientCredits
        if agent is not None:
            from app.services.entitlements import check_agent_can_call

            await check_agent_can_call(db, org, agent)  # PlanLimit (an InsufficientCredits) when over the agent limit

        from app.services import recordings, telephony
        from app.services.billing.credits import reserve_for_call

        # Set credits aside and cap the call at what the balance covers.
        requested = (agent.max_duration_seconds if agent else 600) or 600
        max_seconds, rate, reserved = await reserve_for_call(db, org, agent, requested)

        room_name = f"call-{uuid.uuid4()}"
        if from_number:
            # Explicit overrides can use owned lines or fresh, tenant-scoped carrier approvals.
            if not any(n.number == from_number for n in await telephony.outbound_numbers(db, org.id)):
                raise CallSetupError("That number isn't on this account — pick one of your phone numbers.")
        else:
            from app.services import number_health

            try:
                from_number = await telephony.campaign_caller_id_for(db, org.id, agent, campaign_id, lead.id if lead else None, target=phone)
            except telephony.TelephonyError as exc:
                raise CallSetupError(str(exc)) from exc
            except number_health.CallersResting as exc:
                raise CallersResting({"capped": "Every number in this campaign's rotation has reached today's call limit.",
                                      "resting": "Every number in this campaign's rotation is resting (low pickups).",
                                      }.get(exc.reason, "All rotation numbers are pacing."), exc.retry_at) from exc
        call_log = CallLog(
            id=uuid.uuid4(),
            org_id=org.id,
            lead_id=lead.id if lead else None,
            campaign_id=campaign_id,
            agent_id=agent.id if agent else None,
            call_type="outbound",
            to_phone=phone,
            from_phone=from_number or None,
            livekit_room_name=room_name,
            credits_reserved=reserved,
            credit_rate=rate,
            status="initiated",
            started_at=datetime.now(timezone.utc),
        )
        if dnc_overridden:
            # The account placed this call itself, past the do-not-call block: on record as its decision.
            call_log.extracted_data = {**(call_log.extracted_data or {}), "_dnc_override": dnc_overridden}
        carrier = await telephony.carrier_of(db, org.id, from_number)
        from app.services import voice_connection

        own_trunk = await voice_connection.dial_trunk(db, org.id, from_number)
        trunk_id = own_trunk or outbound_trunk(carrier)
        if carrier != "bandwidth" and not trunk_id:
            raise CallSetupError("The selected carrier outbound trunk isn't configured.")
        record = recordings.enabled_for(agent)
        if record and settings.recording_via_twilio and carrier == "twilio" and not own_trunk:
            # The Twilio trunk records the call; it's copied into the bucket after the call ends.
            from app.services import twilio_recordings

            twilio_recordings.mark_pending(call_log)
        db.add(call_log)
        await db.flush()

        variables = {**(lead_variables(lead) if lead else {}), **(variables or {}), "phone": phone}
        if lead and agent and (lead.custom_fields or {}).get("crm_fields"):
            # Fill the script's {{variables}} from the CRM contact (Integrations → Script variables).
            from app.models.crm import CrmConnection
            from app.services.crm import variables as crm_vars

            conns = (await db.execute(select(CrmConnection).where(CrmConnection.org_id == org.id))).scalars().all()
            variables = crm_vars.apply(variables, lead, agent, list(conns))
        from app.agent.runtime import account_pronunciations, account_redacts
        from app.services.fact_card import card_for
        from app.services.texting import tools_for as _text_tools
        metadata = _build_metadata(call_log, agent, variables, "outbound", lead, max_seconds=max_seconds,
                                   pronunciations=await account_pronunciations(db, agent.org_id if agent else None),
                                   text_tools=await _text_tools(db, agent),
                                   fact_card=await card_for(db, agent),
                                   redact_sensitive=await account_redacts(db, agent.org_id if agent else None))
        if record and (carrier in ("signalwire", "plivo") or own_trunk) and settings.recording_via_twilio:
            # Twilio-recording mode: carriers off the Twilio trunk are recorded in our worker instead.
            call_log.recording_key = recordings.key_for(org.id, call_log.id)
            call_log.recording_status = "worker_pending"
            metadata = json.dumps({**json.loads(metadata), "record_key": call_log.recording_key,
                                   "worker_recording": True})

        if trunk_id:
            # How the worker dials a teammate for a warm transfer: same trunk and caller ID as this call.
            metadata = json.dumps({**json.loads(metadata), "dial": {"trunk_id": trunk_id, "from": from_number or ""}})

        # CRM/context, credit checks and metadata preparation can await network work.
        # Re-read the saved rules immediately before committing a real dial.
        await _check_campaign_schedule(db, campaign_id)
        if lead:
            now = datetime.now(timezone.utc)
            await db.execute(update(Lead).where(Lead.id == lead.id)
                             .values(status="calling", last_called_at=now, updated_at=now))
        await db.commit()
        log.info("dispatching_call", lead_id=str(lead.id) if lead else None, phone=phone,
                 room=room_name, agent=str(agent.id) if agent else "legacy")

        if carrier == "bandwidth":
            # Bandwidth rings the contact; on answer it hands the call to LiveKit and the agent joins there.
            from app.services import bandwidth

            recording_key = recordings.key_for(org.id, call_log.id) if record and settings.recordings_ready else None
            try:
                await bandwidth.place_call(str(call_log.id), phone, from_number, metadata, recording_key)
            except bandwidth.BandwidthError as exc:
                log.error("bandwidth_dial_failed", call_log_id=str(call_log.id), error=str(exc))
                await _mark_call_failed(call_log.id, lead.id if lead else None, "failed",
                                        "Call failed — the call couldn't be placed.", detail=str(exc))
                raise CallSetupError("The call couldn't be placed. If this keeps happening, message us in the chat.") from exc
            return call_log

        lk = _lk()
        try:
            await self._create_room_and_dispatch(lk, room_name, metadata)
        except Exception as exc:
            log.error("dispatch_call_failed", error=str(exc), room=room_name)
            await _mark_call_failed(call_log.id, lead.id if lead else None, "failed", "Call failed — the call couldn't be started.",
                                    detail=str(exc))
            raise
        finally:
            await lk.aclose()

        # Dial in the background and wait for the outcome, so a carrier rejection
        # (403, busy, no answer…) is recorded on the call instead of it looking
        # "in progress" forever.
        sip_req = api.CreateSIPParticipantRequest(
            sip_trunk_id=trunk_id,
            sip_call_to=phone,
            sip_number=from_number,
            room_name=room_name,
            participant_identity=f"sip_{phone.lstrip('+')}",
            participant_name=(lead.name if lead else phone) or phone,
            play_dialtone=False,
            ringing_timeout=timedelta(seconds=45),
            wait_until_answered=True,
            krisp_enabled=True,
        )
        log.info("livekit_sip_dialing", room=room_name, to=phone, from_number=from_number or "trunk default",
                 trunk=trunk_id, carrier=carrier)
        # LiveKit egress records every carrier's calls (started once the contact answers).
        recording_key = recordings.key_for(org.id, call_log.id) if record and not settings.recording_via_twilio else None
        task = asyncio.create_task(_dial_and_watch(sip_req, call_log.id, lead.id if lead else None, room_name,
                                                   recording_key))
        _BACKGROUND.add(task)
        task.add_done_callback(_BACKGROUND.discard)
        return call_log

    async def update_call_outcome(
        self,
        call_log_id: str,
        outcome: str,
        transcript: list[dict] | None,
        meeting_link: str | None,
        qualification_score: int | None,
        db: AsyncSession,
        agreed_meeting_time: str | None = None,
        prospect_email: str | None = None,
        metrics: dict | None = None,
        ended_at: float | None = None,
    ) -> CallLog | None:
        call_log = (await db.execute(
            select(CallLog).where(CallLog.id == uuid.UUID(call_log_id))
        )).scalar_one_or_none()
        if not call_log:
            log.warning("update_call_outcome_not_found", call_log_id=call_log_id)
            return None
        # A dial that already failed (e.g. carrier 403) keeps its specific reason;
        # the worker's empty "no answer" report afterwards shouldn't overwrite it.
        if call_log.ended_at and call_log.status in ("failed", "no_answer") and not transcript:
            return call_log

        prev_outcome = call_log.outcome
        review_meta = dict(call_log.response_analysis or {})
        if "_review_schema" not in review_meta:
            review_meta["_counted_outcome"] = prev_outcome if prev_outcome in ("meeting_booked", "qualified", "interested") else None
        review_meta["_review_schema"] = 1
        review_meta["_reported_outcome"] = outcome
        now = datetime.now(timezone.utc)
        # The worker reports a few seconds (up to ~20 s) after the caller hangs up; end the call when they left.
        if ended_at:
            left = datetime.fromtimestamp(ended_at, tz=timezone.utc)
            if left <= now:
                now = left
        # Talk time runs from pickup for phone calls (ringing isn't billed), from start for web calls.
        started = call_log.answered_at or call_log.started_at
        if started and started.tzinfo is None:  # SQLite drops tzinfo
            started = started.replace(tzinfo=timezone.utc)
        duration = max(0, int((now - started).total_seconds())) if started else None
        if (call_log.call_type == "outbound" and not call_log.answered_at
                and not any(t.get("role") == "user" for t in (transcript or []))):
            duration = 0  # never picked up

        from app.agent.runtime import reconcile_outcome

        outcome = reconcile_outcome(outcome, transcript) or outcome
        from app.agent.runtime import account_redacts, redact_transcript

        if await account_redacts(db, call_log.org_id):
            transcript = redact_transcript(transcript)
        status = {"no_answer": "no_answer", "voicemail": "no_answer", "failed": "failed"}.get(outcome, "completed")
        await db.execute(update(CallLog).where(CallLog.id == call_log.id).values(
            status=status,
            outcome=outcome,
            transcript=transcript,
            response_analysis=review_meta,
            meeting_link=meeting_link,
            agreed_meeting_time=agreed_meeting_time or None,
            prospect_email=prospect_email or None,
            duration_seconds=duration,
            ended_at=now,
            **({"metrics": metrics} if metrics else {}),
        ))

        if call_log.lead_id:
            from app.services.contacts import next_status

            current = (await db.execute(select(Lead.status).where(Lead.id == call_log.lead_id))).scalar_one_or_none()
            lead_values: dict = {"updated_at": now}
            if "_lead_status_before" not in review_meta:
                review_meta["_lead_status_before"] = current
            if (status_after := next_status(current, outcome)) is not None:
                lead_values["status"] = status_after
                if status_after != current:
                    review_meta["_lead_status_written"] = status_after
            if qualification_score is not None:
                lead_values["qualification_score"] = qualification_score
            if meeting_link:
                lead_values["notes"] = f"Meeting: {meeting_link}"
            if outcome == "do_not_call":
                lead_values["do_not_call"] = True  # the contact asked not to be called again
            await db.execute(update(Lead).where(Lead.id == call_log.lead_id).values(**lead_values))
            await _mark_number(db, call_log.lead_id, call_log.to_phone, outcome)
            from app.agent.runtime import carrier_intercept

            if call_log.call_type == "outbound" and outcome in ("voicemail", "no_answer", "failed") \
                    and carrier_intercept(transcript):
                # "The number you have dialed is not in service": rule the number out so it's never redialed.
                await _mark_number(db, call_log.lead_id, call_log.to_phone, "disconnected")

        if outcome == "do_not_call" and call_log.org_id:
            from app.services import suppression

            # The number, not just this contact: every contact with it, in every campaign, stops being dialed.
            await suppression.suppress_number(db, call_log.org_id, call_log.from_phone if call_log.call_type == "inbound"
                                              else call_log.to_phone)

        if call_log.call_type == "inbound":
            # A callback where the person talked to us: none of the account's campaigns redials that number.
            from app.services.callbacks import after_call

            await after_call(db, call_log, outcome, transcript)

        already_counted = bool(review_meta.get("_counted_outcome")) or prev_outcome in ("meeting_booked", "qualified", "interested")  # a repeated report
        if call_log.campaign_id and not already_counted:
            inc: dict = {}
            if outcome == "meeting_booked":
                inc = {"total_booked": Campaign.total_booked + 1, "total_qualified": Campaign.total_qualified + 1}
            elif outcome in ("qualified", "interested"):
                inc = {"total_qualified": Campaign.total_qualified + 1}
            if inc:
                await db.execute(update(Campaign).where(Campaign.id == call_log.campaign_id).values(**inc))
                review_meta["_counted_outcome"] = outcome

        await db.execute(update(CallLog).where(CallLog.id == call_log.id).values(response_analysis=dict(review_meta)))
        await db.commit()
        await db.refresh(call_log)
        await charge_call(db, call_log)
        await db.commit()
        log.info("call_outcome_updated", call_log_id=call_log_id, outcome=outcome, duration=duration,
                 credits=call_log.credits_charged)
        return call_log


async def analyze_and_store(call_log_id: str, force: bool = False) -> None:
    """Background: run post-call analysis and save summary/sentiment/extracted fields.

    force=True (the Re-analyze button) also lets the analyzer correct an outcome it set before."""
    try:
        await _analyze(call_log_id, force=force)
    finally:
        await emit_call_events(uuid.UUID(call_log_id))


def calendar_connected(agent) -> bool:
    """The agent books through a calendar of its own (booking on, with a key and an event type saved)."""
    if agent is None or not getattr(agent, "enable_booking", False):
        return False
    provider = getattr(agent, "calendar_provider", None)
    if provider in ("google", "outlook"):  # booked through a connection (Integrations), not a saved key
        return True
    if provider == "calendly" and getattr(agent, "calcom_event_type_id", None):
        return True  # token on the agent, or the Calendly account connected under Integrations
    return bool(getattr(agent, "calcom_api_key_enc", None) and getattr(agent, "calcom_event_type_id", None))


def booking_status(call_log, agent) -> str | None:
    """confirmed (the calendar returned a booking), failed, tentative (times offered, nothing booked) or None."""
    from app.agent.runtime import booking_state

    if call_log.meeting_link:
        return "confirmed"
    state = booking_state(call_log.transcript)
    if state is None and call_log.outcome == "meeting_booked" and calendar_connected(agent):
        return "tentative"
    return state


def unconfirmed_booking(call_log, agent) -> bool:
    """A call scored "meeting booked" with no calendar booking behind it, on an agent that books through a
    calendar. Agreeing to a time on the call is not a meeting on the calendar."""
    if call_log.outcome != "meeting_booked" or call_log.meeting_link:
        return False
    return booking_status(call_log, agent) in ("failed", "tentative")


# Scripts that show a contact answered in the agent's (non-Latin) language.
_SCRIPT = {"zh": r"[\u4e00-\u9fff]", "ja": r"[\u3040-\u30ff\u4e00-\u9fff]", "ko": r"[\uac00-\ud7af]",
           "ar": r"[\u0600-\u06ff]", "hi": r"[\u0900-\u097f]", "ru": r"[\u0400-\u04ff]"}


async def fix_false_language_barriers(days: int = 14, limit: int = 1000) -> int:
    """Repair: calls on a non-English agent scored "language barrier" although the contact answered in the agent's
    own language (a Mandarin agent's calls answered in Mandarin). Re-analyzed now that the review knows the agent's
    language."""
    import re as _re

    from app.agent.runtime import contact_turns
    from app.database import AsyncSessionLocal

    since = datetime.now(timezone.utc) - timedelta(days=days)
    async with AsyncSessionLocal() as db:
        rows = (await db.execute(select(CallLog.id, CallLog.transcript, Agent.language)
                                 .join(Agent, Agent.id == CallLog.agent_id).where(
            CallLog.started_at >= since, CallLog.outcome == "language_barrier",
            Agent.language.in_(tuple(_SCRIPT)),
        ).limit(limit))).all()
    ids = [str(cid) for cid, transcript, lang in rows
           if any(_re.search(_SCRIPT[lang], t) for t in contact_turns(transcript))]
    for cid in ids:
        try:
            await _analyze(cid, force=True)
        except Exception as exc:
            log.warning("language_barrier_repair_failed", call_log_id=cid, error=str(exc))
    if ids:
        log.info("false_language_barriers_repaired", count=len(ids))
    return len(ids)


async def fix_unconfirmed_bookings(days: int = 30, limit: int = 2000) -> int:
    """Repair: recent calls counted as booked meetings that the calendar never confirmed."""
    from app.database import AsyncSessionLocal

    since = datetime.now(timezone.utc) - timedelta(days=days)
    async with AsyncSessionLocal() as db:
        rows = (await db.execute(select(CallLog, Agent).outerjoin(Agent, Agent.id == CallLog.agent_id).where(
            CallLog.started_at >= since, CallLog.meeting_link.is_(None),
            CallLog.outcome.in_(("meeting_booked", "no_decision", "completed", "insufficient_conversation", "callback")),
        ).order_by(CallLog.started_at.desc()).limit(limit))).all()

        def needs(c, a) -> bool:
            ra = c.response_analysis or {}
            if ra.get("_manual_outcome"):
                return False
            return unconfirmed_booking(c, a) or (
                ra.get("meeting_response") == "accepted" and booking_status(c, a) in ("failed", "tentative"))

        ids = [str(c.id) for c, a in rows if needs(c, a)]
    for cid in ids:
        try:
            await _analyze(cid)
        except Exception as exc:
            log.warning("unconfirmed_booking_repair_failed", call_log_id=cid, error=str(exc))
    if ids:
        log.info("unconfirmed_bookings_repaired", count=len(ids))
    return len(ids)


_SILENT_VAGUE = ("insufficient_conversation", "completed", "no_decision", "hung_up")


def silent_pickup_outcome(call_log, previous: str | None) -> str | None:
    """An outbound call where the contact never said a live word isn't a conversation, whatever the analysis
    makes of the agent's own lines ("insufficient conversation"). It keeps the no-conversation result the agent
    recorded (voicemail / screened / no answer) so the contact gets its retry. None: not such a call."""
    from app.agent.runtime import NO_CONVERSATION_OUTCOMES, contact_turns, person_answered

    if call_log.call_type != "outbound" or call_log.outcome not in _SILENT_VAGUE:
        return None
    if person_answered(call_log.transcript):
        return None
    if previous in NO_CONVERSATION_OUTCOMES:
        return previous
    from app.agent.runtime import screener_match

    if any(t.get("role") == "tool" and t.get("tool") == "call_screener" for t in call_log.transcript or []) or any(
            t.get("role") in ("user", "caller") and screener_match(t.get("text") or "") for t in call_log.transcript or []):
        return "screened"
    return "voicemail" if contact_turns(call_log.transcript) else "no_answer"


async def fix_silent_pickups(days: int = 14, limit: int = 1000) -> int:
    """Repair: recent outbound calls scored "insufficient conversation" although the contact never said a word
    (a mailbox, a screener that never put anyone through, a dead line)."""
    from app.agent.runtime import person_answered
    from app.database import AsyncSessionLocal

    since = datetime.now(timezone.utc) - timedelta(days=days)
    async with AsyncSessionLocal() as db:
        rows = (await db.execute(select(CallLog.id, CallLog.transcript).where(
            CallLog.started_at >= since, CallLog.transcript.isnot(None), CallLog.call_type == "outbound",
            CallLog.outcome.in_(_SILENT_VAGUE),
        ).order_by(CallLog.started_at.desc()).limit(limit))).all()
    ids = [str(r.id) for r in rows if not person_answered(r.transcript)]
    for cid in ids:
        try:
            await _analyze(cid)
        except Exception as exc:
            log.warning("silent_pickup_repair_failed", call_log_id=cid, error=str(exc))
    if ids:
        log.info("silent_pickups_repaired", count=len(ids))
    return len(ids)


async def _analyze(call_log_id: str, force: bool = False) -> None:
    from app.database import AsyncSessionLocal
    from app.services.llm import analyze_call

    async with AsyncSessionLocal() as db:
        call_log = await db.get(CallLog, uuid.UUID(call_log_id))
        if not call_log or not call_log.transcript:
            return
        from app.agent.runtime import reconcile_outcome

        previous = call_log.outcome
        review_meta = dict(call_log.response_analysis or {})
        new_review = force or review_meta.get("_review_schema") == 1
        call_log.outcome = reconcile_outcome(previous, call_log.transcript,
                                             callback_request=(call_log.extracted_data or {}).get("_callback_request"))
        call_log.outcome = silent_pickup_outcome(call_log, previous) or call_log.outcome
        if call_log.outcome != previous:
            call_log.status = {"no_answer": "no_answer", "voicemail": "no_answer",
                               "failed": "failed"}.get(call_log.outcome, "completed")
        agent = await db.get(Agent, call_log.agent_id) if call_log.agent_id else None
        language = getattr(agent, "language", None) if agent else None
        result = await analyze_call(
            call_log.transcript,
            agent.extraction_fields if agent else None,
            agent.success_criteria if agent else "",
            # Only non-English agents: the review is told which language the calls are in.
            **({"language": language} if language and language not in ("en", "multi") else {}),
        )
        if not result:
            if review_meta.get("_review_schema") == 1:
                result = {"summary": call_log.summary, "sentiment": call_log.sentiment,
                          "extracted": call_log.extracted_data or {}, "outcome": call_log.outcome,
                          "response_analysis": {"certainty": "ambiguous", "next_action": "human_review"}}
            else:
                await db.commit()
                return
        from app.services.response_review import RESPONSE_OUTCOMES, review_response
        if new_review:
            result = review_response(result, call_log.transcript)
        elif result.get("outcome") in RESPONSE_OUTCOMES:
            result = {**result, "outcome": call_log.outcome}
        reviewed = new_review and isinstance(result.get("response_analysis"), dict)
        manual_summary = (call_log.extracted_data or {}).get("_manual_summary")
        dnc_record = (call_log.extracted_data or {}).get("_dnc_override")
        call_log.summary = manual_summary or result.get("summary")  # a summary written by hand stays
        call_log.sentiment = result.get("sentiment")
        call_log.extracted_data = {**(result.get("extracted") or {}), "_successful": result.get("successful"),
                                   "_callback_request": result.get("callback_request"),
                                   **({"_manual_summary": manual_summary} if manual_summary else {}),
                                   **({"_dnc_override": dnc_record} if dnc_record else {})}
        # The analyzer's outcome only fills in when the agent didn't pick a specific one — or, when
        # re-analyzing on request, replaces anything but a hard result the agent confirmed.
        replaceable = call_log.outcome in (None, "completed", "failed") or (
            force and call_log.outcome not in ("meeting_booked", "transferred", "do_not_call")) or (
            # A "no" the agent logged that was really the contact not speaking the language.
            call_log.outcome == "not_interested" and result.get("outcome") == "language_barrier")
        replaceable = replaceable or (reviewed and call_log.outcome not in ("meeting_booked", "transferred", "do_not_call"))
        if replaceable and result.get("outcome"):
            if call_log.duration_seconds or call_log.outcome != "failed":
                call_log.outcome = reconcile_outcome(result["outcome"], call_log.transcript,
                                                     callback_request=result.get("callback_request"))
                call_log.status = {"no_answer": "no_answer", "voicemail": "no_answer",
                                   "failed": "failed"}.get(call_log.outcome, "completed")
        booked_state = booking_status(call_log, agent)
        accepted = ((result.get("response_analysis") or {}).get("meeting_response") == "accepted")
        if unconfirmed_booking(call_log, agent) or (
                booked_state in ("failed", "tentative") and accepted
                and call_log.outcome in ("no_decision", "completed", "insufficient_conversation", "callback")):
            # They took a time, but the calendar never confirmed it: interested, and a person locks it in.
            call_log.outcome, call_log.status = "interested", "completed"
        if booked_state:
            call_log.extracted_data = {**(call_log.extracted_data or {}), "_booking_status": booked_state}
        if (silent := silent_pickup_outcome(call_log, previous)) and silent != call_log.outcome:
            call_log.outcome = silent
            call_log.status = "completed" if silent == "screened" else "no_answer"
        if review_meta.get("_manual_outcome"):  # someone corrected this call by hand: that result stays
            call_log.outcome = review_meta["_manual_outcome"]
            call_log.status = {"no_answer": "no_answer", "voicemail": "no_answer",
                               "failed": "failed"}.get(call_log.outcome, "completed")
        if reviewed:
            call_log.response_analysis = {**review_meta, **result["response_analysis"], "response": call_log.outcome}
            if review_meta.get("_manual_outcome"):
                # A result set by hand keeps its own meeting details, without the analysis's reason for another one.
                for key in ("reason", "reason_quote"):
                    call_log.response_analysis.pop(key, None)
                for key in ("timeline", "next_action", "meeting_response"):
                    if key in review_meta:
                        call_log.response_analysis[key] = review_meta[key]
            if call_log.outcome == "do_not_call":
                call_log.response_analysis.update(next_action="none_agreed", next_action_quote=None, channel=None)
            if call_log.outcome == "meeting_booked":
                call_log.response_analysis["next_action"] = "meeting_booked"
            elif call_log.response_analysis.get("next_action") == "meeting_booked":
                # They agreed to a time but the calendar never confirmed it: a person has to lock it in.
                call_log.response_analysis["next_action"] = "human_review"
            if call_log.campaign_id and "_counted_outcome" in review_meta:
                def counts(value):
                    return (int(value in ("meeting_booked", "qualified", "interested")), int(value == "meeting_booked"))
                old_q, old_b = counts(review_meta["_counted_outcome"])
                new_q, new_b = counts(call_log.outcome)
                await db.execute(update(Campaign).where(Campaign.id == call_log.campaign_id).values(
                    total_qualified=Campaign.total_qualified + new_q - old_q,
                    total_booked=Campaign.total_booked + new_b - old_b))
                call_log.response_analysis["_counted_outcome"] = call_log.outcome if new_q else None
            if call_log.lead_id and review_meta.get("_lead_status_written"):
                lead = await db.get(Lead, call_log.lead_id)
                latest = await db.scalar(select(CallLog.id).where(CallLog.lead_id == call_log.lead_id)
                                         .order_by(CallLog.started_at.desc()).limit(1))
                def utc(value):
                    return value.replace(tzinfo=timezone.utc) if value and value.tzinfo is None else value
                if lead and latest == call_log.id and lead.status == review_meta["_lead_status_written"] and utc(lead.updated_at) == utc(call_log.ended_at):
                    from app.services.contacts import next_status
                    before = review_meta.get("_lead_status_before")
                    lead.status = next_status(before, call_log.outcome) or before or "new"
                    lead.updated_at = datetime.now(timezone.utc)
        # A corrected outcome must reach the contact too: someone who talked is never left in a redial state,
        # and a "conversation" that was really a voicemail greeting gets the contact their retry.
        if call_log.lead_id and call_log.outcome not in ("no_answer", "voicemail", "screened", "failed"):
            # The reviewed outcome (often sharper than the agent's own "completed") moves the contact's stage.
            from app.services.contacts import next_status

            lead = await db.get(Lead, call_log.lead_id)
            if lead and (status_after := next_status(lead.status, call_log.outcome)) is not None:
                lead.status = status_after
        elif call_log.lead_id and call_log.outcome == "voicemail":
            latest = (await db.execute(select(CallLog.id).where(CallLog.lead_id == call_log.lead_id)
                                       .order_by(CallLog.started_at.desc()).limit(1))).scalar_one_or_none()
            if latest == call_log.id:
                await db.execute(update(Lead).where(Lead.id == call_log.lead_id, Lead.status == "completed")
                                 .values(status="voicemail"))
        if call_log.lead_id and call_log.outcome:
            await _mark_number(db, call_log.lead_id, call_log.to_phone, call_log.outcome, reviewed=True)
        # Someone who asked not to be called again goes on the Do-Not-Call list.
        if call_log.outcome == "do_not_call" and call_log.lead_id:
            lead = await db.get(Lead, call_log.lead_id)
            if lead:
                lead.do_not_call = True
        if call_log.outcome == "do_not_call" and call_log.org_id:
            from app.services import suppression

            await suppression.suppress_number(db, call_log.org_id, call_log.from_phone if call_log.call_type == "inbound"
                                              else call_log.to_phone)
        # Save evidence and enqueue durable Radar work in the same analysis transaction.
        from app.services.crm.automations import on_analyzed_call
        await db.flush()
        try:
            async with db.begin_nested():
                await on_analyzed_call(db, call_log)
        except Exception as exc:
            # A Radar failure must not discard the existing call analysis or DNC update.
            # The worker recovers eligible analyzed calls after this transaction commits.
            log.warning("radar_enqueue_failed", call_log_id=call_log_id, error=str(exc)[:200])
        await db.commit()
        log.info("call_analyzed", call_log_id=call_log_id, outcome=call_log.outcome)


async def _mark_number(db, lead_id, number: str | None, outcome: str | None, reviewed: bool = False) -> None:
    """Record a call's result on the number it dialed (a contact can have several, see lead_phones)."""
    from app.services import lead_phones

    status = lead_phones.status_for_outcome(outcome)
    if not number or not status:
        return
    lead = await db.get(Lead, lead_id)
    if lead is None:
        return
    rows = lead_phones.numbers(lead)
    if reviewed:
        # The review can correct the live result (e.g. a "conversation" that was really a voicemail greeting).
        for p in rows:
            if p["number"] == number and p.get("status") in ("reached", "no_answer", "voicemail"):
                p["status"] = status
        lead.phones = rows
    else:
        lead_phones.mark(lead, number, status)


async def fix_mislabeled_outcomes(limit: int = 500) -> int:
    """Repair: calls where the contact clearly talked but were labeled no answer / voicemail / failed."""
    from app.agent.runtime import NO_CONVERSATION_OUTCOMES, person_answered
    from app.database import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        rows = (await db.execute(select(CallLog.id, CallLog.transcript).where(
            CallLog.outcome.in_((*NO_CONVERSATION_OUTCOMES, "failed")), CallLog.transcript.isnot(None),
        ).order_by(CallLog.started_at.desc()).limit(limit))).all()
    ids = [str(r.id) for r in rows if person_answered(r.transcript)]
    for cid in ids:
        try:
            await _analyze(cid)
        except Exception as exc:
            log.warning("outcome_repair_failed", call_log_id=cid, error=str(exc))
    if ids:
        log.info("outcomes_repaired", count=len(ids))
    return len(ids)


async def backfill_call_reasons(days: int = 60, limit: int = 5000) -> int:
    """Keep recent calls' reasons right: a refusal ("not interested") gets the reason the contact gave (e.g. "My house
    already sold" = already_sold) by the same rules new calls use; any other result loses a reason it was given (a
    follow-up labeled "Not looking anymore" read as a no). Never changes outcomes."""
    from app.agent.runtime import _live_contact_turns
    from app.database import AsyncSessionLocal
    from app.services.call_reasons import applies, decide, from_rules

    since = datetime.now(timezone.utc) - timedelta(days=days)
    tagged = cleared = 0
    async with AsyncSessionLocal() as db:
        rows = (await db.execute(select(CallLog).where(
            CallLog.started_at >= since, CallLog.transcript.isnot(None), CallLog.response_analysis.isnot(None),
        ).order_by(CallLog.started_at.desc()).limit(limit))).scalars().all()
        for call in rows:
            ra = dict(call.response_analysis or {})
            if ra.get("version") != 1:
                continue
            if not applies(call.outcome):
                if ra.get("reason") or ra.get("reason_quote"):
                    ra.pop("reason", None)
                    ra.pop("reason_quote", None)
                    call.response_analysis = ra
                    cleared += 1
                continue
            turns = _live_contact_turns(call.transcript)
            if ra.get("reason"):
                kept = decide(ra.get("reason"), ra.get("reason_quote"), turns)
                if kept[0] != ra.get("reason"):  # a model pick its own quote doesn't support
                    ra["reason"], ra["reason_quote"] = kept
                    if not kept[0]:
                        ra.pop("reason", None)
                        ra.pop("reason_quote", None)
                    call.response_analysis = ra
                    cleared += 1
                continue
            hit = from_rules(turns)
            if hit:
                ra["reason"], ra["reason_quote"] = hit
                call.response_analysis = ra
                tagged += 1
        await db.commit()
    if tagged or cleared:
        log.info("call_reasons_backfilled", tagged=tagged, cleared=cleared)
    return tagged


async def fix_missed_voicemails(days: int = 14, limit: int = 1000) -> int:
    """Repair: recent calls scored as a conversation (often "callback requested") that were really a recorded
    greeting, e.g. "For a quicker response, text me. Looking forward to connecting soon." Re-analyzing applies
    the voicemail rule and puts the contact back in line for a retry."""
    from app.agent.runtime import NO_CONVERSATION_OUTCOMES, voicemail_answered
    from app.database import AsyncSessionLocal

    since = datetime.now(timezone.utc) - timedelta(days=days)
    async with AsyncSessionLocal() as db:
        rows = (await db.execute(select(CallLog.id, CallLog.transcript).where(
            CallLog.started_at >= since, CallLog.transcript.isnot(None),
            CallLog.outcome.notin_((*NO_CONVERSATION_OUTCOMES, "failed", "meeting_booked", "transferred", "do_not_call")),
        ).order_by(CallLog.started_at.desc()).limit(limit))).all()
    ids = [str(r.id) for r in rows if voicemail_answered(r.transcript)]
    for cid in ids:
        try:
            await _analyze(cid)
        except Exception as exc:
            log.warning("missed_voicemail_repair_failed", call_log_id=cid, error=str(exc))
    if ids:
        log.info("missed_voicemails_repaired", count=len(ids))
    return len(ids)


async def backfill_missing_summaries(days: int = 6, limit: int = 600) -> int:
    """Repair: recent conversations that never got their AI summary (the analysis provider was failing), analyzed
    again now. Stops early if analysis still isn't working."""
    from app.database import AsyncSessionLocal
    from app.services import llm

    since = datetime.now(timezone.utc) - timedelta(days=days)
    async with AsyncSessionLocal() as db:
        ids = (await db.execute(
            select(CallLog.id).where(CallLog.started_at >= since, CallLog.summary.is_(None),
                                     CallLog.transcript.isnot(None), CallLog.ended_at.isnot(None),
                                     CallLog.duration_seconds >= 15,
                                     CallLog.outcome.notin_(("no_answer", "voicemail", "failed", "screened")))
            .order_by(CallLog.started_at.desc()).limit(limit))).scalars().all()
    done = 0
    for call_id in ids:
        await _analyze(str(call_id))
        if llm.ANALYSIS_STATUS.get("ok") is False:
            log.warning("summary_backfill_stopped", reason=llm.ANALYSIS_STATUS.get("error"), done=done)
            break
        done += 1
    if done:
        log.info("summaries_backfilled", count=done)
    return done


async def repair_contact_statuses() -> int:
    """Repair: contacts whose calls say more than their status (a reviewed "Follow-up" left at "Talked, no
    decision", or a later voicemail that wiped out an earlier "call me back"). Replays each contact's calls
    through the same rule live calls use. Contacts already moved to a real stage (by hand or a call) are left alone."""
    from app.database import AsyncSessionLocal
    from app.services.contacts import NO_CONVERSATION, _OPEN, _VAGUE, next_status

    movable = [x for x in (*_OPEN, *_VAGUE) if x]
    fixed = 0
    async with AsyncSessionLocal() as db:
        rows = (await db.execute(
            select(Lead.id, Lead.status, CallLog.outcome)
            .join(CallLog, CallLog.lead_id == Lead.id)
            .where(or_(Lead.status.is_(None), Lead.status.in_(movable)), CallLog.outcome.isnot(None),
                   CallLog.call_type.in_(("outbound", "inbound")))
            .order_by(Lead.id, CallLog.started_at))).all()
        derived: dict = {}
        current: dict = {}
        for lead_id, status, outcome in rows:
            current[lead_id] = status
            derived[lead_id] = next_status(derived.get(lead_id, "new"), outcome) or derived.get(lead_id, "new")
        for lead_id, status in derived.items():
            # Also: left at "wrong number" although a later call (to another of their numbers) reached them.
            stuck_wrong = current[lead_id] == "wrong_number" and status not in ("wrong_number", "new", *NO_CONVERSATION)
            if (status not in movable or stuck_wrong) and status != current[lead_id]:
                same = Lead.status.is_(None) if current[lead_id] is None else Lead.status == current[lead_id]
                await db.execute(update(Lead).where(Lead.id == lead_id, same).values(status=status))
                fixed += 1
        await db.commit()
    if fixed:
        log.info("contact_statuses_repaired", count=fixed)
    return fixed


def _transcript_for_event(turns) -> list[dict]:
    """The call's transcript as [{role, text}], without voice tags."""
    from app.routers.calls import _without_voice_tags

    out = []
    for t in _without_voice_tags(turns or []):
        if isinstance(t, dict) and (t.get("text") or t.get("content")):
            out.append({"role": t.get("role") or t.get("speaker") or "", "text": t.get("text") or t.get("content")})
    return out


async def emit_call_events(call_id: uuid.UUID) -> None:
    """call.completed for every finished phone call, plus meeting.booked when one was booked."""
    from app.database import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        # Claim the call so its events go out exactly once (re-analysis, late worker reports).
        claimed = await db.execute(update(CallLog).where(
            CallLog.id == call_id, CallLog.events_sent_at.is_(None), CallLog.call_type.in_(("outbound", "inbound")),
            CallLog.org_id.isnot(None),
        ).values(events_sent_at=datetime.now(timezone.utc)))
        await db.commit()
        if claimed.rowcount != 1:
            return
        call = await db.get(CallLog, call_id)
        lead = await db.get(Lead, call.lead_id) if call.lead_id else None
        agent = await db.get(Agent, call.agent_id) if call.agent_id else None
        campaign = await db.get(Campaign, call.campaign_id) if call.campaign_id else None
    from app.services import recordings

    data = {
        "call_id": str(call.id),
        "status": call.status,
        "outcome": call.outcome,
        "response_analysis": {k: v for k, v in (call.response_analysis or {}).items() if not k.startswith("_")},
        "summary": public_summary(call.status, call.summary),
        "sentiment": call.sentiment,
        "duration_seconds": call.duration_seconds,
        "to_phone": call.to_phone,
        "contact": {"id": str(lead.id), "name": lead.name, "phone": lead.phone, "email": lead.email,
                    "company": lead.company} if lead else None,
        "agent_id": str(call.agent_id) if call.agent_id else None,
        "agent_name": agent.name if agent else None,
        "campaign_id": str(call.campaign_id) if call.campaign_id else None,
        "campaign_name": campaign.name if campaign else None,
        "meeting_time": call.agreed_meeting_time,
        "meeting_link": call.meeting_link,
        "prospect_email": call.prospect_email,
        "extracted_data": call.extracted_data or {},
        "started_at": call.started_at,
        "ended_at": call.ended_at,
        "recording_url": recordings.link_for(call, recordings.STORED_LINK_TTL_SECONDS),
    }
    data["callback"] = bool(call.call_type == "inbound" and call.callback_match)
    # Who called whom. to_phone stays as it was (the number dialed; our own number on inbound calls).
    inbound = call.call_type == "inbound"
    data["direction"] = call.call_type or "outbound"
    data["from_phone"] = call.from_phone
    data["caller_phone"] = call.from_phone if inbound else None
    data["contact_phone"] = (call.from_phone if inbound else call.to_phone) or (lead.phone if lead else None)
    data["our_number"] = call.to_phone if inbound else call.from_phone
    data["transcript"] = _transcript_for_event(call.transcript)
    await emit_event(call.org_id, "call.completed", data)
    push = True
    if data["callback"]:  # the account can keep callback results out of its CRM
        from app.models.account import Organization
        from app.services.callbacks import settings_for

        async with AsyncSessionLocal() as db:
            org = await db.get(Organization, call.org_id)
            push = bool(org and settings_for(org)["crm_updates"])
    if push:
        from app.services.crm.sync import schedule_push
        schedule_push(call.org_id, data)
    if call.call_type in ("outbound", "inbound"):
        from app.services.texting import schedule_after_call
        schedule_after_call(call.org_id, {**data, "direction": call.call_type,
                                          "to_phone": call.from_phone if call.call_type == "inbound" else call.to_phone})
    if call.outcome == "meeting_booked":
        await emit_event(call.org_id, "meeting.booked", data)
    if call.outcome in QUALIFIED_OUTCOMES and lead:
        await emit_event(call.org_id, "contact.qualified", data)


# Outcomes that send contact.qualified: the person showed real interest on this call.
QUALIFIED_OUTCOMES = frozenset({"interested", "qualified", "meeting_booked", "transferred"})


# Singleton (name kept for existing imports)
call_service = CallService()
outbound_call_service = call_service


async def close_orphaned_calls(min_age_minutes: int = 2) -> int:
    """Close calls still marked live whose LiveKit room is gone — the worker's outcome report was lost (e.g. a
    restart right after hang-up). Otherwise the call shows "in progress" forever and holds a campaign slot."""
    from app.database import AsyncSessionLocal

    if not settings.livekit_ready:
        return 0
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=min_age_minutes)
    async with AsyncSessionLocal() as db:
        rows = (await db.execute(select(CallLog).where(
            CallLog.status.in_(("initiated", "ringing", "connected")), CallLog.ended_at.is_(None),
            CallLog.started_at < cutoff,
        ).limit(200))).scalars().all()
    if not rows:
        return 0
    lk = _lk()
    try:
        live = {r.name for r in (await lk.room.list_rooms(api.ListRoomsRequest())).rooms}
    finally:
        await lk.aclose()
    closed = 0
    for call in rows:
        if call.livekit_room_name and call.livekit_room_name in live:
            continue
        # Unknown talk time: end it at pickup so nobody is billed for time we can't account for.
        start = call.answered_at or call.started_at
        if start and start.tzinfo is None:
            start = start.replace(tzinfo=timezone.utc)
        async with AsyncSessionLocal() as db:
            await outbound_call_service.update_call_outcome(
                call_log_id=str(call.id), outcome="completed" if call.answered_at else "no_answer",
                transcript=call.transcript, meeting_link=None, qualification_score=None, db=db,
                ended_at=start.timestamp() if start else None,
            )
        closed += 1
        log.info("orphaned_call_closed", call_log_id=str(call.id), room=call.livekit_room_name)
    return closed


def start_orphan_sweeper(interval: float = 60.0) -> asyncio.Task:
    async def _loop() -> None:
        while True:
            try:
                await close_orphaned_calls()
            except Exception as exc:
                log.warning("orphan_sweep_failed", error=str(exc)[:200])
            await asyncio.sleep(interval)

    return asyncio.create_task(_loop())
