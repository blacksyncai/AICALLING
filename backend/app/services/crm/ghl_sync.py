"""
GoHighLevel after-call extras, on top of the standard note (outcome, duration, summary, agreed next step,
extracted details, appointment, link to the call's recording and details) that every CRM gets:

- the full transcript, as its own note;
- tags per outcome (configurable), plus ai-transferred / ai-transfer-failed and ai-dnc;
- a follow-up task when the person asked for a callback (due at the agreed callback time);
- extracted fields written into the contact's GHL custom fields (configurable map);
- an opt-out sets the contact's DND for calls (done by the shared sync via mark_dnc).

Settings live in the connection's settings["ghl"]:
  tags: {outcome: [tag, ...]}    extra tags per outcome (e.g. {"meeting_booked": ["policy-review-booked"]})
  create_tasks: bool             default True
  task_assignee: GHL user id     optional
  field_map: {extracted_key: ghl_custom_field_key}
  transcript_note: bool          default True
"""

from __future__ import annotations

import datetime as dt
import uuid

import structlog

from app.services.crm.http import CrmError

log = structlog.get_logger(__name__)


def _speaker(role: str) -> str:
    return {"assistant": "Agent", "user": "Contact", "caller": "Contact"}.get(role, "")


def transcript_text(transcript: list | None) -> str:
    lines = []
    for t in transcript or []:
        if not isinstance(t, dict):
            continue
        who, text = _speaker(t.get("role") or ""), (t.get("text") or "").strip()
        if who and text:
            lines.append(f"{who}: {text}")
    return "\n".join(lines)


def transfer_state(transcript: list | None, outcome: str) -> str:
    """'transferred' | 'transfer_failed' | '' from the call's tool records."""
    tried = ok = False
    for t in transcript or []:
        if isinstance(t, dict) and t.get("role") == "tool" and str(t.get("tool") or "").startswith("transfer"):
            tried = True
            ok = ok or bool((t.get("result") or {}).get("success"))
    if outcome == "transferred" or ok:
        return "transferred"
    return "transfer_failed" if tried else ""


def callback_requested(call) -> bool:
    return call.outcome == "callback" or (call.response_analysis or {}).get("next_action") == "callback_requested"


async def after_log(db, conn, http, contact_id: str, call, data: dict) -> list[str]:
    """Run the extras. Returns problems (empty = all good); never raises for one failed extra."""
    from app.models.call_log import CallLog
    from app.models.lead import Lead

    gs = ((conn.settings or {}).get("ghl") or {})
    problems: list[str] = []
    stored = None
    if call.call_id:
        try:
            stored = await db.get(CallLog, uuid.UUID(call.call_id))
        except ValueError:
            stored = None
    transcript = (stored.transcript if stored else None) or []

    text = transcript_text(transcript)
    if text and gs.get("transcript_note", True) and (conn.settings or {}).get("note_transcript", True):
        body = f"BlackSync AI call transcript ({call.started_at:%b %-d, %Y %-I:%M %p} UTC)\n\n" if call.started_at else \
            "BlackSync AI call transcript\n\n"
        try:
            await http.request("POST", f"/contacts/{contact_id}/notes", json={"body": (body + text)[:60000]})
        except CrmError as exc:
            problems.append(f"transcript note: {exc}")

    tags = list((gs.get("tags") or {}).get(call.outcome or "", []) or [])
    transfer = transfer_state(transcript, call.outcome)
    if transfer:
        tags.append("ai-transferred" if transfer == "transferred" else "ai-transfer-failed")
    if call.outcome == "do_not_call":
        tags.append("ai-dnc")
    tags = [t for t in dict.fromkeys(str(x).strip() for x in tags) if t]
    if tags:
        try:
            await http.request("POST", f"/contacts/{contact_id}/tags", json={"tags": tags})
        except CrmError as exc:
            problems.append(f"tags: {exc}")

    if callback_requested(call) and gs.get("create_tasks", True):
        lead = None
        contact = data.get("contact") or {}
        if contact.get("id"):
            try:
                lead = await db.get(Lead, uuid.UUID(contact["id"]))
            except ValueError:
                lead = None
        due = (lead.next_attempt_at if lead and lead.next_attempt_at else None) or \
            dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1)
        if due.tzinfo is None:
            due = due.replace(tzinfo=dt.timezone.utc)
        task = {"title": f"Call back {contact.get('name') or call.phone} (asked on an AI call)",
                "body": (call.summary or "")[:2000], "dueDate": due.isoformat(), "completed": False}
        if gs.get("task_assignee"):
            task["assignedTo"] = gs["task_assignee"]
        try:
            await http.request("POST", f"/contacts/{contact_id}/tasks", json=task)
        except CrmError as exc:
            problems.append(f"callback task: {exc}")

    field_map = {k: v for k, v in (gs.get("field_map") or {}).items() if k and v}
    if field_map:
        values = {**(call.extracted or {}), "summary": call.summary, "outcome": call.outcome_label,
                  "duration_seconds": call.duration_seconds, "next_action": (call.response_analysis or {}).get("next_action"),
                  "appointment_time": call.meeting_time, "transfer_status": transfer}
        # A mapping holds the GHL custom field's id (picked from the list) or its key ("contact.x", typed by hand).
        fields = [{("key" if "." in ghl_key else "id"): ghl_key,
                   "field_value": values[k] if not isinstance(values[k], (dict, list)) else str(values[k])}
                  for k, ghl_key in field_map.items() if values.get(k) not in (None, "", [], {})]
        if fields:
            try:
                await http.request("PUT", f"/contacts/{contact_id}", json={"customFields": fields})
            except CrmError as exc:
                problems.append(f"custom fields: {exc}")
    return problems
