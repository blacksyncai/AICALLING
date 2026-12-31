"""
BlackSync — AI voice-agent platform API (FastAPI).

Start with:
    uvicorn main:app --reload --port 8000

Agent worker is a SEPARATE process:
    python agent_worker.py dev
"""

from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import settings
from app.routers import white_label
from app.routers import account_tree
from app.database import create_all_tables
from app.routers import (
    number_registration, account, activity, admin, agent_builder, agents, analytics, auth, billing, business_profile, calendar, calls, onboarding, campaigns, contacts, crm, integrations, radar, radar_automations, internal, lead_finder, track_desk, recording_links, meetings, phone_numbers, speech,
    public_api, search, sparky, support, voice_samples,
    settings as settings_router,
)

log = structlog.get_logger(__name__)
_STARTED_AT = __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat(timespec="seconds")


# ── Lifespan (startup / shutdown) ─────────────────────────────────────────────


@asynccontextmanager
async def lifespan(app: FastAPI):
    log.info("pounce_starting", environment=settings.environment)
    await create_all_tables()
    log.info("database_tables_ready")
    try:
        from app.database import AsyncSessionLocal as _S
        from app.services.support.kb_seed import seed as _seed_help
        async with _S() as _db:
            await _seed_help(_db)
    except Exception as exc:
        log.warning("help_center_seed_failed", error=str(exc)[:200])
    from app.database import AsyncSessionLocal
    from app.services.accounts import bootstrap
    from app.services.auth import load_signing_key
    async with AsyncSessionLocal() as db:
        await load_signing_key(db)
        await bootstrap(db)
    from app.services import secret_store
    async with AsyncSessionLocal() as db:
        await secret_store.load_all(db)
    from app.services.playbooks import seed_playbooks
    async with AsyncSessionLocal() as db:
        try:
            await seed_playbooks(db)
        except Exception as exc:  # never block startup on the reference library
            log.warning("playbook_seed_failed", error=str(exc))
    from app.routers.business_profile import start_refresh_loop
    refresh_task = start_refresh_loop()
    from app.services.crm.sync import start_poll_loop
    crm_task = start_poll_loop()
    from app.services.external_numbers import worker as lc_worker
    lc_task = asyncio.create_task(lc_worker()) if settings.run_startup_jobs else None
    from app.services.crm.automations import start_worker
    radar_task = start_worker() if settings.run_startup_jobs else asyncio.create_task(asyncio.sleep(0))
    from app.services import phone_pack
    pack_task = phone_pack.start_worker() if settings.run_startup_jobs else asyncio.create_task(asyncio.sleep(0))
    from app.services.billing import manual_plans
    manual_plan_task = manual_plans.start_worker() if settings.run_startup_jobs else asyncio.create_task(asyncio.sleep(0))
    from app.services.track_desk import start_worker as start_track_desk
    track_desk_task = start_track_desk() if settings.run_startup_jobs else asyncio.create_task(asyncio.sleep(0))
    from app.services.call_alerts import start_worker as start_alerts
    alert_task = start_alerts() if settings.run_startup_jobs else asyncio.create_task(asyncio.sleep(0))
    from app.services.texting import start_worker as start_texting
    texting_task = start_texting() if settings.run_startup_jobs else asyncio.create_task(asyncio.sleep(0))
    from app.services import prospector
    prospector_task = prospector.start_worker() if settings.run_startup_jobs else asyncio.create_task(asyncio.sleep(0))
    from app.services.sparky_extras import start_worker as start_sparky_reports
    sparky_report_task = start_sparky_reports() if settings.run_startup_jobs else asyncio.create_task(asyncio.sleep(0))
    from app.services.outbound_call import fix_mislabeled_outcomes
    from app.services.outbound_call import repair_contact_statuses

    async def _repairs():
        try:
            from app.services.call_corrections import send_maxwell_reminder
            await send_maxwell_reminder()
        except Exception as exc:
            log.warning("reminder_send_failed", error=str(exc)[:300])
        try:
            from app.services.billing.promos import ensure_maxwell_stripe_code
            await ensure_maxwell_stripe_code()
        except Exception as exc:
            from app.services.billing.promos import MAXWELL_STRIPE
            MAXWELL_STRIPE.update(error=f"{type(exc).__name__}: {str(exc)[:200]}")
            log.warning("maxwell_stripe_code_failed", error=str(exc)[:300])
        try:
            from app.services.billing.promos import grant_emailed_orgs
            await grant_emailed_orgs()
        except Exception as exc:
            log.warning("black_friday_skip_traces_failed", error=str(exc)[:300])
        try:
            from app.services.call_corrections import create_black_friday_codes
            await create_black_friday_codes()
        except Exception as exc:
            from app.services.call_corrections import BLACK_FRIDAY_RESULT
            BLACK_FRIDAY_RESULT.update(error=f"{type(exc).__name__}: {str(exc)[:200]}")
            log.warning("black_friday_codes_failed", error=str(exc)[:300])
        try:
            from app.services.number_audit import run as audit_numbers
            await audit_numbers()
        except Exception as exc:
            from app.services.number_audit import REPORT
            REPORT.update(error=f"{type(exc).__name__}: {str(exc)[:200]}")
            log.warning("number_audit_failed", error=str(exc)[:300])
        try:
            from app.services.call_corrections import connect_lions_gate_form
            await connect_lions_gate_form()
        except Exception as exc:
            from app.services.call_corrections import LIONS_GATE_FORM_RESULT
            LIONS_GATE_FORM_RESULT.update(status="error", error=f"{type(exc).__name__}: {str(exc)[:200]}")
            log.warning("lions_gate_form_failed", error=str(exc)[:300])
        try:
            from app.agent import openai_tts as _otts
            await _otts.check()
        except Exception as exc:
            log.warning("openai_voice_check_failed", error=str(exc)[:300])
        try:
            from app.services.call_corrections import lions_gate_start_small
            await lions_gate_start_small()
        except Exception as exc:
            from app.services.call_corrections import LIONS_GATE_START_SMALL
            LIONS_GATE_START_SMALL.update(status="error", error=f"{type(exc).__name__}: {str(exc)[:200]}")
            log.warning("lions_gate_start_small_failed", error=str(exc)[:300])
        try:
            from app.services.call_corrections import lions_gate_form_all_conversations
            await lions_gate_form_all_conversations()
        except Exception as exc:
            from app.services.call_corrections import LIONS_GATE_FORM_WIDEN
            LIONS_GATE_FORM_WIDEN.update(status="error", error=f"{type(exc).__name__}: {str(exc)[:200]}")
            log.warning("lions_gate_form_widen_failed", error=str(exc)[:300])
        try:
            from app.services.call_corrections import stop_fred_auto_calls
            await stop_fred_auto_calls()
        except Exception as exc:
            from app.services.call_corrections import FRED_STOP_RESULT
            FRED_STOP_RESULT.update(status="error", error=f"{type(exc).__name__}: {str(exc)[:200]}")
        try:
            from app.services.call_corrections import book_brian_melin
            await book_brian_melin()
        except Exception as exc:
            log.warning("brian_booking_failed", error=str(exc)[:300])
        try:
            from app.services.call_corrections import unlock_models_for_blacksync
            await unlock_models_for_blacksync()
            from app.services.call_corrections import relock_models_for_blacksync
            await relock_models_for_blacksync()
        except Exception as exc:
            log.warning("blacksync_unlock_failed", error=str(exc)[:300])
        try:
            from app.services.call_corrections import move_ultra_fast_agents_to_ultra
            await move_ultra_fast_agents_to_ultra()
        except Exception as exc:
            log.warning("ultra_fast_move_failed", error=str(exc)[:300])
        try:
            from app.services.call_corrections import resync_faith_reid_call
            await resync_faith_reid_call()
        except Exception as exc:
            log.warning("faith_resync_failed", error=str(exc)[:300])
        try:
            from app.services.call_corrections import fix_steven_call
            await fix_steven_call()
        except Exception as exc:
            log.warning("call_correction_failed", error=str(exc)[:300])
        await fix_mislabeled_outcomes()
        from app.services.outbound_call import fix_missed_voicemails
        await fix_missed_voicemails()
        from app.services.outbound_call import fix_silent_pickups
        await fix_silent_pickups()
        from app.services.outbound_call import fix_unconfirmed_bookings
        await fix_unconfirmed_bookings()
        from app.services.outbound_call import fix_false_language_barriers
        await fix_false_language_barriers()
        from app.services.outbound_call import backfill_call_reasons
        await backfill_call_reasons()
        await repair_contact_statuses()
        try:
            from app.services.outbound_call import backfill_missing_summaries
            await backfill_missing_summaries()
            await repair_contact_statuses()  # sharper outcomes can move contacts on
        except Exception as exc:
            log.warning("summary_backfill_failed", error=str(exc)[:200])
        from app.agent.voices import move_retired_voices
        log.info("retired_voices_moved", agents=await move_retired_voices())

    repair_task = asyncio.create_task(_repairs() if settings.run_startup_jobs else asyncio.sleep(0))
    async def _after_start():
        """Slow start-up work (carrier and LiveKit syncs, resuming campaigns) runs once the API is already
        answering: doing it first kept the API closed for ~20 s on every deploy."""
        if settings.run_startup_jobs:
            from app.agent.templates import refresh_welcome_agents
            try:
                log.info("welcome_agents_refreshed", count=await refresh_welcome_agents())
            except Exception as exc:
                log.warning("welcome_agents_refresh_failed", error=str(exc))
        if settings.run_startup_jobs and settings.livekit_ready:
            from app.services.telephony import ensure_callback_routing
            try:  # every number can take calls: inbound campaigns and callbacks to outbound numbers
                log.info("inbound_numbers_synced", count=await ensure_callback_routing())
            except Exception as exc:
                log.warning("inbound_numbers_sync_failed", error=str(exc))
        if settings.run_startup_jobs and settings.livekit_ready and settings.bandwidth_ready:
            # Bandwidth hands answered calls to LiveKit: keep its inbound trunk + routing in place.
            try:
                from sqlalchemy import select as _select

                from app.database import AsyncSessionLocal
                from app.models.billing import PhoneNumber
                from app.services import bandwidth

                async with AsyncSessionLocal() as db:
                    bw = (await db.execute(_select(PhoneNumber.number).where(
                        PhoneNumber.status == "active", PhoneNumber.carrier == "bandwidth"))).scalars().all()
                await bandwidth.ensure_bridge_trunk(list(bw) or await bandwidth.list_numbers())
                log.info("bandwidth_bridge_ready", numbers=len(bw))
            except Exception as exc:
                log.warning("bandwidth_bridge_failed", error=str(exc)[:200])
        if settings.run_startup_jobs:
            # Older Lead Finder contacts named the data vendor in their note; customers shouldn't see it.
            try:
                from sqlalchemy import update as _update

                from app.database import AsyncSessionLocal
                from app.models.lead import Lead
                async with AsyncSessionLocal() as db:
                    await db.execute(_update(Lead).where(Lead.notes == "Saved from Lead Finder (DataSkip).")
                                     .values(notes="Saved from Lead Finder."))
                    await db.commit()
            except Exception as exc:
                log.warning("lead_note_cleanup_failed", error=str(exc)[:200])
        if settings.run_startup_jobs:
            from app.routers.campaigns import resume_running_campaigns
            try:
                await resume_running_campaigns()
            except Exception as exc:
                log.warning("campaign_resume_failed", error=str(exc)[:200])

    after_start_task = asyncio.create_task(_after_start())
    from app.services.outbound_call import start_orphan_sweeper
    sweeper_task = start_orphan_sweeper() if settings.run_startup_jobs else asyncio.create_task(asyncio.sleep(0))
    from app.services.call_triggers import start_sweeper as start_trigger_sweeper
    trigger_task = start_trigger_sweeper() if settings.run_startup_jobs else asyncio.create_task(asyncio.sleep(0))
    from app.services.accounts import start_webhook_worker
    webhook_task = start_webhook_worker() if settings.run_startup_jobs else asyncio.create_task(asyncio.sleep(0))
    from app.services.entitlements import start_expiry_sweeper
    expiry_task = start_expiry_sweeper() if settings.run_startup_jobs else asyncio.create_task(asyncio.sleep(0))
    from app.services.onboarding_emails import start_sweeper as start_followup_sweeper
    followup_task = start_followup_sweeper() if settings.run_startup_jobs else asyncio.create_task(asyncio.sleep(0))
    from app.services import twilio_recordings
    rec_task =(twilio_recordings.start_sweeper() if settings.run_startup_jobs and settings.twilio_ready
                else asyncio.create_task(asyncio.sleep(0)))
    from app.services.number_registration import start_worker as start_registration_worker
    registration_task = start_registration_worker() if settings.run_startup_jobs and settings.number_registration_worker_enabled else asyncio.create_task(asyncio.sleep(0))
    from app.services.caller_reputation import start_sweeper as start_reputation_sweeper
    reputation_task = start_reputation_sweeper() if settings.run_startup_jobs else asyncio.create_task(asyncio.sleep(0))
    from app.services.billing.subscriptions import start_helcim_sweeper
    helcim_task = start_helcim_sweeper() if settings.run_startup_jobs else asyncio.create_task(asyncio.sleep(0))
    from app.services import call_review
    review_task = call_review.start_worker() if settings.run_startup_jobs else asyncio.create_task(asyncio.sleep(0))
    from app.services.plivo_inventory import start_worker as start_plivo_inventory
    inventory_task = start_plivo_inventory() if settings.run_startup_jobs and settings.plivo_inventory_sync_enabled else asyncio.create_task(asyncio.sleep(0))
    yield
    inventory_task.cancel()
    review_task.cancel()
    helcim_task.cancel()
    reputation_task.cancel()
    registration_task.cancel()
    rec_task.cancel()
    followup_task.cancel()
    expiry_task.cancel()
    trigger_task.cancel()
    webhook_task.cancel()
    sweeper_task.cancel()
    refresh_task.cancel()
    crm_task.cancel()
    if lc_task:
        lc_task.cancel()
    radar_task.cancel()
    pack_task.cancel()
    manual_plan_task.cancel()
    after_start_task.cancel()
    alert_task.cancel()
    texting_task.cancel()
    prospector_task.cancel()
    sparky_report_task.cancel()
    track_desk_task.cancel()
    repair_task.cancel()
    log.info("pounce_shutting_down")


# ── App ───────────────────────────────────────────────────────────────────────

from fastapi.responses import JSONResponse  # noqa: E402

from app.services.entitlements import PlanLimit  # noqa: E402

app = FastAPI(
    title="BlackSync API",
    description="Build, test and deploy AI voice agents that call your leads.",
    version="0.1.0",
    lifespan=lifespan,
    docs_url="/docs",
    redoc_url="/redoc",
)


@app.exception_handler(PlanLimit)
async def _plan_limit(_request, exc: PlanLimit):
    """Something the account's plan doesn't include — a 402 with an upgrade suggestion the UI can show."""
    return JSONResponse(status_code=402, content={"detail": exc.detail()})


from starlette.exceptions import HTTPException as StarletteHTTPException  # noqa: E402
from fastapi.exception_handlers import http_exception_handler  # noqa: E402

from app.services.public_errors import public_detail  # noqa: E402


@app.exception_handler(StarletteHTTPException)
async def _public_http_error(request, exc: StarletteHTTPException):
    """Customers never see setting names or internal vendors in errors; we log the real text."""
    shown = public_detail(request.url.path, exc.detail)
    if shown != exc.detail:
        structlog.get_logger("errors").warning("error_hidden", path=request.url.path, detail=str(exc.detail)[:500])
        exc = StarletteHTTPException(status_code=exc.status_code, detail=shown, headers=exc.headers)
    return await http_exception_handler(request, exc)

# ── CORS ──────────────────────────────────────────────────────────────────────

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── Routers ───────────────────────────────────────────────────────────────────

for r in (number_registration, auth, account, activity, admin, agents, agent_builder, billing, business_profile, calendar, calls, onboarding, campaigns, contacts, lead_finder, meetings, phone_numbers, speech, analytics, crm, radar, radar_automations, integrations, public_api, search, sparky, support, voice_samples,
          settings_router, internal, track_desk, recording_links):
    app.include_router(r.router)
app.include_router(phone_numbers.admin_router)
from app.routers import external_numbers, voice_connection
app.include_router(external_numbers.router)
app.include_router(voice_connection.router)
app.include_router(white_label.router)
from app.routers import apps as apps_router  # noqa: E402
app.include_router(apps_router.router)
from app.routers import lead_sources as lead_sources_router  # noqa: E402
app.include_router(lead_sources_router.router)
app.include_router(lead_sources_router.hooks)
from app.routers import buying as buying_router  # noqa: E402
app.include_router(buying_router.router)
app.include_router(account_tree.router)
app.include_router(billing.admin_router)
app.include_router(support.admin_router)
from app.routers import admin_emails  # noqa: E402
app.include_router(admin_emails.router)
from app.routers import bandwidth_hooks  # noqa: E402
app.include_router(bandwidth_hooks.router)
from app.routers import texting as texting_router  # noqa: E402
app.include_router(texting_router.router)
from app.routers import resend_hooks  # noqa: E402
app.include_router(resend_hooks.router)
from app.routers import mcp, oauth  # noqa: E402
app.include_router(oauth.router)
app.include_router(oauth.well_known)
app.include_router(mcp.router)
from app.routers import admin_mcp  # noqa: E402
app.include_router(admin_mcp.router)


# ── Health ────────────────────────────────────────────────────────────────────


@app.get("/health", tags=["infra"])
@app.get("/api/health", tags=["infra"], include_in_schema=False)  # through the web app: the deploy health check
async def health():
    return {
        "status": "ok",
        "service": "blacksync-api",
        # Which build is answering (Railway sets the commit) and since when: confirms a deploy went live.
        "version": (os.environ.get("RAILWAY_GIT_COMMIT_SHA") or "")[:7] or None,
        "started_at": _STARTED_AT,
        # After-call analysis: whether the last one worked, on which model, and the main model's error if any.
        "analysis": __import__("app.services.llm", fromlist=["ANALYSIS_STATUS"]).ANALYSIS_STATUS,
        # Black Friday credit-pack codes in Stripe: which exist and are active (or why creating them failed).
        "promo_codes": (lambda r: {"error": r.get("error")} if r.get("error") else
                        {"codes": [{"code": c["code"], "active": c["active"], "percent_off": c["percent_off"]}
                                   for c in r.get("codes", [])],
                         **{k: {x: r[k].get(x) for x in ("percent_off", "created", "covers_links", "products")}
                            for k in ("BF30", "BF35") if r.get(k)},
                         "links": r.get("links"), "link_error": r.get("link_error"),
                         "diagnostics": r.get("diagnostics")} if r else None)(
            __import__("app.services.call_corrections", fromlist=["BLACK_FRIDAY_RESULT"]).BLACK_FRIDAY_RESULT),
        # Black Friday: each emailed account's skip-trace balance after the 20 free were added.
        "maxwell_stripe_code": __import__("app.services.billing.promos", fromlist=["MAXWELL_STRIPE"]).MAXWELL_STRIPE or None,
        "number_audit": __import__("app.services.number_audit", fromlist=["REPORT"]).REPORT or None,
        "openai_voice_check": __import__("app.agent.openai_tts", fromlist=["CHECK"]).CHECK or None,
        "fred_stop": __import__("app.services.call_corrections", fromlist=["FRED_STOP_RESULT"]).FRED_STOP_RESULT or None,
        "lions_gate_form_widen": __import__("app.services.call_corrections", fromlist=["LIONS_GATE_FORM_WIDEN"]).LIONS_GATE_FORM_WIDEN or None,
        "lions_gate_start_small": __import__("app.services.call_corrections", fromlist=["LIONS_GATE_START_SMALL"]).LIONS_GATE_START_SMALL or None,
        "lions_gate_form": __import__("app.services.call_corrections", fromlist=["LIONS_GATE_FORM_RESULT"]).LIONS_GATE_FORM_RESULT or None,
        "black_friday_skip_traces": __import__("app.services.billing.promos", fromlist=["GRANT_RESULT"]).GRANT_RESULT or None,
        "environment": settings.environment,
        "demo_mode": settings.demo_mode,
        "voice_ready": settings.voice_ready,
        "phone_ready": settings.phone_ready,
    }


@app.get("/", tags=["infra"])
async def root():
    return {"message": "BlackSync API — AI voice agents", "docs": "/docs"}

from app.routers import call_alerts  # noqa: E402
app.include_router(call_alerts.router)
app.include_router(call_alerts.admin_router)
