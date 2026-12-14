"""Evidence-based groups for contact-reading adapters, enriched by saved BlackSync calls."""
import datetime as dt
from sqlalchemy import select
from app.models.call_log import CallLog
from app.models.lead import Lead
from app.services.contacts import normalize_phone
from app.services.crm import radar


def aware(value):
    return value.replace(tzinfo=dt.timezone.utc) if value and value.tzinfo is None else value


async def enrich(db, org_id, provider, signals):
    """Merge BlackSync's own call history into CRM contacts, matched by phone number (not only by a saved CRM link):
    contacts imported from a CSV or another source are the same people the CRM has, and calls to them count.
    Counts are merged with the CRM's (max, not sum), since calls BlackSync logged to the CRM appear in both."""
    if not signals:
        return
    by_phone: dict[str, list] = {}
    for s in signals:
        for n in {normalize_phone(s.phone), *(normalize_phone(x) for x in s.extra.get("phones", []) or [])}:
            if n:
                by_phone.setdefault(n, []).append(s)
    if not by_phone:
        return
    nums = list(by_phone)
    rows = []
    for i in range(0, len(nums), 500):
        chunk = nums[i:i + 500]
        rows += (await db.execute(select(CallLog.call_type, CallLog.outcome, CallLog.started_at,
            CallLog.duration_seconds, CallLog.to_phone, CallLog.from_phone, CallLog.status).where(
            CallLog.org_id == org_id, CallLog.call_type.in_(("outbound", "inbound")),
            CallLog.status.in_(("completed", "failed", "no_answer")),
            ((CallLog.call_type == "outbound") & CallLog.to_phone.in_(chunk))
            | ((CallLog.call_type == "inbound") & CallLog.from_phone.in_(chunk)))
            .order_by(CallLog.started_at))).all()
    stats: dict[int, dict] = {}
    for call in rows:
        phone = normalize_phone(call.from_phone if call.call_type == "inbound" else call.to_phone)
        when = aware(call.started_at)
        if not when:
            continue
        connected = (call.duration_seconds or 0) > 0 and call.outcome not in (
            "voicemail", "screened", "no_answer", "failed", "wrong_number")
        for s in by_phone.get(phone, []):
            st = stats.setdefault(id(s), {"s": s, "calls": 0, "connected": 0, "last_call": None, "result": "",
                                          "last_in": None, "last": None, "dnc": False})
            st["last"] = max(filter(None, [st["last"], when]))
            if call.outcome == "do_not_call":
                st["dnc"] = True
            if call.call_type == "outbound" and call.status != "failed":  # a carrier failure never rang them
                st["calls"] += 1
                st["last_call"], st["result"] = when, call.outcome or ""
            elif call.call_type == "inbound" and connected:
                st["last_in"] = when
            if connected:
                st["connected"] += 1
    for st in stats.values():
        s = st["s"]
        s.extra["blacksync_history"] = True
        s.extra["blacksync_calls"] = st["calls"]
        if st["dnc"]:
            s.dnc = True
        s.last_activity_at = max(filter(None, [s.last_activity_at, st["last"]]), default=None)
        if st["calls"]:
            if s.contacted is False:
                s.contacted = None  # BlackSync's attempts supersede a stale CRM "not contacted" flag
            s.calls = max(s.calls if s.calls_known else 0, st["calls"])
            s.calls_known = True
            if not s.last_call_at or st["last_call"] > s.last_call_at:
                s.last_call_at, s.last_call_result = st["last_call"], st["result"]
        if st["last_in"] and (not s.last_inbound_at or st["last_in"] > s.last_inbound_at):
            s.last_inbound_at, s.inbound_kind = st["last_in"], "Called your BlackSync agent"
        if st["connected"]:
            s.connected_calls = max(s.connected_calls, st["connected"])
            s.contacted = True


def build(signals, now=None):
    now = now or dt.datetime.now(dt.timezone.utc)
    groups = {p["key"]: [] for p in radar.PLAYS}
    groups.update(contacted=[], unknown=[])
    descriptions = [*radar.PLAYS,
        {"key": "contacted", "title": "Contacted", "why": "A recorded conversation or the CRM's explicit contacted flag.",
         "suggest": "Review the last conversation before choosing a next step."},
        {"key": "unknown", "title": "Needs activity data", "why": "Not enough verified history to classify this contact.",
         "suggest": "Missing history does not mean the contact has never been called."}]
    for s in signals:
        if s.dnc or not s.phone or any(word in s.status.casefold() for word in (
                "lost", "dead", "trash", "not interested", "do not", "archived")):
            continue
        # Without activity dates, the absence of CRM history cannot establish that an old lead is quiet.
        has_evidence = s.calls_known or s.contacted is False or any((s.last_activity_at, s.last_inbound_at,
                                                  s.last_call_at, s.deal_updated_at, s.won_at))
        if s.extra.get("activity_incomplete"):
            hit = (("stuck", f"No deal updates in {s.deal_stage} since {s.deal_updated_at.date()}")
                   if s.deal_open and s.deal_updated_at and (now-s.deal_updated_at).days >= 21 else None)
        else:
            hit = radar.classify(s, now) if has_evidence else None
        if hit:
            key, reason = hit
        elif s.contacted is False:
            key, reason = "never_called", (f"Still marked “{s.status}” in the CRM" if s.status
                                           else "CRM explicitly marks this contact as not contacted")
        elif (s.contacted is True or s.connected_calls) and s.last_activity_at and (now - s.last_activity_at).days >= 30:
            key, reason = "went_cold", f"Worked before, quiet since {s.last_activity_at:%b %-d}" + (
                f" · {s.status}" if s.status else "")
        elif s.contacted is True or s.connected_calls:
            key, reason = "contacted", "Contacted in the CRM" if not s.connected_calls else "Recorded conversation"
        else:
            key, reason = "unknown", "CRM call and stage history is unavailable"
        if s.extra.get("blacksync_history"):
            reason = "BlackSync call history · " + reason
        item = radar.build_segment([s], "", "", now)["plays"][0]["items"][0]
        item.update(reason=reason, calls=s.calls if s.extra.get("blacksync_history") or s.calls_known else None,
                    last_touch=(s.last_activity_at or s.last_call_at or s.last_inbound_at).isoformat()
                               if any((s.last_activity_at, s.last_call_at, s.last_inbound_at)) else None)
        groups[key].append(item)
    return {"scanned": len(signals), "plays": [{**p, "items": groups[p["key"]], "count": len(groups[p["key"]])}
                                                for p in descriptions]}
