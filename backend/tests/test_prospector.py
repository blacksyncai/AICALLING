"""Find B2B (Prospector): free sample, one free contact, cost-plus price per found contact (never for a miss), never the
same person twice, contacts made in the same transaction as the wallet charge and its ledger row."""

import json

import pytest

from app.config import settings
from app.routers import sparky
from app.services import prospector as pz


def _profile(n, title="CFO", company="Acme Freight"):
    return {"fit": "strong", "basic_profile": {"name": f"Person {n}", "current_title": title,
                                                 "location": {"full_location": "Dallas, Texas, United States"}},
            "social_handles": {"professional_network_identifier": {"profile_url": f"https://www.linkedin.com/in/person-{n}"}},
            "experience": {"employment_details": {"current": [{"name": f"{company} {n}", "company_website": f"http://www.acme{n}.com",
                                                                "is_default": True, "company_headcount_latest": 300,
                                                                "company_industries": ["Logistics"]}]}}}


# Who has what: 1 email+phone, 2 email, 3 phone, 4 nothing, 5 email+phone.
EMAIL = {1: "p1@acme1.com", 2: "p2@acme2.com", 5: "p5@acme5.com"}
PHONE = {1: "+12145550101", 3: "+12145550103", 5: "+12145550105"}


@pytest.fixture
def treg(monkeypatch):
    calls = []
    monkeypatch.setattr(settings, "treg_api_key", "treg_test")

    async def fake(tool_id, body, max_cost_usd=None, timeout=60.0):
        calls.append(tool_id)
        if tool_id == pz.SEARCH_TOOL:
            return {"profiles": [_profile(n) for n in range(1, 6)] + [{**_profile(9), "fit": "weak"}],
                    "next_cursor": "c2"}, 9000
        n = int(body["linkedin_url"].rsplit("-", 1)[1])
        if tool_id == pz.EMAIL_TOOL:
            return {"output": {"email": EMAIL.get(n)}, "_treg": {"verification": {"verdict": "valid"}}}, 500
        return {"output": {"phone": PHONE.get(n)}, "_treg": {"verification": {"verdict": "match"}}}, 3000

    monkeypatch.setattr(pz, "_call", fake)
    return calls


def _tool(tool_name, **args):
    return {"content": "", "tool_calls": [{"id": "x", "type": "function",
                                           "function": {"name": tool_name, "arguments": json.dumps(args)}}]}


def _last_tool(messages):
    return json.loads([m for m in messages if m["role"] == "tool"][-1]["content"])


def test_prospector_samples_free_then_charges_per_person_and_never_repeats(client, treg, monkeypatch):
    org_id = client.get("/api/sparky/config").json()["scope"].split(":")[0]
    assert client.post(f"/api/admin/orgs/{org_id}/lookup-balance",
                       json={"amount_cents": 100, "reason": "prospector test"}).status_code == 200

    replies, seen = [], []

    async def fake(messages, tools=True):
        seen.append(messages)
        r = replies.pop(0)
        return r(messages) if callable(r) else r

    monkeypatch.setattr(sparky, "_complete", fake)

    # 1) A free sample runs without approval and shows no contact details.
    replies += [_tool("find_prospects", query="CFOs at logistics companies in Texas"), {"content": "Here they are."}]
    out = client.post("/api/sparky/chat", json={"messages": [{"role": "user", "content": "find Texas logistics CFOs"}]}).json()
    sample = _last_tool(seen[-1])
    assert len(sample["people"]) == 5 and all("email" not in p and "phone" not in p for p in sample["people"])
    assert sample["people"][0]["company"] == "Acme Freight 1" and sample["people"][0]["company_domain"] == "acme1.com"

    # 2) Creating a lead agent waits for approval and is flagged as spending.
    replies += [_tool("create_lead_agent", name="TX CFOs", query="CFOs at logistics companies in Texas", per_run=3)]
    out = client.post("/api/sparky/chat", json={"messages": out["messages"] + [{"role": "user", "content": "go, 3 people"}]}).json()
    assert out["pending"]["tool"] == "create_lead_agent" and out["pending"]["spends"]
    assert "up to 3 people" in out["pending"]["summary"]

    replies += [{"content": "Done."}]
    out = client.post("/api/sparky/decide", json={"messages": out["messages"], "approve": True}).json()
    first = _last_tool(seen[-1])
    # Person 1 is the free contact; 2 (email) and 3 (phone) each cost us under 6¢ → 17¢ each.
    assert first["status"] == "ok" and first["found"] == 3 and first["free_used"] == 1, first
    assert first["charged_cents"] == 34 and first["with_phone"] == 2 and first["added_to_contacts"] == 3
    agent_id = first["agent"]["id"]

    # 3) The next run skips everyone already delivered (and the weak match).
    replies += [_tool("run_lead_agent", agent_id=agent_id, limit=3)]
    out = client.post("/api/sparky/chat", json={"messages": out["messages"] + [{"role": "user", "content": "run again"}]}).json()
    replies += [{"content": "Done."}]
    client.post("/api/sparky/decide", json={"messages": out["messages"], "approve": True})
    second = _last_tool(seen[-1])
    names = [p["name"] for p in second["people"]]
    assert names == ["Person 5"], second  # Person 4 had no email or phone: not delivered, not charged
    assert second["charged_cents"] == 17 and second["free_used"] == 0 and second["not_found"] == 1

    # Every charge is a ledger row: the contact, our data cost (admin only) and the balance after.
    mine = client.get("/api/billing/lookups").json()["ledger"]
    charges = [t for t in mine if t["kind"] == "prospect"]
    assert len(charges) == 3 and all(t["amount_cents"] == -17 and t["contact_id"] for t in charges)
    assert "provider_cost_cents" not in charges[0] and charges[0]["balance_after_cents"] == 100 - 51
    admin = client.get(f"/api/admin/billing/orgs/{org_id}").json()["wallet_ledger"]
    costs = [t["provider_cost_cents"] for t in admin if t["kind"] == "prospect"]
    assert len(costs) == 3 and all(0 < c < 6 for c in costs), costs

    contacts = client.get("/api/contacts/?search=Person").json()
    phones = {c["phone"] for c in contacts.get("contacts", contacts.get("items", []))}
    assert {"+12145550101", "+12145550103", "+12145550105"} <= phones



def test_prospector_stops_when_the_balance_is_empty(client, treg, monkeypatch):
    import asyncio
    import datetime as dt

    from app.database import AsyncSessionLocal
    from app.models.account import Organization
    from app.models.prospector import ProspectAgent

    async def go():
        async with AsyncSessionLocal() as db:
            org = Organization(name="Prospector empty co", lookup_balance_cents=0)
            db.add(org)
            await db.flush()
            # Use up the free contact first so only paid people are left.
            monkeypatch.setattr(pz, "free_left", lambda *a, **k: _zero())
            agent = ProspectAgent(org_id=org.id, name="x", query="CFOs in Texas", schedule="daily", per_run=5,
                                  want_email=True, want_phone=True, status="active", tags=[])
            db.add(agent)
            await db.commit()
            out = await pz.run(db, agent)
            assert out["status"] == "insufficient_balance", out
            assert agent.next_run_at and agent.next_run_at > dt.datetime.now(dt.timezone.utc)

    async def _zero():
        return 0

    asyncio.run(go())
    assert pz.SEARCH_TOOL not in treg  # nothing was bought


def test_deep_search_prices_found_numbers_by_tier(client, treg, monkeypatch):
    import asyncio

    from app.database import AsyncSessionLocal
    from app.models.account import Organization
    from app.models.prospector import ProspectAgent

    base = pz._call
    caps = []

    async def deep(tool_id, body, max_cost_usd=None, timeout=60.0):
        if tool_id == pz.PHONE_TOOL and max_cost_usd and max_cost_usd > pz.PHONE_MAX_USD:
            caps.append(max_cost_usd)
            n = int(body["linkedin_url"].rsplit("-", 1)[1])
            return ({"output": {"phone": "+12145550102"}}, 200_000) if n == 2 else ({"output": {}}, 0)
        return await base(tool_id, body, max_cost_usd=max_cost_usd, timeout=timeout)

    monkeypatch.setattr(pz, "_call", deep)

    async def go():
        async with AsyncSessionLocal() as db:
            org = Organization(name="Deep search co", lookup_balance_cents=500)
            db.add(org)
            await db.flush()
            agent = ProspectAgent(org_id=org.id, name="Deep", query="CFOs in Texas", schedule="once", per_run=4,
                                  want_email=True, want_phone=True, status="active", tags=[])
            db.add(agent)
            await db.commit()
            first = await pz.run(db, agent)
            offer = first["deep_search_available"]
            assert offer["people"] == 1 and offer["max_each_cents"] == 30, first
            await db.refresh(org)
            bal = org.lookup_balance_cents
            out = await pz.deep_search(db, org, agent_id=agent.id, limit=2, max_each_cents=30)
            assert out["searched"] == 2 and out["found"] == 1 and out["charged_cents"] == 25, out  # 20¢ cost → 25¢ tier
            await db.refresh(org)
            assert org.lookup_balance_cents == bal - 25
            assert caps == [0.25, 0.25]
            again = await pz.deep_search(db, org, agent_id=agent.id, limit=2, max_each_cents=30)
            assert again["status"] == "nothing_to_search"  # each person is deep-searched once

    asyncio.run(go())


def test_cost_plus_tiers():
    from app.services.billing import wallet

    tiers, over = wallet.DEFAULT_TIERS, wallet.DEFAULT_OVER_MARKUP_CENTS
    price = lambda cents: wallet.price_cents(int(cents * 10_000), tiers, over)
    assert [price(c) for c in (0, 3, 6, 6.01, 12, 12.5, 18, 20, 25)] == [17, 17, 17, 20, 20, 22, 22, 25, 25]
    assert price(25.01) == 31 and price(40) == 45  # above the top tier: our cost + 5¢, never under water
    assert wallet.validate_tiers([[12, 20], [6, 17]]) == [[6, 17], [12, 20]]
    for bad in ([[6, 5]], [[6, 17], [12, 15]], [], [["x", 1]]):
        with pytest.raises(ValueError):
            wallet.validate_tiers(bad)
    assert wallet.top_up_item("wallet_2000")["amount_cents"] == 2000
    assert wallet.top_up_item("wallet_100") is None and wallet.top_up_item("wallet_x") is None


def test_admin_retunes_tiers_without_a_deploy(client):
    bad = client.patch("/api/admin/billing/settings", json={"prospect_price_tiers": [[6, 4]]})
    assert bad.status_code == 400
    ok = client.patch("/api/admin/billing/settings", json={"prospect_price_tiers": [[10, 19], [30, 35]],
                                                            "prospect_over_tier_markup_cents": 7})
    assert ok.status_code == 200, ok.text
    got = client.get("/api/admin/billing/settings").json()
    assert got["prospect_price_tiers"] == [[10, 19], [30, 35]] and got["prospect_over_tier_markup_cents"] == 7
    back = client.patch("/api/admin/billing/settings", json={"prospect_price_tiers": [[6, 17], [12, 20], [18, 22], [25, 25]],
                                                             "prospect_over_tier_markup_cents": 5})
    assert back.status_code == 200, back.text


def test_search_blocked_with_a_top_up_prompt_when_the_wallet_is_low(client, treg, monkeypatch):
    import asyncio

    from app.database import AsyncSessionLocal
    from app.models.account import Organization

    async def go():
        async with AsyncSessionLocal() as db:
            org = Organization(name="Low wallet co", lookup_balance_cents=16)
            db.add(org)
            await db.commit()

            async def none(*a, **k):
                return 0
            monkeypatch.setattr(pz, "free_left", none)
            low = await pz.blocked(db, org.id)
            assert low["status"] == "insufficient_balance" and low["needed_cents"] == 17
            assert low["top_up"]["amounts_cents"] == [1000, 2000, 5000] and low["top_up"]["custom"]
            org.lookup_balance_cents = 17
            await db.commit()
            assert await pz.blocked(db, org.id) is None

    asyncio.run(go())


def test_wallet_top_up_amounts_in_the_catalog(client):
    cat = client.get("/api/billing/catalog").json()
    assert [f["key"] for f in cat["lookup_funds"]] == ["wallet_1000", "wallet_2000", "wallet_5000"]
    assert cat["wallet_custom"] == {"min_cents": 500, "max_cents": 100000}


def test_approving_the_same_lead_agent_twice_runs_it_once(client, treg, monkeypatch):
    """Dec 22: a slow first run, then the same approval again, made a second agent with no free contact left that
    failed with "balance too low" and hid the free contact the first one had found."""
    replies, seen = [], []

    async def fake(messages, tools=True):
        seen.append(messages)
        return replies.pop(0)

    monkeypatch.setattr(sparky, "_complete", fake)
    q = "Owners of roofing companies in Ohio"
    replies += [_tool("create_lead_agent", name="Roofers", query=q, per_run=1)]
    out = client.post("/api/sparky/chat", json={"messages": [{"role": "user", "content": "roofers, 1 person"}]}).json()
    pending_msgs = out["messages"]
    replies += [{"content": "1 contact added."}, {"content": "1 contact added."}]
    client.post("/api/sparky/decide", json={"messages": pending_msgs, "approve": True})
    first = _last_tool(seen[-1])
    client.post("/api/sparky/decide", json={"messages": pending_msgs, "approve": True})
    second = _last_tool(seen[-1])
    assert second == first and first["status"] == "ok"
    # A different call id with the same search within minutes also reuses the first agent.
    replies += [_tool("create_lead_agent", name="Roofers", query=q, per_run=1)]
    again = client.post("/api/sparky/chat", json={"messages": [{"role": "user", "content": "roofers again"}]}).json()
    replies += [{"content": "ok"}]
    client.post("/api/sparky/decide", json={"messages": again["messages"], "approve": True})
    third = _last_tool(seen[-1])
    assert third["agent"]["id"] == first["agent"]["id"] and "already saved" in third["note"]


def test_contacts_list_filters_by_ids(client):
    a = client.post("/api/contacts/", json={"name": "Ids One", "phone": "+12145550199"}).json()
    client.post("/api/contacts/", json={"name": "Ids Two", "phone": "+12145550198"})
    got = client.get(f"/api/contacts/?ids={a['id']},not-a-uuid").json()["items"]
    assert [c["name"] for c in got] == ["Ids One"]
