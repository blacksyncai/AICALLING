"""One-time move of "BlackSync Ultra Fast" (Groq) agents to BlackSync Ultra (Cerebras)."""

import asyncio
import uuid

from tests.test_accounts import _login, _new_account


def test_ultra_fast_agents_move_to_ultra_except_maxwell(client, make_client):
    from app.database import AsyncSessionLocal
    from app.models.account import Organization
    from app.models.agent import Agent
    from app.services.billing.promos import MAXWELL_ORG
    from app.services.call_corrections import move_ultra_fast_agents_to_ultra

    _, email = _new_account(client, name="Groq Co", credits=10)
    c = _login(make_client, email)
    a = c.post("/api/agents/", json={"template": "blank"}).json()
    b = c.post("/api/agents/", json={"template": "blank"}).json()

    async def setup():
        async with AsyncSessionLocal() as db:
            (await db.get(Agent, uuid.UUID(a["id"]))).llm_model = "qwen/qwen3.8-27b"
            (await db.get(Agent, uuid.UUID(b["id"]))).llm_model = "claude-haiku-5-5"
            mx = uuid.UUID(MAXWELL_ORG)
            if not await db.get(Organization, mx):
                db.add(Organization(id=mx, name="Maxwell"))
                await db.flush()
            m = Agent(org_id=mx, name="Max agent", llm_model="qwen/qwen3.8-27b")
            db.add(m)
            await db.commit()
            return m.id

    max_id = asyncio.run(setup())
    assert asyncio.run(move_ultra_fast_agents_to_ultra()) >= 1
    assert asyncio.run(move_ultra_fast_agents_to_ultra()) == 0  # once only

    async def read():
        async with AsyncSessionLocal() as db:
            return [(await db.get(Agent, i)).llm_model for i in (uuid.UUID(a["id"]), uuid.UUID(b["id"]), max_id)]

    assert asyncio.run(read()) == ["gpt-oss-120b", "claude-haiku-5-5", "qwen/qwen3.8-27b"]
