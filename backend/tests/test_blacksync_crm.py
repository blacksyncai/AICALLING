"""BlackSync CRM (crm.blacksync.ai): a fake CRM that follows docs/blacksync-crm-api.md."""

import asyncio
import datetime as dt
import json

import httpx
import pytest

from app.services.crm.http import BaseHttp, CrmError
from app.services.crm.providers import PROVIDERS, CallInfo, Contact

P = PROVIDERS["blacksync_crm"]
CFG = {}


class FakeCrm:
    def __init__(self):
        self.persons = {1: {"id": 1, "name": "Ana Ruiz", "contact_numbers": [{"value": "+15125550181"}],
                            "emails": [], "tags": ["Seller"], "created_at": "2026-12-01T10:00:00Z",
                            "stats": {"calls": 2, "connected_calls": 1, "last_call_at": "2026-12-18T15:00:00Z"}}}
        self.pipelines = [{"id": 7, "name": "Sellers", "stages": [
            {"id": 70, "code": "new", "name": "New", "sort_order": 1},
            {"id": 71, "code": "follow-up", "name": "Follow up", "sort_order": 2},
            {"id": 72, "code": "won", "name": "Won", "sort_order": 3}]}]
        self.leads, self.activities, self.seen = {}, {}, []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        assert req.url.path.startswith("/api/blacksync/v1/") and req.headers["Authorization"] == "Bearer bsc_test"
        path, q = req.url.path.removeprefix("/api/blacksync/v1"), req.url.params
        body = json.loads(req.content) if req.content else {}
        self.seen.append((req.method, path, dict(q), body))
        if path == "/me":
            return httpx.Response(200, json={"data": {"workspace": {"name": "Starlink Realty"}, "user": {"email": "steve@x.com"}}})
        if path == "/persons" and req.method == "GET":
            rows = [p for p in self.persons.values() if not q.get("phone")
                    or q["phone"] in [n["value"] for n in p["contact_numbers"]]]
            return httpx.Response(200, json={"data": rows[: int(q.get("limit", 100))], "meta": {"next_cursor": None}})
        if path == "/persons" and req.method == "POST":
            pid = max(self.persons) + 1
            self.persons[pid] = {"id": pid, **body}
            return httpx.Response(201, json={"data": self.persons[pid]})
        if path.startswith("/persons/") and req.method == "PATCH":
            self.persons[int(path.split("/")[2])].update(body)
            return httpx.Response(200, json={"data": {}})
        if path == "/pipelines":
            return httpx.Response(200, json={"data": self.pipelines})
        if path == "/leads" and req.method == "GET":
            rows = [l for l in self.leads.values() if (not q.get("person_id") or str(l["person_id"]) == q["person_id"])
                    and (not q.get("pipeline_id") or str(l["pipeline_id"]) == q["pipeline_id"])
                    and (not q.get("stage_id") or str(l["stage_id"]) == q["stage_id"]) and l["status"] == "open"]
            if q.get("include") == "person":
                rows = [{**l, "person": self.persons[int(l["person_id"])]} for l in rows]
            return httpx.Response(200, json={"data": rows})
        if path == "/leads" and req.method == "POST":
            lid = 100 + len(self.leads)
            self.leads[lid] = {"id": lid, "status": "open", **body}
            return httpx.Response(201, json={"data": self.leads[lid]})
        if path.startswith("/leads/") and req.method == "PATCH":
            self.leads[int(path.split("/")[2])].update(body)
            return httpx.Response(200, json={"data": {}})
        if path == "/activities" and req.method == "POST":
            self.activities[body["external_id"]] = body  # idempotent on external_id
            return httpx.Response(201, json={"data": {"id": len(self.activities)}})
        return httpx.Response(404, json={"message": "not found"})


@pytest.fixture
def crm(monkeypatch):
    fake = FakeCrm()
    monkeypatch.setattr(BaseHttp, "client_factory",
                        staticmethod(lambda: httpx.AsyncClient(transport=httpx.MockTransport(fake))))
    return fake


def run(coro):
    return asyncio.run(coro)


def test_connects_to_crm_blacksync_by_default_and_rejects_bad_addresses(crm):
    http = P.native_http("bsc_test", CFG)
    assert http.base_url == "https://crm.blacksync.ai/api/blacksync/v1"
    assert run(P.verify(http, CFG)) == "Starlink Realty · steve@x.com"
    for bad in ("http://crm.blacksync.ai", "https://localhost", "https://10.0.0.1", "https://crm.blacksync.ai/x"):
        with pytest.raises(CrmError):
            P.native_http("bsc_test", {"instance_url": bad})
    with pytest.raises(CrmError):
        P.native_http("Bearer bsc_test", CFG)


def test_finds_or_creates_people_and_logs_calls_on_their_lead(crm):
    http = P.native_http("bsc_test", CFG)
    assert run(P.find_or_create(http, CFG, Contact(phone="+15125550181"), False)) == "1"
    assert run(P.find_or_create(http, CFG, Contact(name="Bo Li", phone="+15125550182"), False)) is None
    new = run(P.find_or_create(http, CFG, Contact(name="Bo Li", phone="+15125550182", company="Li Homes"), True))
    assert crm.persons[int(new)]["source"] == "BlackSync AI" and crm.persons[int(new)]["organization_name"] == "Li Homes"

    pipe = run(P.pipelines(http, CFG))[0]
    assert [s["kind"] for s in pipe["stages"]] == ["active", "active", "won"]
    assert run(P.set_stage(http, CFG, "1", pipe, "71", create=True, forward_only=True, name="Ana")) == "Lead created in Follow up"
    assert run(P.set_stage(http, CFG, "1", pipe, "70", create=True, forward_only=True)) is None  # never backwards

    call = CallInfo(call_id="c1", outcome="interested", summary="Wants a CMA next week", duration_seconds=95,
                    started_at=dt.datetime(2026, 12, 18, 15, tzinfo=dt.timezone.utc), transcript="Agent: Hi\nCustomer: Hey")
    run(P.log_call(http, CFG, "1", call))
    run(P.log_call(http, CFG, "1", call))  # a retry doesn't duplicate
    assert list(crm.activities) == ["blacksync-call-c1"]
    act = crm.activities["blacksync-call-c1"]
    assert act["type"] == "call" and act["lead_id"] == 100 and act["additional"]["transcript"].startswith("Agent")
    assert "Wants a CMA" in act["comment"]

    run(P.mark_dnc(http, CFG, "1"))
    assert crm.persons[1]["do_not_call"] is True


def test_pipeline_queue_and_radar(crm):
    http = P.native_http("bsc_test", CFG)
    pipe = run(P.pipelines(http, CFG))[0]
    deal = run(P.enqueue(http, CFG, "1", pipe, "70"))
    assert run(P.enqueue(http, CFG, "1", pipe, "70")) == deal  # reused, not duplicated
    q = run(P.queued(http, CFG, "70"))
    assert q[0]["external_id"] == "1" and q[0]["contact"].phone == "+15125550181"

    sig = run(P.scan_signals(http, CFG, limit=10))
    assert sig[0].calls == 2 and sig[0].connected_calls == 1 and sig[0].tags == ["Seller"]


def test_blacksync_cloud_is_retired_for_new_connections(client):
    keys = [p["key"] for p in client.get("/api/integrations/crm").json()["providers"]]
    assert "blacksync_crm" in keys and "blacksync_cloud" not in keys
    r = client.post("/api/integrations/crm/blacksync_cloud/connect", json={"fields": {"api_key": "x"}})
    assert r.status_code in (400, 403, 404), r.text


def test_rejected_key_says_how_to_reconnect(monkeypatch):
    monkeypatch.setattr(BaseHttp, "client_factory", staticmethod(lambda: httpx.AsyncClient(transport=httpx.MockTransport(
        lambda req: httpx.Response(401, json={"message": "The BlackSync CRM token is missing, wrong or revoked."})))))
    with pytest.raises(CrmError, match=r"^Reconnect: get a new key in BlackSync CRM → Settings → BlackSync AI\.$"):
        run(P.verify(P.native_http("bsc_old", CFG), CFG))
    assert P.auth_fields[0].help == "Paste your key from BlackSync CRM → Settings → BlackSync AI → Create API key."
