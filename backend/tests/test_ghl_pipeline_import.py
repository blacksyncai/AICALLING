"""GoHighLevel: import everyone in a pipeline or stage, custom fields as script variables, notes before the call."""
import asyncio

from app.services.crm.http import CrmError
from app.services.crm.providers import HighLevel

PIPES = {"pipelines": [{"id": "p1", "name": "Sellers", "stages": [
    {"id": "s1", "name": "New lead", "position": 1}, {"id": "s2", "name": "Appointment set", "position": 2}]},
    {"id": "p2", "name": "Buyers", "stages": [{"id": "b1", "name": "Touring", "position": 1}]}]}


class Http:
    def __init__(self):
        self.calls = []

    async def request(self, method, path, params=None, json=None):
        self.calls.append((path, params or {}))
        if path == "/opportunities/pipelines":
            return PIPES
        if path == "/opportunities/search":
            if params.get("contact_id"):
                return {"opportunities": [{"id": "o1", "status": "open", "pipelineId": "p1", "pipelineStageId": "s2",
                                           "monetaryValue": 450000}]}
            stage = params.get("pipeline_stage_id")
            rows = {
                "s1": [{"contactId": "c1", "contact": {"id": "c1", "name": "Ann Lee", "phone": "+15125550101", "tags": ["seller"]}},
                       {"contactId": "c2", "contact": {"id": "c2", "name": "No Phone"}}],   # phone looked up
                "s2": [{"contactId": "c3", "contact": {"id": "c3", "name": "Bo Diaz", "phone": "+15125550103", "tags": ["DNC"]}},
                       {"contactId": "c1", "contact": {"id": "c1", "name": "Ann Lee", "phone": "+15125550101"}}],  # dupe
                "b1": [{"contactId": "c9", "contact": {"id": "c9", "name": "Buyer", "phone": "+15125550109"}}],
            }[stage]
            return {"opportunities": rows, "meta": {}}
        if path == "/contacts/c2":
            return {"contact": {"id": "c2", "contactName": "Cal Ray", "phone": "+15125550102", "tags": []}}
        if path == "/contacts/c1":
            return {"contact": {"id": "c1", "firstName": "Ann", "lastName": "Lee", "phone": "+15125550101",
                                "address1": "12 Oak St", "city": "Austin", "state": "TX", "postalCode": "78701",
                                "source": "Zillow", "assignedTo": "u1", "tags": ["seller", "hot"],
                                "customFields": [{"id": "cf1", "value": "Kitchen remodel"}, {"id": "cf2", "value": ["3", "bed"]},
                                                 {"id": "cfx", "value": "unknown field"}]}}
        if path == "/locations/loc/customFields":
            return {"customFields": [{"id": "cf1", "name": "Motivation", "model": "contact"},
                                     {"id": "cf2", "name": "Bedrooms", "model": "contact"},
                                     {"id": "cf3", "name": "Deal size", "model": "opportunity"}]}
        if path == "/users/":
            return {"users": [{"id": "u1", "name": "Steve Agent"}]}
        if path == "/contacts/c1/notes":
            return {"notes": [{"body": "<p>Wants to list in <b>spring</b></p>", "dateAdded": "2026-12-01T10:00:00Z"},
                              {"body": "Called, no answer", "dateAdded": "2026-11-01T10:00:00Z"}, {"body": " "}]}
        if path == "/locations/loc/tags":
            return {"tags": [{"name": "seller"}]}
        raise CrmError("not found", 404)


CFG = {"location_id": "loc"}


def test_import_options_offer_pipelines_with_their_stages():
    HighLevel._cache.clear()
    opts = asyncio.run(HighLevel().import_options(Http(), CFG))
    pipe = next(o for o in opts if o["key"] == "pipeline")
    assert pipe["type"] == "pipeline" and pipe["stage_key"] == "stages"
    assert [s["label"] for s in pipe["options"][0]["stages"]] == ["New lead", "Appointment set"]
    assert any(o["key"] == "tags" for o in opts)


def test_import_by_stage_and_by_whole_pipeline():
    HighLevel._cache.clear()
    p, http = HighLevel(), Http()
    rows = asyncio.run(p.list_contacts(http, CFG, filters={"stages": ["s1"]}))
    assert [(c.name, c.phone, c.stage) for c in rows] == [("Ann Lee", "+15125550101", "New lead"),
                                                           ("Cal Ray", "+15125550102", "New lead")]
    whole = asyncio.run(p.list_contacts(http, CFG, filters={"pipeline": ["p1"]}))
    assert [c.external_id for c in whole] == ["c1", "c2", "c3"]  # each person once
    assert next(c for c in whole if c.external_id == "c3").dnc is True
    tagged = asyncio.run(p.list_contacts(http, CFG, filters={"pipeline": ["p1"], "tags": ["seller"]}))
    assert [c.external_id for c in tagged] == ["c1"]
    assert asyncio.run(p.list_contacts(http, CFG, filters={"pipeline": ["gone"]})) == []


def test_contact_fields_include_custom_fields_stage_and_owner():
    HighLevel._cache.clear()
    p = HighLevel()
    fields = asyncio.run(p.person_fields(Http(), CFG, "c1"))
    assert fields["first_name"] == "Ann" and fields["full_address"] == "12 Oak St, Austin, TX 78701"
    assert fields["stage"] == "Appointment set" and fields["pipeline"] == "Sellers"
    assert fields["opportunity_value"] == "$450,000" and fields["assigned_agent"] == "Steve Agent"
    assert fields["motivation"] == "Kitchen remodel" and fields["bedrooms"] == "3, bed"
    catalog = {f["key"]: f["label"] for f in asyncio.run(p.field_catalog(Http(), CFG))}
    assert catalog["motivation"] == "Motivation (custom)" and "deal_size" not in catalog


def test_context_has_stage_and_latest_notes_without_html():
    HighLevel._cache.clear()
    text = asyncio.run(HighLevel().context(Http(), CFG, "c1"))
    lines = text.split("\n")
    assert lines[0] == "Pipeline: Sellers › Appointment set"
    assert lines[1] == "Note 2026-12-01: Wants to list in spring" and len(lines) == 3
