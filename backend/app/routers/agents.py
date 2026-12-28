"""
Agents router — create/configure voice agents and test them
(text playground, browser voice call, phone call).
"""

from __future__ import annotations

import uuid

import httpx
import structlog
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select, update

from app.agent.models import RUNTIME_DEFAULT_MODEL
from app.agent.runtime import agent_to_runtime
from app.agent.templates import TEMPLATES, get_template
from app.agent.voices import DEFAULT_VOICE_ID
from app.models.agent import Agent
from app.models.call_log import CallLog
from app.services.accounts import InsufficientCredits
from app.services.auth import Context, CtxDep, DbDep
from app.services.entitlements import PlanLimit

log = structlog.get_logger(__name__)
router = APIRouter(prefix="/api/agents", tags=["agents"])

_EDITABLE = (
    "name", "description", "status", "system_prompt", "first_message", "knowledge_base",
    "language", "llm_model", "temperature", "voice_id", "voice_speed", "voice_tuning", "background_audio",
    "enable_booking", "calendar_provider", "calcom_event_type_id", "calendar_timezone", "transfer_number", "max_duration_seconds",
    "voicemail_action", "voicemail_message", "screener_action",
    "transfer_mode", "transfer_handoff", "transfer_ring_seconds",
    "extraction_fields", "success_criteria", "builder", "ai_disclosure", "caller_number", "record_calls",
    "opener_variants", "fact_card_overrides",
)
MAX_OPENER_VARIANTS = 3


# ── Schemas ───────────────────────────────────────────────────────────────────


class ExtractionField(BaseModel):
    name: str
    description: str = ""


class Pronunciation(BaseModel):
    word: str = Field(max_length=60)
    say: str = Field(max_length=120)


class VoiceTuning(BaseModel):
    voicemail_min_connected_seconds: float = Field(default=8.0, ge=0, le=60)  # the worker never goes under 8
    volume: float = Field(default=1.0, ge=0.5, le=2)
    tone: str = Field(default="", pattern="^(|warm|upbeat|calm|friendly|empathetic)$")
    expressions_enabled: bool = False
    expression_mode: str = Field(default="script", pattern="^(script|automatic)$")
    delivery_style: str = Field(default="natural", pattern="^(natural|warm|calm|confident|custom)$")
    delivery_direction: str = Field(default="", max_length=500)
    automatic_laughter: bool = False
    default_emotion: str = ""

    @field_validator("default_emotion")
    @classmethod
    def _emotion(cls, value: str) -> str:
        from app.agent.expressions import EMOTIONS
        if value and value not in EMOTIONS:
            raise ValueError("Choose a supported voice emotion")
        return value

    # 0–1. Defaults reproduce the worker's standard turn-taking.
    responsiveness: float = Field(default=0.75, ge=0, le=1)
    # Seconds the agent waits after the caller stops talking before it answers. Unset: from responsiveness.
    reply_delay_seconds: float | None = Field(default=None, ge=0.1, le=2.0)
    interruption: float = Field(default=0.75, ge=0, le=1)
    pronunciations: list[Pronunciation] = Field(default_factory=list, max_length=50)

    @field_validator("pronunciations")
    @classmethod
    def _drop_blank(cls, v: list[Pronunciation]) -> list[Pronunciation]:
        return [p for p in v if p.word.strip() and p.say.strip()]

    # Extra names and terms for speech-to-text to listen for (the call's own names are added automatically).
    keyterms: list[str] = Field(default_factory=list, max_length=40)
    # BSA speech recognition (Deepgram Flux) on English calls. None = on (the default); False = standard model.
    bsa_stt: bool | None = None
    # Hide card and social security numbers before the agent hears them (uses the standard model, which can).
    live_number_hiding: bool = False
    stt_model: str = Field(default="", pattern="^(|nova-3|flux)$")  # older setting, read as bsa_stt

    @field_validator("keyterms")
    @classmethod
    def _clean_terms(cls, v: list[str]) -> list[str]:
        out = []
        for t in v:
            t = " ".join(str(t or "").split())[:50]
            if t and t.lower() not in {x.lower() for x in out}:
                out.append(t)
        return out


class AgentCreate(BaseModel):
    template: str = "blank"
    name: str | None = None


class AgentUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    status: str | None = None
    system_prompt: str | None = None
    first_message: str | None = None
    opener_variants: list[str] | None = None
    fact_card_overrides: dict | None = None
    knowledge_base: str | None = None
    language: str | None = None
    llm_model: str | None = None
    temperature: float | None = Field(default=None, ge=0, le=2)
    voice_id: str | None = None
    voice_speed: float | None = Field(default=None, ge=0.5, le=2)
    voice_tuning: VoiceTuning | None = None
    background_audio: bool | None = None
    enable_booking: bool | None = None
    calendar_provider: str | None = Field(default=None, pattern="^(calcom|calendly|ghl|google|outlook)$")
    calcom_event_type_id: str | None = Field(default=None, max_length=64)
    # Write-only: "" removes the saved key.
    calcom_api_key: str | None = Field(default=None, max_length=200)
    calendar_timezone: str | None = Field(default=None, max_length=64)
    calendar_all_agents: bool | None = None  # copy this agent's calendar to every agent (and new ones)
    transfer_number: str | None = None
    voicemail_action: str | None = Field(default=None, pattern="^(hang_up|leave_message|ignore)$")
    voicemail_message: str | None = Field(default=None, max_length=1000)
    screener_action: str | None = Field(default=None, pattern="^(answer|introduce|hang_up)$")
    transfer_mode: str | None = Field(default=None, pattern="^(cold|warm)$")
    transfer_handoff: str | None = Field(default=None, max_length=1000)
    transfer_ring_seconds: int | None = Field(default=None, ge=10, le=45)
    max_duration_seconds: int | None = Field(default=None, ge=30, le=3600)
    extraction_fields: list[ExtractionField] | None = None
    success_criteria: str | None = None
    builder: dict | None = None
    ai_disclosure: bool | None = None
    caller_number: str | None = None
    record_calls: bool | None = None
    specialty: str | None = Field(default=None, max_length=60)


class ChatMessage(BaseModel):
    role: str
    content: str


class ChatRequest(BaseModel):
    messages: list[ChatMessage] = []
    variables: dict = {}
    state: dict = {}


class WebCallRequest(BaseModel):
    variables: dict = {}
    # Browser tests aren't recorded unless the tester ticks "Record this call".
    record: bool = False


class PhoneCallRequest(BaseModel):
    to_phone: str
    name: str = ""
    # One of the account's numbers to call from; empty = the agent's caller ID (or the account default).
    from_number: str = ""
    # The person confirmed calling a do-not-call number anyway (logged as the business's decision).
    override_dnc: bool = False


def catalog_specialty(a: Agent) -> str | None:
    from app.agent.catalog import specialty_label

    return specialty_label(a)


def agent_to_dict(a: Agent, stats: dict | None = None) -> dict:
    d = {
        "id": str(a.id),
        "template": a.template,
        **{k: getattr(a, k) for k in _EDITABLE},
        "extraction_fields": a.extraction_fields or [],
        "opener_variants": a.opener_variants or [],
        "fact_card_overrides": a.fact_card_overrides or {},
        "voice_tuning": a.voice_tuning or {},
        "calendar_timezone": a.calendar_timezone or "",
        "voicemail_action": a.voicemail_action or "hang_up",
        "voicemail_message": a.voicemail_message or "",
        "screener_action": a.screener_action or "answer",
        "transfer_mode": a.transfer_mode or "warm",
        "transfer_handoff": a.transfer_handoff or "",
        "transfer_ring_seconds": a.transfer_ring_seconds or 20,
        "pinned": bool(a.pinned),
        "folder": a.folder or "",
        "calcom_key_set": bool(a.calcom_api_key_enc),
        "calendar_provider": a.calendar_provider or "calcom",
        "ai_disclosure": a.ai_disclosure is not False,
        "caller_number": a.caller_number or "",
        "specialty": catalog_specialty(a) or "",
        "specialty_custom": bool(a.specialty_custom),
        "record_calls": a.record_calls is not False,
        "created_at": a.created_at.isoformat() if a.created_at else None,
        "updated_at": a.updated_at.isoformat() if a.updated_at else None,
    }
    if stats is not None:
        d["stats"] = stats
    return d


async def _get_agent(db, ctx: Context, agent_id: uuid.UUID) -> Agent:
    agent = await db.get(Agent, agent_id)
    if not agent or agent.org_id != ctx.org.id:
        raise HTTPException(status_code=404, detail="Agent not found")
    return agent


def new_agent_from_template(key: str, name: str | None = None) -> Agent:
    t = get_template(key)
    return Agent(
        id=uuid.uuid4(),
        template=t["template"],
        name=name or t["name"],
        description=t["description"],
        system_prompt=t["system_prompt"],
        first_message=t["first_message"],
        knowledge_base=t["knowledge_base"],
        extraction_fields=t["extraction_fields"],
        success_criteria=t["success_criteria"],
        enable_booking=t["enable_booking"],
        llm_model=t.get("llm_model", RUNTIME_DEFAULT_MODEL),
        voice_id=t.get("voice_id", DEFAULT_VOICE_ID),
        **({"max_duration_seconds": t["max_duration_seconds"]} if t.get("max_duration_seconds") else {}),
    )


# ── Routes ────────────────────────────────────────────────────────────────────


@router.get("/templates/list")
async def list_templates(_: CtxDep):
    return [{k: t[k] for k in ("template", "name", "description", "enable_booking")} for t in TEMPLATES if not t.get("hidden")]


@router.get("/")
async def list_agents(ctx: CtxDep, db: DbDep):
    agents = (await db.execute(
        select(Agent).where(Agent.org_id == ctx.org.id)
        .order_by(func.coalesce(Agent.pinned, False).desc(), Agent.created_at.desc())
    )).scalars().all()
    rows = await db.execute(
        select(CallLog.agent_id, func.count(), func.coalesce(func.sum(CallLog.duration_seconds), 0))
        .where(CallLog.org_id == ctx.org.id, CallLog.agent_id.isnot(None))
        .group_by(CallLog.agent_id)
    )
    stats = {r[0]: {"calls": r[1], "seconds": int(r[2] or 0)} for r in rows}
    return [agent_to_dict(a, stats.get(a.id, {"calls": 0, "seconds": 0})) for a in agents]


@router.post("/", status_code=201)
async def create_agent(body: AgentCreate, ctx: CtxDep, db: DbDep):
    from app.services import entitlements

    agent = new_agent_from_template(body.template, body.name)
    if (agent.status or "active") == "active" and agent.template not in entitlements.EXEMPT_TEMPLATES:
        await entitlements.check_agent_activation(db, ctx.org)
    agent.org_id = ctx.org.id
    from app.services import agent_calendar

    await agent_calendar.apply_default(db, agent)
    db.add(agent)
    await db.commit()
    log.info("agent_created", agent_id=str(agent.id), template=body.template)
    return agent_to_dict(agent)


@router.get("/{agent_id}")
async def get_agent(agent_id: uuid.UUID, ctx: CtxDep, db: DbDep):
    return agent_to_dict(await _get_agent(db, ctx, agent_id))


def _prompt_state(agent) -> tuple:
    return (agent.system_prompt or "", agent.first_message or "", (agent.builder or {}).get("sections"))


@router.patch("/{agent_id}")
async def update_agent(agent_id: uuid.UUID, body: AgentUpdate, ctx: CtxDep, db: DbDep):
    from app.services.agent_versions import ensure_baseline, snapshot

    agent = await _get_agent(db, ctx, agent_id)
    before = _prompt_state(agent)
    changes = {k: v for k, v in body.model_dump(exclude_unset=True).items() if v is not None}
    from app.agent.models import MISTRAL_MODELS, requires_unlock

    # An account with its own Mistral key can pick Mistral models (they run on its key).
    own_key = changes.get("llm_model") in MISTRAL_MODELS and bool((ctx.org.llm_settings or {}).get("mistral_key_enc"))
    if (changes.get("llm_model") and changes["llm_model"] != agent.llm_model
            and requires_unlock(changes["llm_model"]) and not ctx.org.models_unlocked and not own_key):
        raise HTTPException(status_code=403, detail="That model is available on request. Contact support to unlock it.")
    if "transfer_number" in changes:
        from app.services.outbound_call import validate_e164
        try:
            changes["transfer_number"] = validate_e164(changes["transfer_number"]) if changes["transfer_number"].strip() else ""
        except ValueError:
            raise HTTPException(status_code=422, detail="Enter a valid transfer phone number, for example +14155550123.") from None
    if changes.get("voice_id"):
        from app.models.account_voice import AccountVoice

        clone = (await db.execute(select(AccountVoice).where(AccountVoice.voice_id == changes["voice_id"]))).scalar_one_or_none()
        if clone is not None and clone.org_id != agent.org_id:
            raise HTTPException(status_code=403, detail="That voice belongs to another account.")
    if {"voice_id", "voice_speed"} & changes.keys():
        from app.agent.elevenlabs_tts import is_elevenlabs_voice, provider_voice_id, voice_settings
        selected_voice = changes.get("voice_id", agent.voice_id)
        if is_elevenlabs_voice(selected_voice):
            try:
                provider_voice_id(selected_voice)
                voice_settings(changes.get("voice_speed", agent.voice_speed or 1.0))
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
    if changes.get("status") == "active" and agent.status != "active":
        from app.services import entitlements

        if agent.template not in entitlements.EXEMPT_TEMPLATES:
            await entitlements.check_agent_activation(db, ctx.org, agent.id)
    if "fact_card_overrides" in changes:
        from app.agent.brain import clean_card

        changes["fact_card_overrides"] = {k: v for k, v in clean_card(changes["fact_card_overrides"]).items()
                                          if k != "needs_review"} or None
    if "opener_variants" in changes:
        lines = [" ".join(str(x or "").split())[:600] for x in changes["opener_variants"]]
        lines = [x for x in lines if x]
        if len(lines) > MAX_OPENER_VARIANTS:
            raise HTTPException(status_code=422, detail=f"Test up to {MAX_OPENER_VARIANTS} other openers at a time.")
        changes["opener_variants"] = lines or None
    # Guardrails: a live agent can't be saved into a state where it can't hold a call.
    will_be_live = changes.get("status", agent.status) == "active"
    if will_be_live and "system_prompt" in changes and not (changes["system_prompt"] or "").strip():
        raise HTTPException(status_code=422, detail="A live agent needs a script. Write the system prompt, "
                                                    "restore an earlier version from History, or pause the agent first.")
    if "voice_id" in changes and not (changes["voice_id"] or "").strip():
        raise HTTPException(status_code=422, detail="Pick a voice for the agent.")
    if {"system_prompt", "first_message", "builder"} & changes.keys():
        await ensure_baseline(db, agent)
    if "builder" in changes and isinstance(agent.builder, dict):
        # Generator-owned metadata can't be dropped or rewritten from the editor.
        for key in ("schema", "spec", "quality", "generation"):
            if key in agent.builder:
                changes["builder"][key] = agent.builder[key]
    if "specialty" in body.model_dump(exclude_unset=True):
        # A person naming the specialty locks it; clearing it goes back to the inferred one.
        # Re-sending the current label (a normal editor save) changes nothing.
        label = (body.specialty or "").strip()[:60]
        if label != (catalog_specialty(agent) or ""):
            agent.specialty, agent.specialty_custom = (label, True) if label else (None, None)
        changes.pop("specialty", None)
    if "calcom_api_key" in changes:
        from app.services import secret_store

        key = changes.pop("calcom_api_key").strip()
        if key:
            try:
                agent.calcom_api_key_enc = secret_store.encrypt_value(key)
            except secret_store.SecretStoreError as exc:
                raise HTTPException(status_code=503, detail=str(exc)) from exc
        else:
            agent.calcom_api_key_enc = None
    if "calendar_timezone" in changes:
        from app.services.calendar import valid_timezone

        tz = changes["calendar_timezone"].strip()
        if tz and not valid_timezone(tz):
            raise HTTPException(status_code=400, detail="Unknown time zone. Use a name like America/New_York.")
        changes["calendar_timezone"] = tz or None
    if "calcom_event_type_id" in changes:
        changes["calcom_event_type_id"] = changes["calcom_event_type_id"].strip()
    if "caller_number" in changes:
        from app.services import telephony

        if changes["caller_number"]:
            owned = {n.number for n in await telephony.outbound_numbers(db, ctx.org.id)}
            if changes["caller_number"] not in owned:
                raise HTTPException(status_code=400, detail="That number isn't on this account.")
        else:
            changes["caller_number"] = None
    everywhere = changes.pop("calendar_all_agents", False)
    for key, value in changes.items():
        setattr(agent, key, value)
    if _prompt_state(agent) != before:
        await snapshot(db, agent, "edited", ctx.user.id)
    if everywhere and agent.calcom_event_type_id:
        from app.services import agent_calendar

        n = await agent_calendar.use_everywhere(db, ctx.org.id, agent)
        log.info("calendar_copied_to_agents", org_id=str(ctx.org.id), agents=n)
    await db.commit()
    await db.refresh(agent)
    return agent_to_dict(agent)


class CalendlyIn(BaseModel):
    api_key: str = Field(default="", max_length=400)  # blank: use the token already saved on this agent


@router.post("/{agent_id}/calendly/event-types")
async def calendly_event_types(agent_id: uuid.UUID, body: CalendlyIn, ctx: CtxDep, db: DbDep):
    """The event types a Calendly token can book, to pick one in the editor (nothing is saved here)."""
    from app.services.calendar import calendly_event_types as list_types
    from app.services.secret_store import decrypt_value

    agent = await _get_agent(db, ctx, agent_id)
    key = body.api_key.strip()
    if not key and agent.calendar_provider == "calendly":
        key = decrypt_value(agent.calcom_api_key_enc) or ""
    if not key:  # Calendly connected under Integrations (sign-in): use that connection
        from app.services import apps
        from app.services.calendar import CalendarUnavailable

        try:
            key = await apps.calendly_token(db, ctx.org.id)
        except CalendarUnavailable:
            key = ""
    if not key:
        raise HTTPException(status_code=400, detail="Connect Calendly under Integrations, or paste a personal access token.")
    try:
        return {"event_types": await list_types(key)}
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in (401, 403):
            raise HTTPException(status_code=400, detail="Calendly didn't accept that token. Create a personal access "
                                "token under Calendly → Integrations → API & Webhooks.") from exc
        raise HTTPException(status_code=502, detail="Couldn't reach Calendly. Try again.") from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail="Couldn't reach Calendly. Try again.") from exc


@router.post("/{agent_id}/calcom/event-types")
async def calcom_event_types(agent_id: uuid.UUID, body: CalendlyIn, ctx: CtxDep, db: DbDep):
    """The event types a Cal.com key can book, to pick one in the editor (nothing is saved here)."""
    from app.services.calendar import calcom_event_types as list_types
    from app.services.secret_store import decrypt_value

    agent = await _get_agent(db, ctx, agent_id)
    key = body.api_key.strip()
    if not key and (agent.calendar_provider or "calcom") == "calcom":
        key = decrypt_value(agent.calcom_api_key_enc) or ""
    if not key:
        raise HTTPException(status_code=400, detail="Paste your Cal.com API key first.")
    try:
        return {"event_types": await list_types(key)}
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in (401, 403):
            raise HTTPException(status_code=400, detail="Cal.com didn't accept that key. Create one under Cal.com → "
                                "Settings → Developer → API keys.") from exc
        raise HTTPException(status_code=502, detail="Couldn't reach Cal.com. Try again.") from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail="Couldn't reach Cal.com. Try again.") from exc


_NOT_REACHED = {"no_answer", "voicemail", "failed", "busy", "screened", None}


@router.get("/{agent_id}/openers")
async def opener_results(agent_id: uuid.UUID, ctx: CtxDep, db: DbDep, days: int = 30):
    """Opener A/B test results: how each first line did on outbound calls that reached a person."""
    from datetime import datetime, timedelta, timezone

    agent = await _get_agent(db, ctx, agent_id)
    since = datetime.now(timezone.utc) - timedelta(days=max(1, min(days, 365)))
    rows = (await db.execute(select(CallLog.opener_variant, CallLog.outcome, CallLog.duration_seconds).where(
        CallLog.agent_id == agent.id, CallLog.opener_variant.is_not(None), CallLog.started_at >= since).limit(20000))).all()
    lines = [agent.first_message or ""] + list(agent.opener_variants or [])
    out = [{"variant": i, "line": line, "placed": 0, "reached": 0, "hung_up_early": 0, "conversations": 0,
            "meetings": 0} for i, line in enumerate(lines)]
    for variant, outcome, secs in rows:
        if variant is None or variant >= len(out):
            continue  # an opener that has since been removed
        r = out[variant]
        r["placed"] += 1
        if outcome in _NOT_REACHED:
            continue
        r["reached"] += 1
        secs = secs or 0
        if secs < 15:
            r["hung_up_early"] += 1
        if secs >= 30:
            r["conversations"] += 1
        if outcome == "meeting_booked":
            r["meetings"] += 1
    for r in out:
        n = r["reached"]
        r["conversation_rate"] = round(r["conversations"] / n, 3) if n else None
        r["early_hangup_rate"] = round(r["hung_up_early"] / n, 3) if n else None
    ready = [r for r in out if r["reached"] >= 30]
    leader = max(ready, key=lambda r: r["conversation_rate"]) if len(ready) >= 2 else None
    return {"days": days, "variants": out, "leader": leader["variant"] if leader else None,
            "note": None if leader else "Results firm up after about 30 answered calls per opener."}


@router.get("/{agent_id}/versions")
async def list_versions(agent_id: uuid.UUID, ctx: CtxDep, db: DbDep):
    from app.models.playbook import AgentVersion
    from app.services.agent_versions import version_to_dict

    agent = await _get_agent(db, ctx, agent_id)
    rows = (await db.execute(select(AgentVersion).where(AgentVersion.agent_id == agent.id, AgentVersion.org_id == ctx.org.id)
                             .order_by(AgentVersion.version.desc()))).scalars().all()
    return {"versions": [version_to_dict(v) for v in rows]}


async def _get_version(db, ctx: Context, agent_id: uuid.UUID, version_id: uuid.UUID):
    from app.models.playbook import AgentVersion

    agent = await _get_agent(db, ctx, agent_id)
    v = await db.get(AgentVersion, version_id)
    if not v or v.agent_id != agent.id or v.org_id != ctx.org.id:
        raise HTTPException(status_code=404, detail="Version not found")
    return agent, v


@router.get("/{agent_id}/versions/{version_id}")
async def get_version(agent_id: uuid.UUID, version_id: uuid.UUID, ctx: CtxDep, db: DbDep):
    from app.services.agent_versions import version_to_dict

    _, v = await _get_version(db, ctx, agent_id, version_id)
    return version_to_dict(v, full=True)


@router.post("/{agent_id}/versions/{version_id}/restore")
async def restore_version(agent_id: uuid.UUID, version_id: uuid.UUID, ctx: CtxDep, db: DbDep):
    from app.services.agent_versions import snapshot

    agent, v = await _get_version(db, ctx, agent_id, version_id)
    agent.system_prompt = v.system_prompt
    agent.first_message = v.first_message
    if v.sections is not None:
        agent.builder = {**(agent.builder or {}), "sections": dict(v.sections)}
    await snapshot(db, agent, "restored", ctx.user.id, note=f"Restored version {v.version}")
    await db.commit()
    await db.refresh(agent)
    return agent_to_dict(agent)


class PinRequest(BaseModel):
    pinned: bool


class FolderRequest(BaseModel):
    folder: str = ""  # "demo" or "" (the main list)


@router.post("/{agent_id}/folder")
async def set_agent_folder(agent_id: uuid.UUID, body: FolderRequest, ctx: CtxDep, db: DbDep):
    """Move an agent into the Demos folder or back to the main list. Only where it's listed changes."""
    if body.folder not in ("", "demo"):
        raise HTTPException(status_code=400, detail="Folder is 'demo' or empty.")
    agent = await _get_agent(db, ctx, agent_id)
    await db.execute(update(Agent).where(Agent.id == agent.id)
                     .values(folder=body.folder or None, updated_at=agent.updated_at))
    await db.commit()
    return {"folder": body.folder}


@router.post("/{agent_id}/pin")
async def pin_agent(agent_id: uuid.UUID, body: PinRequest, ctx: CtxDep, db: DbDep):
    agent = await _get_agent(db, ctx, agent_id)
    # Pinning isn't an edit: keep "edited …" as it was.
    await db.execute(update(Agent).where(Agent.id == agent.id)
                     .values(pinned=body.pinned or None, updated_at=agent.updated_at))
    await db.commit()
    await db.refresh(agent)
    return {"pinned": bool(agent.pinned)}


@router.post("/{agent_id}/duplicate", status_code=201)
async def duplicate_agent(agent_id: uuid.UUID, ctx: CtxDep, db: DbDep):
    from app.services import entitlements

    src = await _get_agent(db, ctx, agent_id)
    if (src.status or "active") == "active":
        await entitlements.check_agent_activation(db, ctx.org)
    copy = Agent(id=uuid.uuid4(), org_id=ctx.org.id, template=src.template,
                 **{k: getattr(src, k) for k in _EDITABLE}, calcom_api_key_enc=src.calcom_api_key_enc)
    copy.name = f"{src.name} (copy)"
    db.add(copy)
    await db.commit()
    return agent_to_dict(copy)


@router.delete("/{agent_id}", status_code=204)
async def delete_agent(agent_id: uuid.UUID, ctx: CtxDep, db: DbDep):
    agent = await _get_agent(db, ctx, agent_id)
    await db.delete(agent)
    await db.commit()


class StressTestRequest(BaseModel):
    variables: dict = {}
    scenarios: list[str] = []


_stress_runs: dict[str, list[float]] = {}
STRESS_RUNS_PER_DAY = 20  # each run is ~8 simulated calls on the platform's model credits


@router.post("/{agent_id}/stress-test")
async def stress_test_agent(agent_id: uuid.UUID, body: StressTestRequest, ctx: CtxDep, db: DbDep):
    """Simulated callers put the agent through tricky situations in text; each call is graded."""
    import time

    from app.services import stress_test
    from app.services.llm import LLMNotConfigured

    agent = await _get_agent(db, ctx, agent_id)
    now = time.time()
    recent = [t for t in _stress_runs.get(str(ctx.org.id), []) if now - t < 86400]
    if len(recent) >= STRESS_RUNS_PER_DAY:
        raise HTTPException(status_code=429, detail="Daily stress-test limit reached. Try again tomorrow.")
    _stress_runs[str(ctx.org.id)] = [*recent, now]
    variables = {"name": "Jordan", "first_name": "Jordan", "full_name": "Jordan Lee", **body.variables}
    try:
        out = await stress_test.run(agent_to_runtime(agent, secrets=True), variables, body.scenarios or None)
    except LLMNotConfigured as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    # Keep the run so it can be reopened later (results only live in the tab otherwise).
    from app.models.stress_test import StressTestRun

    row = StressTestRun(org_id=ctx.org.id, agent_id=agent.id, user_id=ctx.user.id, passed=out["passed"],
                        total=out["total"], cost_usd=out["usage"]["cost_usd"], usage=out["usage"], results=out["results"])
    db.add(row)
    await db.commit()
    return _run_out(row, full=True, staff=ctx.user.is_superadmin)


def _run_out(r, full: bool = False, staff: bool = False) -> dict:
    """What a run cost us in model usage is internal: only BlackSync staff see it."""
    out = {"id": str(r.id), "created_at": r.created_at.isoformat() if r.created_at else None, "passed": r.passed,
           "total": r.total}
    if staff:
        out["cost_usd"] = r.cost_usd
    if full:
        out["results"] = r.results or []
        if staff:
            out["usage"] = r.usage or {}
    return out


@router.get("/{agent_id}/stress-tests")
async def list_stress_tests(agent_id: uuid.UUID, ctx: CtxDep, db: DbDep):
    """This agent's recent stress-test runs, newest first."""
    from app.models.stress_test import StressTestRun

    agent = await _get_agent(db, ctx, agent_id)
    rows = (await db.execute(select(StressTestRun).where(StressTestRun.org_id == ctx.org.id, StressTestRun.agent_id == agent.id)
                             .order_by(StressTestRun.created_at.desc()).limit(20))).scalars().all()
    return {"runs": [_run_out(r, staff=ctx.user.is_superadmin) for r in rows]}


@router.get("/{agent_id}/stress-tests/{run_id}")
async def get_stress_test(agent_id: uuid.UUID, run_id: uuid.UUID, ctx: CtxDep, db: DbDep):
    from app.models.stress_test import StressTestRun

    agent = await _get_agent(db, ctx, agent_id)
    row = await db.get(StressTestRun, run_id)
    if not row or row.org_id != ctx.org.id or row.agent_id != agent.id:
        raise HTTPException(status_code=404, detail="Stress test not found")
    return _run_out(row, full=True, staff=ctx.user.is_superadmin)


@router.post("/{agent_id}/chat")
async def chat_with_agent(agent_id: uuid.UUID, body: ChatRequest, ctx: CtxDep, db: DbDep):
    """Text playground — same prompt, knowledge and tools as the voice agent."""
    from app.services.llm import LLMNotConfigured, playground_reply

    agent = await _get_agent(db, ctx, agent_id)
    try:
        return await playground_reply(
            agent_to_runtime(agent, secrets=True),
            {"name": "there", **body.variables},
            [m.model_dump() for m in body.messages],
            body.state,
        )
    except LLMNotConfigured as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        log.warning("playground_failed", error=str(exc))
        raise HTTPException(status_code=502, detail=str(exc))


@router.post("/{agent_id}/web-call")
async def start_web_call(agent_id: uuid.UUID, body: WebCallRequest, ctx: CtxDep, db: DbDep):
    """Browser voice test — returns a LiveKit URL + token for livekit-client."""
    from app.services.outbound_call import CallSetupError, call_service

    from app.services.billing.credits import ensure_can_test

    agent = await _get_agent(db, ctx, agent_id)
    try:
        await ensure_can_test(db, ctx.org)
        return await call_service.start_web_call(agent, db, body.variables, record=body.record)
    except InsufficientCredits as exc:
        raise HTTPException(status_code=402, detail=str(exc))
    except CallSetupError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        log.error("web_call_failed", error=str(exc))
        raise HTTPException(status_code=502, detail=f"Could not start web call: {exc}")


@router.post("/{agent_id}/phone-call")
async def start_phone_call(agent_id: uuid.UUID, body: PhoneCallRequest, ctx: CtxDep, db: DbDep):
    """Have the agent call a phone number right now (e.g. your own mobile)."""
    from app.services.outbound_call import CallSetupError, call_service

    from app.services.outbound_call import DoNotCallBlocked

    agent = await _get_agent(db, ctx, agent_id)
    override = {"user_id": str(ctx.user.id), "email": getattr(ctx.user, "email", "") or ""} if body.override_dnc else None
    try:
        call = await call_service.dispatch_call(None, db, agent=agent, to_phone=body.to_phone,
                                                from_number=body.from_number.strip() or None, dnc_override=override)
    except DoNotCallBlocked as exc:
        raise HTTPException(status_code=409, detail={
            "code": "do_not_call", "message": str(exc),
            "override": "This number is on your do-not-call list. You can still call it yourself: the call is logged "
                        "as your business's decision, not BlackSync's."})
    except PlanLimit as exc:
        raise exc.http()
    except InsufficientCredits as exc:
        raise HTTPException(status_code=402, detail=str(exc))
    except (CallSetupError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        log.error("phone_call_failed", error=str(exc))
        raise HTTPException(status_code=502, detail=f"Could not place call: {exc}")
    return {"call_id": str(call.id), "room": call.livekit_room_name, "status": call.status}
