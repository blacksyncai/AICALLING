"""
Buying signals: a per-account timeline of the steps toward buying credits, and sales alerts for the admin dashboard.

Recorded here (BuyingEvent): logged in, visited billing, viewed credit packs, picked a pack, applied a discount code.
Checkouts come from Purchase rows (started = created; completed = paid, confirmed by Stripe's webhook; abandoned =
canceled / failed, or still unpaid after an hour). Only the customer's own people count: a BlackSync admin viewing
the account records nothing.

Alerts (admin only, shown in the dashboard, never emailed to the customer):
  low_credits        balance under LOW_DAYS days of the last week's usage (or under LOW_FLOOR credits), no
                     auto-recharge, not unlimited.
  viewed_no_buy      viewed or picked a credit pack in the last week and bought nothing since.
  checkout_abandoned started a credit checkout that wasn't paid (in the last week).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select

UTC = timezone.utc
FRONTEND_KINDS = {"login", "billing_viewed", "credit_packs_viewed", "credit_pack_selected"}
LABELS = {
    "login": "Logged into BlackSync",
    "billing_viewed": "Visited the billing page",
    "credit_packs_viewed": "Viewed credit packs",
    "credit_pack_selected": "Selected a credit pack",
    "code_applied": "Applied a discount code",
    "checkout_started": "Started checkout",
    "checkout_completed": "Completed checkout",
    "checkout_abandoned": "Abandoned checkout",
}
# The same step again within this many minutes is one event (a page refresh isn't a new visit).
DEDUPE_MINUTES = {"login": 30, "billing_viewed": 30, "credit_packs_viewed": 30, "credit_pack_selected": 5, "code_applied": 5}
LOW_DAYS, LOW_FLOOR, WINDOW_DAYS, ABANDON_MINUTES = 3, 20, 7, 60


async def record(db, ctx, kind: str, detail: dict | None = None) -> bool:
    """Save one step for the signed-in customer. Returns False when skipped (admin viewing, or a repeat)."""
    from app.models.buying import BuyingEvent

    if ctx.impersonating:
        return False
    now = datetime.now(UTC)
    since = now - timedelta(minutes=DEDUPE_MINUTES.get(kind, 0))
    if DEDUPE_MINUTES.get(kind):
        q = select(BuyingEvent.detail).where(BuyingEvent.org_id == ctx.org.id, BuyingEvent.user_id == ctx.user.id,
                                             BuyingEvent.kind == kind, BuyingEvent.created_at >= since)
        if any((d or {}) == (detail or {}) for d in (await db.execute(q)).scalars().all()):
            return False
    db.add(BuyingEvent(org_id=ctx.org.id, user_id=ctx.user.id, kind=kind, detail=detail or None))
    await db.commit()
    return True


def _purchase_rows(p, now: datetime) -> list[dict]:
    what = f"{p.credits:,} credits" if p.credits else (p.pack_key or p.kind)
    base = {"amount": round((p.amount_cents or 0) / 100, 2), "pack": p.pack_key, "purchase_id": str(p.id)}
    rows = [{"at": p.created_at, "kind": "checkout_started", "detail": {**base, "what": what}}]
    if p.status in ("paid", "refunded", "partially_refunded") and p.fulfilled_at:
        rows.append({"at": p.fulfilled_at, "kind": "checkout_completed", "detail": {**base, "what": what}})
    elif p.status in ("canceled", "failed") or (p.status == "pending" and _aware(p.created_at) < now - timedelta(minutes=ABANDON_MINUTES)):
        rows.append({"at": p.fulfilled_at or p.created_at + timedelta(minutes=ABANDON_MINUTES), "kind": "checkout_abandoned",
                     "detail": {**base, "what": what, "status": p.status, "error": (p.error or "")[:200] or None}})
    return rows


def _aware(d: datetime) -> datetime:
    return d if d.tzinfo else d.replace(tzinfo=UTC)


async def timeline(db, org_id: uuid.UUID, days: int = 30, limit: int = 300) -> list[dict]:
    """Newest first: recorded steps and credit checkouts, with who did them."""
    from app.models.account import User
    from app.models.billing import Purchase
    from app.models.buying import BuyingEvent

    now = datetime.now(UTC)
    since = now - timedelta(days=days)
    events = (await db.execute(select(BuyingEvent, User.email).outerjoin(User, User.id == BuyingEvent.user_id)
                               .where(BuyingEvent.org_id == org_id, BuyingEvent.created_at >= since)
                               .order_by(BuyingEvent.created_at.desc()).limit(limit))).all()
    rows = [{"at": e.created_at, "kind": e.kind, "detail": e.detail or {}, "user": email} for e, email in events]
    buys = (await db.execute(select(Purchase, User.email).outerjoin(User, User.id == Purchase.created_by)
                             .where(Purchase.org_id == org_id, Purchase.created_at >= since)
                             .order_by(Purchase.created_at.desc()).limit(limit))).all()
    for p, email in buys:
        rows += [{**r, "user": email} for r in _purchase_rows(p, now)]
    rows.sort(key=lambda r: _aware(r["at"]), reverse=True)
    return [{**r, "at": _aware(r["at"]).isoformat(), "label": LABELS.get(r["kind"], r["kind"])} for r in rows[:limit]]


async def alerts(db) -> list[dict]:
    """Open sales alerts across accounts, most recent first."""
    from app.models.account import CreditTransaction, Organization
    from app.models.billing import AutoRecharge, Purchase
    from app.models.buying import BuyingEvent

    now = datetime.now(UTC)
    since = now - timedelta(days=WINDOW_DAYS)
    out: list[dict] = []
    names = {}

    async def name(org_id):
        if org_id not in names:
            org = await db.get(Organization, org_id)
            names[org_id] = org.name if org else "Deleted account"
        return names[org_id]

    last_paid = dict((await db.execute(select(Purchase.org_id, func.max(Purchase.fulfilled_at))
                                       .where(Purchase.status.in_(("paid", "refunded", "partially_refunded")))
                                       .group_by(Purchase.org_id))).all())

    # Viewed or picked packs, nothing bought since.
    looked = (await db.execute(select(BuyingEvent.org_id, func.max(BuyingEvent.created_at))
                               .where(BuyingEvent.kind.in_(("credit_packs_viewed", "credit_pack_selected")),
                                      BuyingEvent.created_at >= since).group_by(BuyingEvent.org_id))).all()
    for org_id, at in looked:
        paid = last_paid.get(org_id)
        if paid is None or _aware(paid) < _aware(at):
            out.append({"kind": "viewed_no_buy", "org_id": str(org_id), "org_name": await name(org_id),
                        "at": _aware(at).isoformat(), "message": "Viewed credit packs but didn't buy."})

    # Started a credit checkout and didn't pay.
    started = (await db.execute(select(Purchase).where(Purchase.created_at >= since, Purchase.kind != "auto_recharge")
                                .order_by(Purchase.created_at.desc()))).scalars().all()
    seen: set = set()
    for p in started:
        if p.org_id in seen:
            continue
        seen.add(p.org_id)  # newest checkout per account decides
        if any(r["kind"] == "checkout_abandoned" for r in _purchase_rows(p, now)):
            paid = last_paid.get(p.org_id)
            if paid is None or _aware(paid) < _aware(p.created_at):
                out.append({"kind": "checkout_abandoned", "org_id": str(p.org_id), "org_name": await name(p.org_id),
                            "at": _aware(p.created_at).isoformat(), "amount": round((p.amount_cents or 0) / 100, 2),
                            "message": f"Started checkout for ${p.amount_cents / 100:,.2f} and didn't pay."})

    # Running low: under LOW_DAYS days of last week's burn (or under LOW_FLOOR), no auto-recharge.
    burn = dict((await db.execute(select(CreditTransaction.org_id, func.sum(-CreditTransaction.amount))
                                  .where(CreditTransaction.kind == "usage", CreditTransaction.created_at >= since)
                                  .group_by(CreditTransaction.org_id))).all())
    auto = set((await db.execute(select(AutoRecharge.org_id).where(AutoRecharge.enabled.is_(True)))).scalars().all())
    for org_id, used in burn.items():
        used = int(used or 0)
        if used <= 0 or org_id in auto:
            continue
        org = await db.get(Organization, org_id)
        if not org or org.unlimited_credits or org.status != "active":
            continue
        per_day = used / WINDOW_DAYS
        balance = org.credits_balance or 0
        if balance < max(LOW_FLOOR, per_day * LOW_DAYS):
            days_left = round(balance / per_day, 1) if per_day else None
            out.append({"kind": "low_credits", "org_id": str(org_id), "org_name": org.name, "at": now.isoformat(),
                        "balance": balance, "per_day": round(per_day, 1), "days_left": days_left,
                        "message": f"{balance:,} credits left, about {days_left:g} days at last week's pace."
                        if days_left is not None else f"{balance:,} credits left."})
    order = {"checkout_abandoned": 0, "low_credits": 1, "viewed_no_buy": 2}
    out.sort(key=lambda a: (order[a["kind"]], a["at"]), reverse=False)
    return out
