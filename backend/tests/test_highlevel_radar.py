import asyncio
import datetime as dt

from app.services.crm import radar_discovery, radar_history
from app.services.crm.http import CrmError
from app.services.crm.providers import HighLevel


def _run(conv_error=None):
    now = dt.datetime.now(dt.timezone.utc)
    ago = lambda d: (now - dt.timedelta(days=d)).isoformat()
    contacts = [{"id": c, "contactName": n, "phone": f"+1512555010{i}", "dateAdded": ago(90), "source": "Facebook"}
                for i, (c, n) in enumerate([("a", "Fresh"), ("b", "Tried"), ("c", "Hot"), ("d", "Talked"),
                                             ("e", "Stuck"), ("f", "Many")])]
    call = lambda d, status, secs=0, direction="outbound": {
        "messageType": "TYPE_CALL", "direction": direction, "dateAdded": ago(d), "meta": {"call": {"status": status, "duration": secs}}}
    messages = {
        "cb": [call(9, "no-answer"), call(5, "voicemail")],
        "cc": [call(20, "no-answer"), {"messageType": "TYPE_SMS", "direction": "inbound", "dateAdded": ago(1)}],
        "cd": [call(60, "completed", 240)],
        "ce": [call(40, "completed", 300)],
        "cf": [call(d, "no-answer") for d in range(10, 18)],
    }

    class Http:
        async def request(self, method, path, params=None, json=None):
            if path == "/contacts/":
                return {"contacts": contacts, "meta": {}}
            if path == "/opportunities/pipelines":
                return {"pipelines": [{"id": "p", "name": "Sellers", "stages": [{"id": "s1", "name": "Listing appt", "position": 1}]}]}
            if path == "/opportunities/search":
                return {"opportunities": [{"contactId": "e", "status": "open", "pipelineStageId": "s1",
                                           "lastStageChangeAt": ago(30)}], "meta": {}}
            if path == "/conversations/search":
                if conv_error:
                    raise CrmError("forbidden", conv_error)
                return {"conversations": [{"id": "c" + k[1], "contactId": k[1], "lastMessageDate": 1} for k in messages]}
            if path == "/calendars/":
                return {"calendars": []}
            if path.endswith("/tasks/search"):
                return {"tasks": []}
            if path.startswith("/conversations/"):
                return {"messages": {"messages": messages[path.split("/")[2]], "nextPage": False}}
            raise CrmError("not found", 404)

    p, state = HighLevel(), {}
    config = {"location_id": "loc"}
    signals = asyncio.run(radar_discovery.contact_signals(p, Http(), config))
    asyncio.run(p.contact_history(Http(), config, signals, state))
    groups = {i["name"]: pl["key"] for pl in radar_history.build(signals, now)["plays"] for i in pl["items"]}
    return groups, state, signals


def test_highlevel_radar_reads_calls_texts_and_stages():
    groups, state, signals = _run()
    assert groups["Fresh"] == "never_called"
    assert groups["Tried"] == "unreached"
    assert groups["Many"] == "unreached"  # called 8 times and never reached still shows
    assert groups["Hot"] == "hot"
    assert groups["Talked"] == "went_cold"
    assert groups["Stuck"] in ("stuck", "went_cold")
    assert signals[0].source == "Facebook"
    assert not state.get("warnings")


def test_highlevel_without_conversation_access_says_so():
    groups, state, _ = _run(conv_error=403)
    assert any("conversations" in w for w in state["warnings"])
