"""Call brain step 1: the client fact card, identity answers and the safe fallback (app/agent/brain.py)."""
import asyncio
import uuid

from app.agent import brain
from app.agent.runtime import build_instructions

CARD = {"company_name": "Acme Capital Investments", "short_name": "ACI", "short_name_said": "A C I",
        "what_we_do": "We buy houses for cash in the area.", "caller_name": "Jennifer",
        "forbidden_claims": ["We're licensed real estate agents."], "needs_review": ["short_name"],
        "bogus": "dropped", "machine_name": "Acme {{x}} Capital"}


def test_card_is_cleaned_and_rendered():
    card = brain.clean_card(CARD)
    assert "bogus" not in card and card["machine_name"] == "Acme x Capital"
    assert card["needs_review"] == ["short_name"]
    text = brain.render(card)
    assert "ACI is Acme Capital Investments, we buy houses for cash in the area." in text
    assert 'say it as "A C I"' in text
    assert "Never say or imply: We're licensed real estate agents." in text
    assert "Never invent specifics" in text
    assert "public records" in text  # no source on the card: the honest fallback, not an invented source
    assert not brain.usable({"short_name": "ACI"})


def test_agent_overrides_replace_single_fields():
    card = brain.merge(CARD, {"caller_name": "Maddy", "needs_review": ["caller_name"]})
    assert card["caller_name"] == "Maddy" and card["company_name"] == "Acme Capital Investments"


def test_prompt_only_gets_the_card_when_one_is_passed():
    cfg = {"system_prompt": "Pitch.", "business_name": "Acme"}
    assert "# WHO YOU REPRESENT" not in build_instructions(cfg, {}, channel="phone", call_type="outbound")
    with_card = build_instructions({**cfg, "fact_card": brain.clean_card(CARD)}, {}, channel="phone", call_type="outbound")
    assert "# WHO YOU REPRESENT" in with_card
    assert with_card.index("# WHO YOU REPRESENT") < with_card.index("# YOUR ROLE AND SCRIPT")


def test_draft_from_profile_marks_everything_for_review():
    from app.models.builder import BusinessProfile
    from app.services.fact_card import draft_from_profile

    p = BusinessProfile(name="River Bend Investments", description="River Bend Investments (RBI) buys homes as-is. Call us.")
    card = draft_from_profile(p)
    assert card["short_name"] == "RBI" and card["what_we_do"].startswith("River Bend Investments (RBI) buys")
    assert set(card["needs_review"]) == {k for k in card if k != "needs_review"}


def test_card_reaches_calls_only_when_the_admin_switch_is_on(client):
    saved = client.put("/api/business-profile/fact-card", json={"card": CARD})
    assert saved.status_code == 200, saved.text
    assert saved.json()["enabled"] is False and "# WHO YOU REPRESENT" in saved.json()["preview"]

    from sqlalchemy import select

    from app.database import AsyncSessionLocal
    from app.models.account import Organization
    from app.services.fact_card import card_for

    org_id = uuid.UUID(client.get("/api/auth/me").json()["org"]["id"])

    class _Agent:
        def __init__(self):
            self.org_id = org_id
            self.fact_card_overrides = {"caller_name": "Maddy"}

    async def load():
        async with AsyncSessionLocal() as db:
            return await card_for(db, _Agent())

    assert asyncio.run(load()) is None  # off by default
    try:
        assert client.patch(f"/api/admin/orgs/{org_id}", json={"fact_card_enabled": True}).status_code == 200
        card = asyncio.run(load())
        assert card["company_name"] == "Acme Capital Investments" and card["caller_name"] == "Maddy"
        assert "needs_review" not in card
    finally:
        client.patch(f"/api/admin/orgs/{org_id}", json={"fact_card_enabled": False})

    async def enabled():
        async with AsyncSessionLocal() as db:
            return (await db.execute(select(Organization.fact_card_enabled).where(Organization.id == org_id))).scalar_one()

    assert asyncio.run(enabled()) is False
