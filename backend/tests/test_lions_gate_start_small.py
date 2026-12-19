"""Lions Gate starts slow: 50 leads per agent, other drafts deleted, extra leads stay in contacts."""

import asyncio
import uuid

from tests.test_billing import _account


def test_trims_to_fifty_and_deletes_other_drafts(client, make_client, monkeypatch):
    from sqlalchemy import func, select

    from app.database import AsyncSessionLocal
    from app.models.campaign import Campaign
    from app.models.lead import Lead
    from app.services import call_corrections as cc

    org, c = _account(client, make_client, "LG Small Co")
    agent = c.post("/api/agents/", json={"template": "sales_sdr"}).json()
    ids = {k: str(uuid.uuid4()) for k in ("a", "b", "hold")}

    async def seed():
        async with AsyncSessionLocal() as db:
            for k, cid in ids.items():
                db.add(Campaign(id=uuid.UUID(cid), org_id=uuid.UUID(org["id"]), name=k,
                                agent_id=uuid.UUID(agent["id"])))
            await db.flush()
            for k, n in (("a", 129), ("b", 129), ("hold", 10)):
                for i in range(n):
                    db.add(Lead(org_id=uuid.UUID(org["id"]), name=f"{k}{i}", phone=f"+1555{abs(hash(k)) % 1000:03d}{i:04d}",
                                campaign_id=uuid.UUID(ids[k])))
            await db.commit()

    asyncio.run(seed())
    monkeypatch.setattr(cc, "LIONS_GATE_ORG", org["id"])
    monkeypatch.setattr(cc, "_LG_KEEP", {ids["a"]: "A · Zane", ids["b"]: "B · Marissa"})
    monkeypatch.setattr(cc, "_LG_DELETE", (ids["hold"],))
    asyncio.run(cc.lions_gate_start_small())

    async def check():
        async with AsyncSessionLocal() as db:
            count = lambda cid: db.execute(select(func.count()).select_from(Lead).where(Lead.campaign_id == uuid.UUID(cid)))
            total = (await db.execute(select(func.count()).select_from(Lead).where(Lead.org_id == uuid.UUID(org["id"])))).scalar_one()
            return ((await count(ids["a"])).scalar_one(), (await count(ids["b"])).scalar_one(),
                    await db.get(Campaign, uuid.UUID(ids["hold"])), total)

    a, b, hold, total = asyncio.run(check())
    assert (a, b, hold, total) == (50, 50, None, 268)

    async def shown():
        async with AsyncSessionLocal() as db:
            return [(await db.get(Campaign, uuid.UUID(ids[k]))).total_targets for k in ("a", "b")]
    assert asyncio.run(shown()) == [50, 50]
    asyncio.run(cc.lions_gate_start_small())  # second run is a no-op
    assert asyncio.run(check())[:2] == (50, 50)
