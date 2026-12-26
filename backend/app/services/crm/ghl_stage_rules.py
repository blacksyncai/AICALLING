"""
GoHighLevel stage rules: "when a deal (opportunity) moves into <stage> of <pipeline>, call it with <agent>".

Native, no GHL workflow needed: every poll (about a minute) each enabled rule reads the opportunities in its stage and
starts a call (through call_triggers, so DND / do-not-call / consent / calling hours / dedupe / the 30-minute loop
guard all apply) for each one that moved into the stage AFTER the rule was turned on. Deals already sitting in the
stage when a rule is created are never called; each move into the stage calls at most once.
"""

from __future__ import annotations

import datetime as dt
import uuid

import structlog

from app.models.crm import CrmConnection
from app.services.crm.http import CrmError

log = structlog.get_logger()
UTC = dt.timezone.utc
MAX_PER_RULE = 25  # calls started per rule per poll; the rest are picked up next poll


def rules(conn: CrmConnection) -> list[dict]:
    return list(((conn.settings or {}).get("ghl") or {}).get("stage_rules") or [])


def _when(v) -> dt.datetime | None:
    if not v:
        return None
    try:
        d = dt.datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=UTC)


def new_rule(pipeline: dict, stage_id: str, agent_id: str, event: str) -> dict:
    stage = next((s for s in pipeline["stages"] if s["id"] == stage_id), None)
    if not stage:
        raise ValueError("That stage isn't in the pipeline.")
    return {"id": uuid.uuid4().hex[:12], "pipeline_id": pipeline["id"], "pipeline_name": pipeline["name"],
            "stage_id": stage_id, "stage_name": stage["label"], "agent_id": agent_id, "event": event, "enabled": True,
            "since": dt.datetime.now(UTC).isoformat(), "called": 0, "last_error": None}


async def run(db, conn: CrmConnection, http=None) -> int:
    """Start calls for deals that entered a rule's stage since the rule was turned on. Returns calls queued."""
    from app.models.account import Organization
    from app.services import call_triggers, ghl_calendar as ghl

    every = [dict(r) for r in rules(conn)]  # copied now: starting a call commits, which reloads conn.settings
    active = [r for r in every if r.get("enabled")]
    if not active:
        return 0
    http = http or ghl.http(conn, ghl.CONTACT_VERSION)
    org = await db.get(Organization, conn.org_id)
    queued, changed = 0, False
    for rule in active:
        since = _when(rule.get("since"))
        try:
            res = await http.request("GET", "/opportunities/search", params={
                "location_id": ghl.location_id(conn), "pipeline_id": rule["pipeline_id"],
                "pipeline_stage_id": rule["stage_id"], "status": "open", "limit": 100})
        except CrmError as exc:
            rule["last_error"] = f"Couldn't read the stage: {exc}"[:300]
            changed = True
            continue
        started = 0
        for opp in res.get("opportunities") or []:
            if started >= MAX_PER_RULE or not isinstance(opp, dict):
                break
            if opp.get("pipelineStageId") not in (None, rule["stage_id"]):
                continue
            moved = _when(opp.get("lastStageChangeAt") or opp.get("updatedAt"))
            if not moved or (since and moved < since):
                continue  # was already in the stage when the rule was turned on
            contact = opp.get("contact") or {}
            phone = contact.get("phone") or ""
            if not phone:
                continue
            payload = {
                "event": rule.get("event") or "stage_changed", "agent_id": rule["agent_id"], "phone": phone,
                "name": contact.get("name") or opp.get("name") or "", "email": contact.get("email") or "",
                "contact_id": opp.get("contactId") or contact.get("id") or "", "tags": contact.get("tags") or [],
                "idempotency_key": f"stage:{rule['id']}:{opp.get('id')}:{moved.isoformat()}",
                "variables": {"pipeline": rule.get("pipeline_name", ""), "stage": rule.get("stage_name", ""),
                              "opportunity": opp.get("name") or "", "opportunity_value": opp.get("monetaryValue") or ""},
            }
            try:
                status, body = await call_triggers.submit(db, org, payload, source="ghl_stage")
            except call_triggers.TriggerError as exc:
                if exc.code not in ("suppressed", "loop_guard", "consent_required"):
                    rule["last_error"] = exc.message[:300]
                    changed = True
                continue
            if not body.get("duplicate"):
                started += 1
                rule["called"] = int(rule.get("called") or 0) + 1
                rule["last_error"] = None
                changed = True
        queued += started
    if changed:
        # Keep edits made meanwhile (a rule turned off or deleted): only counters and errors are written back.
        mine = {r["id"]: r for r in every}
        gs = {**((conn.settings or {}).get("ghl") or {})}
        gs["stage_rules"] = [{**r, **({k: mine[r["id"]][k] for k in ("called", "last_error")} if r["id"] in mine else {})}
                             for r in rules(conn)]
        conn.settings = {**(conn.settings or {}), "ghl": gs}
    return queued
