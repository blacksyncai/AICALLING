"""Admin-controlled platform pricing and policies (PlatformSetting rows, with safe defaults)."""

from __future__ import annotations

from sqlalchemy import select

from app.models.billing import BillingAudit, PlatformSetting

# Credits per connected minute, by LLM model (0.8–1.3). Admin-editable; these are the starting values.
DEFAULT_MODEL_RATES = {"ministral-3b-latest": 0.8, "ministral-8b-latest": 0.9, "gpt-4.1-mini": 0.8, "claude-haiku-5-5": 0.9, "gemini-3.1-flash-lite": 0.8,
                       "gpt-4.1-nano": 1.0, "gpt-4o-mini": 1.0, "ministral-14b-latest": 1.0, "mistral-small-latest": 1.0,
                       "mistral-medium-latest": 1.3, "mistral-5-nano": 0.9,
                       "qwen-3.8-27b": 1.1, "qwen/qwen3.8-27b": 1.1, "gpt-4.1": 1.1, "gpt-4o": 1.2, "gpt-oss-120b": 1.2, "inkling-2-small": 1.2, "claude-sonnet-5-5": 1.3}
# Agents with no model set, or one missing from the table, pay this (was GPT-4.1 mini's rate before mini
# dropped to 0.8; kept at 0.9 so only mini's price changed).
FALLBACK_RATE = 0.9
# Earlier defaults; a saved copy of one of them follows the current defaults instead.
_LEGACY_MODEL_RATES = [
    {"gpt-4.1-nano": 1.0, "gpt-4.1-mini": 1.0, "gpt-4o-mini": 1.0, "gpt-4.1": 1.4, "gpt-4o": 1.5},
    {"gpt-4.1-nano": 1.0, "gpt-4.1-mini": 1.0, "gpt-4o-mini": 1.0, "gpt-4.1": 1.2, "gpt-4o": 1.3},
    {"gpt-4.1-nano": 1.0, "gpt-4.1-mini": 1.0, "gpt-4o-mini": 1.0, "gpt-4.1": 1.2, "gpt-4o": 1.2},
]
# Per-model rates that were once the default; a saved copy follows the current default instead.
_SUPERSEDED_RATES = {"mistral-medium-latest": [1.1], "gpt-oss-120b": [1.6, 1.45], "qwen-3.8-27b": [1.2], "gpt-4.1": [1.2, 1.4], "gpt-4.1-mini": [1.0, 0.9],
                     "claude-haiku-5-5": [1.0], "ministral-8b-latest": [1.0], "ministral-3b-latest": [1.0]}

DEFAULTS: dict = {
    # None = paid lookups are OFF until an admin confirms a retail price.
    "property_lookup_price_cents": 12,
    # "match" = charge only when an owner is found; "completed" = every completed lookup.
    "lookup_charge_policy": "match",
    "lookup_free_daily": 5,
    # Prospector (B2B people search through Treg), charged from the lookup balance per person delivered.
    # Profile = name, title, company, LinkedIn; email and phone are added only when one is found.
    # Cost-plus tiers for each found contact: [most our data cost may be (¢), price charged (¢)], and above the
    # last tier our cost + the flat markup. Only contacts with a verified email or phone are charged.
    "prospect_price_tiers": [[6, 17], [12, 20], [18, 22], [25, 25]],
    "prospect_over_tier_markup_cents": 5,
    # Retired per-field prices (kept so saved values still load).
    "prospect_profile_cents": 5,
    "prospect_email_cents": 5,
    "prospect_phone_cents": 20,
    # Deep search for numbers the standard lookup missed: our data cost (at most this) + the markup, only when found.
    "prospect_deep_max_cents": 25,
    "prospect_deep_markup_cents": 6,
    # Free contacts (profile + email + phone) per account, once, to try it.
    "prospect_free_contacts": 1,
    # Most people one agent run may deliver, and most a single account may spend on Prospector in a month.
    "prospect_max_per_run": 100,
    "prospect_monthly_cap_cents": 10000,
    "model_credit_rates": DEFAULT_MODEL_RATES,
    # Extra credits/min for Premium (cloned) voices.
    "premium_voice_surcharge": 0.0,
    # Phone numbers included with any paid plan before the add-on applies.
    "included_phone_numbers": 1,
    "auto_recharge_max_monthly_cents": 200000,
    # Let account managers buy numbers themselves (off = they request one and an admin assigns it).
    "self_serve_numbers": False,
    # Phone line (Twilio) fee: credits per started minute of a connected phone call, on top of the AI rate.
    "phone_minute_fee": 0.053,
    # Phone calls shorter than this (and voicemails) aren't charged AI time — only the phone line fee.
    "min_ai_billable_seconds": 10,
    # Most phone calls one account's campaigns place at once, across all its campaigns (a campaign's own limit
    # still applies). Campaigns each at their own limit together broke the carrier's concurrency (Plivo 403/503).
    "account_max_concurrent_calls": 10,
    # Browser test minutes each account gets free; after that tests use credits at the AI rate (no phone fee).
    "free_test_minutes": 10,
    # Free calling credits for a self-serve signup (no card).
    "trial_credits": 30,
    # Route inbound calls on Plivo numbers into BlackSync (callbacks). Replaces whatever Plivo app the numbers use.
    "plivo_inbound_routing": True,
    # Entitlements for accounts without a paid plan (free trial). "teams" keeps today's access; "solo" is stricter.
    "no_plan_entitlements": "teams",
    # Plans whose accounts can use Radar (paid or admin-assigned). Accounts without a plan get the demo preview.
    "radar_plans": ["growth", "teams", "managed"],
    # Names BlackSync staff can reply as in support chats and tickets ("Send as").
    "support_personas": ["Giovanna P", "Macco", "Dannish", "Joshi"],
    # Booking links: Managed "Contact Sales", Managed onboarding, and "Have a Developer Build It".
    "sales_booking_url": "https://cal.com/hamza-basal-v1hqkl/onboarding-call",
    "onboarding_booking_url": "https://cal.com/hamza-basal-v1hqkl/onboarding-call",
    "expert_booking_url": "https://cal.com/hamza-basal-v1hqkl/onboarding-call",
    # Who gets Sparky: "admins" (BlackSync staff only), "beta" (staff + the accounts in sparky_beta_orgs) or "all".
    "sparky_access": "admins",
    "sparky_beta_orgs": [],
    # Most Sparky replies one account can get per day (each reply may take several model steps).
    "sparky_daily_limit": 300,
}


async def get_all(db) -> dict:
    rows = (await db.execute(select(PlatformSetting))).scalars().all()
    out = dict(DEFAULTS)
    for r in rows:
        if r.key in DEFAULTS:
            out[r.key] = _current(r.key, r.value)
    return out


# Old defaults of simple settings: a saved value equal to one of these follows the new default.
_SUPERSEDED_VALUES = {"phone_minute_fee": [0.08]}


def _current(key: str, value):
    if key in _SUPERSEDED_VALUES and value in _SUPERSEDED_VALUES[key]:
        return DEFAULTS[key]
    if key != "model_credit_rates":
        return value
    if value in _LEGACY_MODEL_RATES:
        return DEFAULT_MODEL_RATES
    # Models added after the admin saved their rates start at the default rate.
    saved = {k: v for k, v in (value or {}).items() if v not in _SUPERSEDED_RATES.get(k, [])}
    return {**DEFAULT_MODEL_RATES, **saved}


async def get(db, key: str):
    row = await db.get(PlatformSetting, key)
    return _current(key, row.value) if row is not None else DEFAULTS.get(key)


async def set_value(db, key: str, value, admin_id, reason: str) -> None:
    """Change a setting and audit it. Caller commits."""
    row = await db.get(PlatformSetting, key)
    previous = row.value if row is not None else DEFAULTS.get(key)
    if row is None:
        db.add(PlatformSetting(key=key, value=value, updated_by=admin_id))
    else:
        row.value, row.updated_by = value, admin_id
    db.add(BillingAudit(admin_id=admin_id, target="pricing", previous=f"{key}={previous}"[:64],
                        adjustment="set", new=f"{key}={value}"[:64], reason=reason))


def rate_for(rates: dict, surcharge: float, model: str | None, premium_voice: bool) -> float:
    base = float(rates.get(model or "", FALLBACK_RATE))
    return round(base + (surcharge if premium_voice else 0.0), 3)
