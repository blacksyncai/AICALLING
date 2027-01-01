"""Public skip-trace API (/api/v1/skip-trace): BlackSync-branded owner lookups with an account API key."""

from tests.test_lead_finder import FOUND, MISS, _account, _addr, _credits, no_free_lookups, provider  # noqa: F401


def _key(c):
    r = c.post("/api/integrations/api-keys", json={"name": "MLS app"})
    assert r.status_code in (200, 201), r.text
    return {"Authorization": f"Bearer {r.json()['key']}"}


def test_single_lookup_is_white_label_and_billed(client, make_client, provider):
    _, c = _account(client, make_client, name="MLS Co", credits=3)
    h = _key(c)
    api = make_client()
    assert api.post("/api/v1/skip-trace", json=_addr(2)).status_code == 401

    r = api.post("/api/v1/skip-trace", headers=h, json={"address": "1252 E 21st St, Erie, PA 16503"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["found"] is True and body["cached"] is False
    assert body["owner"]["name"] == "Dana Reyes" and body["owner"]["mailing_address"]["address"] == "PO Box 12"
    assert body["phones"][0] == {"number": "+18145550101", "type": "mobile", "dnc": True}
    assert body["emails"] == ["dana.reyes@example.com"] and body["account"]["credits"] == 2
    assert "dataskip" not in r.text.lower() and "dsk_" not in r.text

    again = api.post("/api/v1/skip-trace", headers=h, json=_addr(2))
    assert again.json()["cached"] is True and len(provider.calls) == 1  # same address: free
    assert api.get(f"/api/v1/skip-trace/{body['id']}", headers=h).json()["owner"]["name"] == "Dana Reyes"

    provider.reply = MISS
    miss = api.post("/api/v1/skip-trace", headers=h, json=_addr(5)).json()
    assert miss["found"] is False and miss["owner"] is None and _credits(c) == 2  # no match is free

    bad = api.post("/api/v1/skip-trace", headers=h, json={"city": "Erie"})
    assert bad.status_code == 400

    _, other = _account(client, make_client, name="Other Co")
    assert make_client().get(f"/api/v1/skip-trace/{body['id']}", headers=_key(other)).status_code == 404


def test_out_of_lookups_is_a_clean_402(client, make_client, provider):
    _, c = _account(client, make_client, name="Broke Co", credits=0)
    r = make_client().post("/api/v1/skip-trace", headers=_key(c), json=_addr(7))
    assert r.status_code == 402 and "dataskip" not in r.text.lower()
    assert provider.calls == []


def test_batch_runs_and_returns_results(client, make_client, provider):
    _, c = _account(client, make_client, name="Batch Co", credits=5)
    h = _key(c)
    api = make_client()
    r = api.post("/api/v1/skip-trace/batch", headers=h, json={"addresses": [
        {"street": "101 Main St", "city": "Erie", "state": "PA"},
        {"address": "102 Oak St, Erie, PA 16503"},
        {"street": "203 Elm St", "city": "Erie", "state": "PA"},
        {"street": "no number", "city": "Erie", "state": "PA"}]})
    assert r.status_code == 202, r.text
    b = r.json()
    assert b["addresses"] == 3 and len(b["invalid"]) == 1
    done = api.get(f"/api/v1/skip-trace/batch/{b['id']}", headers=h).json()
    assert done["status"] == "done" and done["found"] == 2 and done["not_found"] == 1
    assert done["results"][0]["owner"]["name"] == "Dana Reyes" and done["results"][0]["phones"]
    assert "dataskip" not in str(done).lower() and _credits(c) == 3


def test_admin_tool_creates_a_working_key(client, make_client, provider):
    import asyncio

    from app.connector.admin_tools import ADMIN_TOOLS
    from app.connector.tools import Session
    from app.database import AsyncSessionLocal
    from app.models.account import User
    from sqlalchemy import select

    org, _ = _account(client, make_client, name="Keyless Co", credits=2)

    async def mint():
        async with AsyncSessionLocal() as db:
            admin = (await db.execute(select(User).limit(1))).scalar_one()
            s = Session(db=db, user=admin, ctx=None)
            return await ADMIN_TOOLS["admin_create_api_key"].handler(s, {"account_id": org["id"], "name": "MLS (n8n)"})

    out = asyncio.run(mint())
    assert out["key"].startswith("bsk_") and out["account"] == "Keyless Co"
    r = make_client().post("/api/v1/skip-trace", headers={"Authorization": f"Bearer {out['key']}"}, json=_addr(9))
    assert r.status_code == 200 and r.json()["found"] is True


def test_admin_moves_api_keys_and_copies_crm_to_new_account(client, make_client, provider):
    import asyncio

    from app.connector.admin_tools import ADMIN_TOOLS
    from app.connector.tools import Session
    from app.database import AsyncSessionLocal
    from app.models.account import User
    from app.models.crm import CrmConnection
    from sqlalchemy import select

    old, _ = _account(client, make_client, name="Old Co", credits=2)
    new, _ = _account(client, make_client, name="New Co", credits=2)

    async def run(args):
        async with AsyncSessionLocal() as db:
            admin = (await db.execute(select(User).limit(1))).scalar_one()
            s = Session(db=db, user=admin, ctx=None)
            if args is None:
                key = await ADMIN_TOOLS["admin_create_api_key"].handler(s, {"account_id": old["id"], "name": "n8n"})
                import uuid
                db.add(CrmConnection(id=uuid.uuid4(), org_id=uuid.UUID(old["id"]), provider="followupboss",
                                     secret_enc="enc", account_label="Fred", settings={"log_calls": True,
                                     "activity_agent_id": "x", "auto_imports": [{"campaign_id": "y"}]}))
                await db.commit()
                return key
            return await ADMIN_TOOLS["admin_move_connections"].handler(s, args)

    key = asyncio.run(run(None))["key"]
    args = {"from_account_id": old["id"], "to_account_id": new["id"]}
    preview = asyncio.run(run(args))
    assert preview["needs_confirmation"] and preview["crms_to_copy"][0]["dropped_settings"] == ["activity_agent_id", "auto_imports"]
    done = asyncio.run(run({**args, "confirmed": True}))
    assert done["done"] and done["api_keys_to_move"][0]["name"] == "n8n"

    async def check():
        async with AsyncSessionLocal() as db:
            import uuid
            rows = (await db.execute(select(CrmConnection).where(CrmConnection.org_id == uuid.UUID(new["id"])))).scalars().all()
            return [(r.provider, r.secret_enc, r.settings) for r in rows]
    assert asyncio.run(check()) == [("followupboss", "enc", {"log_calls": True})]
    r = make_client().post("/api/v1/skip-trace", headers={"Authorization": f"Bearer {key}"}, json=_addr(9))
    assert r.status_code == 200  # same key, now billed to New Co


def test_paid_lookup_needs_an_accepted_price(client, make_client, provider):
    _, c = _account(client, make_client, name="Price Co", credits=0)
    h = _key(c)
    api = make_client()
    before = client.get("/api/admin/billing/settings").json()["property_lookup_price_cents"]
    client.patch("/api/admin/billing/settings", json={"property_lookup_price_cents": 25})
    try:
        r = api.post("/api/v1/skip-trace", headers=h, json=_addr(31))
        assert r.status_code == 402 and r.json()["code"] == "confirm_price" and r.json()["price_cents"] == 25
        assert "usage" not in r.json()
        # A ceiling under today's price isn't accepted; one at or above it is (then the balance decides).
        r = api.post("/api/v1/skip-trace", headers=h, json={**_addr(31), "max_price_cents": 20})
        assert r.json()["code"] == "confirm_price"
        r = api.post("/api/v1/skip-trace", headers=h, json={**_addr(31), "max_price_cents": 40})
        assert r.status_code == 402 and r.json()["code"] == "insufficient_balance"
        assert provider.calls == []  # nothing looked up, nothing charged
    finally:
        client.patch("/api/admin/billing/settings", json={"property_lookup_price_cents": before} if before
                     else {"clear_lookup_price": True})
