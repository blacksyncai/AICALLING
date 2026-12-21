"""Prospector: free sample, one free contact, pay per person found, never the same person twice, contacts made."""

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
    # Person 1 is the free contact; 2 = profile+email (10¢); 3 = profile+phone (25¢).
    assert first["status"] == "ok" and first["found"] == 3 and first["free_used"] == 1, first
    assert first["charged_cents"] == 35 and first["with_phone"] == 2 and first["added_to_contacts"] == 2
    agent_id = first["agent"]["id"]

    # 3) The next run skips everyone already delivered (and the weak match).
    replies += [_tool("run_lead_agent", agent_id=agent_id, limit=3)]
    out = client.post("/api/sparky/chat", json={"messages": out["messages"] + [{"role": "user", "content": "run again"}]}).json()
    replies += [{"content": "Done."}]
    client.post("/api/sparky/decide", json={"messages": out["messages"], "approve": True})
    second = _last_tool(seen[-1])
    names = [p["name"] for p in second["people"]]
    assert names == ["Person 4", "Person 5"], second
    assert second["charged_cents"] == 5 + 30 and second["free_used"] == 0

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


def test_deep_search_finds_missing_numbers_at_cost_plus_markup(client, treg, monkeypatch):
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
            assert offer["people"] == 2 and offer["max_each_cents"] == 31 and offer["max_total_cents"] == 62, first
            await db.refresh(org)
            bal = org.lookup_balance_cents
            out = await pz.deep_search(db, org, agent_id=agent.id, limit=2, max_each_cents=31)
            assert out["searched"] == 2 and out["found"] == 1 and out["charged_cents"] == 26, out  # 20¢ cost + 6¢
            await db.refresh(org)
            assert org.lookup_balance_cents == bal - 26
            assert caps == [0.25, 0.25]
            again = await pz.deep_search(db, org, agent_id=agent.id, limit=2, max_each_cents=31)
            assert again["status"] == "nothing_to_search"  # each person is deep-searched once

    asyncio.run(go())
