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
            {"id": 2, "first_name": "New", "cell_phone_1": "5125550103", "status": "0", "date_created": now.isoformat()}]

    class Http:
        async def request(self, *a, **k):
            return {"data": rows, "last_page": 1}

    signals = asyncio.run(radar_discovery.contact_signals(BoldTrail(), Http(), {}))
    groups = {i["name"]: p["key"] for p in radar_history.build(signals, now)["plays"] for i in p["items"]}
    assert groups == {"Faith": "revive", "New": "unknown"}
    assert signals[0].source == "Zillow" and signals[0].tags == ["buyer"]
