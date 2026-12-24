"""
The client fact card (call brain step 1): loading it for a call and drafting it from the business profile.

A card only reaches a call when the account's admin switch (Organization.fact_card_enabled) is on and the card
has a company name. Drafts never switch anything on; every drafted field is marked needs_review.
"""

from __future__ import annotations

import json
import re

import structlog
from sqlalchemy import select

from app.agent import brain
from app.models.account import Organization
from app.models.builder import BusinessProfile

log = structlog.get_logger(__name__)


async def card_for(db, agent) -> dict | None:
    """The merged card for this agent's calls, or None when the account doesn't use one."""
    org_id = getattr(agent, "org_id", None)
    if agent is None or org_id is None:
        return None
    try:
        enabled = (await db.execute(select(Organization.fact_card_enabled).where(Organization.id == org_id))).scalar_one_or_none()
        if not enabled:
            return None
        raw = (await db.execute(select(BusinessProfile.fact_card).where(BusinessProfile.org_id == org_id))).scalar_one_or_none()
    except Exception as exc:  # a call must never fail because of the card
        log.warning("fact_card_load_failed", error=str(exc)[:200])
        return None
    card = brain.merge(raw, getattr(agent, "fact_card_overrides", None))
    card.pop("needs_review", None)  # the call doesn't need to know what a person hasn't confirmed yet
    return card if brain.usable(card) else None


def _initials(name: str) -> str:
    words = [w for w in re.findall(r"[A-Za-z][A-Za-z']*", name) if w.lower() not in
             {"the", "of", "and", "llc", "inc", "co", "corp", "ltd", "group", "company"}]
    return "".join(w[0].upper() for w in words) if 2 <= len(words) <= 5 else ""


def draft_from_profile(profile: BusinessProfile | None) -> dict:
    """A first card from what the profile already knows, without an AI call. Every field needs review."""
    if profile is None:
        return {}
    from app.services.knowledge import iter_items

    name = (profile.name or "").strip()
    raw: dict = {"company_name": name}
    m = re.search(r"\(([A-Z]{2,6})\)", profile.description or "")
    short = m.group(1) if m else ""
    if not short:
        found = re.search(r"\b([A-Z]{2,5})\b", " ".join(i.get("text", "") for _, i in iter_items(profile.knowledge)))
        short = found.group(1) if found and found.group(1) == _initials(name) else ""
    if short:
        raw["short_name"] = short
        raw["short_name_said"] = " ".join(short)
    first = re.split(r"(?<=[.!?])\s+", (profile.description or "").strip())[0] if profile.description else ""
    if first:
        raw["what_we_do"] = first
        raw["general_line"] = f"We're {name}. {first}" if name else first
    if name:
        raw["machine_name"] = name
    card = brain.clean_card(raw)
    card["needs_review"] = [k for k in card if k != "needs_review"]
    return card


async def draft_with_ai(profile: BusinessProfile | None) -> dict:
    """The profile draft, improved from the website facts by the analysis model when it's available."""
    card = draft_from_profile(profile)
    if profile is None:
        return card
    from app.services.knowledge import iter_items
    from app.services.website import _json_chat, _messages

    facts = [i.get("text", "") for _, i in iter_items(profile.knowledge)][:120]
    data = json.dumps({"name": profile.name, "industry": profile.industry, "description": profile.description,
                       "facts": facts})[:24000]
    system = (
        "You fill a fact card that an AI phone agent uses to say who it represents. Use only what the data states; "
        "leave a field empty rather than guess. Return JSON with these keys (strings unless noted): company_name, "
        "short_name (an abbreviation the business itself uses, else empty), short_name_said (how to say it aloud, "
        "e.g. \"R C I\"), what_we_do (one plain sentence a caller would understand), general_line (one true, general "
        "sentence the agent can say when asked something it doesn't know, e.g. \"We're a local investment firm that "
        "buys homes.\"), service_area, hours, allowed_claims (list of short facts the business states about itself, "
        "max 8). Never invent numbers, years, licences or awards.")
    try:
        out = await _json_chat(_messages(system, "business profile", data))
    except Exception as exc:
        log.warning("fact_card_ai_draft_failed", error=str(exc)[:200])
        return card
    merged = {**card, **{k: v for k, v in brain.clean_card(out).items() if k != "needs_review"}}
    merged = brain.clean_card(merged)
    merged["needs_review"] = [k for k in merged if k != "needs_review"]
    return merged
