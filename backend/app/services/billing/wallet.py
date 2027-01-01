"""
The prepaid wallet: dollars (the account's lead balance, `lookup_balance_cents`), never expiring, spent on lead data.

Find B2B (Prospector) is priced cost-plus: what the data waterfall actually cost us for one person, mapped through
an admin-editable tier table to the price the customer pays. Only a person who comes back with a verified email or
phone is charged; a lookup that finds nothing is free however far the waterfall went. Every charge is one ledger row
(contact, our cost, price, balance after), written in the same transaction as the contact itself.
"""

from __future__ import annotations

import math

from sqlalchemy import select, update

from app.models.account import Organization
from app.models.billing import LookupBalanceTransaction

# (most our data cost may be, in cents) → price charged, in cents. Above the last tier: our cost + OVER_MARKUP.
DEFAULT_TIERS = [[6, 17], [12, 20], [18, 22], [25, 25]]
DEFAULT_OVER_MARKUP_CENTS = 5
TOP_UPS_CENTS = (1000, 2000, 5000)
CUSTOM_MIN_CENTS, CUSTOM_MAX_CENTS = 500, 100_000


def tiers_from(cfg: dict) -> tuple[list[list[int]], int]:
    raw = cfg.get("prospect_price_tiers") or DEFAULT_TIERS
    tiers = sorted(([int(a), int(b)] for a, b in raw), key=lambda t: t[0])
    return tiers, int(cfg.get("prospect_over_tier_markup_cents", DEFAULT_OVER_MARKUP_CENTS))


def validate_tiers(raw) -> list[list[int]]:
    """Admin input → a clean tier table, or ValueError with a plain reason."""
    try:
        tiers = sorted(([int(a), int(b)] for a, b in raw), key=lambda t: t[0])
    except (TypeError, ValueError) as exc:
        raise ValueError("Each tier needs a max cost and a price, in cents.") from exc
    if not 1 <= len(tiers) <= 12:
        raise ValueError("Use between 1 and 12 tiers.")
    last_cost = last_price = -1
    for cost, price in tiers:
        if cost <= last_cost or cost < 0 or price <= 0 or price > 10_000:
            raise ValueError("Tier costs must go up, and prices must be above $0.")
        if price < cost:
            raise ValueError(f"A tier priced at {price}¢ for costs up to {cost}¢ would lose money.")
        if price < last_price:
            raise ValueError("Prices can't go down as the cost goes up.")
        last_cost, last_price = cost, price
    return tiers


def price_cents(cost_micro: int, tiers: list[list[int]], over_markup: int) -> int:
    """What one found contact costs the customer, from what it cost us (micro-dollars: 1¢ = 10,000)."""
    cost = max(0, cost_micro) / 10_000
    for max_cost, price in tiers:
        if cost <= max_cost:
            return price
    return math.ceil(cost) + over_markup  # never under water, whatever the waterfall cost


def min_price(tiers: list[list[int]]) -> int:
    return min(p for _, p in tiers)


def max_tier_price(tiers: list[list[int]]) -> int:
    return max(p for _, p in tiers)


def top_up_item(key: str) -> dict | None:
    """'wallet_2000' → a one-time top-up of $20 (preset or custom amount), or None."""
    if not key.startswith("wallet_"):
        return None
    try:
        cents = int(key.removeprefix("wallet_"))
    except ValueError:
        return None
    if not CUSTOM_MIN_CENTS <= cents <= CUSTOM_MAX_CENTS:
        return None
    return {"key": key, "name": f"${cents / 100:,.2f}".replace(".00", ""), "amount_cents": cents,
            "grant_cents": cents}


async def charge(db, org_id, cents: int, *, provider_cost_micro: int, note: str, contact_id=None,
                 prospect_id=None, user_id=None) -> int | None:
    """Take `cents` from the wallet and write the ledger row, or return None (and change nothing) when the balance
    can't cover it. Atomic per row; the caller commits it together with the contact."""
    bal = (await db.execute(
        update(Organization).where(Organization.id == org_id, Organization.lookup_balance_cents >= cents)
        .values(lookup_balance_cents=Organization.lookup_balance_cents - cents)
        .returning(Organization.lookup_balance_cents))).scalar_one_or_none()
    if bal is None:
        return None
    db.add(LookupBalanceTransaction(org_id=org_id, amount_cents=-cents, balance_after_cents=bal, kind="prospect",
                                    note=note[:500], provider_cost_micro=provider_cost_micro, contact_id=contact_id,
                                    prospect_id=prospect_id, created_by=user_id))
    return bal


async def balance(db, org_id) -> int:
    return int((await db.execute(select(Organization.lookup_balance_cents).where(Organization.id == org_id)))
               .scalar_one() or 0)


def low_balance(balance_cents: int, needed_cents: int) -> dict:
    """What a blocked search returns: plain words, and how to top up."""
    return {"status": "insufficient_balance", "balance_cents": balance_cents, "needed_cents": needed_cents,
            "message": f"Balance ${balance_cents / 100:.2f}. Each found contact costs from ${needed_cents / 100:.2f}. "
                       f"Top up to keep searching.",
            "top_up": {"url": "/billing?tab=lookups", "amounts_cents": list(TOP_UPS_CENTS), "custom": True}}
