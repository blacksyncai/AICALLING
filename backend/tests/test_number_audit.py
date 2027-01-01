"""Read-only number audit: platform numbers against Plivo's inventory and renewal dates."""
import asyncio
import uuid
from datetime import date, timedelta

from app.database import AsyncSessionLocal
from app.models.billing import PhoneNumber
from app.services import number_audit, telephony
from tests.test_phone_numbers import _account


def test_audit_matches_plivo_inventory_and_renewals(client, make_client, monkeypatch):
    org, _ = _account(client, make_client, "Audit Co")
    org_id = uuid.UUID(org["id"])
    today = date.today()
    tag = str(uuid.uuid4().int)[:4]
    on, gone = f"+1205555{tag}", f"+1205556{tag}"

    async def setup():
        async with AsyncSessionLocal() as db:
            db.add(PhoneNumber(org_id=org_id, number=on, carrier="plivo", status="active"))
            db.add(PhoneNumber(org_id=org_id, number=gone, carrier="plivo", status="active"))
            await db.commit()
    asyncio.run(setup())

    async def objects():
        return [{"number": on.lstrip("+"), "added_on": str(today - timedelta(days=40)),
                 "renewal_date": str(today + timedelta(days=20)), "monthly_rental_rate": "0.50"},
                {"number": f"1205557{tag}", "added_on": str(today - timedelta(days=60)),
                 "renewal_date": str(today + timedelta(days=3)), "monthly_rental_rate": "0.50"}]

    async def owned(warnings=None):
        return []
    monkeypatch.setattr(number_audit, "_plivo_objects", objects)
    monkeypatch.setattr(telephony, "list_owned", owned)

    report = asyncio.run(number_audit.run())
    p = report["plivo"]
    assert p["total"] == 2 and p["renewed"] == 2 and p["renews_in_7_days"] == 1 and p["monthly_cost"] == 1.0
    assert [r["number"] for r in p["not_on_platform"]] == [f"••{tag}"]
    assert any(r["number"] == f"••{tag}" and r["org_id"] == str(org_id) for r in p["platform_says_plivo_but_missing"])
    mine = next(r for r in p["numbers"] if r["org_id"] == str(org_id))
    assert mine["on_platform"] and mine["renewed"] and "+1" not in str(report)
