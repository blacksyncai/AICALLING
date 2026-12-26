"""BlackSync Admin: the separate platform-admin MCP server at /api/admin-mcp."""

import uuid
from urllib.parse import parse_qs, urlparse

from tests.test_connector import BASE, REDIRECT, _connect, _pkce

ADMIN_RES = f"{BASE}/api/admin-mcp"
SCRIPT = ("You are Maya from Acme Roofing. Call homeowners who asked about a roof quote, confirm their address, "
          "ask about the roof's age and any leaks, and book a free inspection. Keep replies short and friendly. "
          "If they are busy, offer a callback time. Never pressure anyone.") * 2


def _request(anon, resource=ADMIN_RES):
    reg = anon.post("/api/oauth/register", json={"client_name": "Claude", "redirect_uris": [REDIRECT],
                                                  "token_endpoint_auth_method": "none"})
    client_id = reg.json()["client_id"]
    verifier, challenge = _pkce()
    r = anon.get("/api/oauth/authorize", params={
        "response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT, "state": "s",
        "code_challenge": challenge, "code_challenge_method": "S256", "scope": "blacksync", "resource": resource},
        follow_redirects=False)
    assert r.status_code == 302, r.text
    return client_id, verifier, parse_qs(urlparse(r.headers["location"]).query)["req"][0]


def _admin_connect(user_client, anon):
    client_id, verifier, req = _request(anon)
    info = user_client.get("/api/oauth/request", params={"req": req}).json()
    assert info["admin"] and info["accounts"] == []
    r = user_client.post("/api/oauth/approve", json={"req": req, "approve": True})
    assert r.status_code == 200, r.text
    code = parse_qs(urlparse(r.json()["redirect"]).query)["code"][0]
    tok = anon.post("/api/oauth/token", data={"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT,
                                              "client_id": client_id, "code_verifier": verifier, "resource": ADMIN_RES})
    assert tok.status_code == 200, tok.text
    return tok.json()["access_token"]


def _rpc(c, token, method, params=None, path="/api/admin-mcp"):
    return c.post(path, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
                  headers={"Authorization": f"Bearer {token}"})


def _tool(c, token, name, args=None):
    r = _rpc(c, token, "tools/call", {"name": name, "arguments": args or {}})
    assert r.status_code == 200, r.text
    out = r.json()["result"]
    return out["structuredContent"], out.get("isError", False)


def _customer(client, name):
    r = client.post("/api/admin/orgs", json={"name": name, "owner_email": f"{uuid.uuid4().hex[:8]}@acme.test"})
    assert r.status_code == 201, r.text
    body = r.json()
    return (body.get("org") or body)["id"]


def test_the_customer_connector_is_unchanged_and_tokens_dont_cross(client, make_client):
    anon = make_client()
    customer = _connect(client, anon)["access_token"]
    names = {t["name"] for t in _rpc(anon, customer, "tools/list", path="/api/mcp").json()["result"]["tools"]}
    assert not any(n.startswith("admin_") for n in names)
    assert _rpc(anon, customer, "tools/list").status_code == 401  # a customer token on the admin server

    admin = _admin_connect(client, make_client())
    assert _rpc(anon, admin, "tools/list", path="/api/mcp").status_code == 401  # an admin token on /api/mcp
    # Admin connections are not listed with the customer's connected assistants.
    listed = {c["id"] for c in client.get("/api/oauth/connections").json()["connections"]}
    assert all(c["id"] not in listed for c in client.get("/api/admin/ai-access").json()["connections"])

    pr = make_client().get("/.well-known/oauth-protected-resource/api/admin-mcp").json()
    assert pr["resource"] == ADMIN_RES and pr["resource_name"] == "BlackSync Admin"
    assert make_client().post("/api/admin-mcp", json={}).status_code == 401


def test_approval_needs_a_super_admin_with_the_portal_unlocked(client, make_client):
    locked = make_client()
    assert locked.post("/api/auth/login", json={"email": "admin@test.dev", "password": "admin-pass-123"}).status_code == 200
    _, _, req = _request(make_client())
    assert locked.get("/api/oauth/request", params={"req": req}).json()["admin_unlocked"] is False
    assert locked.post("/api/oauth/approve", json={"req": req, "approve": True}).status_code == 423
    assert locked.post("/api/oauth/approve", json={"req": req, "approve": True, "admin_password": "nope"}).status_code == 403
    ok = locked.post("/api/oauth/approve", json={"req": req, "approve": True, "admin_password": "portal-pass-456"})
    assert ok.status_code == 200 and "code=" in ok.json()["redirect"]


def test_admin_works_in_any_account_and_everything_is_logged(client, make_client):
    org = _customer(client, "Acme Roofing")
    anon = make_client()
    token = _admin_connect(client, anon)

    init = _rpc(anon, token, "initialize").json()["result"]
    assert init["serverInfo"]["title"] == "BlackSync Admin"
    tools = {t["name"]: t for t in _rpc(anon, token, "tools/list").json()["result"]["tools"]}
    assert {"admin_list_accounts", "admin_use_account", "admin_add_credits", "create_agent", "add_contacts"} <= set(tools)
    assert "account_id" in tools["create_agent"]["inputSchema"]["properties"]

    found, err = _tool(anon, token, "admin_list_accounts", {"query": "Acme Roofing"})
    assert not err and any(a["id"] == org for a in found["accounts"])
    out, err = _tool(anon, token, "list_agents")
    assert err and "Pick the customer account" in out["error"]

    used, err = _tool(anon, token, "admin_use_account", {"account_id": org})
    assert not err and used["account"]["name"] == "Acme Roofing"
    agent, err = _tool(anon, token, "create_agent", {"name": "Roof Quotes", "system_prompt": SCRIPT,
                                                     "first_message": "Hey, is this {{name}}?"})
    assert not err, agent
    assert agent["acting_account"]["id"] == org
    added, err = _tool(anon, token, "add_contacts", {"contacts": [{"name": "Pat", "phone": "+14155550111"}]})
    assert not err and added["added"] == 1
    detail = client.get(f"/api/admin/orgs/{org}").json()
    assert detail["agents"] >= 1 and detail["contacts"] == 1

    other = _customer(client, "Other Co")
    out, err = _tool(anon, token, "list_agents", {"account_id": other})
    assert not err and out["acting_account"]["name"] == "Other Co"

    preview, err = _tool(anon, token, "admin_add_credits", {"account_id": org, "amount": 50})
    assert not err and preview["needs_confirmation"]
    done, err = _tool(anon, token, "admin_add_credits", {"account_id": org, "amount": 50, "confirmed": True})
    assert not err and done["balance"] == preview["balance_after"]

    page = client.get("/api/admin/ai-access").json()
    assert page["server_url"] == ADMIN_RES
    assert any(c["account"] == "Acme Roofing" for c in page["connections"])
    logged = {a["tool"] for a in page["actions"]}
    assert {"create_agent", "add_contacts", "admin_use_account", "admin_add_credits"} <= logged
    assert next(a for a in page["actions"] if a["tool"] == "create_agent")["account"] == "Acme Roofing"

    conn = next(c["id"] for c in page["connections"] if c["account"] == "Acme Roofing")
    assert client.delete(f"/api/admin/ai-access/{conn}").status_code == 204
    assert _rpc(anon, token, "tools/list").status_code == 401


def test_contacts_get_their_variables_from_add_csv_and_update(client, make_client):
    org = _customer(client, "Porch Light")
    anon = make_client()
    token = _admin_connect(client, anon)
    _tool(anon, token, "admin_use_account", {"account_id": org})

    added, err = _tool(anon, token, "add_contacts", {"contacts": [
        {"name": "Ann", "phone": "+14155550201", "variables": {"Area": "Austin", "loan amount": "250k"}},
        {"name": "Bob", "phone": "+14155550202"}]})
    assert not err and added["added"] == 2, added
    # Bob was added without his columns: the CSV fills them in, and adds Cy as a new contact.
    csv = "name,phone,area,property\nBob,+14155550202,Dallas,Condo\nCy,+14155550203,Houston,House\n"
    out, err = _tool(anon, token, "import_contacts_csv", {"csv": csv})
    assert not err and out["created"] == 1 and out["duplicates"] == 1 and out["updated"] == 0
    out, err = _tool(anon, token, "import_contacts_csv", {"csv": csv, "update_existing": True})
    assert not err and out["updated"] == 2 and out["created"] == 0

    people = {c["name"]: c for c in _tool(anon, token, "list_contacts", {"limit": 10})[0]["contacts"]}
    assert people["Ann"]["variables"] == {"area": "Austin", "loan_amount": "250k"}
    assert people["Bob"]["variables"] == {"area": "Dallas", "property": "Condo"}
    assert people["Cy"]["variables"] == {"area": "Houston", "property": "House"}

    upd, err = _tool(anon, token, "update_contact", {"contact_id": people["Ann"]["id"],
                                                     "variables": {"area": "Round Rock", "loan_amount": ""}})
    assert not err and upd["variables"] == {"area": "Round Rock"}


def test_resync_one_call_to_a_crm(client, make_client, monkeypatch):
    import asyncio
    from datetime import datetime, timezone

    from app.database import AsyncSessionLocal
    from app.models.call_log import CallLog
    from app.models.crm import CrmConnection
    from app.services.crm import sync

    org_id = _customer(client, "Resync Co")
    call_id, other_org_call = uuid.uuid4(), uuid.uuid4()

    async def seed():
        async with AsyncSessionLocal() as db:
            db.add(CrmConnection(org_id=uuid.UUID(org_id), provider="blacksync_crm", account_label="CRM",
                                 settings={"pipeline_id": "p1"}))
            db.add(CallLog(id=call_id, org_id=uuid.UUID(org_id), call_type="outbound", to_phone="+14047870000",
                           livekit_room_name="r-" + uuid.uuid4().hex[:6], status="completed", outcome="callback",
                           started_at=datetime.now(timezone.utc), duration_seconds=60))
            other = _customer(client, "Other Resync Co")
            db.add(CallLog(id=other_org_call, org_id=uuid.UUID(other), call_type="outbound", to_phone="+14047870001",
                           livekit_room_name="r-" + uuid.uuid4().hex[:6], status="completed", outcome="callback",
                           started_at=datetime.now(timezone.utc), duration_seconds=60))
            await db.commit()
    asyncio.run(seed())

    pushed = []

    async def fake_push(db, conn, data, *, raise_errors=False, retry=False):
        pushed.append((conn.provider, data["call_id"], data["outcome"]))
        await sync.add_log(db, conn, "call", "ok", "Logged callback requested call with Faith. Moved to Follow up requested.",
                           call_id=uuid.UUID(data["call_id"]))
    monkeypatch.setattr(sync, "push_call_to", fake_push)

    admin = _admin_connect(client, make_client())
    anon = make_client()
    args = {"account_id": org_id, "call_id": str(call_id), "crm": "blacksync_crm"}
    preview, err = _tool(anon, admin, "admin_resync_call_crm", args)
    assert not err and preview["needs_confirmation"] and pushed == []

    done, err = _tool(anon, admin, "admin_resync_call_crm", {**args, "confirmed": True})
    assert not err and done["error"] is None
    assert pushed == [("blacksync_crm", str(call_id), "callback")]
    assert done["result"][0]["message"].endswith("Moved to Follow up requested.")

    # Another account's call, or a CRM that isn't connected, is refused and nothing is sent.
    _, err = _tool(anon, admin, "admin_resync_call_crm", {**args, "call_id": str(other_org_call), "confirmed": True})
    assert err
    _, err = _tool(anon, admin, "admin_resync_call_crm", {**args, "crm": "hubspot", "confirmed": True})
    assert err and len(pushed) == 1
