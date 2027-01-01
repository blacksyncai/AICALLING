"""Lead sources: Zillow (via Zapier) and other lead providers post leads to a private URL; the agent calls them."""

import uuid

from app.services import lead_intake
from tests.test_accounts import _login, _new_account


def test_reads_zillow_zapier_and_form_shapes():
    zap = {"Lead ID": "Z-991", "Contact Name": "Dana Cruz", "Contact Phone": "(415) 555-0177",
           "Contact Email": "dana@example.com", "Listing Address": "12 Oak St", "Price": 650000,
           "Agent Phone": "+14155550100", "Message": "Can I see it Saturday?"}
    t = lead_intake.to_trigger(zap, "zillow", "agent-1")
    assert (t["phone"], t["name"], t["email"]) == ("(415) 555-0177", "Dana Cruz", "dana@example.com")
    assert t["idempotency_key"] == "zillow:Z-991" and t["tags"] == ["Zillow"] and t["event"] == "new_lead"
    assert t["variables"]["listing_address"] == "12 Oak St" and t["variables"]["price"] == 650000
    assert t["variables"]["lead_source"] == "Zillow" and "contact_phone" not in t["variables"]

    nested = {"lead": {"id": 7, "borrower": {"first_name": "Bo", "last_name": "Diaz", "mobile": "4155550102"},
                       "loan_amount": "420000", "loan_purpose": "Purchase"}}
    t = lead_intake.to_trigger(nested, "zillow_mortgage", "a")
    assert (t["phone"], t["name"]) == ("4155550102", "Bo Diaz")
    assert t["idempotency_key"] == "zillow_mortgage:7" and t["variables"]["lead_loan_amount"] == "420000"
    assert t["variables"]["lead_source"] == "Zillow Home Loans"


def test_lead_url_creates_contact_calls_once_and_can_be_paused(client, make_client, monkeypatch):
    from app.services import quiet_hours
    from app.services.outbound_call import call_service

    dialed = []

    async def fake_dispatch(lead, db, **kw):
        dialed.append(lead.phone)

        class Call:
            id = uuid.uuid4()
        return Call()

    monkeypatch.setattr(call_service, "dispatch_call", fake_dispatch)
    monkeypatch.setattr(quiet_hours, "ok_to_call", lambda phone, now: True)

    _, email = _new_account(client, name="Zillow Team", credits=100)
    c = _login(make_client, email)
    agent = c.post("/api/agents/", json={"template": "blank"}).json()
    r = c.post("/api/lead-sources", json={"source": "zillow"})
    assert r.status_code == 201, r.text
    src = r.json()
    assert src["name"] == "Zillow" and src["url"].startswith("/api/hooks/leads/")
    hook = make_client()  # no login: the URL is the secret

    lead = {"Lead ID": "Z-1", "Contact Name": "Dana Cruz", "Contact Phone": "(415) 555-0177", "Listing Address": "12 Oak St"}
    r = hook.post(src["url"], json=lead)
    assert r.status_code == 409 and r.json()["error"] == "agent_required" and not dialed

    assert c.patch(f"/api/lead-sources/{src['id']}", json={"agent_id": agent["id"]}).status_code == 200
    r = hook.post(src["url"], json=lead)
    assert r.status_code == 201, r.text
    assert r.json()["status"] == "calling" and dialed == ["+14155550177"]
    again = hook.post(src["url"], json=lead)  # Zillow / Zapier resends: never a second call
    assert again.status_code == 200 and again.json()["duplicate"] is True and len(dialed) == 1

    # A form post works too.
    r = hook.post(src["url"], data={"first_name": "Bo", "last_name": "Diaz", "phone": "4155550102"})
    assert r.status_code == 201, r.text and dialed[-1] == "+14155550102"
    contacts = c.get("/api/contacts/?search=Dana").json()
    items = contacts.get("items") or contacts.get("contacts") or []
    assert any(x.get("name") == "Dana Cruz" for x in items)

    got = c.get("/api/lead-sources").json()["sources"][0]
    assert got["received"] == 4 and got["last_error"] is None

    assert hook.post(src["url"], json={"name": "No phone"}).status_code == 422
    assert hook.post(src["url"], content=b"not json at all{").status_code in (400, 422)
    assert hook.post("/api/hooks/leads/" + "x" * 40, json=lead).status_code == 404

    c.patch(f"/api/lead-sources/{src['id']}", json={"active": False})
    assert hook.post(src["url"], json={**lead, "Lead ID": "Z-2"}).status_code == 409
    new = c.patch(f"/api/lead-sources/{src['id']}", json={"active": True, "new_url": True}).json()
    assert new["url"] != src["url"] and hook.post(src["url"], json=lead).status_code == 404

    # Another account can't see or change it, or point it at its own agent.
    _, other_email = _new_account(client, name="Other Co", credits=10)
    o = _login(make_client, other_email)
    assert o.get("/api/lead-sources").json()["sources"] == []
    assert o.patch(f"/api/lead-sources/{src['id']}", json={"active": False}).status_code == 404
    other_agent = o.post("/api/agents/", json={"template": "blank"}).json()
    assert c.patch(f"/api/lead-sources/{src['id']}", json={"agent_id": other_agent["id"]}).status_code == 404


def test_google_ads_lead_form_webhook(client, make_client, monkeypatch):
    """Google Ads lead forms post user_column_data with a key; its test button must never place a call."""
    from app.services import quiet_hours
    from app.services.outbound_call import call_service

    dialed = []

    async def fake_dispatch(lead, db, **kw):
        dialed.append(lead.phone)

        class Call:
            id = uuid.uuid4()
        return Call()

    monkeypatch.setattr(call_service, "dispatch_call", fake_dispatch)
    monkeypatch.setattr(quiet_hours, "ok_to_call", lambda phone, now: True)

    _, email = _new_account(client, name="PPC Team", credits=100)
    c = _login(make_client, email)
    agent = c.post("/api/agents/", json={"template": "blank"}).json()
    src = c.post("/api/lead-sources", json={"source": "google_ads", "agent_id": agent["id"]}).json()
    assert src["name"] == "Google Ads lead forms" and src["key"]
    hook = make_client()

    def lead(**kw):
        return {"lead_id": "GA-1", "api_version": "1.0", "form_id": 42, "campaign_id": 7, "gcl_id": "abc",
                "google_key": src["key"], "is_test": False,
                "user_column_data": [{"column_name": "Full Name", "string_value": "Ana Ruiz", "column_id": "FULL_NAME"},
                                     {"column_name": "User Phone", "string_value": "+14155550188", "column_id": "PHONE_NUMBER"},
                                     {"column_name": "User Email", "string_value": "ana@example.com", "column_id": "EMAIL"},
                                     {"column_name": "Zip", "string_value": "94110", "column_id": "POSTAL_CODE"}], **kw}

    t = lead_intake.to_trigger(lead(), "google_ads", "a")
    assert (t["phone"], t["name"], t["email"]) == ("+14155550188", "Ana Ruiz", "ana@example.com")
    assert t["idempotency_key"] == "google_ads:GA-1" and t["variables"]["postal_code"] == "94110"
    assert "google_key" not in t["variables"] and t["tags"] == ["Google Ads"]

    r = hook.post(src["url"], json=lead(is_test=True))  # Google's "Send test data"
    assert r.status_code == 200 and r.json()["test"] is True and not dialed
    assert hook.post(src["url"], json=lead(google_key="wrong")).status_code == 403 and not dialed
    r = hook.post(src["url"], json=lead())
    assert r.status_code == 201, r.text
    assert dialed == ["+14155550188"]
