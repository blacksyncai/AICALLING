"""Intapp DealCloud: client-credentials token, schema-driven contact fields, rows query/create, interaction log."""

import json

import pytest

from app.services.crm.http import CrmError, DealCloudHttp
from app.services.crm.providers import PROVIDERS, Contact
from tests.test_re_crms import CALL, api, run  # noqa: F401  (api is a fixture)

TYPES = [{"apiName": "Company", "singularName": "Company", "id": 2011, "entryListId": 2011},
         {"apiName": "Contact", "singularName": "Contact", "id": 2012, "entryListId": 2012},
         {"apiName": "Interaction", "singularName": "Interaction", "id": 2013, "entryListId": 2013}]
CONTACT_FIELDS = [{"apiName": "FirstName", "fieldType": 1}, {"apiName": "LastName", "fieldType": 1},
                  {"apiName": "Email", "fieldType": 1}, {"apiName": "BusinessPhone", "fieldType": 1},
                  {"apiName": "Company", "fieldType": 5, "entryLists": [2011]}]
INTERACTION_FIELDS = [{"apiName": "Subject", "fieldType": 1}, {"apiName": "Notes", "fieldType": 1},
                      {"apiName": "Date", "fieldType": 4}, {"apiName": "Contacts", "fieldType": 5, "entryLists": [2012]}]
ROW = {"EntryId": 501, "FirstName": "Dana", "LastName": "Reyes", "Email": "dana@example.com",
       "BusinessPhone": "(415) 555-0123", "Company": {"id": 9, "name": "Reyes Holdings"},
       "CreatedDate": "2026-12-01T10:00:00Z"}


@pytest.fixture(autouse=True)
def fresh_tokens():
    DealCloudHttp._tokens.clear()


def handler_for(state, rows=None):
    def handler(req):
        import httpx
        path = req.url.path
        if path == "/api/rest/v1/oauth/token":
            form = dict(x.split("=", 1) for x in req.content.decode().split("&"))
            assert form["grant_type"] == "client_credentials" and form["client_secret"] == "sek"
            return httpx.Response(200, json={"access_token": "T1", "expires_in": 900})
        assert req.headers["authorization"] == "Bearer T1"
        if path == "/api/rest/v4/schema/entrytypes":
            return httpx.Response(200, json=TYPES)
        if path == "/api/rest/v4/schema/entrytypes/2012/fields":
            return httpx.Response(200, json=CONTACT_FIELDS)
        if path == "/api/rest/v4/schema/entrytypes/2013/fields":
            return httpx.Response(200, json=INTERACTION_FIELDS)
        if path == "/api/rest/v4/data/entrydata/rows/query/2012":
            state["queries"].append(json.loads(req.content))
            return httpx.Response(200, json={"totalRecords": 1, "rows": rows if rows is not None else [ROW]})
        if req.method == "POST" and path.startswith("/api/rest/v4/data/entrydata/rows/"):
            body = json.loads(req.content)
            state["created"].append((path, body))
            return httpx.Response(200, json=[{**body[0], "EntryId": 777}])
        return httpx.Response(404, json={"message": "nope"})
    return handler


def test_dealcloud_reads_imports_and_finds_contacts(api):
    p = PROVIDERS["dealcloud"]
    state = {"queries": [], "created": []}
    api["handler"] = handler_for(state)
    http = p.native_http("sek", {"site": "https://acme.dealcloud.com/", "client_id": "106"})
    assert run(p.verify(http, {"site": "acme.dealcloud.com"})) == "DealCloud · acme.dealcloud.com"
    contacts = run(p.list_contacts(http, {}))
    assert contacts == [Contact(name="Dana Reyes", phone="+14155550123", email="dana@example.com",
                                company="Reyes Holdings", external_id="501", created_at=contacts[0].created_at)]
    assert run(p.find_or_create(http, {}, Contact(name="Dana", phone="+14155550123"), create=False)) == "501"
    assert json.loads(state["queries"][-1]["query"]) == {"BusinessPhone": {"$contains": "5550123"}}


def test_dealcloud_creates_contact_and_logs_interaction(api):
    p = PROVIDERS["dealcloud"]
    state = {"queries": [], "created": []}
    api["handler"] = handler_for(state, rows=[])
    http = p.native_http("sek", {"site": "acme.dealcloud.com", "client_id": "106"})
    new_id = run(p.find_or_create(http, {}, Contact(name="Sam Lee", phone="+14155550199", email="sam@x.com"), create=True))
    assert new_id == "777"
    path, body = state["created"][0]
    assert path.endswith("/rows/2012") and body == [{"EntryId": -1, "BusinessPhone": "+14155550199",
                                                     "FirstName": "Sam", "LastName": "Lee", "Email": "sam@x.com"}]
    run(p.log_call(http, {}, "501", CALL))
    path, body = state["created"][1]
    assert path.endswith("/rows/2013")
    entry = body[0]
    assert entry["EntryId"] == -1 and entry["Contacts"] == 501 and "Wants a tour" in entry["Notes"]
    assert entry["Subject"].startswith("BlackSync AI call") and entry["Date"].startswith("2026-10-14")


def test_dealcloud_rejects_a_site_that_is_not_dealcloud():
    with pytest.raises(CrmError):
        PROVIDERS["dealcloud"].native_http("sek", {"site": "evil.example.com", "client_id": "1"})


def test_brokerage_crms_without_an_api_connect_by_webhook(client, monkeypatch):
    import asyncio
    from app.services import accounts
    from app.services.crm.providers import CallInfo

    listed = {p["key"]: p for p in client.get("/api/integrations/crm").json()["providers"]}
    for key in ("dealrelations", "dealstudio", "tupelo", "salestream", "dealcloud"):
        assert listed[key]["native"] is True and not listed[key]["setup_required_reason"]
    assert [f["name"] for f in listed["tupelo"]["fields"]] == ["api_key"]

    p = PROVIDERS["tupelo"]
    with pytest.raises(CrmError):
        p.native_http("http://insecure.example.com", {})
    sent = []
    http = p.native_http("https://hooks.zapier.com/hooks/catch/1/abc", {})

    async def fake_request(method, path, **kw):
        sent.append(kw["json"])
    monkeypatch.setattr(http, "request", fake_request)
    monkeypatch.setattr(accounts, "is_public_url", lambda url: True)
    asyncio.run(p.verify(http, {}))
    asyncio.run(p.log_call(http, {}, "+12055550100", CallInfo(call_id="c1", outcome="meeting_booked",
                                                                summary="Wants to list", phone="+12055550100")))
    assert sent[0]["event"] == "connected"
    assert sent[1]["event"] == "call.completed" and sent[1]["outcome"] == "meeting_booked" and sent[1]["crm"] == "Tupelo"

    monkeypatch.setattr(accounts, "is_public_url", lambda url: False)
    with pytest.raises(CrmError):
        asyncio.run(p.verify(http, {}))
