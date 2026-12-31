"""Admin corrections to a call: what was actually said, and a trimmed recording (the original is kept)."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import structlog

log = structlog.get_logger(__name__)


async def apply_correction(db, call, turns: list[dict], keep: float | None, by: str | None = None) -> None:
    from app.services import recordings

    meta = dict(call.response_analysis or {})
    record = dict(meta.get("_correction") or {})
    record.setdefault("original_transcript", call.transcript)
    record.update(at=datetime.now(timezone.utc).isoformat(), by=by)
    if keep is not None and call.recording_key:
        record["original_recording_key"] = await recordings.replace_with_trimmed(call.recording_key, keep)
        record["kept_seconds"] = keep
    if turns:
        call.transcript = turns
    meta["_correction"] = record
    call.response_analysis = meta
    await db.commit()
    if turns:
        from app.services.outbound_call import _analyze

        await _analyze(str(call.id), force=True)
        await db.refresh(call)
    log.info("call_corrected", call_log_id=str(call.id), turns=len(turns), kept_seconds=keep)


# One-off: a PorchLight call cut off by a deploy on 2026-11-06 (transcript provided by the admin from the recording).
_STEVEN = uuid.UUID("c5361037-8732-44dc-a647-1d37fa6d3dc1")
_STEVEN_TURNS = [
    ("user", "Hello?"),
    ("assistant", "Hey Steven, this is Sofia from Danny Burgess's team at PorchLight. Your home search came up as we "
                  "were going through an older list, and Danny wanted me to reach out. Are you still looking around, "
                  "or leaning towards somewhere else?"),
    ("user", "What are you talking about? Leaning towards what?"),
    ("user", "Is this AI, or is this a person or AI?"),
    ("assistant", "Yes, I'm an AI assistant helping Danny's team with follow-up."),
    ("user", "I don't know the name of the company."),
    ("assistant", "I'm with PorchLight Bay Area."),
    ("user", "PorchLight Bay Area. And what do you do, actually?"),
    ("assistant", "We help folks find homes that match what they're looking for. Are you still looking around the Bay "
                  "Area, or leaning towards somewhere else?"),
    ("user", "No, I'm still looking."),
    ("assistant", "Got it. What are your must-have features, like number of bedrooms or baths?"),
    ("user", "Three, three and three, and about twenty-seven or twenty-six hundred square feet."),
]


async def fix_steven_call() -> None:
    from app.database import AsyncSessionLocal
    from app.models.call_log import CallLog

    async with AsyncSessionLocal() as db:
        call = await db.get(CallLog, _STEVEN)
        if call is None or (call.response_analysis or {}).get("_correction"):
            return
        await apply_correction(db, call, [{"role": r, "text": t} for r, t in _STEVEN_TURNS], 83.5,
                               by="hamza@blacksync.ai")


# ── One-off: Maxwell's reminder for his 12:00 PM call with Jose Morales (approved by the admin, Nov 17 2026) ──

REMINDER_DEADLINE = "2026-11-17T18:00:00+00:00"  # 12:00 PM Central: after that a reminder is pointless
REMINDER_KEY = "reminder:maxwell:jose-morales:2026-11-17"
REMINDER_SUBJECT = "Reminder: call with Jose Morales today at 12:00 PM"
REMINDER_SENDER = "BlackSync <notifications@blacksync.ai>"
REMINDER_TO = (("maxwelljones214@gmail.com", REMINDER_KEY), ("hamza@blacksync.ai", REMINDER_KEY + ":copy"))
REMINDER_HTML = """<!doctype html>
<html>
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Reminder: call with Jose Morales today at 12:00 PM</title></head>
<body style="margin:0;padding:24px 12px;background:#f4f4f5;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;color:#18181b;">
  <div style="max-width:560px;margin:0 auto;background:#ffffff;border-radius:12px;border:1px solid #e4e4e7;overflow:hidden;">
    <div style="padding:24px;">
      <p style="margin:0 0 16px;font-size:16px;line-height:1.5;">Hey Maxwell,</p>
      <p style="margin:0 0 20px;font-size:16px;line-height:1.5;">Friendly reminder: you have a scheduled call coming up <strong>today at 12:00 PM Central</strong> with Jose Morales.</p>

      <table role="presentation" cellpadding="0" cellspacing="0" style="width:100%;border-collapse:collapse;background:#fafafa;border:1px solid #e4e4e7;border-radius:10px;">
        <tr><td style="padding:14px 16px 6px;font-size:13px;color:#71717a;width:90px;vertical-align:top;">Who</td><td style="padding:14px 16px 6px;font-size:15px;font-weight:600;">Jose Morales</td></tr>
        <tr><td style="padding:6px 16px;font-size:13px;color:#71717a;vertical-align:top;">When</td><td style="padding:6px 16px;font-size:15px;">Tuesday, November 17 at 12:00 PM Central</td></tr>
        <tr><td style="padding:6px 16px;font-size:13px;color:#71717a;vertical-align:top;">Phone</td><td style="padding:6px 16px;font-size:15px;"><a href="tel:+12057711681" style="color:#ea580c;text-decoration:none;">(205) 771-1681</a></td></tr>
        <tr><td style="padding:6px 16px 14px;font-size:13px;color:#71717a;vertical-align:top;">Property</td><td style="padding:6px 16px 14px;font-size:15px;">8722 Highlands Drive, Trussville, AL 35173</td></tr>
      </table>

      <p style="margin:20px 0 8px;font-size:14px;font-weight:600;">Where things stand</p>
      <p style="margin:0 0 20px;font-size:15px;line-height:1.55;color:#3f3f46;">His listing expired, and Vivian talked with him about taking another look at why it didn't sell. He's potentially open to an in-person visit, but said he needs to consult first, so he chose a call back today at 12 to talk it through.</p>

      <p style="margin:0;font-size:15px;line-height:1.5;">Good luck on the call!<br><span style="color:#71717a;">— BlackSync</span></p>
    </div>
  </div>
</body>
</html>
"""


async def send_maxwell_reminder() -> int:
    """Send the approved reminder once per recipient, only before the call. Returns how many went out."""
    from datetime import datetime, timezone

    from sqlalchemy import select

    from app.database import AsyncSessionLocal
    from app.models.email_message import EmailMessage
    from app.services.email import email_enabled, send_email

    if datetime.now(timezone.utc) >= datetime.fromisoformat(REMINDER_DEADLINE) or not email_enabled():
        return 0
    sent = 0
    for to, key in REMINDER_TO:
        async with AsyncSessionLocal() as db:
            if await db.scalar(select(EmailMessage.id).where(EmailMessage.notification_key == key)):
                continue  # already sent (a restart must never send it twice)
        if await send_email(to, REMINDER_SUBJECT, REMINDER_HTML, sender=REMINDER_SENDER, kind="reminder",
                            idempotency_key=key):
            sent += 1
            log.info("maxwell_reminder_sent", to_domain=to.split("@")[-1])
    return sent


# ── Brian Melin (PorchLight / RCI, Nov 19): agreed to 4:45 PM, the call ended before the booking was sent ─────────
BRIAN_CALL = "7211f71f-ae5a-413c-a32e-7b95177e7115"
BRIAN_START = "2026-11-20T00:45:00Z"  # Thu Nov 19, 4:45 PM Pacific (the slot Maya offered and he picked)
BRIAN_EMAIL = "brian26267@gmail.com"  # spelled and confirmed twice on the call


async def book_brian_melin() -> str | None:
    """Book the meeting Brian agreed to on Maya's calendar, once. Returns the receipt, or None when skipped."""
    from app.database import AsyncSessionLocal
    from app.models.agent import Agent
    from app.models.call_log import CallLog
    from app.models.lead import Lead
    from app.services import calendar as cal
    from app.services.secret_store import decrypt_value

    if datetime.now(timezone.utc) >= datetime.fromisoformat(BRIAN_START.replace("Z", "+00:00")):
        return None
    async with AsyncSessionLocal() as db:
        call = await db.get(CallLog, uuid.UUID(BRIAN_CALL))
        if call is None or (call.extracted_data or {}).get("_manual_booking") or call.meeting_link:
            return None  # already booked: a restart must never book twice
        agent = await db.get(Agent, call.agent_id)
        lead = await db.get(Lead, call.lead_id) if call.lead_id else None
        fields = (lead.custom_fields or {}) if lead else {}
        receipt = await cal.create_booking(
            BRIAN_START, BRIAN_EMAIL, (lead.name if lead else "") or "Brian Melin", agent.calcom_event_type_id,
            decrypt_value(agent.calcom_api_key_enc), agent.calendar_timezone, provider=agent.calendar_provider,
            phone=call.to_phone or "", address=str(fields.get("property_address") or fields.get("address") or ""))
        label = "Thursday, November 19 at 4:45 PM"
        call.transcript = list(call.transcript or []) + [{
            "role": "tool", "tool": "book_appointment", "args": {"slot": label, "email": BRIAN_EMAIL, "by": "admin"},
            "result": {"output": {"booked": label, "link": receipt}, "success": True}}]
        call.meeting_link, call.agreed_meeting_time, call.prospect_email = receipt, label, BRIAN_EMAIL
        call.outcome, call.status = "meeting_booked", "completed"
        call.extracted_data = {**(call.extracted_data or {}), "_booking_status": "confirmed", "_manual_booking": receipt}
        call.response_analysis = {**(call.response_analysis or {}), "_manual_outcome": "meeting_booked",
                                  "next_action": "meeting_booked"}
        if lead is not None:
            lead.status = "meeting_booked"
            lead.email = lead.email or BRIAN_EMAIL
        await db.commit()
        log.info("brian_melin_booked", receipt=receipt[:120])
        return receipt



# ── Black Friday 2026 credit-pack codes ─────────────────────────────────────────────────────────────────────────
BLACK_FRIDAY_ENDS = 1796111999  # Mon Nov 30 2026, 11:59:59 PM Pacific
BLACK_FRIDAY_RESULT: dict = {}


async def create_black_friday_codes() -> dict:
    """BLACKFRIDAY30 (75-credit pack) and BLACKFRIDAY35 (500 and 1,000 packs) in Stripe. Safe to run repeatedly."""
    from app.services.billing import catalog, stripe_api

    if not stripe_api.ready() or datetime.now(timezone.utc).timestamp() > BLACK_FRIDAY_ENDS:
        return {}
    products = {}
    for key in ("credits_75", "credits_500", "credits_1000"):
        price = await stripe_api.retrieve_price(catalog.CREDIT_PACKS[key]["price_id"])
        products[key] = (price or {}).get("product")
    if not all(products.values()):
        BLACK_FRIDAY_RESULT.update(error=f"price lookup failed: {products}")
        return BLACK_FRIDAY_RESULT
    small, big = [products["credits_75"]], sorted({products["credits_500"], products["credits_1000"]})
    shared = products["credits_75"] in big
    # The email's payment links prefill BF30 / BF35: those codes must exist and cover the links' own products.
    links = {"https://buy.stripe.com/eVqaEZ1Ia94f74K5S2asg08": 30, "https://buy.stripe.com/9B6aEZdqS4NZ3SygwGasg09": 35,
             "https://buy.stripe.com/5kQdRbdqS6W7gFk0xIasg0a": 35}
    try:
        link_products = await stripe_api.payment_link_products(list(links))
    except Exception as exc:
        link_products = {}
        BLACK_FRIDAY_RESULT["link_error"] = f"{type(exc).__name__}: {str(exc)[:160]}"
    for pct, base in ((30, small), (35, big)):
        want = sorted({*base, *(p for url, ps in link_products.items() if links[url] == pct for p in ps if p)})
        code = f"BF{pct}"
        info = await stripe_api.promo_code_info(code)
        if info is None:
            made = await stripe_api.ensure_percent_promo(code=code, percent_off=pct, product_ids=want,
                                                         expires_at=BLACK_FRIDAY_ENDS,
                                                         name=f"Black Friday · {pct}% off credits (links)")
            info = {**made, "created": True}
        info["covers_links"] = all(p in (info.get("products") or want) or not info.get("products")
                                   for url, ps in link_products.items() if links[url] == pct for p in ps)
        BLACK_FRIDAY_RESULT[code] = info
    BLACK_FRIDAY_RESULT["links"] = {url[-10:]: ps for url, ps in link_products.items()}
    try:
        BLACK_FRIDAY_RESULT["diagnostics"] = await stripe_api.promo_diagnostics(
            ["BF30", "BF35", "BLACKFRIDAY35"], list(links))
    except Exception as exc:
        BLACK_FRIDAY_RESULT["diagnostics"] = {"error": f"{type(exc).__name__}: {str(exc)[:200]}"}
    BLACK_FRIDAY_RESULT.update(
        shared_product=shared,
        codes=[await stripe_api.ensure_percent_promo(code="BLACKFRIDAY30", percent_off=30, product_ids=small,
                                                     expires_at=BLACK_FRIDAY_ENDS, name="Black Friday · 30% off credits"),
               await stripe_api.ensure_percent_promo(code="BLACKFRIDAY35", percent_off=35, product_ids=big,
                                                     expires_at=BLACK_FRIDAY_ENDS, name="Black Friday · 35% off credits")])
    log.info("black_friday_codes", **{k: v for k, v in BLACK_FRIDAY_RESULT.items()})
    return BLACK_FRIDAY_RESULT



async def email_helcim_status(org_id: str) -> bool:
    """One-off, read-only: an account owner's Helcim customer and subscriptions (next billing date), emailed to the
    internal support inbox (settings.support_notify_email). Looks the owner up by the account's member emails."""
    import html
    import os

    from sqlalchemy import select

    from app.config import settings
    from app.database import AsyncSessionLocal
    from app.models.account import Membership, Organization, User
    from app.services.billing import helcim_api
    from app.services.email import send_email

    if not helcim_api.ready() or not settings.support_notify_email:
        return False
    async with AsyncSessionLocal() as db:
        org = await db.get(Organization, uuid.UUID(org_id))
        members = (await db.execute(select(User).join(Membership, Membership.user_id == User.id)
                                    .where(Membership.org_id == org.id))).scalars().all()
    terms = [u.email for u in members if u.email] + [f"{u.first_name} {u.last_name}".strip() for u in members]
    customers = []
    for term in [t for t in terms if t]:
        for c in await helcim_api.find_customers(term):
            if c.get("customerCode") and all(x.get("customerCode") != c["customerCode"] for x in customers):
                customers.append(c)
    codes = {c["customerCode"] for c in customers}
    subs = [x for x in await helcim_api.list_subscriptions() if x.get("customerCode") in codes]
    plans = {}
    if subs:
        for plan in helcim_api._data(await helcim_api._request("GET", "/payment-plans")) or []:
            plans[plan.get("id")] = plan.get("name")
    skip = {"cardToken", "bankToken", "cardHolderName", "cardF6L4", "cardBin"}
    rows = "".join(
        "<tr><td style='padding:6px;border:1px solid #ddd;vertical-align:top'>" + html.escape(
            f"Subscription {x.get('id')} · plan {plans.get(x.get('paymentPlanId'), x.get('paymentPlanId'))}") +
        "</td><td style='padding:6px;border:1px solid #ddd'>" + "<br>".join(
            html.escape(f"{k}: {v}") for k, v in x.items() if k not in skip and not isinstance(v, (dict, list))) +
        "</td></tr>" for x in subs)
    who = "".join(f"<li>{html.escape(str(c.get('customerCode')))} · "
                  f"{html.escape(str(c.get('contactName') or c.get('businessName') or ''))}</li>" for c in customers)
    body = (f"<p>Helcim lookup for the account {html.escape(org.name)} (read-only).</p><p><b>Customers found:</b></p>"
            f"<ul>{who or '<li>none</li>'}</ul><p><b>Subscriptions:</b></p>"
            + (f"<table style='border-collapse:collapse;font-size:13px'>{rows}</table>" if subs else "<p>none</p>"))
    commit = (os.environ.get("RAILWAY_GIT_COMMIT_SHA") or "local")[:7]
    return await send_email(settings.support_notify_email, f"Helcim subscription: {org.name}", body,
                            kind="admin_report", idempotency_key=f"helcim-{org_id[:8]}-{commit}")


LIONS_GATE_ORG = "d0ce0a2b-bc1d-4146-bf01-ba2e618f808e"
LIONS_GATE_FORM = "https://41dfzc.share-na2.hsforms.com/24Sl1fn8aSEOkSX2icWi-Pw"
LIONS_GATE_FORM_RESULT: dict = {}


async def connect_lions_gate_form() -> None:
    """Oksana (Lions Gate) wants calls pushed to her HubSpot form, not through CRM access. Connect it once.

    Only reads the form's definition to verify it; nothing is submitted until a real call qualifies.
    """
    from sqlalchemy import select

    from app.database import AsyncSessionLocal
    from app.models.account import Organization
    from app.models.crm import CrmConnection
    from app.services import secret_store
    from app.services.crm import sync
    from app.services.crm.providers import PROVIDERS

    org_id = uuid.UUID(LIONS_GATE_ORG)
    async with AsyncSessionLocal() as db:
        if not await db.get(Organization, org_id):
            LIONS_GATE_FORM_RESULT.update(status="no_account")
            return
        conn = (await db.execute(select(CrmConnection).where(
            CrmConnection.org_id == org_id, CrmConnection.provider == "hubspot_form"))).scalar_one_or_none()
        if conn:
            LIONS_GATE_FORM_RESULT.update(status="exists", label=conn.account_label, connection_status=conn.status,
                                          settings={k: conn.settings.get(k) for k in ("log_calls", "only_outcomes")}
                                          if conn.settings else None)
            return
        p = PROVIDERS["hubspot_form"]
        label = await p.verify(p.native_http(LIONS_GATE_FORM, {}), {})
        conn = CrmConnection(org_id=org_id, provider="hubspot_form", method="api_key", config={},
                             account_label=label[:255], secret_enc=secret_store.encrypt_value(LIONS_GATE_FORM),
                             settings={**sync.defaults(), "create_contacts": True,
                                       # Leads worth her follow-up, not every dial (each submission is a HubSpot contact).
                                       "only_outcomes": ["meeting_booked", "interested", "callback", "transferred"]})
        db.add(conn)
        await db.flush()
        await sync.add_log(db, conn, "test", "ok", f"Connected to HubSpot form ({label}).")
        await db.commit()
        LIONS_GATE_FORM_RESULT.update(status="created", label=label)
        log.info("lions_gate_form_connected", label=label)


LIONS_GATE_START_SMALL: dict = {}
_LG_KEEP = {"00828c0d-42b7-492e-952e-5cfea38b75da": "A · Zane", "ea5e8c13-7a53-4072-b8ba-5934ef06bfa9": "B · Marissa"}
_LG_DELETE = ("d2d02e48-4751-44c0-8f0e-7d74d28b6331", "2701ede9-20a3-4e10-bb9f-89c157d22c28")


async def lions_gate_start_small(per_agent: int = 50) -> None:
    """Start Lions Gate slow: 50 leads on agent A, 50 on agent B; the other draft campaigns go.

    Leads taken out stay in her contacts (just not in a campaign), so batches can be added later.
    Only touches drafts nobody has dialed, so it is a no-op once calling starts.
    """
    from sqlalchemy import func, select, update

    from app.database import AsyncSessionLocal
    from app.models.campaign import Campaign
    from app.models.lead import Lead
    from app.services.inbound import deactivate

    org_id = uuid.UUID(LIONS_GATE_ORG)
    async with AsyncSessionLocal() as db:
        out: dict = {}
        for cid in _LG_DELETE:
            camp = await db.get(Campaign, uuid.UUID(cid))
            if not camp or camp.org_id != org_id:
                out[cid[:8]] = "gone"
                continue
            if camp.status != "draft":
                out[cid[:8]] = f"kept ({camp.status})"
                continue
            await db.execute(update(Lead).where(Lead.campaign_id == camp.id).values(campaign_id=None))
            await deactivate(db, camp)
            await db.delete(camp)
            out[cid[:8]] = f"deleted {camp.name}"
        for cid, label in _LG_KEEP.items():
            camp = await db.get(Campaign, uuid.UUID(cid))
            if not camp or camp.org_id != org_id or camp.status != "draft":
                out[label] = "skipped"
                continue
            ids = (await db.execute(select(Lead.id).where(Lead.campaign_id == camp.id)
                                    .order_by(Lead.created_at, Lead.id))).scalars().all()
            dialed = (await db.execute(select(func.count()).select_from(Lead).where(
                Lead.campaign_id == camp.id, Lead.status != "new"))).scalar_one()
            if dialed:
                out[label] = f"skipped ({dialed} already called)"
                continue
            extra = ids[per_agent:]
            if extra:
                await db.execute(update(Lead).where(Lead.id.in_(extra)).values(campaign_id=None))
            camp.total_targets = min(len(ids), per_agent)  # the count the campaign page shows
            camp.name = f"Dec 3 Expired Listings | {label} · first {per_agent}"
            camp.description = (f"Expired listings from Oksana's December 2 export. Starting slow: {per_agent} leads "
                                "per agent; more get added gradually.")
            out[label] = f"{min(len(ids), per_agent)} leads ({len(extra)} moved out)"
        await db.commit()
        LIONS_GATE_START_SMALL.update(status="done", result=out)
        log.info("lions_gate_start_small", result=out)


LIONS_GATE_FORM_WIDEN: dict = {}
# Every call where the owner actually talked: yes, no, maybe, sold, went to the bank. Not voicemails or no-answers.
LIONS_GATE_FORM_OUTCOMES = ["meeting_booked", "interested", "callback", "transferred", "qualified", "not_qualified",
                            "not_interested", "no_decision", "potential_follow_up", "information_requested",
                            "declined_conversation"]


async def lions_gate_form_all_conversations() -> None:
    """Oksana wants every real conversation in her HubSpot form, not only the warm ones; send the ones already missed."""
    from sqlalchemy import select

    from app.database import AsyncSessionLocal
    from app.models.agent import Agent
    from app.models.call_log import CallLog
    from app.models.crm import CrmConnection, CrmSyncLog
    from app.models.lead import Lead
    from app.services.crm import sync
    from app.services.crm.blacksync_delivery import completed_call_data

    org_id = uuid.UUID(LIONS_GATE_ORG)
    async with AsyncSessionLocal() as db:
        conn = (await db.execute(select(CrmConnection).where(
            CrmConnection.org_id == org_id, CrmConnection.provider == "hubspot_form"))).scalar_one_or_none()
        if not conn:
            LIONS_GATE_FORM_WIDEN.update(status="no_form")
            return
        conn.settings = {**(conn.settings or {}), "only_outcomes": LIONS_GATE_FORM_OUTCOMES}
        await db.commit()
        sent = set((await db.execute(select(CrmSyncLog.call_id).where(
            CrmSyncLog.connection_id == conn.id, CrmSyncLog.kind == "call", CrmSyncLog.status == "ok",
            CrmSyncLog.call_id.is_not(None)))).scalars().all())
        calls = (await db.execute(select(CallLog).where(
            CallLog.org_id == org_id, CallLog.outcome.in_(LIONS_GATE_FORM_OUTCOMES),
            # Backfill only the calls made before the change; later ones are pushed as they finish.
            CallLog.started_at < datetime(2026, 12, 4, tzinfo=timezone.utc))
            .order_by(CallLog.started_at))).scalars().all()
        pushed, failed = [], []
        # Browser test calls have no phone and never belong in her HubSpot; clear the errors a first pass logged for them.
        from sqlalchemy import delete
        await db.execute(delete(CrmSyncLog).where(CrmSyncLog.connection_id == conn.id, CrmSyncLog.status == "error",
                                                  CrmSyncLog.message.like("%Missing required form fields%")))
        if conn.status == "error" and "Missing required form fields" in (conn.last_error or ""):
            conn.status, conn.last_error = "connected", None
        await db.commit()
        for call in calls:
            if call.id in sent or call.call_type == "web" or not (call.to_phone or call.from_phone):
                continue
            lead = await db.get(Lead, call.lead_id) if call.lead_id else None
            agent = await db.get(Agent, call.agent_id) if call.agent_id else None
            try:
                await sync.push_call_to(db, conn, completed_call_data(call, lead, agent), raise_errors=True)
                pushed.append(f"{(lead.name if lead else '') or call.to_phone[-4:]} ({call.outcome})")
            except Exception as exc:  # one bad record doesn't stop the rest
                failed.append(f"{call.id}: {str(exc)[:120]}")
            await db.commit()
        LIONS_GATE_FORM_WIDEN.update(status="done", pushed=pushed, failed=failed)
        log.info("lions_gate_form_widened", pushed=len(pushed), failed=len(failed))


FRED_STOP_RESULT: dict = {}


async def stop_fred_auto_calls() -> None:
    """Fred (Romvari Realty) paused everything but Follow Up Boss "speed to lead" kept dialing with Maya. Turn it off."""
    from sqlalchemy import select

    from app.database import AsyncSessionLocal
    from app.models.crm import CrmConnection

    org_id = uuid.UUID("fa6a54b5-bc1d-4d36-866c-515154f464d5")
    async with AsyncSessionLocal() as db:
        conns = (await db.execute(select(CrmConnection).where(CrmConnection.org_id == org_id))).scalars().all()
        changed = []
        for conn in conns:
            s = dict(conn.settings or {})
            for key in ("speed_to_lead_agent_id", "activity_agent_id"):
                if s.get(key):
                    changed.append(f"{conn.provider}.{key}")
                    s[key] = None
            s["pending"], s["activity_pending"] = [], []
            conn.settings = s
        await db.commit()
        FRED_STOP_RESULT.update(status="done", turned_off=changed)


FAITH_RESYNC: dict = {}


async def resync_faith_reid_call() -> None:
    """Zee updated BlackSync CRM's outcome-to-stage mapping at 18:39 UTC Dec 23 and asked to send today's Faith Reid
    callback call (synced at 18:09, before the change) through again. One call, one CRM, once: skipped when that call
    already has a sync log from after the mapping change. Places no calls."""
    from app.database import AsyncSessionLocal
    from app.models.agent import Agent
    from app.models.call_log import CallLog
    from app.models.crm import CrmConnection, CrmSyncLog
    from app.models.lead import Lead
    from app.services.crm import sync
    from app.services.crm.blacksync_delivery import completed_call_data
    from sqlalchemy import select

    org_id = uuid.UUID("ad71a442-957f-4dfc-83ce-d34a07570869")
    call_id = uuid.UUID("bf7958c0-fca1-4b61-9131-ac71ab08cf0c")
    changed_at = datetime(2026, 12, 23, 18, 39, 27, tzinfo=timezone.utc)
    async with AsyncSessionLocal() as db:
        conn = (await db.execute(select(CrmConnection).where(
            CrmConnection.org_id == org_id, CrmConnection.provider == "blacksync_crm"))).scalar_one_or_none()
        call = await db.get(CallLog, call_id)
        if not conn or not call or call.org_id != org_id:
            FAITH_RESYNC.update(status="missing")
            return
        done = await db.scalar(select(CrmSyncLog.id).where(
            CrmSyncLog.connection_id == conn.id, CrmSyncLog.call_id == call_id, CrmSyncLog.created_at > changed_at).limit(1))
        if done:
            FAITH_RESYNC.update(status="already_done")
            return
        lead = await db.get(Lead, call.lead_id) if call.lead_id else None
        agent = await db.get(Agent, call.agent_id) if call.agent_id else None
        try:
            await sync.push_call_to(db, conn, completed_call_data(call, lead, agent), raise_errors=True)
            FAITH_RESYNC.update(status="done")
        except Exception as exc:
            FAITH_RESYNC.update(status="error", error=str(exc)[:200])
        await db.commit()
        log.info("faith_reid_resync", **FAITH_RESYNC)


async def unlock_models_for_blacksync() -> None:
    """Zee asked (Dec 23) to unlock the locked models on the BlackSync account only, to test Mistral Nano/Flash.
    Runs once (a platform marker), so locking it again later from Admin sticks. Other accounts are untouched."""
    from app.database import AsyncSessionLocal
    from app.models.account import Organization
    from app.models.billing import PlatformSetting

    marker = "oneoff:blacksync_models_unlocked"
    async with AsyncSessionLocal() as db:
        if await db.get(PlatformSetting, marker) is not None:
            return
        org = await db.get(Organization, uuid.UUID("ad71a442-957f-4dfc-83ce-d34a07570869"))
        if org is None:
            return
        org.models_unlocked = True
        db.add(PlatformSetting(key=marker, value=True))
        await db.commit()
        log.info("blacksync_models_unlocked")


async def relock_models_for_blacksync() -> None:
    """Zee (Dec 23): lock the on-request models on the BlackSync account again; BlackSync Mini is open to all now.
    Runs once (a platform marker), so a later unlock from Admin sticks."""
    from app.database import AsyncSessionLocal
    from app.models.account import Organization
    from app.models.billing import PlatformSetting

    marker = "oneoff:blacksync_models_relocked"
    async with AsyncSessionLocal() as db:
        if await db.get(PlatformSetting, marker) is not None:
            return
        org = await db.get(Organization, uuid.UUID("ad71a442-957f-4dfc-83ce-d34a07570869"))
        if org is None:
            return
        org.models_unlocked = False
        db.add(PlatformSetting(key=marker, value=True))
        await db.commit()


async def move_ultra_fast_agents_to_ultra() -> int:
    """Dec 31: the Groq account behind "BlackSync Ultra Fast" hit its free daily limit, so those agents went silent
    mid-call. Zee asked to move them to the first option, BlackSync Super Intelligence · Ultra (Cerebras). Runs once
    (a platform marker). Maxwell's account is left as is: he asked that nothing change there without his OK."""
    from sqlalchemy import select

    from app.database import AsyncSessionLocal
    from app.models.agent import Agent
    from app.models.billing import PlatformSetting
    from app.services.billing.promos import MAXWELL_ORG

    marker = "oneoff:ultra_fast_agents_to_ultra"
    async with AsyncSessionLocal() as db:
        if await db.get(PlatformSetting, marker) is not None:
            return 0
        agents = (await db.execute(select(Agent).where(Agent.llm_model == "qwen/qwen3.8-27b"))).scalars().all()
        moved, kept = [], []
        for a in agents:
            if str(a.org_id) == MAXWELL_ORG:
                kept.append(str(a.id))
                continue
            a.llm_model = "gpt-oss-120b"
            moved.append(str(a.id))
        db.add(PlatformSetting(key=marker, value={"moved": moved, "kept_maxwell": kept}))
        await db.commit()
        log.info("ultra_fast_agents_moved", moved=len(moved), agents=moved, kept_maxwell=kept)
        return len(moved)
