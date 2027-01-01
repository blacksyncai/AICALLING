"""
Calling credits.

`Organization.credits_balance` is the spendable total; `CreditLot` rows record
what that total is made of (included-with-plan, purchased, granted…), what each
lot cost and when it expires. The two always agree: every change goes through
`add_lot` / `consume`, which update both and write a CreditTransaction.

Call billing (documented rounding):
  exact usage = connected seconds × credit rate ÷ 60 (in thousandths of a credit)
  Whole credits are deducted; the leftover fraction carries to the account's next
  call, so 10 calls of 6 seconds at 1 credit/min cost exactly 1 credit in total.
Balances never go below zero — anything owed beyond the balance is recorded as
the call's shortfall.
"""

from __future__ import annotations

import math
import uuid
from datetime import datetime, timezone

import structlog
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import CreditTransaction, Organization
from app.models.billing import CallUsage, CreditLot
from app.models.call_log import CallLog
from app.services.billing import catalog, settings_store

log = structlog.get_logger(__name__)

# Spend order: included credits first (they expire), then free grants, then what was bought (oldest first).
_ORDER = {"included": 0, "grant": 1, "legacy": 2, "purchased": 3, "auto_recharge": 3}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime | None) -> datetime | None:
    return dt.replace(tzinfo=timezone.utc) if dt is not None and dt.tzinfo is None else dt


def exact_balance_milli(org: Organization) -> int:
    """The true balance in thousandths of a credit: whole credits minus the fraction already used. Below zero only
    when calls coming in were answered on an empty balance (see charge_call)."""
    balance = (org.credits_balance or 0) * 1000 - (org.credit_carry_milli or 0)
    return balance if (org.credits_balance or 0) < 0 else max(0, balance)


def exact(milli: int | None) -> float:
    return round((milli or 0) / 1000, 3)


# Calls that never connected (no answer, busy, failed dial) are never billed.
UNBILLED_OUTCOMES = {"no_answer", "failed"}
# Calls where no person talked with the agent: they pay only the phone line, never AI time.
NO_HUMAN_OUTCOMES = {"voicemail", "no_answer", "screened", "failed", "busy"}


def human_spoke(call) -> bool:
    """AI time is billed only when a person actually talked on the call. Judged on the transcript (machine
    greetings, screeners and phone trees excluded), not the outcome label: a silent pickup labeled "completed" or a
    phone menu labeled "no_decision" used to bill AI time (PorchLight, Dec 7-9: ~90% of credits on calls with no
    person). Inbound calls and calls without a transcript keep the old rule (the caller dialed us)."""
    if call.call_type != "outbound":
        return True
    transcript = call.transcript
    if not transcript:
        return False
    from app.agent.runtime import person_answered

    return person_answered(transcript)


async def _live_lots(db: AsyncSession, org_id: uuid.UUID) -> list[CreditLot]:
    lots = (await db.execute(select(CreditLot).where(CreditLot.org_id == org_id, CreditLot.credits_remaining > 0)
                             .with_for_update())).scalars().all()
    return sorted(lots, key=lambda l: (_ORDER.get(l.source, 2), _aware(l.expires_at) or datetime.max.replace(tzinfo=timezone.utc),
                                       _aware(l.created_at)))


async def reconcile(db: AsyncSession, org: Organization) -> None:
    """Credits that predate lots (or were changed outside them) become a 'legacy' lot so the totals agree."""
    await db.flush()  # sessions don't autoflush; pending lot changes must count
    # Every balance change starts here: lock the account row so concurrent charges, expiries and refunds run
    # one at a time (each then reads the balance and carry the previous one left, never a stale copy).
    # NO KEY UPDATE, not UPDATE: charges still run one at a time, but rows that only point at the account (a user
    # switching into it, a new call log) aren't held up waiting for a charge to finish.
    await db.execute(select(Organization.id).where(Organization.id == org.id).with_for_update(key_share=True))
    await db.refresh(org, ["credits_balance", "credit_carry_milli"])
    in_lots = (await db.execute(select(func.coalesce(func.sum(CreditLot.credits_remaining), 0))
                                .where(CreditLot.org_id == org.id))).scalar_one()
    diff = (org.credits_balance or 0) - int(in_lots)
    if diff > 0:
        db.add(CreditLot(org_id=org.id, source="legacy", credits_granted=diff, credits_remaining=diff))
        await db.flush()
    elif diff < 0:
        await _take_from_lots(db, org.id, -diff)


async def _take_from_lots(db: AsyncSession, org_id: uuid.UUID, amount: int) -> list[tuple[CreditLot, int]]:
    taken: list[tuple[CreditLot, int]] = []
    left = amount
    for lot in await _live_lots(db, org_id):
        if left <= 0:
            break
        n = min(left, lot.credits_remaining)
        lot.credits_remaining -= n
        left -= n
        taken.append((lot, n))
    await db.flush()
    return taken


async def _change_balance(db: AsyncSession, org: Organization, amount: int) -> int:
    await db.execute(update(Organization).where(Organization.id == org.id)
                     .values(credits_balance=Organization.credits_balance + amount))
    await db.refresh(org, ["credits_balance"])
    return org.credits_balance


async def add_lot(db: AsyncSession, org: Organization, credits: int, *, source: str, kind: str, note: str,
                  amount_paid_cents: int | None = None, purchase_id: uuid.UUID | None = None,
                  stripe_ref: str | None = None, expires_at: datetime | None = None,
                  created_by: uuid.UUID | None = None) -> CreditLot:
    """Add credits as a new lot (caller commits)."""
    await reconcile(db, org)
    lot = CreditLot(org_id=org.id, source=source, credits_granted=credits, credits_remaining=credits,
                    amount_paid_cents=amount_paid_cents, purchase_id=purchase_id, stripe_ref=stripe_ref,
                    expires_at=expires_at)
    db.add(lot)
    await db.flush()
    balance = await _change_balance(db, org, credits)
    db.add(CreditTransaction(org_id=org.id, amount=credits, balance_after=balance, kind=kind, note=note,
                             amount_milli=credits * 1000, balance_after_milli=exact_balance_milli(org),
                             purchase_id=purchase_id, lot_id=lot.id, stripe_ref=stripe_ref, created_by=created_by))
    return lot


async def consume(db: AsyncSession, org: Organization, amount: int, *, kind: str, note: str,
                  call_id: uuid.UUID | None = None, created_by: uuid.UUID | None = None,
                  stripe_ref: str | None = None, record: bool = True) -> tuple[int, int]:
    """Spend up to `amount` credits, never below zero. Returns (taken, shortfall). Caller commits.
    record=False leaves the ledger row to the caller (calls write one exact row themselves)."""
    if amount <= 0:
        return 0, 0
    await reconcile(db, org)
    taken = min(amount, max(0, org.credits_balance or 0))
    if taken:
        await _take_from_lots(db, org.id, taken)
        balance = await _change_balance(db, org, -taken)
        if record:
            db.add(CreditTransaction(org_id=org.id, amount=-taken, balance_after=balance, kind=kind, note=note,
                                     amount_milli=-taken * 1000, balance_after_milli=exact_balance_milli(org),
                                     call_id=call_id, stripe_ref=stripe_ref, created_by=created_by))
    return taken, amount - taken


async def take_from_lot(db: AsyncSession, org: Organization, lot: CreditLot, amount: int, *, kind: str,
                        note: str, stripe_ref: str | None = None) -> int:
    """Remove up to `amount` unused credits from one specific lot (refunds/disputes). Returns what was taken."""
    await reconcile(db, org)
    await db.refresh(lot, ["credits_remaining"])
    n = max(0, min(amount, lot.credits_remaining, org.credits_balance or 0))
    if n:
        lot.credits_remaining -= n
        await db.flush()
        balance = await _change_balance(db, org, -n)
        db.add(CreditTransaction(org_id=org.id, amount=-n, balance_after=balance, kind=kind, note=note,
                                 amount_milli=-n * 1000, balance_after_milli=exact_balance_milli(org),
                                 lot_id=lot.id, purchase_id=lot.purchase_id, stripe_ref=stripe_ref))
    return n


async def expire_included(db: AsyncSession, org: Organization, *, before: datetime | None = None,
                          note: str = "Included credits expired at the end of the billing cycle") -> int:
    """Remove unused included credits whose cycle has ended (or all of them, when a new cycle replaces them)."""
    await reconcile(db, org)
    q = select(CreditLot).where(CreditLot.org_id == org.id, CreditLot.source == "included",
                                CreditLot.credits_remaining > 0)
    lots = (await db.execute(q)).scalars().all()
    cutoff = before or _now()
    total = 0
    for lot in lots:
        if before is None and lot.expires_at and _aware(lot.expires_at) > cutoff:
            continue
        total += lot.credits_remaining
        lot.credits_remaining = 0
    await db.flush()
    if total:
        balance = await _change_balance(db, org, -total)
        db.add(CreditTransaction(org_id=org.id, amount=-total, balance_after=balance, kind="expired", note=note,
                                 amount_milli=-total * 1000, balance_after_milli=exact_balance_milli(org)))
    return total


async def expire_due(db: AsyncSession, org: Organization) -> None:
    """Lazy expiry — run before reading or spending a balance."""
    if await expire_included(db, org):
        await db.commit()


# ── Rates & estimates ─────────────────────────────────────────────────────────


async def rate_for_agent(db: AsyncSession, agent) -> float:
    cfg = await settings_store.get_all(db)
    return settings_store.rate_for(cfg["model_credit_rates"], float(cfg["premium_voice_surcharge"] or 0),
                                   getattr(agent, "llm_model", None), await _is_premium(agent))


async def _is_premium(agent) -> bool:
    """Premium = anything outside the curated standard voices (clones, owned or pasted voice IDs)."""
    if agent is None or not getattr(agent, "voice_id", None):
        return False
    from app.routers.settings import _premium_ids, _standard_ids

    standard = set(_standard_ids(set(_premium_ids(set()))))
    return agent.voice_id not in standard


async def cents_per_credit(db: AsyncSession, org_id: uuid.UUID) -> float:
    """Weighted average of what the account paid for its remaining paid credits (list price if none)."""
    lots = (await db.execute(select(CreditLot).where(
        CreditLot.org_id == org_id, CreditLot.credits_remaining > 0, CreditLot.amount_paid_cents.is_not(None),
        CreditLot.credits_granted > 0))).scalars().all()
    credits = sum(l.credits_remaining for l in lots)
    if not credits:
        return catalog.LIST_CENTS_PER_CREDIT
    cents = sum(l.amount_paid_cents * l.credits_remaining / l.credits_granted for l in lots)
    return cents / credits


async def breakdown(db: AsyncSession, org: Organization) -> dict:
    await expire_due(db, org)
    await reconcile(db, org)
    await db.commit()
    lots = (await db.execute(select(CreditLot).where(CreditLot.org_id == org.id, CreditLot.credits_remaining > 0)))\
        .scalars().all()
    included = [l for l in lots if l.source == "included"]
    return {
        # What's really left after per-second usage (e.g. 148.92).
        "balance": exact(exact_balance_milli(org)),
        "balance_whole": org.credits_balance or 0,
        "included": sum(l.credits_remaining for l in included),
        "included_expires_at": min((_aware(l.expires_at) for l in included if l.expires_at), default=None),
        "purchased": sum(l.credits_remaining for l in lots if l.source in ("purchased", "auto_recharge")),
        "other": sum(l.credits_remaining for l in lots if l.source in ("grant", "legacy")),
        "cents_per_credit": round(await cents_per_credit(db, org.id), 4),
        "unlimited": bool(org.unlimited_credits),
    }


# ── Calls ─────────────────────────────────────────────────────────────────────

# Credits set aside per in-flight call, so parallel calls can't spend the same balance.
RESERVE_STALE_HOURS = 2


async def reserved_in_flight(db: AsyncSession, org_id: uuid.UUID, exclude: uuid.UUID | None = None) -> int:
    from datetime import timedelta

    q = select(func.coalesce(func.sum(CallLog.credits_reserved), 0)).where(
        CallLog.org_id == org_id, CallLog.ended_at.is_(None), CallLog.credits_charged.is_(None),
        CallLog.started_at >= _now() - timedelta(hours=RESERVE_STALE_HOURS))
    if exclude:
        q = q.where(CallLog.id != exclude)
    return int((await db.execute(q)).scalar_one())


async def reserve_for_call(db: AsyncSession, org: Organization, agent, requested_seconds: int, *, customer_carrier: bool = False) -> tuple[int, float, int]:
    """Before dialing: (seconds allowed, rate, credits reserved). Raises InsufficientCredits."""
    from app.services.accounts import InsufficientCredits
    from app.services.billing import settings_store

    rate = await rate_for_agent(db, agent)
    if org.unlimited_credits:
        return requested_seconds, rate, 0
    line_fee = 0.0 if customer_carrier else float(await settings_store.get(db, "phone_minute_fee") or 0)
    per_min = rate + line_fee  # AI + phone line (the account's own carrier is its own line)
    await expire_due(db, org)
    await db.refresh(org, ["credits_balance"])
    available = (org.credits_balance or 0) - await reserved_in_flight(db, org.id)
    min_needed = max(1, math.ceil(per_min))  # at least one minute of talk time
    if available < min_needed:
        raise InsufficientCredits("You're out of calling credits. Buy more under Billing & Usage.")
    allowed = min(requested_seconds, int(available / per_min * 60))
    reserve = min(available, math.ceil(allowed * per_min / 60))
    return max(60, allowed), rate, reserve


async def free_test_seconds_left(db: AsyncSession, org: Organization) -> int:
    """Browser-test seconds still free for this account (FREE_TEST_MINUTES minus what tests already used)."""
    from app.services.billing import settings_store

    allowance = int(float(await settings_store.get(db, "free_test_minutes") or 0) * 60)
    used = (await db.execute(select(func.coalesce(func.sum(CallUsage.free_seconds), 0))
                             .where(CallUsage.org_id == org.id, CallUsage.call_type == "web"))).scalar_one()
    return max(0, allowance - int(used or 0))


async def ensure_can_test(db: AsyncSession, org: Organization) -> None:
    """Browser tests: free minutes left, or a balance to bill them against."""
    from app.services.accounts import InsufficientCredits

    if org.unlimited_credits or await free_test_seconds_left(db, org) > 0 or exact_balance_milli(org) >= 100:
        return
    raise InsufficientCredits("Your free test minutes are used up and you're out of credits. Add credits under Billing & Usage.")


def _mins(seconds: int) -> str:
    return f"{seconds // 60}:{seconds % 60:02d}"


async def charge_call(db: AsyncSession, call: CallLog) -> CallUsage | None:
    """Bill a finished call exactly once (CallUsage.call_id is unique). Caller commits.

    Phone calls: connected seconds × the model's rate (1.0 or 1.2 credits/min), plus the phone line fee
    (PHONE_MINUTE_FEE credits per started minute, the way the carrier bills). Never-connected calls are free;
    calls where no person spoke (voicemail, silence, screeners, phone trees) and calls shorter than
    min_ai_billable_seconds pay only the phone line fee.
    Browser tests: the account's free test minutes first, then seconds × the model's rate (no phone fee)."""
    from app.services.billing import settings_store

    if call.credits_charged is not None or call.call_type not in ("outbound", "web", "inbound") or not call.org_id:
        return None
    existing = (await db.execute(select(CallUsage).where(CallUsage.call_id == call.id))).scalar_one_or_none()
    if existing:
        call.credits_charged = existing.credits_deducted
        return existing
    org = await db.get(Organization, call.org_id)
    if not org:
        return None
    from app.models.agent import Agent

    agent = await db.get(Agent, call.agent_id) if call.agent_id else None
    seconds = max(0, int(call.duration_seconds or 0))
    phone = call.call_type in ("outbound", "inbound")
    # Only connected talk time is billed: a call that rang out, was busy or never connected costs nothing.
    # A line that picked up and stayed silent ("no answer" after pickup) is connected time and is billed.
    if (call.outcome in UNBILLED_OUTCOMES and (not phone or call.answered_at is None)) or \
            (phone and call.answered_at is None and seconds == 0):
        seconds = 0
    rate = call.credit_rate if call.credit_rate is not None else await rate_for_agent(db, agent)
    call.credit_rate = rate  # keep the rate this call was billed at
    free = 0
    if not phone and seconds:
        free = min(seconds, await free_test_seconds_left(db, org))
    billable = seconds - free
    # Voicemails and very short phone calls only cost the phone line, not AI time.
    min_ai = int(await settings_store.get(db, "min_ai_billable_seconds") or 0)
    if phone and (call.outcome in NO_HUMAN_OUTCOMES or seconds < min_ai or not human_spoke(call)):
        billable = 0
    # Per second at the model's rate, kept to a thousandth of a credit: 66s at 1.0/min = 1.100 credits.
    ai_milli = round(billable * rate * 1000 / 60)
    fee_milli = 0
    if phone and seconds:
        fee = 0.0 if call.customer_carrier else float(await settings_store.get(db, "phone_minute_fee") or 0)
        fee_milli = math.ceil(seconds / 60) * round(fee * 1000)
    exact_milli = ai_milli + fee_milli
    call.credits_used_milli = exact_milli
    usage = CallUsage(org_id=org.id, call_id=call.id, agent_id=call.agent_id, call_type=call.call_type,
                      model=(agent.llm_model if agent else "") or "", voice_id=(agent.voice_id if agent else "") or "",
                      connected_seconds=seconds, credit_rate=rate, credits_exact_milli=exact_milli,
                      phone_fee_milli=fee_milli, free_seconds=free)
    db.add(usage)
    if org.unlimited_credits or exact_milli == 0:
        call.credits_charged = 0
        await db.flush()
        return usage
    await expire_due(db, org)
    await reconcile(db, org)
    # Whole credits leave the lots as the used fraction adds up; the ledger row shows the exact amount.
    old_carry = org.credit_carry_milli or 0
    whole, carry = divmod(old_carry + exact_milli, 1000)
    if phone:
        note = (f"Call to {call.to_phone or 'contact'} · {_mins(seconds)} · AI {ai_milli / 1000:g} "
                f"({rate:g}/min) + phone {fee_milli / 1000:g}")
    else:
        note = f"Browser test · {_mins(seconds)}" + (f" ({_mins(free)} free)" if free else "") + f" at {rate:g} credits/min"
    taken, shortfall = await consume(db, org, int(whole), kind="usage", note=note, call_id=call.id, record=False)
    if shortfall and call.call_type == "inbound":
        # Calls coming in are answered even on an empty balance: they still pay, and the balance goes below zero.
        # The next credits bought cover it first (reconcile takes the deficit out of the new lot).
        await _change_balance(db, org, -shortfall)
        taken, shortfall = taken + shortfall, 0
        note += " · balance below zero (call coming in)"
    if shortfall:
        carry = 0  # the balance ran out; what it couldn't cover is recorded as the shortfall
    await db.execute(update(Organization).where(Organization.id == org.id).values(credit_carry_milli=carry))
    org.credit_carry_milli = carry
    billed_milli = taken * 1000 + carry - old_carry  # = exact_milli unless the balance ran out
    db.add(CreditTransaction(org_id=org.id, amount=-taken, balance_after=org.credits_balance or 0, kind="usage", note=note,
                             amount_milli=-max(0, billed_milli), balance_after_milli=exact_balance_milli(org),
                             call_id=call.id))
    usage.credits_deducted, usage.shortfall = taken, shortfall
    call.credits_charged = taken
    await db.flush()
    if shortfall:
        log.warning("call_credit_shortfall", org_id=str(org.id), call_id=str(call.id), shortfall=shortfall)
    return usage


def call_cost_milli(call: CallLog) -> int:
    """What a call cost, in thousandths of a credit."""
    if call.credits_used_milli is not None:
        return int(call.credits_used_milli)
    return int(call.credits_charged or 0) * 1000


def call_refunded_milli(call: CallLog) -> int:
    return sum(int(r.get("milli") or 0) for r in ((call.response_analysis or {}).get("_refunds") or []))


async def refund_call(db: AsyncSession, org: Organization, call: CallLog, milli: int, *, note: str,
                      created_by: uuid.UUID | None = None) -> int:
    """Give back up to what a call cost (exact to a thousandth of a credit). Caller commits. Returns the milli
    actually refunded."""
    left = call_cost_milli(call) - call_refunded_milli(call)
    milli = max(0, min(int(milli), left))
    if milli <= 0:
        return 0
    await reconcile(db, org)
    carry = (org.credit_carry_milli or 0) - milli
    whole = 0
    if carry < 0:
        whole = math.ceil(-carry / 1000)
        carry += whole * 1000
    text = f"Refund for call to {call.to_phone or 'contact'}" + (f": {note}" if note else "")
    if whole:
        lot = CreditLot(org_id=org.id, source="grant", credits_granted=whole, credits_remaining=whole)
        db.add(lot)
        await db.flush()
        await _change_balance(db, org, whole)
    await db.execute(update(Organization).where(Organization.id == org.id).values(credit_carry_milli=carry))
    org.credit_carry_milli = carry
    db.add(CreditTransaction(org_id=org.id, amount=whole, balance_after=org.credits_balance or 0, kind="refund",
                             note=text[:500], amount_milli=milli, balance_after_milli=exact_balance_milli(org),
                             call_id=call.id, created_by=created_by))
    meta = dict(call.response_analysis or {})
    meta["_refunds"] = [*(meta.get("_refunds") or []), {
        "milli": milli, "note": note[:300], "by": str(created_by) if created_by else None,
        "at": datetime.now(timezone.utc).isoformat()}]
    call.response_analysis = meta
    await db.flush()
    log.info("call_refunded", org_id=str(org.id), call_id=str(call.id), milli=milli)
    return milli
