"""
Inbound calls: an account's own number answered by one of its agents.

Wiring (all in the platform's LiveKit project):
  Twilio number → Elastic SIP trunk origination → LiveKit inbound trunk (the number must be in its
  list) → dispatch rule (a room per call, with our agent dispatched into it) → the worker asks
  /internal/inbound-call which agent owns the dialed number.
  Provisioned SignalWire numbers use a separate authenticated SIP handoff/trunk and dispatch rule.
  Plivo numbers come in through Plivo Zentrunk on their own LiveKit trunk (see plivo.route_inbound).

A live inbound campaign sets PhoneNumber.inbound_agent_id / inbound_campaign_id; pausing clears them.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

import structlog
from livekit import api
from sqlalchemy import String, cast, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.agent import Agent
from app.models.billing import PhoneNumber
from app.models.call_log import CallLog
from app.models.campaign import Campaign
from app.models.lead import Lead
from app.services.contacts import normalize_phone

log = structlog.get_logger(__name__)


SIGNALWIRE_INBOUND_NAME = "BlackSync SignalWire inbound"


class InboundError(RuntimeError):
    pass


def _lk() -> api.LiveKitAPI:
    return api.LiveKitAPI(url=settings.livekit_http_url, api_key=settings.livekit_api_key,
                          api_secret=settings.livekit_api_secret)


async def _inbound_trunk(lk: api.LiveKitAPI, *, signalwire: bool = False):
    from app.services.bandwidth import BRIDGE_TRUNK_NAME

    # The Bandwidth hand-off trunk is managed separately; numbers from the main carrier never go on it.
    trunks = [t for t in (await lk.sip.list_inbound_trunk(api.ListSIPInboundTrunkRequest())).items
              if t.name != BRIDGE_TRUNK_NAME]
    if signalwire:
        trunk = next((t for t in trunks if t.name == SIGNALWIRE_INBOUND_NAME), None)
        if trunk is None:
            raise InboundError("Inbound routing for this number has not been provisioned yet.")
        return trunk
    from app.services.plivo import INBOUND_NAME as PLIVO_INBOUND_NAME

    trunks = [t for t in trunks if t.name not in (SIGNALWIRE_INBOUND_NAME, PLIVO_INBOUND_NAME)]
    if not trunks:
        raise InboundError("Inbound calling isn't set up on the platform yet (no LiveKit inbound trunk).")
    want = getattr(settings, "livekit_sip_inbound_trunk_id", "") or ""
    return next((t for t in trunks if t.sip_trunk_id == want), None) or trunks[0]


async def ensure_routing(number: str, *, signalwire: bool = False) -> None:
    """Make sure calls to `number` reach LiveKit and get our agent: number on the inbound trunk, agent on the rule."""
    if not settings.livekit_ready:
        raise InboundError("Voice isn't configured on the platform.")
    lk = _lk()
    try:
        trunk = await _inbound_trunk(lk, signalwire=signalwire)
        if signalwire:
            if number not in trunk.numbers or not trunk.auth_username or not trunk.auth_password:
                raise InboundError("Inbound routing for this number has not been securely provisioned yet.")
            try:
                fingerprint = json.loads(trunk.metadata or "{}").get("blacksync_inbound_auth_sha256", "")
                if not isinstance(fingerprint, str) or len(fingerprint) != 64:
                    raise ValueError("Missing fingerprint")
            except (ValueError, TypeError, AttributeError):
                raise InboundError("Secure inbound credential verification is not configured yet.") from None
            from app.services.signalwire import SignalWireError, verify_inbound_routing
            try:
                await verify_inbound_routing(number, trunk.auth_username, fingerprint)
            except SignalWireError as exc:
                raise InboundError(str(exc)) from exc
        if trunk.numbers and number not in trunk.numbers:
            await lk.sip.update_inbound_trunk_fields(trunk.sip_trunk_id, numbers=api.ListUpdate(add=[number]))
        agent_name = settings.livekit_agent_name or "closer"
        rules = (await lk.sip.list_dispatch_rule(api.ListSIPDispatchRuleRequest())).items
        rule = next((r for r in rules if not r.trunk_ids or trunk.sip_trunk_id in r.trunk_ids), None)
        meta = json.dumps({"call_type": "inbound"})
        if rule is None:
            await lk.sip.create_dispatch_rule(api.CreateSIPDispatchRuleRequest(
                rule=api.SIPDispatchRule(dispatch_rule_individual=api.SIPDispatchRuleIndividual(room_prefix="call-")),
                trunk_ids=[trunk.sip_trunk_id], name="BlackSync inbound",
                room_config=api.RoomConfiguration(agents=[api.RoomAgentDispatch(agent_name=agent_name, metadata=meta)])))
        elif not any(a.agent_name == agent_name for a in rule.room_config.agents):
            info = api.SIPDispatchRuleInfo()
            info.CopyFrom(rule)
            info.room_config.agents.append(api.RoomAgentDispatch(agent_name=agent_name, metadata=meta))
            await lk.sip.update_dispatch_rule(rule.sip_dispatch_rule_id, info)
            log.info("inbound_dispatch_agent_added", rule=rule.sip_dispatch_rule_id)
    finally:
        await lk.aclose()


async def campaign_number(db: AsyncSession, campaign: Campaign) -> PhoneNumber | None:
    if not campaign.phone_number_id:
        return None
    row = await db.get(PhoneNumber, campaign.phone_number_id)
    return row if row and row.org_id == campaign.org_id and row.status == "active" else None


async def activate(db: AsyncSession, campaign: Campaign) -> PhoneNumber:
    """Point the campaign's number at its agent (another live campaign on the number is paused)."""
    row = await campaign_number(db, campaign)
    if not row:
        raise InboundError("Pick one of your phone numbers for this inbound campaign.")
    if not campaign.agent_id:
        raise InboundError("Pick the agent that answers.")
    if row.inbound_campaign_id and row.inbound_campaign_id != campaign.id:
        other = await db.get(Campaign, row.inbound_campaign_id)
        if other and other.status == "running":
            other.status = "paused"
    if row.carrier == "signalwire":
        await ensure_routing(row.number, signalwire=True)
    elif row.carrier == "plivo":
        # Plivo numbers come in on their own trunk (Plivo Zentrunk → LiveKit), never the Twilio one.
        from app.services import plivo

        try:
            await plivo.route_inbound(row.number)
        except plivo.PlivoError as exc:
            raise InboundError(str(exc)) from exc
    else:
        await ensure_routing(row.number)
    row.inbound_agent_id, row.inbound_campaign_id = campaign.agent_id, campaign.id
    return row


async def deactivate(db: AsyncSession, campaign: Campaign) -> None:
    row = await campaign_number(db, campaign)
    if row and row.inbound_campaign_id == campaign.id:
        row.inbound_agent_id = row.inbound_campaign_id = None


async def _bandwidth_bridge(db: AsyncSession, to_number: str, from_number: str, room: str) -> dict | None:
    """An outbound call placed through Bandwidth arriving at LiveKit after the contact answered: hand back that
    call's prepared config (it's an outbound call, not a new inbound one)."""
    from app.services import bandwidth

    if not settings.bandwidth_ready:
        return None
    pending = bandwidth.take_bridge(to_number, from_number)
    if pending is None:
        return None
    call_id = uuid.UUID(pending["call_log_id"])
    now = datetime.now(timezone.utc)
    call = await db.get(CallLog, call_id)
    if call is None or call.ended_at is not None:
        return None
    call.livekit_room_name, call.answered_at, call.status = room, now, "connected"
    await db.commit()
    log.info("bandwidth_call_bridged", call_log_id=str(call_id), room=room)
    if pending.get("record_key"):
        import asyncio

        from app.services.outbound_call import _BACKGROUND, _start_recording

        task = asyncio.create_task(_start_recording(call_id, room, pending["record_key"]))
        _BACKGROUND.add(task)
        task.add_done_callback(_BACKGROUND.discard)
    return pending["metadata"]


async def original_called(db, row, trunk, original):
    from app.config import settings
    from app.services.external_numbers import active
    if original and trunk and trunk in settings.lc_trusted_trunks.replace(" ", "").split(","):
        if any(r.number == original and r.destination == row.number for r in await active(db, row.org_id)):
            return original


async def route_call(db: AsyncSession, to_number: str, from_number: str, room: str, trunk="", original="") -> dict | None:
    """The agent config + a new call log for an inbound call, or None when nobody answers this number.

    A number with a live inbound campaign is answered by that campaign's agent. Any other account number is
    answered when the caller is returning one of the account's outbound calls (Smart Callback Recognition, see
    services/callbacks): by the agent that called them, or the account's fallback agent."""
    import asyncio

    from app.agent.runtime import lead_variables
    from app.services import callbacks

    bridged = await _bandwidth_bridge(db, to_number, from_number, room)
    if bridged is not None:
        return bridged
    to_n = "+" + normalize_phone(to_number).lstrip("+") if to_number else ""
    row = (await db.execute(select(PhoneNumber).where(PhoneNumber.number == to_n, PhoneNumber.status == "active"))).scalar_one_or_none()
    if not row or not row.org_id:
        return None
    from app.models.account import Organization

    org = await db.get(Organization, row.org_id)
    if org is None:
        return None
    cb = callbacks.settings_for(org)
    caller = normalize_phone(from_number or "")
    # Caller lookup (connected CRM and/or the account's URL) runs alongside everything below.
    from app.services import caller_lookup

    lookup_cfg = caller_lookup.raw_settings(org)
    lookup_task = None
    if caller and (lookup_cfg["crm"] or lookup_cfg["url"]):
        budget = caller_lookup.HOLD_SECONDS if lookup_cfg["hold"] else caller_lookup.LOOKUP_SECONDS
        lookup_task = asyncio.create_task(caller_lookup.lookup(row.org_id, lookup_cfg, "+" + caller.lstrip("+"),
                                                               row.number, budget=budget))
    lookup_started = datetime.now(timezone.utc)
    match = None
    # Bandwidth numbers reach LiveKit only through the outbound-call bridge (a late hand-off isn't a callback).
    if cb["enabled"] and caller and row.carrier != "bandwidth":
        try:  # never hold the caller up for long: an unmatched callback still gets answered below
            match = await asyncio.wait_for(callbacks.find_match(db, row.org_id, caller, row.number, cb["window_days"]), 2.5)
        except Exception as exc:
            log.warning("callback_lookup_failed", to=row.number, error=f"{type(exc).__name__}: {str(exc)[:120]}")
            match = None

    via_campaign = bool(row.inbound_agent_id)
    agent = None
    if via_campaign:
        agent = await db.get(Agent, row.inbound_agent_id)
        if agent and agent.org_id != row.org_id:
            agent = None
    elif cb["enabled"]:
        agent = await callbacks.original_agent(db, row.org_id, match, cb)
    if agent is None:
        if lookup_task is not None:
            lookup_task.cancel()
        if match is not None and not via_campaign:
            await callbacks.record_missed(db, row.org_id, match, caller or from_number, row.number, room,
                                          "no agent is available to answer callbacks")
        return None

    from app.services.accounts import InsufficientCredits, ensure_can_call
    from app.services.billing.credits import reserve_for_call

    from app.services.entitlements import PlanLimit, check_agent_can_call

    try:
        if org.status == "suspended":
            ensure_can_call(org)  # a suspended account answers nothing
        await check_agent_can_call(db, org, agent)
        try:
            max_seconds, rate, reserved = await reserve_for_call(db, org, agent, agent.max_duration_seconds or 600)
        except PlanLimit:
            raise
        except InsufficientCredits:
            # Someone calling in is never turned away for credits: the agent answers, the call is billed as
            # usual and the balance can go below zero (outbound dialing stays stopped until it's topped up).
            from app.services.billing.credits import rate_for_agent

            max_seconds, rate, reserved = agent.max_duration_seconds or 600, await rate_for_agent(db, agent), 0
            log.info("inbound_call_on_overdraft", org_id=str(org.id), to=row.number)
    except InsufficientCredits as exc:
        log.warning("inbound_call_refused", to=row.number, reason=str(exc)[:120])
        if match is not None:
            await callbacks.record_missed(db, row.org_id, match, caller or from_number, row.number, room,
                                          "the account is out of calling credits")
        return None

    lead = None
    if match is not None:
        lead = match.lead  # None when the number matches several different contacts
    elif caller:
        lead = (await db.execute(select(Lead).where(Lead.org_id == row.org_id, Lead.phone == caller).limit(1))).scalar_one_or_none()
        if lead is None:  # one of a contact's other numbers (see lead_phones)
            lead = (await db.execute(select(Lead).where(
                Lead.org_id == row.org_id, cast(Lead.phones, String).like(f'%"{caller}"%')).limit(1))).scalar_one_or_none()
    campaign_id = row.inbound_campaign_id or (match.campaign.id if match and match.campaign and match.lead else None)
    now = datetime.now(timezone.utc)
    call = CallLog(id=uuid.uuid4(), org_id=row.org_id, agent_id=agent.id, lead_id=lead.id if lead else None,
                   campaign_id=campaign_id, call_type="inbound", livekit_room_name=room,
                   to_phone=row.number, from_phone=caller or from_number, status="connected", started_at=now, answered_at=now,
                   credits_reserved=reserved, credit_rate=rate,
                   callback_of=match.call.id if match and match.call else None,
                   callback_match=match.confidence if match else None)
    from app.services import recordings

    record_key = None
    if recordings.enabled_for(agent) and settings.recording_via_twilio:
        from app.services import twilio_recordings

        twilio_recordings.mark_pending(call)
    elif recordings.enabled_for(agent):
        record_key = recordings.key_for(row.org_id, call.id)
    forwarded = await original_called(db, row, trunk, original)
    if forwarded:
        call.original_dialed_number = forwarded
    db.add(call)
    if match is not None and caller:
        await callbacks.hold_redials(db, row.org_id, caller)
    await db.commit()
    if record_key:
        from app.services.outbound_call import _BACKGROUND, _start_recording

        task = asyncio.create_task(_start_recording(call.id, room, record_key))
        _BACKGROUND.add(task)
        task.add_done_callback(_BACKGROUND.discard)
    use_vars = lead is not None and (match is None or cb["use_variables"])
    variables = lead_variables(lead) if use_vars else {"phone": caller}
    if forwarded:
        variables["original_dialed_number"] = forwarded
    found, lookup_pending = None, False
    if lookup_task is not None:
        left = caller_lookup.LOOKUP_SECONDS - (datetime.now(timezone.utc) - lookup_started).total_seconds()
        done, _ = await asyncio.wait({lookup_task}, timeout=max(0.05, left))
        if done:
            try:
                found = lookup_task.result()
            except Exception:
                found = None
        elif lookup_cfg["hold"]:
            # Still looking: the agent says the hold line, and picks the answer up when it lands.
            lookup_pending = True
            call.extracted_data = {**(call.extracted_data or {}), "_caller_lookup": {"status": "pending"}}
            await db.commit()
            from app.services.outbound_call import _BACKGROUND

            late = asyncio.create_task(caller_lookup.finish_late(call.id, lookup_task))
            _BACKGROUND.add(late)
            late.add_done_callback(_BACKGROUND.discard)
        else:
            lookup_task.cancel()
    if found:
        variables = {**variables, **{k: v for k, v in found["variables"].items() if v}}
        call.extracted_data = {**(call.extracted_data or {}), "_caller_lookup": {
            "status": "found", "sources": found["sources"], "ms": found["ms"]}}
        await db.commit()
    log.info("inbound_call_routed", to=row.number, agent=agent.name, call_log_id=str(call.id), known_caller=bool(lead),
             callback=match.confidence if match else None, variables=sorted(variables)[:20])
    from app.agent.runtime import runtime_for
    cfg = await runtime_for(db, agent, secrets=True)
    cfg["max_duration_seconds"] = min(cfg.get("max_duration_seconds") or 600, max_seconds)
    if found:
        cfg["caller_lookup_brief"] = caller_lookup.brief(found)
    if lookup_pending:
        cfg["first_message"] = lookup_cfg["hold_line"] or caller_lookup.DEFAULT_HOLD_LINE
    if match is not None:
        info = callbacks.brief(match, org.name or "", cb)
        if not use_vars:
            info["first_name"] = ""
        cfg["callback"] = info
        if found and not info.get("first_name") and found["variables"].get("first_name"):
            info["first_name"] = found["variables"]["first_name"]
        if lookup_pending:
            pass  # the hold line stays; the callback greeting would promise a name we don't have yet
        elif not via_campaign or not (cfg.get("first_message") or "").strip():
            # The agent's own opening is written for calls it places ("Hi, this is Sofia calling about...").
            cfg["first_message"] = callbacks.greeting(info, cfg.get("language"))
    from app.services import telephony
    from app.services.outbound_call import outbound_trunk

    trunk_id = outbound_trunk(await telephony.carrier_of(db, row.org_id, row.number))
    return {"agent": cfg, "agent_id": str(agent.id), "call_type": "inbound",
            "call_log_id": str(call.id), "variables": variables,
            **({"lookup_pending": True} if lookup_pending else {}),
            # How the worker dials a teammate for a warm transfer: out through this number's carrier.
            **({"dial": {"trunk_id": trunk_id, "from": row.number}} if trunk_id else {})}
