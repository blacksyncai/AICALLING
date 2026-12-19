import asyncio
import datetime as dt

from app.services.crm import radar_discovery, radar_history
from app.services.crm.providers import BoldTrail


def test_boldtrail_contacts_are_grouped_by_their_dates_not_left_unknown():
    now = dt.datetime.now(dt.timezone.utc)
    old = (now - dt.timedelta(days=400)).strftime("%Y-%m-%d %H:%M:%S")
    quiet = (now - dt.timedelta(days=200)).strftime("%Y-%m-%d %H:%M:%S")
    rows = [{"id": 1, "first_name": "Faith", "cell_phone_1": "5125550101", "status": 0, "date_created": old,
             "updated_at": quiet, "hashtags": [{"name": "buyer"}], "source": "Zillow"},
            {"id": 2, "first_name": "Ozzie", "cell_phone_1": "5125550102", "status": 3, "date_created": old,
             "updated_at": (now - dt.timedelta(days=55)).isoformat()},
            {"id": 3, "first_name": "Andrew", "cell_phone_1": "5125550103", "status": 7, "date_created": old,
             "updated_at": (now - dt.timedelta(days=5)).isoformat()},
            {"id": 4, "first_name": "Gone", "cell_phone_1": "5125550104", "status": 6, "date_created": old}]

    class Http:
        async def request(self, *a, **k):
            return {"data": rows, "last_page": 1}

    signals = asyncio.run(radar_discovery.contact_signals(BoldTrail(), Http(), {}))
    groups = {i["name"]: p["key"] for p in radar_history.build(signals, now)["plays"] for i in p["items"]}
    assert groups == {"Faith": "never_called", "Ozzie": "went_cold", "Andrew": "contacted"}
    assert signals[0].source == "Zillow" and signals[0].tags == ["buyer"]


def test_boldtrail_call_history_fills_unreached_and_never_called():
    now = dt.datetime.now(dt.timezone.utc)
    old = (now - dt.timedelta(days=60)).isoformat()
    ago = lambda d: (now - dt.timedelta(days=d)).isoformat()
    rows = [{"id": 1, "first_name": "Tried", "cell_phone_1": "5125550101", "status": 7, "date_created": old},
            {"id": 2, "first_name": "Fresh", "cell_phone_1": "5125550102", "status": 7, "date_created": old},
            {"id": 3, "first_name": "Hot", "cell_phone_1": "5125550103", "status": 7, "date_created": old}]
    calls = {"1": [{"type": "call", "direction": "outbound", "result": 2, "date": ago(10)},
                   {"type": "call", "direction": "outbound", "result": 1, "date": ago(5)}],
             "2": [],
             "3": [{"type": "text", "direction": "inbound", "date": ago(1)}]}

    class Http:
        async def request(self, method, path, params=None, json=None):
            if path == "/contacts":
                return {"data": rows, "last_page": 1}
            if path.endswith("/calls"):
                return {"data": calls[path.split("/")[2]]}
            from app.services.crm.http import CrmError
            raise CrmError("not found", 404)

    p, state = BoldTrail(), {}
    signals = asyncio.run(radar_discovery.contact_signals(p, Http(), {}))
    asyncio.run(p.contact_history(Http(), {}, signals, state))
    groups = {i["name"]: p_["key"] for p_ in radar_history.build(signals, now)["plays"] for i in p_["items"]}
    assert groups == {"Tried": "unreached", "Fresh": "never_called", "Hot": "hot"}
    assert state["probe"]["/contact/{id}/calls"]["rows"] == 2 and state["probe"]["/contact/{id}/notes"] == {"error": 404}


def test_boldtrail_contact_record_gives_calls_visits_and_closings():
    now = dt.datetime.now(dt.timezone.utc)
    ago = lambda d: (now - dt.timedelta(days=d)).strftime("%Y-%m-%d %H:%M:%S")
    rows = [{"id": i, "first_name": n, "cell_phone_1": f"51255501{i:02d}", "status": st, "date_created": ago(300),
             "updated_at": ago(40)} for i, n, st in ((1, "Tried", 7), (2, "Never", 3), (3, "Visitor", 7),
                                                     (4, "Cold", 4), (5, "Past", 2))]
    recs = {"1": {"last_call": ago(10)}, "2": {"last_call": None}, "3": {"last_call": ago(30), "last_visit": ago(1)},
            "4": {"last_call": ago(60)}, "5": {"last_closing_date": ago(400)}}

    class Http:
        async def request(self, method, path, params=None, json=None):
            if path == "/contacts":
                return {"data": rows, "last_page": 1}
            parts = path.split("/")
            if len(parts) == 3:
                return {"id": parts[2], **recs[parts[2]]}
            from app.services.crm.http import CrmError
            raise CrmError("nope", 401)

    p = BoldTrail()
    signals = asyncio.run(radar_discovery.contact_signals(p, Http(), {}))
    asyncio.run(p.contact_history(Http(), {}, signals, {}))
    groups = {i["name"]: p_["key"] for p_ in radar_history.build(signals, now)["plays"] for i in p_["items"]}
    assert groups == {"Tried": "unreached", "Never": "never_called", "Visitor": "hot", "Cold": "went_cold",
                      "Past": "past_client"}
