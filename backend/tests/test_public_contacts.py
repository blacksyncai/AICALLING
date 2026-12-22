"""Public API v1 contacts: upsert by phone with variables, PATCH and DELETE."""

from tests.test_accounts import _login, _new_account


def _api(client, make_client, name):
    _, email = _new_account(client, name=name)
    c = _login(make_client, email)
    key = c.post("/api/integrations/api-keys", json={"name": "engine"}).json()["key"]
    return c, make_client(), {"Authorization": f"Bearer {key}"}


def test_create_upserts_by_phone_with_variables(client, make_client):
    c, api, h = _api(client, make_client, "Upsert Co")
    camp = c.post("/api/campaigns/", json={"name": "Engine"}).json()

    first = api.post("/api/v1/contacts", headers=h, json={
        "name": "Dana Lee", "phone": "(415) 555-0142", "tags": ["engine"], "campaign_id": camp["id"],
        "variables": {"Loan Amount": 250000, "city": "Austin"}})
    assert first.status_code == 201
    d = first.json()
    assert d["created"] is True and d["phone"] == "+14155550142"
    assert d["custom_fields"] == {"loan_amount": "250000", "city": "Austin"}

    # Same number again (any format): updates the same contact, no duplicate.
    again = api.post("/api/v1/contacts", headers=h, json={
        "phone": "+1 415 555 0142", "company": "Lee Homes", "tags": ["hot"],
        "variables": {"city": "Dallas", "loan_amount": ""}, "custom_fields": {"source": "nextlink"}})
    assert again.status_code == 200
    a = again.json()
    assert a["created"] is False and a["id"] == d["id"]
    assert a["name"] == "Dana Lee" and a["company"] == "Lee Homes"  # blank fields don't wipe existing ones
    assert a["tags"] == ["engine", "hot"]
    assert a["custom_fields"] == {"city": "Dallas", "source": "nextlink"}  # "" removed loan_amount
    assert c.get("/api/contacts").json()["total"] == 1
    assert c.get(f"/api/campaigns/{camp['id']}").json()["total_targets"] == 1
    assert len(api.get("/api/v1/contacts?phone=4155550142", headers=h).json()["contacts"]) == 1

    # Opting out of upsert keeps the old always-create behaviour.
    dup = api.post("/api/v1/contacts", headers=h, json={"phone": "+14155550142", "upsert": False})
    assert dup.status_code == 201 and dup.json()["id"] != d["id"]


def test_patch_get_and_delete(client, make_client):
    c, api, h = _api(client, make_client, "Patch Co")
    other_c, other_api, other_h = _api(client, make_client, "Other Co")
    cid = api.post("/api/v1/contacts", headers=h, json={"name": "Sam", "phone": "+14155550177",
                                                         "variables": {"tier": "gold"}}).json()["id"]

    p = api.patch(f"/api/v1/contacts/{cid}", headers=h, json={
        "name": "Sam Ortiz", "phone": "+14155550178", "status": "interested", "do_not_call": True,
        "variables": {"tier": "", "rate": 6.5}})
    assert p.status_code == 200
    j = p.json()
    assert j["name"] == "Sam Ortiz" and j["phone"] == "+14155550178" and j["status"] == "interested"
    assert j["custom_fields"] == {"rate": "6.5"}
    assert api.patch(f"/api/v1/contacts/{cid}", headers=h, json={"status": "bogus"}).status_code == 400
    assert api.get(f"/api/v1/contacts/{cid}", headers=h).json()["name"] == "Sam Ortiz"

    # Another account's key can't see, change or delete it.
    assert other_api.get(f"/api/v1/contacts/{cid}", headers=other_h).status_code == 404
    assert other_api.patch(f"/api/v1/contacts/{cid}", headers=other_h, json={"name": "x"}).status_code == 404
    assert other_api.delete(f"/api/v1/contacts/{cid}", headers=other_h).status_code == 404

    assert api.delete(f"/api/v1/contacts/{cid}", headers=h).status_code == 204
    assert api.get(f"/api/v1/contacts/{cid}", headers=h).status_code == 404
    assert c.get("/api/contacts").json()["total"] == 0


def test_list_paginates_with_cursor_offset_and_total(client, make_client):
    import asyncio
    from datetime import datetime, timezone

    from sqlalchemy import update

    from app.database import AsyncSessionLocal
    from app.models.lead import Lead

    c, api, h = _api(client, make_client, "Pages Co")
    ids = [api.post("/api/v1/contacts", headers=h, json={"phone": f"+1415555{n:04d}"}).json()["id"] for n in range(7)]

    # Old shape still works: newest first, default limit.
    plain = api.get("/api/v1/contacts", headers=h).json()
    assert [x["id"] for x in plain["contacts"]] == ids[::-1] and plain["total"] == 7 and plain["has_more"] is False

    def walk_cursor():
        seen, url = [], "/api/v1/contacts?limit=3"
        while url:
            page = api.get(url, headers=h).json()
            assert page["total"] == 7 and len(page["contacts"]) <= 3
            seen += [x["id"] for x in page["contacts"]]
            url = page["next"] and page["next"].split("testserver", 1)[-1]
            assert bool(page["next"]) == page["has_more"] == bool(page["next_cursor"])
        return seen

    assert walk_cursor() == ids[::-1]

    # Bulk imports share a timestamp: the cursor still visits each contact exactly once.
    same = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)

    async def flatten():
        async with AsyncSessionLocal() as db:
            await db.execute(update(Lead).where(Lead.id.in_([__import__("uuid").UUID(i) for i in ids])).values(created_at=same))
            await db.commit()

    asyncio.run(flatten())
    tied = walk_cursor()
    assert sorted(tied) == sorted(ids) and len(set(tied)) == 7

    off = api.get("/api/v1/contacts?limit=3&offset=6", headers=h).json()
    assert len(off["contacts"]) == 1 and off["offset"] == 6 and off["has_more"] is False
    assert api.get("/api/v1/contacts?limit=501", headers=h).status_code == 422
    assert api.get("/api/v1/contacts?limit=500", headers=h).status_code == 200
    assert api.get("/api/v1/contacts?cursor=garbage", headers=h).status_code == 400
