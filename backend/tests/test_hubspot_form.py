"""HubSpot form integration: each qualifying call is submitted to a client's HubSpot form (no CRM access)."""
import asyncio
import datetime as dt
import json
import pathlib
import uuid

import httpx
import pytest

from app.services.crm import providers
from app.services.crm.http import BaseHttp, CrmError
from app.services.crm.providers import PROVIDERS, CallInfo, parse_hubspot_form_link

LINK = "https://41dfzc.share-na2.hsforms.com/24Sl1fn8aSEOkSX2icWi-Pw"
GUID = "e129757e-7f1a-4843-a449-7da27168be3f"
DEFINITION = json.loads((pathlib.Path(__file__).parent / "fixtures" / "hubspot_form_definition.json").read_text())
P = PROVIDERS["hubspot_form"]


@pytest.fixture
def hs(monkeypatch):
    sent: list[httpx.Request] = []

    def handler(req: httpx.Request):
        sent.append(req)
        if req.method == "GET" and "render-definition" in req.url.path:
            return httpx.Response(200, json=DEFINITION)
        if req.method == "POST" and "/submissions/v3/integration/submit/" in req.url.path:
            return httpx.Response(200, json={"inlineMessage": "Thanks"})
        return httpx.Response(404, json={"message": "nope"})

    monkeypatch.setattr(BaseHttp, "client_factory",
                        staticmethod(lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))))
    providers._FORM_DEFS.clear()
    return sent


def test_share_link_resolves_portal_and_form():
    assert parse_hubspot_form_link(LINK) == ("244171560", GUID, "na2")
    assert parse_hubspot_form_link(f"244171560/{GUID}")[:2] == ("244171560", GUID)
    with pytest.raises(CrmError):
        parse_hubspot_form_link("https://example.com/form")


def booked_call(**kw):
    start = dt.datetime(2026, 12, 4, 15, 30, tzinfo=dt.timezone(dt.timedelta(hours=-5), "EST"))
    base = dict(call_id=str(uuid.uuid4()), outcome="meeting_booked", summary="Agreed to a 15-minute call with Oksana.",
                duration_seconds=120, phone="+19733367463", meeting_time="Friday at 3:30 PM", meeting_start=start,
                url="https://blacksync.si/calls/1", transcript="Agent: Hi Sai…",
                contact={"name": "Sai", "full_name": "Sai Gali", "email": "sai@example.com", "phone": "+19733367463",
                         "property_address": "2246 Donnington NW Lane", "property_city": "Concord",
                         "listing_status": "Expired"})
    base.update(kw)
    return CallInfo(**base)


def test_booked_call_submits_mapped_fields(hs):
    http = P.native_http(LINK, {})

    async def run():
        assert "244171560" in await P.verify(http, {})
        await P.log_call(http, {}, "form", booked_call())

    asyncio.run(run())
    post = [r for r in hs if r.method == "POST"]
    assert len(post) == 1 and post[0].url.host == "api.hsforms.com"
    assert post[0].url.path == f"/submissions/v3/integration/submit/244171560/{GUID}"
    vals = {f["name"]: f["value"] for f in json.loads(post[0].content)["fields"]}
    assert vals["firstname"] == "Sai" and vals["lastname"] == "Gali" and vals["email"] == "sai@example.com"
    assert vals["bsync_phone"] == "+19733367463"
    assert vals["bsync_property_address"] == "2246 Donnington NW Lane, Concord"
    assert vals["bsync_appointment_type"] == "Phone Call"
    assert vals["bsync_appointment_date__time"] == str(int(dt.datetime(2026, 12, 4, tzinfo=dt.timezone.utc).timestamp() * 1000))
    assert vals["bsync_appointment_time"] == "3:30 PM EST"
    assert vals["lead_source"] == "Expired"            # matched one of the form's options
    assert vals["lead_source_vendor"] == "BSync"       # the form's hidden value
    assert vals["bsync_call_result"] == "Meeting booked" and vals["bsync_call_link"].endswith("/calls/1")
    assert "phone" not in vals and "lead_type" not in vals   # only fields the form has / listed options


def test_missing_details_still_satisfy_required_fields_and_skip_dnc(hs):
    http = P.native_http(LINK, {})
    call = booked_call(outcome="interested", meeting_start=None, meeting_time="",
                       contact={"name": "", "phone": "+14155550123"})

    async def run():
        await P.log_call(http, {}, "form", call)
        await P.log_call(http, {}, "form", booked_call(outcome="do_not_call"))

    asyncio.run(run())
    post = [r for r in hs if r.method == "POST"]
    assert len(post) == 1
    vals = {f["name"]: f["value"] for f in json.loads(post[0].content)["fields"]}
    assert vals["firstname"] == "Unknown" and vals["lastname"] == "-" and vals["bsync_property_address"] == "Not provided"
    assert "email" not in vals and "bsync_appointment_type" not in vals


def test_in_person_meeting_detected(hs):
    vals = P.values(booked_call(summary="They'll meet Oksana in person at the property."),
                    {"bsync_appointment_type": {"type": "dropdownSelect", "options": ["Phone Call", "In-Person"]}})
    assert vals["bsync_appointment_type"] == "In-Person"


def test_sync_fills_contact_fields_and_meeting_from_the_record(client, hs, monkeypatch):
    from cryptography.fernet import Fernet

    from app.config import settings
    from app.database import AsyncSessionLocal
    from app.models.crm import CrmConnection
    from app.models.lead import Lead
    from app.services import secret_store
    from app.services.crm import sync

    monkeypatch.setattr(settings, "secrets_encryption_key", Fernet.generate_key().decode())
    org_id = uuid.UUID(client.get("/api/auth/me").json()["org"]["id"])
    lead_id = uuid.uuid4()

    async def run():
        async with AsyncSessionLocal() as db:
            db.add(Lead(id=lead_id, org_id=org_id, name="Jacob", phone="+18282056365", email="jake@example.com",
                        custom_fields={"full_name": "Jacob Frogge", "property_address": "105 Lake Mist Drive",
                                       "property_city": "Belmont", "listing_status": "Withdrawn"}))
            conn = CrmConnection(org_id=org_id, provider="hubspot_form", method="api_key", config={},
                                 account_label="form", secret_enc=secret_store.encrypt_value(LINK),
                                 settings={**sync.defaults(), "only_outcomes": ["meeting_booked", "interested"]})
            db.add(conn)
            await db.commit()
            base = {"duration_seconds": 90, "to_phone": "+18282056365", "summary": "Booked a call with Oksana.",
                    "contact": {"id": str(lead_id), "name": "Jacob", "phone": "+18282056365"},
                    "started_at": "2026-12-03T15:00:00+00:00"}
            await sync.push_call_to(db, conn, {**base, "call_id": str(uuid.uuid4()), "outcome": "not_interested"})
            await sync.push_call_to(db, conn, {**base, "call_id": str(uuid.uuid4()), "outcome": "meeting_booked",
                                               "meeting_time": "2026-12-05T14:00:00-05:00"}, raise_errors=True)
            await db.commit()

    asyncio.run(run())
    post = [r for r in hs if r.method == "POST"]
    assert len(post) == 1   # the not-interested call isn't submitted
    vals = {f["name"]: f["value"] for f in json.loads(post[0].content)["fields"]}
    assert (vals["firstname"], vals["lastname"]) == ("Jacob", "Frogge")
    assert vals["bsync_property_address"] == "105 Lake Mist Drive, Belmont" and vals["email"] == "jake@example.com"
    assert vals["bsync_appointment_time"].startswith("2:00 PM")
    assert "lead_source" not in vals   # "Withdrawn" isn't one of the form's options
