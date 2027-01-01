"""
Lead intake: turn a lead posted to an account's lead-source URL into a "new_lead" call trigger.

Lead providers and Zapier send leads in many shapes (Zillow's Zapier trigger, web forms, flat or nested JSON, form
posts, "Contact Phone" style labels). We read what we can find: the phone, name, email and the lead's own id
(so a resent lead never calls twice); everything else simple (property address, price, loan amount, message,
lead type…) goes to the agent as the lead's details.
"""

from __future__ import annotations

import re
import secrets

SOURCES: dict[str, dict] = {
    "zillow": {"name": "Zillow", "tag": "Zillow"},
    "zillow_mortgage": {"name": "Zillow Home Loans", "tag": "Zillow"},
    "realtor": {"name": "Realtor.com", "tag": "Realtor.com"},
    "google_ads": {"name": "Google Ads lead forms", "tag": "Google Ads"},
    "website": {"name": "Website or landing page form", "tag": "Website"},
    "other": {"name": "Other lead source", "tag": ""},
}
MAX_DETAILS = 40
_OTHERS = ("agent", "owner", "loan_officer", "realtor", "lender")  # their own fields, not the lead's


def new_token() -> str:
    return secrets.token_urlsafe(32)


def _key(k: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(k).lower()).strip("_")


def flatten(raw, prefix: str = "", depth: int = 0) -> dict[str, object]:
    """{"contact": {"phone": "…"}} -> {"contact_phone": "…"}; lists of scalars become comma-joined text."""
    out: dict[str, object] = {}
    if not isinstance(raw, dict) or depth > 3:
        return out
    for k, v in raw.items():
        key = _key(f"{prefix}_{k}" if prefix else k)
        if not key:
            continue
        if isinstance(v, dict):
            out.update(flatten(v, key, depth + 1))
        elif isinstance(v, list):
            if v and all(isinstance(x, dict) for x in v):
                out.update(flatten(v[0], key, depth + 1))
            else:
                text = ", ".join(str(x) for x in v if x not in (None, "") and not isinstance(x, (dict, list)))
                if text:
                    out[key] = text
        elif v not in (None, ""):
            out[key] = v
    return out


def _pick(flat: dict, exact: tuple[str, ...], contains: tuple[str, ...] = (), skip: tuple[str, ...] = ()) -> tuple[str, str]:
    for k in exact:
        if flat.get(k) not in (None, ""):
            return k, str(flat[k]).strip()
    for e in exact:  # nested: {"lead": {"borrower": {"first_name": …}}} -> lead_borrower_first_name
        for k, v in flat.items():
            if k.endswith("_" + e) and not any(s in k for s in _OTHERS + skip) and str(v).strip():
                return k, str(v).strip()
    for k, v in flat.items():
        if any(c in k for c in contains) and not any(s in k for s in skip) and str(v).strip():
            return k, str(v).strip()
    return "", ""


def google_ads_fields(raw: dict) -> dict:
    """Google Ads lead-form webhook -> flat fields: its answers come as user_column_data
    [{"column_id": "PHONE_NUMBER", "string_value": "…"}, …] next to lead_id, campaign_id, gcl_id…"""
    cols = raw.get("user_column_data")
    if not isinstance(cols, list):
        return raw
    out = {k: v for k, v in raw.items() if k not in ("user_column_data", "google_key", "api_version", "is_test")}
    for c in cols:
        if not isinstance(c, dict):
            continue
        key = _key(c.get("column_id") or c.get("column_name") or "")
        value = c.get("string_value")
        if key and value not in (None, ""):
            out[key] = value
    return out


def to_trigger(raw: dict, source: str, agent_id: str) -> dict:
    """A call_triggers body (event new_lead) from a posted lead."""
    from app.services.contacts import normalize_phone

    flat = flatten(google_ads_fields(raw))
    used: set[str] = set()
    phone_key, phone = "", ""
    for k in ("phone", "phone_number", "contact_phone", "mobile", "mobile_phone", "cell", "cell_phone",
              "lead_phone", "buyer_phone", "borrower_phone", "primary_phone"):
        if flat.get(k) not in (None, "") and normalize_phone(str(flat[k])):
            phone_key, phone = k, str(flat[k])
            break
    if not phone:
        for k, v in flat.items():
            if any(c in k for c in ("phone", "mobile", "cell")) and not any(s in k for s in _OTHERS) \
                    and normalize_phone(str(v)):
                phone_key, phone = k, str(v)
                break
    used.add(phone_key)
    email_key, email = _pick(flat, ("email", "email_address", "contact_email", "lead_email", "buyer_email", "borrower_email"),
                             ("email",), _OTHERS)
    used.add(email_key)
    name_key, name = _pick(flat, ("name", "full_name", "contact_name", "lead_name", "buyer_name", "borrower_name"),
                           skip=("first", "last", "middle", "user", "file", "company", "street", "city", "property", "listing"))
    used.add(name_key)
    if not name:
        fk, first = _pick(flat, ("first_name", "firstname", "contact_first_name", "lead_first_name", "borrower_first_name"))
        lk, last = _pick(flat, ("last_name", "lastname", "contact_last_name", "lead_last_name", "borrower_last_name"))
        name, used = " ".join(x for x in (first, last) if x), used | {fk, lk}
    id_key, lead_id = _pick(flat, ("lead_id", "zillow_lead_id", "leadid", "contact_id", "id", "inquiry_id", "request_id"))
    used.add(id_key)
    details: dict[str, object] = {}
    for k, v in flat.items():
        if k in used or len(details) >= MAX_DETAILS:
            continue
        if isinstance(v, (int, float, bool)) or (isinstance(v, str) and len(v) <= 500):
            details[k[:64]] = v
    meta = SOURCES.get(source) or SOURCES["other"]
    details["lead_source"] = str(flat.get("lead_source") or flat.get("source") or meta["name"])[:120]
    body = {"event": "new_lead", "agent_id": agent_id, "phone": phone, "name": name[:255], "email": email[:255],
            "variables": details, "tags": [t for t in (meta["tag"],) if t]}
    if lead_id:
        body["idempotency_key"] = f"{source}:{lead_id}"[:128]
    return body


async def receive(db, row, raw: dict) -> tuple[int, dict]:
    """Queue the call for one posted lead. Returns (http status, body for the poster). Commits."""
    from datetime import datetime, timezone

    from app.models.account import Organization
    from app.services import call_triggers

    now = datetime.now(timezone.utc)
    if raw.get("is_test") is True and isinstance(raw.get("user_column_data"), list):
        # Google Ads' "Send test data" button: confirm the connection, never call the sample lead.
        row.received, row.last_received_at, row.last_error = (row.received or 0) + 1, now, None
        await db.commit()
        return 200, {"ok": True, "test": True}
    if not row.agent_id:
        row.last_error = "A lead arrived but no agent is picked for this lead source, so nobody called it."
        row.received, row.last_received_at = (row.received or 0) + 1, now
        await db.commit()
        return 409, {"error": "agent_required", "message": "This lead source has no agent to call with yet."}
    from app.models.lead_sources import LeadSource

    row_id = row.id
    org = await db.get(Organization, row.org_id)
    body = to_trigger(raw, row.source, str(row.agent_id))
    try:
        status, out = await call_triggers.submit(db, org, body, source=f"lead:{row.source}"[:16])
    except call_triggers.TriggerError as exc:
        await db.rollback()
        row = await db.get(LeadSource, row_id)
        row.last_error = exc.message[:500]
        row.received, row.last_received_at = (row.received or 0) + 1, now
        await db.commit()
        return exc.status, exc.body()
    row = await db.get(LeadSource, row_id)
    row.received, row.last_received_at, row.last_error = (row.received or 0) + 1, now, None
    await db.commit()
    return status, {"ok": True, "status": out.get("status"), "duplicate": out.get("duplicate", False)}
