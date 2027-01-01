"""
The call brain, layer 1 step 1: the client fact card, identity answers and the safe fallback.

Everything the agent is told about who it represents lives here, in one place, so the wording can be revised
without touching the worker. It's added to the prompt only for accounts with the fact card switched on
(Organization.fact_card_enabled, admin-only, off by default) and a card with at least a company name.

Card (BusinessProfile.fact_card, per account; Agent.fact_card_overrides replaces single fields for one agent):
    company_name      the name callers hear ("River Crossing Investments")
    short_name        an abbreviation people hear on the call ("RCI")
    short_name_said   how to say it aloud ("R C I")
    machine_name      what to say to a phone menu or AI front desk ("River Crossing Investments")
    what_we_do        one sentence
    general_line      a true, general answer for anything not on the card
    caller_name / caller_role
    service_area
    number_source     how the contact was found, in words the client is happy to have said
    hours
    allowed_claims / forbidden_claims   lists of short sentences
    needs_review      field names that were filled in automatically and not yet confirmed by a person
"""

from __future__ import annotations

import re

TEXT_FIELDS = ("company_name", "short_name", "short_name_said", "machine_name", "what_we_do", "general_line",
               "caller_name", "caller_role", "service_area", "number_source", "hours")
LIST_FIELDS = ("allowed_claims", "forbidden_claims")
LIMITS = {"what_we_do": 300, "general_line": 300, "number_source": 300}
MAX_CLAIMS = 12


def _text(value, limit: int = 120) -> str:
    text = " ".join(str(value or "").split())
    return re.sub(r"[{}<>]", "", text)[:limit]  # no template or markup characters in a prompt fact


def clean_card(raw) -> dict:
    """Only known fields, trimmed; empty fields dropped."""
    raw = raw if isinstance(raw, dict) else {}
    card: dict = {}
    for key in TEXT_FIELDS:
        value = _text(raw.get(key), LIMITS.get(key, 120))
        if value:
            card[key] = value
    for key in LIST_FIELDS:
        items = raw.get(key) if isinstance(raw.get(key), list) else []
        cleaned = [c for c in (_text(i, 200) for i in items) if c][:MAX_CLAIMS]
        if cleaned:
            card[key] = cleaned
    review = raw.get("needs_review") if isinstance(raw.get("needs_review"), list) else []
    review = [k for k in review if k in card]
    if review:
        card["needs_review"] = review
    return card


def merge(account_card: dict | None, agent_overrides: dict | None) -> dict:
    """The account's card with one agent's own values on top (a multi-brand account)."""
    card = clean_card(account_card)
    for key, value in clean_card(agent_overrides).items():
        if key != "needs_review":
            card[key] = value
    return card


def usable(card: dict | None) -> bool:
    return bool(card and card.get("company_name"))


def render(card: dict, cfg: dict | None = None) -> str:
    """The prompt section: who the agent represents, how to answer identity questions, and the safe fallback."""
    cfg = cfg or {}
    name = card["company_name"]
    short = card.get("short_name")
    said = card.get("short_name_said") or short
    caller = card.get("caller_name") or (cfg.get("persona_name") or "").strip()
    lines = ["# WHO YOU REPRESENT (the client's fact card: the only company facts you may state)"]
    facts = [f"- Company: {name}."]
    if short:
        facts.append(f"- {short} (say it as \"{said}\") is short for {name}. If anyone asks what {short} is, or "
                     f"repeats it back wrong, answer plainly: \"{short} is {name}"
                     + (f", {card['what_we_do'][0].lower() + card['what_we_do'][1:]}" if card.get("what_we_do") else "")
                     + ".\"")
    if card.get("what_we_do"):
        facts.append(f"- What they do: {card['what_we_do']}")
    if caller:
        facts.append(f"- You are {caller}" + (f", {card['caller_role']}" if card.get("caller_role") else "") + f", calling for {name}.")
    if card.get("service_area"):
        facts.append(f"- Area served: {card['service_area']}.")
    if card.get("hours"):
        facts.append(f"- Hours: {card['hours']}.")
    if card.get("number_source"):
        facts.append(f"- How you got their details (say only this): {card['number_source']}")
    for claim in card.get("allowed_claims") or []:
        facts.append(f"- You may say: {claim}")
    for claim in card.get("forbidden_claims") or []:
        facts.append(f"- Never say or imply: {claim}")
    lines += facts

    general = card.get("general_line") or (card.get("what_we_do") and f"We're {name}. {card['what_we_do']}") \
        or f"We're {name}."
    machine = card.get("machine_name") or name
    source = (f"say only what the card says: {card['number_source']}" if card.get("number_source") else
              "don't make up a source: say it's from public records or business listings only if that's true for "
              "this call, otherwise say you don't have that in front of you and offer to take them off the list")
    lines += [
        "",
        "## Answering who you are (one short line each, then back to the point)",
        f"- \"Who is this?\" / \"Who are you with?\": your name and {name}, and why you're calling, in one line.",
        f"- \"What is {short or name}?\" or \"What company is that?\": say what the company is in one plain sentence.",
        f"- \"How did you get my number?\": {source}.",
        "- \"Are you a robot / AI?\": answer honestly that you're an AI assistant calling for "
        f"{name}, then carry on if they're fine with it.",
        "- \"Is this a scam?\" / \"Why are you calling me?\": who you are, the one-line reason, and offer to let "
        "them go if it's not a fit.",
        f"- To a phone menu or AI front desk asking who's calling: say just \"{caller + ' with ' if caller else ''}{machine}\".",
        "",
        "## When the card doesn't cover it (safe fallback)",
        f"- If they ask something about the company that isn't above, give a true, general answer and move on: "
        f"\"{general}\" Then offer to have someone follow up with the specifics.",
        "- Never invent specifics: no numbers, prices, dates, licences, years in business, office locations, "
        "people's names, reviews or past conversations that aren't on this card or in your instructions.",
        "- A short honest \"I don't have that in front of me\" beats a made-up detail every time.",
    ]
    return "\n".join(lines)
