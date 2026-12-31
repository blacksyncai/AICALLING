"""
CRM / app adapters. Each provider knows how to:

- verify a connection (returns a label like "Acme Realty · jo@acme.com"),
- find or create a contact for a called number,
- log a finished call on that contact (call activity and/or note),
- list contacts (import, and new leads for speed-to-lead).

Paths are relative to the provider's API root so the same code runs natively
(API key) or through Nango's proxy (OAuth). See http.py.
"""

from __future__ import annotations

import asyncio
import re

import datetime as dt
from dataclasses import dataclass, field
from typing import Any

from app.services.contacts import normalize_phone
from app.services.crm.http import BaseHttp, CrmError, NangoHttp, NativeHttp

UTC = dt.timezone.utc
_DNC_TAGS = {"dnc", "do not call", "do-not-call", "donotcall", "do not contact", "dnd"}


@dataclass
class Contact:
    name: str = ""
    phone: str = ""
    email: str = ""
    company: str = ""
    external_id: str = ""
    created_at: dt.datetime | None = None
    tags: list[str] = field(default_factory=list)
    stage: str = ""
    dnc: bool = False               # marked do-not-call / bad number in the CRM
    contacted: bool | None = None   # the CRM shows earlier contact (None = unknown)
    extra: dict = field(default_factory=dict)  # optional Radar hints: last_activity_at, last_call_at, source, won_at


@dataclass
class CallInfo:
    call_id: str
    outcome: str = ""
    summary: str = ""
    duration_seconds: int = 0
    phone: str = ""
    agent_name: str = ""
    meeting_time: str = ""
    meeting_link: str = ""
    started_at: dt.datetime | None = None
    url: str = ""
    recording_url: str = ""  # signed, expiring link that plays the call's audio
    extracted: dict = field(default_factory=dict)
    direction: str = "outbound"
    transcript: str = ""
    response_analysis: dict = field(default_factory=dict)
    # The contact's saved details (name, email, phone, custom fields like property_address) and the
    # booked meeting's start as an aware datetime. Filled for integrations that need the whole record.
    contact: dict = field(default_factory=dict)
    meeting_start: dt.datetime | None = None

    @property
    def routing_outcome(self):
        from app.services.response_review import routing_outcome
        return routing_outcome(self)

    @property
    def outcome_label(self) -> str:
        base = OUTCOME_LABELS.get(self.outcome or "", (self.outcome or "Completed").replace("_", " ").title())
        from app.services.call_reasons import applies, label as reason_label
        reason = reason_label((self.response_analysis or {}).get("reason")) if applies(self.outcome) else None
        return f"{base} · {reason}" if reason else base

    @property
    def connected(self) -> bool:
        return self.outcome not in ("no_answer", "failed", "voicemail", "screened") and self.duration_seconds > 0

    def note(self, html: bool = False) -> str:
        m, s = divmod(int(self.duration_seconds or 0), 60)
        lines = [f"BlackSync AI call: {self.outcome_label}",
                 f"Agent: {self.agent_name or 'AI agent'} · Duration {m}:{s:02d}"]
        if self.meeting_time:
            lines.append(f"Meeting: {self.meeting_time}" + (f" ({self.meeting_link})" if self.meeting_link else ""))
        if self.summary:
            lines += ["", self.summary]
        if self.response_analysis.get("version") == 1:
            review = self.response_analysis
            lines += ["", f"Agreed next step: {review.get('next_action', 'none_agreed').replace('_', ' ')}"]
            if review.get("evidence_quote"):
                lines.append(f"Contact evidence: {review['evidence_quote']}")
            if review.get("next_action_quote"):
                lines.append(f"Next-step evidence: {review['next_action_quote']}")
        details = [f"{k.replace('_', ' ').capitalize()}: {v}" for k, v in (self.extracted or {}).items()
                   if v not in (None, "", [], {}) and not isinstance(v, (dict, list))]
        if details:
            lines += ["", *details[:12]]
        if self.url:
            lines += ["", f"Call details and recording: {self.url}"]
        text = "\n".join(lines)
        if html:
            from html import escape
            return "<br>".join(escape(x) for x in text.split("\n"))
        return text


OUTCOME_LABELS = {
    "no_decision": "Spoke — no decision", "insufficient_conversation": "Insufficient conversation",
    "busy": "Busy / bad timing", "information_requested": "Information requested", "potential_follow_up": "Potential follow-up", "declined_conversation": "Declined conversation",
    "meeting_booked": "Meeting booked", "interested": "Interested", "not_interested": "Not interested",
    "callback": "Callback requested", "no_answer": "No answer", "voicemail": "Left voicemail",
    "screened": "Call screener, no answer", "language_barrier": "Language barrier", "hung_up": "Hung up",
    "failed": "Call failed", "completed": "Completed", "qualified": "Qualified", "not_qualified": "Not qualified",
    "do_not_call": "Asked not to be called", "wrong_number": "Wrong number", "transferred": "Transferred",
}


def split_name(name: str) -> tuple[str, str]:
    parts = (name or "").strip().split()
    if not parts:
        return "", ""
    return parts[0], " ".join(parts[1:])


def _digits(p: str) -> str:
    return "".join(ch for ch in p or "" if ch.isdigit())


def _parse_time(v: Any) -> dt.datetime | None:
    if v in (None, ""):
        return None
    try:
        if isinstance(v, (int, float)):
            return dt.datetime.fromtimestamp(v / 1000 if v > 1e11 else v, tz=UTC)
        text = str(v).strip()
        if text.endswith("GMT") or text.endswith("UTC"):  # Lofty: "2026-11-01T00:00:46GMT"
            text = text[:-3].rstrip() + "+00:00"
        d = dt.datetime.fromisoformat(text.replace("Z", "+00:00").replace(" ", "T", 1))
        return d if d.tzinfo else d.replace(tzinfo=UTC)
    except (ValueError, OverflowError):
        return None


def _stage_index(pipeline: dict, stage_id: str) -> int:
    return next((i for i, st in enumerate(pipeline.get("stages") or []) if st["id"] == stage_id), -1)


def _stage_label(pipeline: dict, stage_id: str) -> str:
    return next((st["label"] for st in pipeline.get("stages") or [] if st["id"] == stage_id), stage_id)


def _should_move(pipeline: dict, current: str | None, target: str, forward_only: bool) -> bool:
    """Never touch closed (won/lost) deals; with forward_only, never move a deal back down the board."""
    if not current:
        return True
    if current == target:
        return False
    cur = next((st for st in pipeline.get("stages") or [] if st["id"] == current), None)
    if cur and cur.get("kind") in ("won", "lost"):
        return False
    return not forward_only or _stage_index(pipeline, target) > _stage_index(pipeline, current)


@dataclass
class AuthField:
    name: str
    label: str
    secret: bool = True
    placeholder: str = ""
    help: str = ""


class Provider:
    key = ""
    name = ""
    category = "crm"
    description = ""
    auth_fields: list[AuthField] = []
    nango_providers: tuple[str, ...] = ()  # Nango provider names this adapter can drive
    native = True
    can_import = True
    can_new_leads = True
    docs_url = ""

    def http(self, secret: str, config: dict) -> BaseHttp:
        if config.get("nango_connection_id"):
            return NangoHttp(config["nango_integration"], config["nango_connection_id"], headers=self.nango_headers())
        return self.native_http(secret, config)

    def nango_headers(self) -> dict:
        return {}

    def native_http(self, secret: str, config: dict) -> BaseHttp:
        raise CrmError(f"{self.name} connects through OAuth only.")

    async def verify(self, http: BaseHttp, config: dict) -> str:
        raise NotImplementedError

    async def find_or_create(self, http: BaseHttp, config: dict, c: Contact, create: bool) -> str | None:
        raise NotImplementedError

    async def log_call(self, http: BaseHttp, config: dict, external_id: str, call: CallInfo) -> None:
        raise NotImplementedError

    async def list_contacts(self, http: BaseHttp, config: dict, limit: int = 500,
                            since: dt.datetime | None = None, filters: dict | None = None) -> list[Contact]:
        raise NotImplementedError

    async def import_options(self, http: BaseHttp, config: dict) -> list[dict]:
        """Filters the import dialog offers: [{key, label, type: multi|single, options: [{value, label}]}]."""
        return []

    async def mark_dnc(self, http: BaseHttp, config: dict, external_id: str) -> None:
        """Flag the contact as do-not-call in the CRM (when the CRM has a way to)."""
        return None

    # Pipeline sync: each call result can move the contact's deal/opportunity to a mapped stage.
    pipeline_noun = ""  # "opportunity" / "deal" / "stage" — empty when the CRM has no pipelines

    async def pipelines(self, http: BaseHttp, config: dict) -> list[dict]:
        """[{id, name, stages: [{id, label, kind: active|won|lost}]}] in board order."""
        return []

    async def set_stage(self, http: BaseHttp, config: dict, external_id: str, pipeline: dict, stage_id: str,
                        *, create: bool, forward_only: bool, name: str = "") -> str | None:
        """Move the contact's deal in `pipeline` to `stage_id`. Returns what happened, or None if nothing changed."""
        return None

    # BlackSync pipeline inside the CRM: drag a card into the queue stage and the agent calls them.
    can_install = False
    install_style = "pipeline"  # "pipeline" (stages on a board) or "tags" (tag a person to queue them)

    can_activity = False

    # Script variables: the CRM fields we can fill {{variables}} from, and one contact's values.
    can_map_fields = False

    async def field_catalog(self, http: BaseHttp, config: dict) -> list[dict]:
        """[{key, label}] of fields a contact can have (standard + the account's custom fields)."""
        return []

    async def person_fields(self, http: BaseHttp, config: dict, external_id: str) -> dict[str, str]:
        """{field key: value as text} for one contact (keys from field_catalog)."""
        return {}

    async def recent_activity(self, http: BaseHttp, config: dict, since: dt.datetime) -> list[dict]:
        """Buying signals since `since`: [{external_id, contact: Contact, kind, at}] (newest first)."""
        return []

    async def install_pipeline(self, http: BaseHttp, config: dict, name: str, stages: list[dict]) -> dict:
        """Create (or reuse, by name) a pipeline with these stages [{key, label, kind}]. Returns the pipeline
        snapshot with each stage's CRM id and its BlackSync key."""
        raise CrmError(f"{self.name} doesn't support a BlackSync pipeline yet.")

    async def queued(self, http: BaseHttp, config: dict, stage_id: str, limit: int = 10) -> list[dict]:
        """Deals waiting in a stage: [{deal_id, external_id (contact/lead), contact: Contact}]."""
        return []

    async def move_deal(self, http: BaseHttp, config: dict, deal_id: str, stage_id: str) -> None:
        return None

    async def enqueue(self, http: BaseHttp, config: dict, external_id: str, pipeline: dict, stage_id: str) -> str:
        """Put a contact into a BlackSync pipeline stage (reuse its card there, or create one). Returns the deal id."""
        raise CrmError(f"{self.name} can't queue contacts yet.")

    async def deal_stage(self, http: BaseHttp, config: dict, deal_id: str) -> str | None:
        return None

    async def context(self, http: BaseHttp, config: dict, external_id: str) -> str:
        """What the CRM knows about this contact, condensed for the agent (notes, last touches, stage)."""
        return ""

    can_scan = False

    async def scan_signals(self, http: BaseHttp, config: dict, limit: int = 1000, quick: bool = False,
                           depth: str = "", cursor: Any = None, state: dict | None = None) -> list:
        """Radar input: a radar.Signals per contact (created, inbound, calls, deals).

        depth: "quick" (newest), "recent" (recent activity) or "old" (oldest first, to dig up old leads).
        cursor/state: providers that page with a cursor read where the last batch stopped from `cursor` and
        leave the next one in state["next"], so Radar can scan the next batch."""
        return []


# ── Close ─────────────────────────────────────────────────────────────────────


class Close(Provider):
    key, name = "close", "Close"
    description = "Log every AI call on the lead with the summary and outcome, and import leads to call."
    auth_fields = [AuthField("api_key", "API key", placeholder="api_…", help="Close → Settings → Developer → API Keys.")]
    nango_providers = ("close",)
    docs_url = "https://developer.close.com"

    def native_http(self, secret, config):
        return NativeHttp("https://api.close.com/api", basic=(secret, ""))

    async def verify(self, http, config):
        me = await http.request("GET", "/v1/me/")
        org = ((me.get("organizations") or [{}])[0] or {}).get("name", "")
        who = " ".join(x for x in (me.get("first_name"), me.get("last_name")) if x) or me.get("email", "")
        return " · ".join(x for x in (org, who) if x)

    async def find_or_create(self, http, config, c, create):
        if c.phone:
            found = await http.request("GET", "/v1/lead/", params={"query": f'phone_number:"{c.phone}"', "_limit": 1,
                                                                   "_fields": "id"})
            if found.get("data"):
                return found["data"][0]["id"]
        if c.email:
            found = await http.request("GET", "/v1/lead/", params={"query": f'email_address:"{c.email}"', "_limit": 1,
                                                                   "_fields": "id"})
            if found.get("data"):
                return found["data"][0]["id"]
        if not create:
            return None
        contact: dict = {"name": c.name or c.phone}
        if c.phone:
            contact["phones"] = [{"phone": c.phone, "type": "mobile"}]
        if c.email:
            contact["emails"] = [{"email": c.email, "type": "office"}]
        lead = await http.request("POST", "/v1/lead/", json={"name": c.company or c.name or c.phone, "contacts": [contact]})
        return lead["id"]

    pipeline_noun = "opportunity"

    async def pipelines(self, http, config):
        pipes = (await http.request("GET", "/v1/pipeline/")).get("data") or []
        return [{"id": p["id"], "name": p.get("name") or "Pipeline",
                 "stages": [{"id": st["id"], "label": st.get("label") or st["id"], "kind": st.get("type") or "active"}
                            for st in p.get("statuses") or [] if st.get("id")]} for p in pipes if p.get("id")]

    async def set_stage(self, http, config, external_id, pipeline, stage_id, *, create, forward_only, name=""):
        stage_ids = {st["id"] for st in pipeline.get("stages") or []}
        opps = (await http.request("GET", "/v1/opportunity/", params={
            "lead_id": external_id, "_fields": "id,status_id,date_updated", "_limit": 50})).get("data") or []
        mine = [o for o in opps if o.get("status_id") in stage_ids]
        label = _stage_label(pipeline, stage_id)
        if mine:
            opp = mine[0]
            if not _should_move(pipeline, opp.get("status_id"), stage_id, forward_only):
                return None
            await http.request("PUT", f"/v1/opportunity/{opp['id']}/", json={"status_id": stage_id})
            return f"Moved to {label}"
        if not create:
            return None
        await http.request("POST", "/v1/opportunity/", json={"lead_id": external_id, "status_id": stage_id,
                                                              "note": "Created by BlackSync AI after a call."})
        return f"Opportunity created in {label}"

    can_install = True

    async def install_pipeline(self, http, config, name, stages):
        pipes = (await http.request("GET", "/v1/pipeline/")).get("data") or []
        pipe = next((p for p in pipes if (p.get("name") or "").strip().lower() == name.strip().lower()), None)
        if pipe is None:
            pipe = await http.request("POST", "/v1/pipeline/", json={"name": name})
            pipe["statuses"] = []
        have = {(st.get("label") or "").lower(): st for st in pipe.get("statuses") or []}
        out = []
        for st in stages:
            found = have.get(st["label"].lower())
            if not found:
                found = await http.request("POST", "/v1/status/opportunity/", json={
                    "label": st["label"], "type": st.get("kind", "active"), "pipeline_id": pipe["id"]})
            out.append({"id": found["id"], "label": st["label"], "kind": st.get("kind", "active"), "key": st["key"]})
        return {"id": pipe["id"], "name": name, "stages": out}

    async def queued(self, http, config, stage_id, limit=10):
        opps = (await http.request("GET", "/v1/opportunity/", params={
            "status_id": stage_id, "_limit": limit, "_fields": "id,lead_id,contact_id"})).get("data") or []
        out = []
        for o in opps:
            if not o.get("lead_id"):
                continue
            lead = await http.request("GET", f"/v1/lead/{o['lead_id']}/", params={"_fields": ",".join(self._LEAD_FIELDS)})
            with_phone = [ct for ct in lead.get("contacts") or [] if ct.get("phones")]
            ct = next((x for x in with_phone if x.get("id") == o.get("contact_id")), None) or (with_phone[0] if with_phone else None)
            pick = None
            if ct:
                emails = [e.get("email") for e in ct.get("emails") or [] if e.get("email")]
                pick = Contact(ct.get("name") or lead.get("display_name", ""), ct["phones"][0]["phone"], (emails or [""])[0],
                               lead.get("display_name", ""), lead["id"], stage=lead.get("status_label") or "")
            out.append({"deal_id": o["id"], "external_id": o["lead_id"], "contact": pick})
        return out

    async def move_deal(self, http, config, deal_id, stage_id):
        await http.request("PUT", f"/v1/opportunity/{deal_id}/", json={"status_id": stage_id})

    async def enqueue(self, http, config, external_id, pipeline, stage_id):
        ids = {st["id"] for st in pipeline.get("stages") or []}
        opps = (await http.request("GET", "/v1/opportunity/", params={
            "lead_id": external_id, "_fields": "id,status_id", "_limit": 50})).get("data") or []
        mine = next((o for o in opps if o.get("status_id") in ids), None)
        if mine:
            if mine.get("status_id") != stage_id:
                await self.move_deal(http, config, mine["id"], stage_id)
            return mine["id"]
        created = await http.request("POST", "/v1/opportunity/", json={
            "lead_id": external_id, "status_id": stage_id, "note": "Queued by BlackSync Radar."})
        return created["id"]

    async def deal_stage(self, http, config, deal_id):
        return (await http.request("GET", f"/v1/opportunity/{deal_id}/", params={"_fields": "status_id"})).get("status_id")

    async def context(self, http, config, external_id):
        parts: list[str] = []
        try:
            lead = await http.request("GET", f"/v1/lead/{external_id}/",
                                      params={"_fields": "display_name,description,status_label,opportunities"})
        except CrmError:
            return ""
        if lead.get("status_label"):
            parts.append(f"Lead status: {lead['status_label']}.")
        for o in (lead.get("opportunities") or [])[:2]:
            parts.append(f"Opportunity: {o.get('status_label') or ''}" + (f" — {o['note']}" if o.get("note") else "") + ".")
        if lead.get("description"):
            parts.append(lead["description"].strip())
        try:
            notes = (await http.request("GET", "/v1/activity/note/", params={"lead_id": external_id, "_limit": 3})).get("data") or []
            for n in notes:
                text = (n.get("note") or "").replace("**", "").strip()
                if text:
                    parts.append(f"Note ({(n.get('date_created') or '')[:10]}): {text}")
            calls = (await http.request("GET", "/v1/activity/call/", params={"lead_id": external_id, "_limit": 3})).get("data") or []
            for c in calls:
                when = (c.get("date_created") or "")[:10]
                disp = c.get("disposition") or c.get("status") or "call"
                parts.append(f"Earlier call {when}: {disp.replace('-', ' ')}"
                             + (f", {int(c['duration'])}s" if c.get("duration") else "")
                             + (f" — {c['note'][:200]}" if c.get("note") else "") + ".")
        except CrmError:
            pass
        return "\n".join(parts)[:1500]

    can_scan = True

    async def _activities(self, http, kind: str, since: dt.datetime, cap: int) -> list[dict]:
        out, skip = [], 0
        while len(out) < cap:
            page = await http.request("GET", f"/v1/activity/{kind}/", params={
                "date_created__gte": since.strftime("%Y-%m-%dT%H:%M:%S"), "_limit": 100, "_skip": skip})
            rows = page.get("data") or []
            out += rows
            if not page.get("has_more") or not rows:
                break
            skip += 100
        return out

    async def scan_signals(self, http, config, limit=1000, quick=False, depth="", cursor=None, state=None):
        from app.services.crm.radar import Signals

        quick = quick or depth == "quick"
        now = dt.datetime.now(UTC)
        if quick:
            limit = min(limit, 300)
        leads, skip = [], 0
        while len(leads) < limit:
            page = await http.request("GET", "/v1/lead/", params={
                "_limit": 100, "_skip": skip,
                "_fields": "id,display_name,contacts,date_created,date_updated,status_label,opportunities"})
            leads += page.get("data") or []
            if not page.get("has_more"):
                break
            skip += 100
        calls = await self._activities(http, "call", now - dt.timedelta(days=180), 4000)
        inbound: dict[str, tuple[dt.datetime, str]] = {}
        for kind, label, is_in in (("email", "Emailed you", lambda a: a.get("direction") == "incoming"),
                                   ("sms", "Texted you", lambda a: a.get("direction") == "inbound"),
                                   ("form_submission", "Filled out a form", lambda a: True)):
            try:
                for a in await self._activities(http, kind, now - dt.timedelta(days=30), 1500):
                    when = _parse_time(a.get("date_created"))
                    if a.get("lead_id") and when and is_in(a) and (a["lead_id"] not in inbound or when > inbound[a["lead_id"]][0]):
                        inbound[a["lead_id"]] = (when, label)
            except CrmError:
                pass
        by_lead: dict[str, list[dict]] = {}
        for c in calls:
            if c.get("lead_id"):
                by_lead.setdefault(c["lead_id"], []).append(c)
                if c.get("direction") == "inbound":
                    when = _parse_time(c.get("date_created"))
                    if when and (c["lead_id"] not in inbound or when > inbound[c["lead_id"]][0]):
                        inbound[c["lead_id"]] = (when, "Called you")
        out = []
        for lead in leads[:limit]:
            contacts = self._contacts_of(lead)
            if not contacts:
                continue
            c0 = contacts[0]
            lc = [c for c in by_lead.get(lead["id"], []) if c.get("direction") != "inbound"]
            connected = [c for c in lc if (c.get("disposition") in ("answered", None) and (c.get("duration") or 0) >= 30)]
            last = max(lc, key=lambda c: c.get("date_created") or "") if lc else None
            opps = lead.get("opportunities") or []
            open_opps = [o for o in opps if o.get("status_type") == "active"]
            won = [o for o in opps if o.get("status_type") == "won"]
            o0 = max(open_opps, key=lambda o: o.get("date_updated") or "") if open_opps else None
            inb = inbound.get(lead["id"])
            out.append(Signals(
                external_id=lead["id"], name=c0.name, phone=c0.phone, company=lead.get("display_name", ""), email=c0.email,
                created_at=_parse_time(lead.get("date_created")), last_activity_at=_parse_time(lead.get("date_updated")),
                last_inbound_at=inb[0] if inb else None, inbound_kind=inb[1] if inb else "",
                calls=len(lc), connected_calls=len(connected),
                last_call_at=_parse_time(last.get("date_created")) if last else None,
                last_call_result=((last.get("disposition") or "").replace("-", " ").replace("vm ", "voicemail ")) if last else "",
                deal_stage=(o0 or {}).get("status_label") or "", deal_open=bool(o0),
                deal_updated_at=_parse_time((o0 or {}).get("date_updated")),
                won_at=_parse_time(max((o.get("date_won") or o.get("date_updated") or "") for o in won)) if won else None,
                status=lead.get("status_label") or "", dnc=c0.dnc))
        return out

    async def log_call(self, http, config, external_id, call):
        body = {"lead_id": external_id, "direction": "outbound", "status": "completed",
                "duration": int(call.duration_seconds or 0), "phone": call.phone, "note": call.note()}
        if call.started_at:
            body["date_created"] = call.started_at.isoformat()
        try:
            await http.request("POST", "/v1/activity/call/", json=body)
        except CrmError as exc:
            if exc.status in (401, 403):
                raise
            await http.request("POST", "/v1/activity/note/", json={"lead_id": external_id, "note": call.note()})

    _LEAD_FIELDS = ["id", "display_name", "contacts", "date_created", "status_label"]

    async def import_options(self, http, config):
        out = []
        try:
            st = (await http.request("GET", "/v1/status/lead/")).get("data") or []
            out.append({"key": "status", "label": "Lead statuses", "type": "multi",
                        "options": [{"value": x["label"], "label": x["label"]} for x in st]})
        except CrmError:
            pass
        try:
            pipes = (await http.request("GET", "/v1/pipeline/")).get("data") or []
            opts = [{"value": p["id"], "label": p.get("name") or "Pipeline",
                     "stages": [{"value": st["id"], "label": st.get("label") or st["id"], "kind": st.get("type") or "active"}
                                for st in p.get("statuses") or [] if st.get("id")]}
                    for p in pipes if p.get("id")]
            if opts:
                # Pick a pipeline, then any of its stages (the "opp_status" filter); no stages = the whole pipeline.
                out.insert(0, {"key": "pipeline", "label": "Pipeline", "type": "pipeline", "stage_key": "opp_status",
                               "options": opts})
        except CrmError:
            pass
        try:
            views = (await http.request("GET", "/v1/saved_search/", params={"_limit": 200})).get("data") or []
            usable = [v for v in views if v.get("s_query") or (isinstance(v.get("query"), str) and v["query"].strip())]
            if usable:
                out.append({"key": "view", "label": "Smart view", "type": "single",
                            "options": [{"value": v["id"], "label": v.get("name") or "Smart view"} for v in usable]})
        except CrmError:
            pass
        return out

    @staticmethod
    def _contacts_of(lead: dict) -> list[Contact]:
        status = lead.get("status_label") or ""
        dnc = any(w in status.lower() for w in ("do not call", "dnc", "do not contact"))
        out = []
        for ct in lead.get("contacts") or []:
            phones = [p.get("phone") for p in ct.get("phones") or [] if p.get("phone")]
            if not phones:
                continue
            emails = [e.get("email") for e in ct.get("emails") or [] if e.get("email")]
            out.append(Contact(ct.get("name") or lead.get("display_name", ""), phones[0], (emails or [""])[0],
                               lead.get("display_name", ""), lead["id"], _parse_time(lead.get("date_created")),
                               stage=status, dnc=dnc))
        return out

    async def _view_leads(self, http, view_id: str, cap: int):
        """Leads in a smart view (both classic query views and newer filter-builder views)."""
        view = await http.request("GET", f"/v1/saved_search/{view_id}/")
        if isinstance(view.get("query"), str) and view["query"].strip() and not view.get("s_query"):
            async for lead in self._query_leads(http, view["query"], cap):
                yield lead
            return
        cursor, seen = None, 0
        while seen < cap:
            body: dict = {"query": view.get("s_query"), "_fields": {"lead": self._LEAD_FIELDS}, "_limit": 200}
            if cursor:
                body["cursor"] = cursor
            page = await http.request("POST", "/v1/data/search/", json=body)
            for lead in page.get("data") or []:
                if lead.get("id", "").startswith("lead_") or "contacts" in lead:
                    seen += 1
                    yield lead
            cursor = page.get("cursor")
            if not cursor:
                break

    async def _query_leads(self, http, query: str, cap: int):
        skip = 0
        while skip < cap:
            params = {"_limit": 100, "_skip": skip, "_fields": ",".join(self._LEAD_FIELDS)}
            if query:
                params["query"] = query
            page = await http.request("GET", "/v1/lead/", params=params)
            for lead in page.get("data") or []:
                yield lead
            if not page.get("has_more"):
                break
            skip += 100

    async def _stage_lead_ids(self, http, status_ids: list[str], cap: int = 2000) -> list[str]:
        ids: list[str] = []
        for sid in status_ids:
            skip = 0
            while len(ids) < cap:
                page = await http.request("GET", "/v1/opportunity/", params={"status_id": sid, "_limit": 100, "_skip": skip,
                                                                            "_fields": "lead_id"})
                ids += [o["lead_id"] for o in page.get("data") or [] if o.get("lead_id")]
                if not page.get("has_more"):
                    break
                skip += 100
        return list(dict.fromkeys(ids))

    async def list_contacts(self, http, config, limit=500, since=None, filters=None):
        f = filters or {}
        statuses = set(f.get("status") or [])
        view = (f.get("view") or [""])[0] if isinstance(f.get("view"), list) else (f.get("view") or "")
        stage_ids = list(f.get("opp_status") or [])
        pipeline = (f.get("pipeline") or [""])[0] if isinstance(f.get("pipeline"), list) else (f.get("pipeline") or "")
        if pipeline and not stage_ids:
            pipes = (await http.request("GET", "/v1/pipeline/")).get("data") or []
            stage_ids = [st["id"] for p in pipes if p.get("id") == pipeline for st in p.get("statuses") or []]
        stage_leads = set(await self._stage_lead_ids(http, stage_ids)) if stage_ids else None
        cap = max(limit * 3, 300)

        def keep(lead: dict) -> bool:
            if statuses and (lead.get("status_label") or "") not in statuses:
                return False
            if stage_leads is not None and lead.get("id") not in stage_leads:
                return False
            created = _parse_time(lead.get("date_created"))
            return not (since and created and created <= since)

        out: list[Contact] = []
        if view:
            source = self._view_leads(http, view, cap)
        elif stage_leads is not None and not statuses:
            async def by_id():
                for lid in list(stage_leads)[:cap]:
                    try:
                        yield await http.request("GET", f"/v1/lead/{lid}/", params={"_fields": ",".join(self._LEAD_FIELDS)})
                    except CrmError as exc:
                        if exc.status in (401, 403):
                            raise
            source = by_id()
        else:
            parts = []
            if since:
                parts.append(f'created > "{since.strftime("%Y-%m-%d %H:%M:%S")}"')
            if statuses:
                parts.append("(" + " or ".join(f'lead_status:"{x}"' for x in statuses) + ")")
            source = self._query_leads(http, " ".join(parts), cap)
        async for lead in source:
            if keep(lead):
                out += self._contacts_of(lead)
            if len(out) >= limit:
                break
        return out[:limit]


# ── Follow Up Boss ────────────────────────────────────────────────────────────


def _fub_next(page: dict) -> tuple[str, dict] | None:
    """FUB disables deep offset paging; each page carries a nextLink to follow instead."""
    from urllib.parse import parse_qsl, urlparse

    link = ((page.get("_metadata") or {}).get("nextLink") or "").strip()
    if not link:
        return None
    u = urlparse(link)
    return u.path, dict(parse_qsl(u.query))

_FUB_OUTCOMES = {"meeting_booked": "Interested", "interested": "Interested", "callback": "Interested",
                 "not_interested": "Not Interested", "no_answer": "No Answer", "screened": "No Answer", "voicemail": "Left Message",
                 "wrong_number": "Bad Number", "failed": "No Answer"}


class FollowUpBoss(Provider):
    key, name = "followupboss", "Follow Up Boss"
    description = "Log AI calls and notes on the person, create new people, import leads and auto-call new ones."
    auth_fields = [AuthField("api_key", "API key", placeholder="fka_…", help="Follow Up Boss → Admin → API → Create API key.")]
    docs_url = "https://docs.followupboss.com"
    nango_providers = ("followupboss",)  # "Sign in with Follow Up Boss" once the Nango integration is set up

    def nango_headers(self):
        return {"X-System": "BlackSync"}

    def native_http(self, secret, config):
        return NativeHttp("https://api.followupboss.com", basic=(secret, ""),
                          headers={"X-System": "BlackSync"})

    async def verify(self, http, config):
        me = await http.request("GET", "/v1/me")
        return " · ".join(x for x in (me.get("account", {}).get("name") if isinstance(me.get("account"), dict) else "",
                                      me.get("name"), me.get("email")) if x)

    async def find_or_create(self, http, config, c, create):
        for params in ({"phone": _digits(c.phone)[-10:]} if c.phone else None, {"email": c.email} if c.email else None):
            if not params:
                continue
            found = await http.request("GET", "/v1/people", params={**params, "limit": 1, "fields": "id"})
            if found.get("people"):
                return str(found["people"][0]["id"])
        if not create:
            return None
        first, last = split_name(c.name)
        # Plain /people (not /events): adds the contact quietly — no "New lead" texts, lead routing
        # or action plans firing on the team because of an AI call.
        person: dict = {"firstName": first or c.phone, "lastName": last, "source": "BlackSync AI"}
        if c.phone:
            person["phones"] = [{"value": c.phone}]
        if c.email:
            person["emails"] = [{"value": c.email}]
        created = await http.request("POST", "/v1/people", params={"deduplicate": "true"}, json=person)
        pid = created.get("id") or (created.get("person") or {}).get("id")
        if not pid:
            raise CrmError("Follow Up Boss didn't return the new person.")
        return str(pid)

    pipeline_noun = "stage"

    async def pipelines(self, http, config):
        stages = (await http.request("GET", "/v1/stages", params={"limit": 100})).get("stages") or []
        def kind(n: str) -> str:
            n = n.lower()
            return "won" if n in ("closed", "past client", "sphere") else "lost" if n in ("trash", "unresponsive") else "active"
        return [{"id": "stages", "name": "Lead stages",
                 "stages": [{"id": st["name"], "label": st["name"], "kind": kind(st["name"])} for st in stages if st.get("name")]}]

    async def set_stage(self, http, config, external_id, pipeline, stage_id, *, create, forward_only, name=""):
        person = await http.request("GET", f"/v1/people/{int(external_id)}", params={"fields": "id,stage"})
        if not _should_move(pipeline, person.get("stage"), stage_id, forward_only):
            return None
        await http.request("PUT", f"/v1/people/{int(external_id)}", json={"stage": stage_id})
        return f"Stage set to {stage_id}"

    can_map_fields = True
    _STANDARD = [
        ("first_name", "First name"), ("last_name", "Last name"), ("full_name", "Full name"), ("email", "Email"),
        ("phone", "Phone"), ("address", "Address (street)"), ("city", "City"), ("state", "State"), ("zip", "ZIP"),
        ("full_address", "Full address"), ("price", "Price"), ("source", "Lead source"), ("stage", "Stage"),
        ("tags", "Tags"), ("assigned_agent", "Assigned agent"), ("lender", "Assigned lender"),
        ("background", "Background"), ("created", "Date added"), ("last_activity", "Last activity"),
    ]

    @staticmethod
    def _slug(label: str) -> str:
        return re.sub(r"[^a-z0-9]+", "_", (label or "").lower()).strip("_")[:48]

    _cf_cache: dict = {}  # account → (fetched at, custom fields); they rarely change

    async def _custom_fields(self, http, *, fresh=False, strict=False) -> list[dict]:
        import time

        key = str(getattr(http, "basic", None) or getattr(http, "connection_id", "") or id(http))
        hit = self._cf_cache.get(key)
        if hit and not fresh and time.monotonic() - hit[0] < 600:
            return hit[1]
        try:
            from app.services.crm.automation_resources import fub_collection
            rows = await fub_collection(http, "customFields", response_key="customfields", strict_response=strict)
        except CrmError:
            if strict:
                raise
            return []
        if strict and any(not r.get("name") or not r.get("label") for r in rows):
            raise CrmError("The CRM returned incomplete custom-field definitions. Review the catalog before syncing.")
        out = [{"name": r["name"], "label": r.get("label") or r["name"],
                "type": r.get("type") or "text", "choices": r.get("choices") or []} for r in rows if r.get("name")]
        if out:
            self._cf_cache[key] = (time.monotonic(), out)
        return out

    async def field_catalog(self, http, config):
        out = [{"key": k, "label": label} for k, label in self._STANDARD]
        seen = {k for k, _ in self._STANDARD}
        for cf in await self._custom_fields(http):
            key = self._slug(cf["label"])
            if key and key not in seen:
                seen.add(key)
                out.append({"key": key, "label": f"{cf['label']} (custom)"})
        return out

    async def person_fields(self, http, config, external_id):
        p = await http.request("GET", f"/v1/people/{int(external_id)}", params={"fields": "allFields"})
        addr = next(iter(p.get("addresses") or []), {}) or {}
        money = p.get("price")
        price = (f"${int(money):,}" if isinstance(money, (int, float)) and money else str(money or ""))
        out = {
            "first_name": p.get("firstName") or "", "last_name": p.get("lastName") or "",
            "full_name": p.get("name") or " ".join(x for x in (p.get("firstName"), p.get("lastName")) if x),
            "email": next((e.get("value") for e in p.get("emails") or [] if e.get("value")), ""),
            "phone": next((x.get("value") for x in p.get("phones") or [] if x.get("value")), ""),
            "address": addr.get("street") or "", "city": addr.get("city") or "", "state": addr.get("state") or "",
            "zip": addr.get("code") or "",
            "full_address": ", ".join(x for x in (addr.get("street"), addr.get("city"),
                                                  " ".join(y for y in (addr.get("state"), addr.get("code")) if y)) if x),
            "price": price, "source": p.get("source") or "", "stage": p.get("stage") or "",
            "tags": ", ".join(t for t in p.get("tags") or [] if isinstance(t, str))[:300],
            "assigned_agent": p.get("assignedTo") or "", "lender": p.get("assignedLenderName") or "",
            "background": (p.get("background") or "")[:500],
            "created": (p.get("created") or "")[:10], "last_activity": (p.get("lastActivity") or "")[:10],
        }
        labels = {cf["name"]: cf["label"] for cf in await self._custom_fields(http)}
        for k, v in p.items():
            if k.startswith("custom") and k in labels and v not in (None, "", []):
                out[self._slug(labels[k])] = ", ".join(map(str, v)) if isinstance(v, list) else str(v)
        return {k: str(v)[:500] for k, v in out.items() if v not in (None, "")}

    can_scan = True

    async def _pages(self, http, path: str, key: str, cap: int, params: dict,
                     start: tuple[str, dict] | None = None, state: dict | None = None) -> list[dict]:
        out: list[dict] = []
        req: tuple[str, dict] | None = start or (path, {**params, "limit": 100})
        while req and len(out) < cap:
            page = await http.request("GET", req[0], params=req[1])
            rows = page.get(key) or []
            out += rows
            req = _fub_next(page) if len(rows) >= 100 else None
        if state is not None:
            state["next"] = list(req) if req else None  # where the next batch starts
        return out

    _FIELDS = "id,name,firstName,lastName,phones,emails,created,updated,stage,tags,lastActivity,contacted,price,source,assignedPondId"
    # (people sort, how many people per batch, read calls?, events to read)
    _DEPTHS = {"quick": ("-created", 300, False, 300), "recent": ("-updated", 1000, True, 1500),
               "old": ("created", 300, False, 0)}

    async def scan_signals(self, http, config, limit=1000, quick=False, depth="", cursor=None, state=None):
        from app.services.crm.radar import Signals

        # quick: the newest people (who came in lately and hasn't been touched); recent: everyone active lately;
        # old: oldest first, to dig up leads from months or years ago. Each batch can be continued (cursor).
        depth = depth or ("quick" if quick else "recent")
        sort, batch, with_calls, n_events = self._DEPTHS.get(depth, self._DEPTHS["recent"])
        start = (cursor[0], dict(cursor[1])) if cursor else None
        people = await self._pages(http, "/v1/people", "people", min(batch, limit), {"sort": sort, "fields": self._FIELDS},
                                   start=start, state=state)
        calls = await self._pages(http, "/v1/calls", "calls", 3000, {"sort": "-created"}) if with_calls else []
        # FUB's lead events are the gold: website visits, property views/saves, inquiries.
        events = await self._pages(http, "/v1/events", "events", n_events, {"sort": "-created"}) if n_events else []
        ponds: dict[str, str] = {}
        if any(p.get("assignedPondId") for p in people):
            from app.services.crm.automation_resources import fub_collection
            try:
                ponds = {str(x.get("id")): x.get("name") or "" for x in await fub_collection(http, "ponds")}
            except Exception:
                pass  # pond names are a filter nicety; the scan still works without them
        by_person: dict[str, list[dict]] = {}
        for c in calls:
            if c.get("personId"):
                by_person.setdefault(str(c["personId"]), []).append(c)
        inbound: dict[str, tuple[dt.datetime, str]] = {}
        for e in events:
            pid, when = str(e.get("personId") or ""), _parse_time(e.get("created"))
            if pid and when and (pid not in inbound or when > inbound[pid][0]):
                kind = e.get("type") or "Activity"
                prop = ((e.get("property") or {}).get("street") or "") if isinstance(e.get("property"), dict) else ""
                inbound[pid] = (when, f"{kind}{(' · ' + prop) if prop else ''}")
        for c in calls:
            if c.get("isIncoming") and c.get("personId"):
                pid, when = str(c["personId"]), _parse_time(c.get("created"))
                if when and (pid not in inbound or when > inbound[pid][0]):
                    inbound[pid] = (when, "Called you")
        out = []
        for p in people[:limit]:
            phones = [x for x in p.get("phones") or [] if x.get("value")]
            if not phones:
                continue
            pid = str(p["id"])
            tags = {t.lower() for t in p.get("tags") or [] if isinstance(t, str)}
            lc = [c for c in by_person.get(pid, []) if not c.get("isIncoming")]
            connected = [c for c in lc if (c.get("duration") or 0) >= 45 or c.get("outcome") in ("Interested", "Not Interested")]
            last = max(lc, key=lambda c: c.get("created") or "") if lc else None
            stage = p.get("stage") or ""
            inb = inbound.get(pid)
            name = p.get("name") or " ".join(x for x in (p.get("firstName"), p.get("lastName")) if x)
            emails = [x.get("value") for x in p.get("emails") or [] if x.get("value")]
            out.append(Signals(
                external_id=pid, name=name, phone=phones[0]["value"], email=(emails or [""])[0],
                created_at=_parse_time(p.get("created")), last_activity_at=_parse_time(p.get("lastActivity") or p.get("updated")),
                last_inbound_at=inb[0] if inb else None, inbound_kind=inb[1] if inb else "",
                calls=len(lc), connected_calls=len(connected), calls_known=with_calls,
                last_call_at=_parse_time(last.get("created")) if last else None,
                last_call_result=(last.get("outcome") or "") if last else "",
                deal_stage=stage, deal_open=stage.lower() not in ("closed", "past client", "trash", "sphere"),
                deal_updated_at=None,
                won_at=_parse_time(p.get("updated")) if stage.lower() in ("closed", "past client") else None,
                status=stage, dnc=stage.lower() == "trash" or bool(_DNC_TAGS & tags),
                source=p.get("source") or "", pond=ponds.get(str(p.get("assignedPondId") or ""), ""),
                tags=[t for t in p.get("tags") or [] if isinstance(t, str)],
                contacted=bool(p.get("contacted")) if p.get("contacted") is not None else None))
        return out

    # ── Radar "open a list": everyone in one pond, lead source or stage ──
    can_segment = True
    _SEGMENT_PARAM = {"pond": "assignedPondId", "source": "source", "stage": "stage"}

    async def segment_options(self, http, config) -> dict:
        from app.services.crm.automation_resources import fub_collection

        async def names(resource, key="name"):
            try:
                rows = await fub_collection(http, resource)
            except Exception:
                return []
            return [{"value": str(r["id"]) if resource == "ponds" else str(r.get(key) or ""), "label": str(r.get(key) or "")}
                    for r in rows if r.get(key)]
        deal = []
        try:
            for pipe in await fub_collection(http, "pipelines"):
                for st in pipe.get("stages") or []:
                    if pipe.get("id") and st.get("id"):
                        deal.append({"value": f"{pipe['id']}:{st['id']}",
                                     "label": f"{pipe.get('name') or pipe['id']} · {st.get('name') or st['id']}"})
        except Exception:
            pass
        return {"pond": await names("ponds"), "source": await names("sources"), "stage": await names("stages"), "deal": deal}

    async def _deal_people(self, http, value: str, cap: int) -> list[dict]:
        """The people on the active deals in one deal stage ("<pipelineId>:<stageId>")."""
        import asyncio
        from app.services.crm import fub_deals

        pipeline_id, _, stage_id = value.partition(":")
        if not (pipeline_id.isdigit() and stage_id.isdigit()):
            raise CrmError("Choose a deal stage from the list.")
        ids = fub_deals.people_ids(await fub_deals.in_pipeline(http, pipeline_id, stage_id, cap=cap))[:cap]
        gate = asyncio.Semaphore(5)

        async def one(pid):
            async with gate:
                try:
                    return await self._person(http, pid, self._FIELDS)
                except CrmError:
                    return None  # deleted or not visible to this key
        return [p for p in await asyncio.gather(*(one(pid) for pid in ids)) if p and p.get("id")]

    async def segment_signals(self, http, config, kind: str, value: str, cap: int = 20000):
        """Everyone in the pond / lead source / stage / deal stage (up to cap). The filter is sent to FUB and also checked
        here, so the list is right even if FUB ignores it (just slower)."""
        from app.services.crm.radar import Signals

        if kind == "deal":
            people, field = await self._deal_people(http, value, min(cap, 1000)), ""
        else:
            field = {"pond": "assignedPondId", "source": "source", "stage": "stage"}[kind]
            people = await self._pages(http, "/v1/people", "people", cap,
                                       {"sort": "-created", "fields": self._FIELDS, self._SEGMENT_PARAM[kind]: value})
        out = []
        for p in people:
            if field and str(p.get(field) or "") != str(value):
                continue
            phones = [x for x in p.get("phones") or [] if x.get("value")]
            if not phones:
                continue
            tags = {t.lower() for t in p.get("tags") or [] if isinstance(t, str)}
            stage = p.get("stage") or ""
            name = p.get("name") or " ".join(x for x in (p.get("firstName"), p.get("lastName")) if x)
            emails = [x.get("value") for x in p.get("emails") or [] if x.get("value")]
            out.append(Signals(
                external_id=str(p["id"]), name=name, phone=phones[0]["value"], email=(emails or [""])[0],
                created_at=_parse_time(p.get("created")), last_activity_at=_parse_time(p.get("lastActivity") or p.get("updated")),
                calls_known=False, deal_stage=stage, status=stage,
                dnc=stage.lower() == "trash" or bool(_DNC_TAGS & tags), source=p.get("source") or "",
                tags=[t for t in p.get("tags") or [] if isinstance(t, str)],
                contacted=bool(p.get("contacted")) if p.get("contacted") is not None else None))
        return out

    # ── BlackSync via tags: tag someone "AI Call - <agent>" and the agent calls them ──
    can_install = True
    install_style = "tags"
    _TAG_LABELS = {"calling": "AI Calling", "no_answer": "AI No Answer", "voicemail": "AI Voicemail",
                   "follow_up": "AI Talked", "booked": "AI Booked", "not_interested": "AI Not Interested",
                   "dnc": "AI Do Not Call"}

    @classmethod
    def _managed(cls, tag: str) -> bool:
        return tag in cls._TAG_LABELS.values() or tag.startswith("AI Call - ")

    async def install_pipeline(self, http, config, name, stages):
        agent = name.split("·", 1)[-1].strip() or "Agent"
        out = []
        for st in stages:
            if st.get("custom"):
                tag = st["label"]  # the user named this tag
            else:
                tag = f"AI Call - {agent}" if st["key"] == "queued" else self._TAG_LABELS.get(st["key"], f"AI {st['label']}")
            out.append({"id": tag, "label": tag, "kind": st.get("kind", "active"), "key": st["key"]})
        await http.request("GET", "/v1/me")  # the key still works
        return {"id": f"tags:{agent}", "name": f"Tags for {agent}", "stages": out}

    async def _person(self, http, pid: str, fields: str) -> dict:
        return await http.request("GET", f"/v1/people/{int(pid)}", params={"fields": fields})

    async def queued(self, http, config, stage_id, limit=10):
        page = await http.request("GET", "/v1/people", params={
            "tags": stage_id, "limit": max(limit, 25), "sort": "updated",
            "fields": "id,name,firstName,lastName,phones,emails,stage,tags"})
        out = []
        for p in page.get("people") or []:
            if stage_id not in (p.get("tags") or []):
                continue  # the tag filter wasn't applied — only take people who really carry the tag
            phones = [x["value"] for x in p.get("phones") or [] if x.get("value")]
            emails = [x.get("value") for x in p.get("emails") or [] if x.get("value")]
            name = p.get("name") or " ".join(x for x in (p.get("firstName"), p.get("lastName")) if x)
            c = Contact(name, phones[0], (emails or [""])[0], "", str(p["id"]), stage=p.get("stage") or "",
                        tags=p.get("tags") or []) if phones else None
            out.append({"deal_id": str(p["id"]), "external_id": str(p["id"]), "contact": c})
        return out[:limit]

    async def move_deal(self, http, config, deal_id, stage_id):
        person = await self._person(http, deal_id, "id,tags")
        tags = [t for t in person.get("tags") or [] if not self._managed(t)] + [stage_id]
        await http.request("PUT", f"/v1/people/{int(deal_id)}", json={"tags": tags})

    async def deal_stage(self, http, config, deal_id):
        tags = (await self._person(http, deal_id, "id,tags")).get("tags") or []
        return next((t for t in tags if self._managed(t)), None)

    async def enqueue(self, http, config, external_id, pipeline, stage_id):
        await self.move_deal(http, config, external_id, stage_id)
        return external_id

    async def context(self, http, config, external_id):
        parts: list[str] = []
        try:
            p = await self._person(http, external_id, "id,name,stage,source,tags,price,assignedTo,created,lastActivity")
        except CrmError:
            return ""
        bits = [f"Stage: {p['stage']}" if p.get("stage") else "", f"Source: {p['source']}" if p.get("source") else "",
                f"Price range: ${p['price']:,}" if isinstance(p.get("price"), (int, float)) and p["price"] else "",
                f"Agent: {p['assignedTo']}" if p.get("assignedTo") else "",
                f"Tags: {', '.join(t for t in (p.get('tags') or []) if not self._managed(t))}" if p.get("tags") else ""]
        parts.append(". ".join(b for b in bits if b) + ".")
        for path, key, fmt in (
            ("/v1/events", "events", lambda e: f"{(e.get('created') or '')[:10]} {e.get('type') or 'Activity'}"
             + (f": {(e.get('property') or {}).get('street')}" if isinstance(e.get("property"), dict) and (e.get("property") or {}).get("street") else "")
             + (f" — {e['message'][:160]}" if e.get("message") else "")),
            ("/v1/notes", "notes", lambda n: f"Note {(n.get('created') or '')[:10]}: {(n.get('body') or '')[:300]}"),
            ("/v1/calls", "calls", lambda c: f"Call {(c.get('created') or '')[:10]}: {c.get('outcome') or ('incoming' if c.get('isIncoming') else 'outgoing')}"
             + (f", {int(c['duration'])}s" if c.get("duration") else "") + (f" — {(c.get('note') or '')[:160]}" if c.get("note") else "")),
        ):
            try:
                rows = (await http.request("GET", path, params={"personId": int(external_id), "limit": 3, "sort": "-created"})).get(key) or []
                parts += [fmt(r) for r in rows]
            except CrmError:
                pass
        return "\n".join(x for x in parts if x.strip(". "))[:1500]

    can_activity = True
    _HOT_EVENTS = {"viewed property", "saved property", "property inquiry", "seller inquiry", "general inquiry",
                   "registration", "visited open house", "property search", "inquiry"}

    async def recent_activity(self, http, config, since):
        out, req = [], ("/v1/events", {"sort": "-created", "limit": 100})
        seen: set[str] = set()
        while req:
            page = await http.request("GET", req[0], params=req[1])
            rows = page.get("events") or []
            stop = False
            for e in rows:
                when = _parse_time(e.get("created"))
                if when and when <= since:
                    stop = True
                    break
                kind = (e.get("type") or "").strip()
                pid = str(e.get("personId") or "")
                if not pid or pid in seen or kind.lower() not in self._HOT_EVENTS:
                    continue
                seen.add(pid)
                prop = (e.get("property") or {}).get("street") if isinstance(e.get("property"), dict) else ""
                out.append({"external_id": pid, "kind": kind + (f" · {prop}" if prop else ""), "at": when})
            req = None if stop or len(rows) < 100 else _fub_next(page)
        for item in out:
            p = await self._person(http, item["external_id"], "id,name,firstName,lastName,phones,emails,stage,tags")
            phones = [x["value"] for x in p.get("phones") or [] if x.get("value")]
            tags = p.get("tags") or []
            emails = [x.get("value") for x in p.get("emails") or [] if x.get("value")]
            name = p.get("name") or " ".join(x for x in (p.get("firstName"), p.get("lastName")) if x)
            item["contact"] = Contact(name, phones[0], (emails or [""])[0], "", item["external_id"], stage=p.get("stage") or "",
                                      tags=tags, dnc=(p.get("stage") or "").lower() == "trash" or bool(_DNC_TAGS & {t.lower() for t in tags})) if phones else None
        return [i for i in out if i.get("contact")]

    async def log_call(self, http, config, external_id, call):
        body = {"personId": int(external_id), "phone": call.phone, "isIncoming": False,
                "duration": int(call.duration_seconds or 0), "note": call.note()}
        if call.outcome in _FUB_OUTCOMES:
            body["outcome"] = _FUB_OUTCOMES[call.outcome]
        await http.request("POST", "/v1/calls", json=body)
        if call.connected and call.summary:
            await http.request("POST", "/v1/notes", json={"personId": int(external_id),
                                                         "subject": f"AI call: {call.outcome_label}", "body": call.note()})
        # Hand the human a task when there's something to do next.
        task = {"meeting_booked": ("Prep for meeting booked by AI" + (f": {call.meeting_time}" if call.meeting_time else ""), 0),
                "callback": ("Call back: asked for a callback on an AI call", 1),
                "interested": ("Follow up: interested on an AI call", 0),
                "potential_follow_up": ("Follow up later: plans on pause (AI call)", 30)}.get(call.routing_outcome)
        if task:
            try:
                person = await self._person(http, external_id, "id,assignedUserId")
                due = (dt.datetime.now(UTC) + dt.timedelta(days=task[1])).strftime("%Y-%m-%d")
                body_t = {"personId": int(external_id), "name": task[0], "type": "Follow Up", "dueDate": due}
                if person.get("assignedUserId"):
                    body_t["assignedUserId"] = person["assignedUserId"]
                await http.request("POST", "/v1/tasks", json=body_t)
            except CrmError:
                pass

    async def import_options(self, http, config):
        async def get(path, key):
            try:
                return (await http.request("GET", path, params={"limit": 100})).get(key) or []
            except CrmError:
                return []
        stages, ponds, users = await get("/v1/stages", "stages"), await get("/v1/ponds", "ponds"), await get("/v1/users", "users")
        tags: dict[str, int] = {}
        try:
            sample = await http.request("GET", "/v1/people", params={"limit": 100, "sort": "-updated", "fields": "id,tags"})
            for p in sample.get("people") or []:
                for t in p.get("tags") or []:
                    tags[t] = tags.get(t, 0) + 1
        except CrmError:
            pass
        out = [{"key": "stage", "label": "Stages", "type": "multi", "options": [{"value": x["name"], "label": x["name"]} for x in stages]},
               {"key": "tags", "label": "Tags", "type": "multi", "free": True,
                "options": [{"value": t, "label": t} for t in sorted(tags, key=lambda t: -tags[t])[:60]]}]
        if ponds:
            out.append({"key": "pond", "label": "Ponds", "type": "multi",
                        "options": [{"value": str(x["id"]), "label": x.get("name") or str(x["id"])} for x in ponds]})
        if users:
            out.append({"key": "agent", "label": "Assigned agent", "type": "multi",
                        "options": [{"value": str(x["id"]), "label": x.get("name") or x.get("email", "")} for x in users]})
        return out

    async def mark_dnc(self, http, config, external_id):
        person = await http.request("GET", f"/v1/people/{int(external_id)}", params={"fields": "id,tags"})
        tags = list(dict.fromkeys([*(person.get("tags") or []), "Do Not Call"]))
        await http.request("PUT", f"/v1/people/{int(external_id)}", json={"tags": tags})

    async def list_contacts(self, http, config, limit=500, since=None, filters=None):
        f = filters or {}
        want_stage, want_tags = set(f.get("stage") or []), {t.lower() for t in f.get("tags") or []}
        want_pond, want_agent = set(f.get("pond") or []), set(f.get("agent") or [])
        out: list[Contact] = []
        pages = 0
        params: dict = {"limit": 100, "sort": "-created",
                        "fields": "id,name,firstName,lastName,phones,emails,created,stage,tags,assignedPondId,assignedUserId,contacted"}
        if len(want_stage) == 1:
            params["stage"] = next(iter(want_stage))
        if len(want_pond) == 1:
            params["assignedPondId"] = next(iter(want_pond))
        req: tuple[str, dict] | None = ("/v1/people", params)
        while req and len(out) < limit and pages < 40:
            page = await http.request("GET", req[0], params=req[1])
            pages += 1
            people = page.get("people") or []
            stop = False
            for p in people:
                created = _parse_time(p.get("created"))
                if since and created and created <= since:
                    stop = True
                    break
                tags = [t for t in p.get("tags") or [] if isinstance(t, str)]
                if want_stage and p.get("stage") not in want_stage:
                    continue
                if want_tags and not want_tags & {t.lower() for t in tags}:
                    continue
                if want_pond and str(p.get("assignedPondId") or "") not in want_pond:
                    continue
                if want_agent and str(p.get("assignedUserId") or "") not in want_agent:
                    continue
                phones = [x for x in p.get("phones") or [] if x.get("value")]
                good = [x["value"] for x in phones if str(x.get("status") or "").lower() not in ("not valid", "bad", "invalid")]
                if not phones:
                    continue
                emails = [x.get("value") for x in p.get("emails") or [] if x.get("value")]
                name = p.get("name") or " ".join(x for x in (p.get("firstName"), p.get("lastName")) if x)
                dnc = (not good) or (p.get("stage") or "").lower() == "trash" or bool(_DNC_TAGS & {t.lower() for t in tags})
                out.append(Contact(name, (good or [phones[0]["value"]])[0], (emails or [""])[0], "", str(p["id"]), created,
                                   tags=tags, stage=p.get("stage") or "", dnc=dnc, contacted=bool(p.get("contacted"))))
            if stop or len(people) < 100:
                break
            req = _fub_next(page)
        return out[:limit]


# ── HubSpot ───────────────────────────────────────────────────────────────────


class HubSpot(Provider):
    key, name = "hubspot", "HubSpot"
    description = "Log AI calls on the contact's timeline, create contacts and import contacts to call."
    auth_fields = [AuthField("api_key", "Private app access token", placeholder="pat-na1-…",
                             help="HubSpot → Settings → Integrations → Private apps. Scopes: crm.objects.contacts.read/write "
                                  "(and crm.objects.deals.read/write plus crm.schemas.deals.read/write for the AI "
                                  "calling pipeline and deal stages).")]
    nango_providers = ("hubspot",)
    docs_url = "https://developers.hubspot.com/docs/api/crm/calls"

    def native_http(self, secret, config):
        return NativeHttp("https://api.hubapi.com", headers={"Authorization": f"Bearer {secret}"})

    async def verify(self, http, config):
        info = await http.request("GET", "/account-info/v3/details")
        return f"HubSpot account {info.get('portalId', '')}".strip()

    async def _search(self, http, prop: str, value: str) -> str | None:
        res = await http.request("POST", "/crm/v3/objects/contacts/search", json={
            "filterGroups": [{"filters": [{"propertyName": prop, "operator": "EQ", "value": value}]}], "limit": 1})
        rows = res.get("results") or []
        return str(rows[0]["id"]) if rows else None

    async def find_or_create(self, http, config, c, create):
        if c.email and (hit := await self._search(http, "email", c.email)):
            return hit
        if c.phone:
            for v in (c.phone, _digits(c.phone)[-10:]):
                if hit := await self._search(http, "phone", v):
                    return hit
        if not create:
            return None
        first, last = split_name(c.name)
        props = {k: v for k, v in {"firstname": first, "lastname": last, "phone": c.phone, "email": c.email,
                                   "company": c.company}.items() if v}
        created = await http.request("POST", "/crm/v3/objects/contacts", json={"properties": props})
        return str(created["id"])

    pipeline_noun = "deal"

    async def pipelines(self, http, config):
        pipes = (await http.request("GET", "/crm/v3/pipelines/deals")).get("results") or []
        out = []
        for p in pipes:
            stages = sorted(p.get("stages") or [], key=lambda st: st.get("displayOrder") or 0)
            out.append({"id": str(p["id"]), "name": p.get("label") or "Pipeline", "stages": [
                {"id": str(st["id"]), "label": st.get("label") or str(st["id"]),
                 "kind": ("won" if (st.get("metadata") or {}).get("probability") in ("1.0", 1, 1.0)
                          else "lost" if (st.get("metadata") or {}).get("probability") in ("0.0", 0, 0.0)
                          and (st.get("metadata") or {}).get("isClosed") in ("true", True) else "active")}
                for st in stages]})
        return out

    async def set_stage(self, http, config, external_id, pipeline, stage_id, *, create, forward_only, name=""):
        stage_ids = {st["id"] for st in pipeline.get("stages") or []}
        assoc = await http.request("GET", f"/crm/v4/objects/contacts/{external_id}/associations/deals", params={"limit": 50})
        deal_ids = [str(r.get("toObjectId")) for r in assoc.get("results") or [] if r.get("toObjectId")]
        label = _stage_label(pipeline, stage_id)
        if deal_ids:
            res = await http.request("POST", "/crm/v3/objects/deals/batch/read", json={
                "properties": ["dealstage", "pipeline"], "inputs": [{"id": d} for d in deal_ids[:50]]})
            mine = [d for d in res.get("results") or []
                    if (d.get("properties") or {}).get("pipeline") == pipeline["id"]
                    and (d.get("properties") or {}).get("dealstage") in stage_ids]
            if mine:
                deal = mine[0]
                if not _should_move(pipeline, deal["properties"]["dealstage"], stage_id, forward_only):
                    return None
                await http.request("PATCH", f"/crm/v3/objects/deals/{deal['id']}", json={"properties": {"dealstage": stage_id}})
                return f"Deal moved to {label}"
        if not create:
            return None
        await http.request("POST", "/crm/v3/objects/deals", json={
            "properties": {"dealname": f"{name or 'Contact'} (BlackSync AI)", "pipeline": pipeline["id"], "dealstage": stage_id},
            "associations": [{"to": {"id": external_id},
                              "types": [{"associationCategory": "HUBSPOT_DEFINED", "associationTypeId": 3}]}]})
        return f"Deal created in {label}"

    can_install = True

    async def install_pipeline(self, http, config, name, stages):
        def meta(kind: str) -> dict:
            return {"probability": "1.0" if kind == "won" else "0.0" if kind == "lost" else "0.5"}

        pipes = (await http.request("GET", "/crm/v3/pipelines/deals")).get("results") or []
        pipe = next((p for p in pipes if (p.get("label") or "").strip().lower() == name.strip().lower()), None)
        if pipe is None:
            pipe = await http.request("POST", "/crm/v3/pipelines/deals", json={
                "label": name, "displayOrder": len(pipes),
                "stages": [{"label": st["label"], "displayOrder": i, "metadata": meta(st.get("kind", "active"))}
                           for i, st in enumerate(stages)]})
        have = {(st.get("label") or "").lower(): st for st in pipe.get("stages") or []}
        out = []
        for i, st in enumerate(stages):
            found = have.get(st["label"].lower())
            if not found:
                found = await http.request("POST", f"/crm/v3/pipelines/deals/{pipe['id']}/stages", json={
                    "label": st["label"], "displayOrder": i, "metadata": meta(st.get("kind", "active"))})
            out.append({"id": str(found["id"]), "label": st["label"], "kind": st.get("kind", "active"), "key": st["key"]})
        return {"id": str(pipe["id"]), "name": name, "stages": out}

    async def queued(self, http, config, stage_id, limit=10):
        res = await http.request("POST", "/crm/v3/objects/deals/search", json={
            "filterGroups": [{"filters": [{"propertyName": "dealstage", "operator": "EQ", "value": stage_id}]}],
            "properties": ["dealstage", "dealname"], "limit": limit})
        out = []
        for d in res.get("results") or []:
            assoc = await http.request("GET", f"/crm/v4/objects/deals/{d['id']}/associations/contacts", params={"limit": 1})
            cid = next((str(r.get("toObjectId")) for r in assoc.get("results") or [] if r.get("toObjectId")), None)
            if not cid:
                continue
            ct = await http.request("GET", f"/crm/v3/objects/contacts/{cid}",
                                    params={"properties": "firstname,lastname,phone,mobilephone,email,company"})
            pr = ct.get("properties") or {}
            phone = pr.get("mobilephone") or pr.get("phone") or ""
            pick = Contact(" ".join(x for x in (pr.get("firstname"), pr.get("lastname")) if x), phone, pr.get("email") or "",
                           pr.get("company") or "", cid) if phone else None
            out.append({"deal_id": str(d["id"]), "external_id": cid, "contact": pick})
        return out

    async def move_deal(self, http, config, deal_id, stage_id):
        await http.request("PATCH", f"/crm/v3/objects/deals/{deal_id}", json={"properties": {"dealstage": stage_id}})

    async def enqueue(self, http, config, external_id, pipeline, stage_id):
        await self.set_stage(http, config, external_id, pipeline, stage_id, create=True, forward_only=False)
        assoc = await http.request("GET", f"/crm/v4/objects/contacts/{external_id}/associations/deals", params={"limit": 50})
        ids = [str(r.get("toObjectId")) for r in assoc.get("results") or [] if r.get("toObjectId")]
        return ids[-1] if ids else ""

    async def deal_stage(self, http, config, deal_id):
        d = await http.request("GET", f"/crm/v3/objects/deals/{deal_id}", params={"properties": "dealstage"})
        return (d.get("properties") or {}).get("dealstage")

    async def log_call(self, http, config, external_id, call):
        ts = (call.started_at or dt.datetime.now(UTC)).astimezone(UTC).isoformat()
        await http.request("POST", "/crm/v3/objects/calls", json={
            "properties": {
                "hs_timestamp": ts, "hs_call_title": f"AI call: {call.outcome_label}", "hs_call_body": call.note(html=True),
                "hs_call_duration": str(int(call.duration_seconds or 0) * 1000), "hs_call_direction": "OUTBOUND",
                "hs_call_status": "COMPLETED" if call.connected else "NO_ANSWER", "hs_call_to_number": call.phone,
                "hs_call_disposition": self._DISPOSITION.get(call.outcome or "", self._DISPOSITION["connected"]
                                                             if call.connected else self._DISPOSITION["no_answer"]),
            },
            "associations": [{"to": {"id": external_id},
                              "types": [{"associationCategory": "HUBSPOT_DEFINED", "associationTypeId": 194}]}],
        })
        await self._advance_lead_status(http, external_id, "CONNECTED" if call.connected else "ATTEMPTED_TO_CONTACT")

    # HubSpot's default call outcomes (Settings → Calling → Call outcomes).
    _DISPOSITION = {"connected": "f240bbac-87c9-4f6e-bf70-924b57d47db7", "no_answer": "73a0d17f-1163-4015-bdd5-ec830791da20",
                    "voicemail": "b2cf5968-551e-4856-9783-52b3da59a7d0", "wrong_number": "17b47fee-58de-441e-a44c-c6300d46f273",
                    "screened": "73a0d17f-1163-4015-bdd5-ec830791da20", "failed": "73a0d17f-1163-4015-bdd5-ec830791da20"}
    # Lead status only moves forward; a person's own statuses (in progress, open deal, unqualified, bad timing) stay.
    _LEAD_RANK = {"": 0, "NEW": 1, "OPEN": 2, "ATTEMPTED_TO_CONTACT": 3, "CONNECTED": 4}

    async def _advance_lead_status(self, http, external_id: str, status: str) -> None:
        try:
            cur = await http.request("GET", f"/crm/v3/objects/contacts/{external_id}", params={"properties": "hs_lead_status"})
            now = str((cur.get("properties") or {}).get("hs_lead_status") or "")
            if now in self._LEAD_RANK and self._LEAD_RANK[status] > self._LEAD_RANK[now]:
                await http.request("PATCH", f"/crm/v3/objects/contacts/{external_id}", json={"properties": {"hs_lead_status": status}})
        except CrmError:
            pass  # the call is logged either way; lead status is a nicety

    async def import_options(self, http, config):
        out = []
        for prop, label in (("lifecyclestage", "Lifecycle stage"), ("hs_lead_status", "Lead status")):
            try:
                d = await http.request("GET", f"/crm/v3/properties/contacts/{prop}")
                opts = [{"value": o["value"], "label": o.get("label") or o["value"]} for o in d.get("options") or [] if not o.get("hidden")]
                if opts:
                    out.append({"key": prop, "label": label, "type": "multi", "options": opts})
            except CrmError:
                pass
        try:
            owners = (await http.request("GET", "/crm/v3/owners", params={"limit": 100})).get("results") or []
            if owners:
                out.append({"key": "hubspot_owner_id", "label": "Contact owner", "type": "multi", "options": [
                    {"value": str(o["id"]), "label": " ".join(x for x in (o.get("firstName"), o.get("lastName")) if x) or o.get("email", "")}
                    for o in owners]})
        except CrmError:
            pass
        return out

    async def list_contacts(self, http, config, limit=500, since=None, filters=None):
        f = filters or {}
        out: list[Contact] = []
        after = None
        props = ["firstname", "lastname", "phone", "mobilephone", "email", "company", "createdate", "lifecyclestage",
                 "hs_lead_status", "notes_last_contacted", self._DNC_PROP]
        conds = []
        if since:
            conds.append({"propertyName": "createdate", "operator": "GT", "value": str(int(since.timestamp() * 1000))})
        for key in ("lifecyclestage", "hs_lead_status", "hubspot_owner_id"):
            if f.get(key):
                conds.append({"propertyName": key, "operator": "IN", "values": list(f[key])})
        if f.get("skip_contacted"):
            conds.append({"propertyName": "notes_last_contacted", "operator": "NOT_HAS_PROPERTY"})
        while len(out) < limit:
            body: dict = {"limit": 100, "properties": props, "sorts": [{"propertyName": "createdate", "direction": "DESCENDING"}]}
            if conds:
                body["filterGroups"] = [{"filters": conds}]
            if after:
                body["after"] = after
            page = await http.request("POST", "/crm/v3/objects/contacts/search", json=body)
            for r in page.get("results") or []:
                p = r.get("properties") or {}
                phone = p.get("phone") or p.get("mobilephone")
                if not phone:
                    continue
                name = " ".join(x for x in (p.get("firstname"), p.get("lastname")) if x)
                status = p.get("hs_lead_status") or ""
                out.append(Contact(name, phone, p.get("email") or "", p.get("company") or "", str(r["id"]),
                                   _parse_time(p.get("createdate")), stage=p.get("lifecyclestage") or "",
                                   dnc=self._is_dnc(p), contacted=bool(p.get("notes_last_contacted"))))
            after = ((page.get("paging") or {}).get("next") or {}).get("after")
            if not after:
                break
        return out[:limit]


    # ── Do not call (BlackSync → HubSpot) ──
    _DNC_PROP = "blacksync_do_not_call"

    @classmethod
    def _is_dnc(cls, p: dict) -> bool:
        return (str(p.get("hs_lead_status") or "").upper() in ("UNQUALIFIED_DNC", "DO_NOT_CALL")
                or str(p.get(cls._DNC_PROP) or "").lower() == "true")

    async def mark_dnc(self, http, config, external_id):
        """Sets the "Do not call (BlackSync)" checkbox (created on first use) and lead status Unqualified."""
        props = {"hs_lead_status": "UNQUALIFIED"}
        try:
            await http.request("GET", f"/crm/v3/properties/contacts/{self._DNC_PROP}")
            props[self._DNC_PROP] = "true"
        except CrmError:
            try:
                await http.request("POST", "/crm/v3/properties/contacts", json={
                    "name": self._DNC_PROP, "label": "Do not call (BlackSync)", "type": "enumeration",
                    "fieldType": "booleancheckbox", "groupName": "contactinformation",
                    "options": [{"label": "Yes", "value": "true"}, {"label": "No", "value": "false"}]})
                props[self._DNC_PROP] = "true"
            except CrmError:
                pass  # no schema scope: lead status alone still marks it
        await http.request("PATCH", f"/crm/v3/objects/contacts/{external_id}", json={"properties": props})

    # ── Script variables: any contact property ──
    can_map_fields = True
    _CONTACT_STD = [("firstname", "First name"), ("lastname", "Last name"), ("email", "Email"), ("phone", "Phone"),
                    ("mobilephone", "Mobile phone"), ("company", "Company"), ("jobtitle", "Job title"),
                    ("address", "Street address"), ("city", "City"), ("state", "State"), ("zip", "ZIP"),
                    ("lifecyclestage", "Lifecycle stage"), ("hs_lead_status", "Lead status")]

    async def field_catalog(self, http, config):
        out = [{"key": k, "label": l} for k, l in self._CONTACT_STD]
        seen = {k for k, _ in self._CONTACT_STD}
        try:
            props = (await http.request("GET", "/crm/v3/properties/contacts")).get("results") or []
            for pr in props:
                name = pr.get("name")
                if name and name not in seen and not pr.get("hidden") and not (pr.get("modificationMetadata") or {}).get("readOnlyValue") \
                        and not name.startswith("hs_"):
                    out.append({"key": name, "label": pr.get("label") or name})
                    seen.add(name)
        except CrmError:
            pass
        return out[:300]

    async def person_fields(self, http, config, external_id):
        keys = [f["key"] for f in await self.field_catalog(http, config)]
        res = await http.request("GET", f"/crm/v3/objects/contacts/{external_id}", params={"properties": ",".join(keys[:250])})
        p = res.get("properties") or {}
        return {k: str(v)[:500] for k, v in p.items() if v not in (None, "") and k in keys}

    async def context(self, http, config, external_id):
        try:
            res = await http.request("GET", f"/crm/v3/objects/contacts/{external_id}", params={"properties": ",".join(self._SCAN_PROPS)})
        except CrmError:
            return ""
        p = res.get("properties") or {}
        bits = []
        if p.get("lifecyclestage"):
            bits.append(f"Lifecycle stage: {p['lifecyclestage']}")
        if p.get("hs_lead_status"):
            bits.append(f"Lead status: {p['hs_lead_status'].replace('_', ' ').lower()}")
        if p.get("notes_last_contacted"):
            bits.append(f"Last contacted: {str(p['notes_last_contacted'])[:10]} ({p.get('num_contacted_notes') or 0} touches)")
        if p.get("recent_conversion_event_name"):
            bits.append(f"Last form: {p['recent_conversion_event_name']} on {str(p.get('recent_conversion_date') or '')[:10]}")
        return "; ".join(bits)

    # ── Speed to lead (HubSpot → BlackSync): new form submissions ──
    can_activity = True

    async def recent_activity(self, http, config, since):
        body = {"limit": 100, "properties": self._SCAN_PROPS,
                "filterGroups": [{"filters": [{"propertyName": "recent_conversion_date", "operator": "GT",
                                               "value": str(int(since.timestamp() * 1000))}]}],
                "sorts": [{"propertyName": "recent_conversion_date", "direction": "DESCENDING"}]}
        res = await http.request("POST", "/crm/v3/objects/contacts/search", json=body)
        out = []
        for r in res.get("results") or []:
            p = r.get("properties") or {}
            c = self._row_contact(r)
            when = _parse_time(p.get("recent_conversion_date"))
            if c and when:
                out.append({"external_id": c.external_id, "contact": c, "at": when,
                            "kind": f"Form: {p.get('recent_conversion_event_name') or 'submission'}"})
        return out

    # ── Radar scan ──
    can_scan = True
    _SCAN_PROPS = ["firstname", "lastname", "phone", "mobilephone", "email", "company", "createdate", "lastmodifieddate",
                   "lifecyclestage", "hs_lead_status", "notes_last_contacted", "num_contacted_notes",
                   "hs_last_sales_activity_timestamp", "recent_conversion_date", "recent_conversion_event_name",
                   "hs_sales_email_last_replied", "hs_lifecyclestage_customer_date", "hubspot_owner_id",
                   "hs_analytics_source", "num_associated_deals", "blacksync_do_not_call"]
    # (sort property, direction, batch)
    _DEPTHS = {"quick": ("createdate", "DESCENDING", 300), "recent": ("lastmodifieddate", "DESCENDING", 1000),
               "old": ("createdate", "ASCENDING", 300)}
    _TALKED = {"CONNECTED", "IN_PROGRESS", "OPEN_DEAL"}

    @classmethod
    def _row_contact(cls, r: dict) -> Contact | None:
        p = r.get("properties") or {}
        phone = p.get("mobilephone") or p.get("phone")
        if not phone:
            return None
        name = " ".join(x for x in (p.get("firstname"), p.get("lastname")) if x)
        return Contact(name, phone, p.get("email") or "", p.get("company") or "", str(r["id"]),
                       _parse_time(p.get("createdate")), stage=p.get("lifecyclestage") or "", dnc=cls._is_dnc(p),
                       contacted=bool(p.get("notes_last_contacted")))

    def _signals(self, r: dict):
        from app.services.crm.radar import Signals

        p = r.get("properties") or {}
        c = self._row_contact(r)
        if not c:
            return None
        status = str(p.get("hs_lead_status") or "")
        life = str(p.get("lifecyclestage") or "")
        touches = int(float(p.get("num_contacted_notes") or 0))
        talked = status in self._TALKED
        inbound = [(d, kind) for d, kind in ((_parse_time(p.get("recent_conversion_date")),
                                              f"Form: {p.get('recent_conversion_event_name') or 'submission'}"),
                                             (_parse_time(p.get("hs_sales_email_last_replied")), "Replied to your email")) if d]
        last_in = max(inbound, key=lambda x: x[0]) if inbound else None
        won = _parse_time(p.get("hs_lifecyclestage_customer_date")) if life == "customer" else None
        lost = status in ("UNQUALIFIED", "BAD_TIMING")
        return Signals(
            external_id=c.external_id, name=c.name, phone=c.phone, email=c.email, company=c.company,
            created_at=c.created_at,
            last_activity_at=_parse_time(p.get("hs_last_sales_activity_timestamp") or p.get("lastmodifieddate")),
            last_inbound_at=last_in[0] if last_in else None, inbound_kind=last_in[1] if last_in else "",
            calls=touches, connected_calls=1 if talked else 0, calls_known=True,
            last_call_at=_parse_time(p.get("notes_last_contacted")),
            last_call_result=status.replace("_", " ").title() if status else "",
            deal_stage=life, deal_open=not won and not lost, won_at=won,
            status="Unqualified" if status == "UNQUALIFIED" else (status.replace("_", " ").title() or life),
            dnc=c.dnc, source=str(p.get("hs_analytics_source") or "").replace("_", " ").title(),
            contacted=c.contacted)

    async def _search_all(self, http, filters: list[dict], sort: tuple[str, str], cap: int,
                          after: str | None = None, state: dict | None = None) -> list[dict]:
        rows: list[dict] = []
        while len(rows) < cap:
            body: dict = {"limit": 100, "properties": self._SCAN_PROPS,
                          "sorts": [{"propertyName": sort[0], "direction": sort[1]}]}
            if filters:
                body["filterGroups"] = [{"filters": filters}]
            if after:
                body["after"] = after
            page = await http.request("POST", "/crm/v3/objects/contacts/search", json=body)
            rows += page.get("results") or []
            after = ((page.get("paging") or {}).get("next") or {}).get("after")
            if not after or int(after) >= 9900:  # HubSpot search stops at 10,000 results
                after = None
                break
        if state is not None:
            state["next"] = [after, {}] if after else None
        return rows[:cap]

    async def scan_signals(self, http, config, limit=1000, quick=False, depth="", cursor=None, state=None):
        depth = depth or ("quick" if quick else "recent")
        prop, direction, batch = self._DEPTHS.get(depth, self._DEPTHS["recent"])
        rows = await self._search_all(http, [], (prop, direction), min(batch, limit),
                                      after=cursor[0] if cursor else None, state=state)
        return [s for s in (self._signals(r) for r in rows) if s]

    # ── Radar "open a list": HubSpot lists, lifecycle stage / lead status, deal stage ──
    can_segment = True

    async def segment_options(self, http, config) -> dict:
        lists, stages, deal = [], [], []
        try:
            res = await http.request("POST", "/crm/v3/lists/search", json={"offset": 0, "count": 500,
                                                                           "additionalProperties": ["hs_list_size"]})
            for lst in res.get("lists") or []:
                if str(lst.get("objectTypeId") or "0-1") == "0-1" and lst.get("listId") is not None:
                    size = (lst.get("additionalProperties") or {}).get("hs_list_size")
                    lists.append({"value": str(lst["listId"]),
                                  "label": f"{lst.get('name') or lst['listId']}" + (f" ({size})" if size else "")})
        except CrmError:
            pass
        for prop, label in (("lifecyclestage", "Lifecycle"), ("hs_lead_status", "Lead status")):
            try:
                d = await http.request("GET", f"/crm/v3/properties/contacts/{prop}")
                stages += [{"value": f"{prop}:{o['value']}", "label": f"{label} · {o.get('label') or o['value']}"}
                           for o in d.get("options") or [] if not o.get("hidden")]
            except CrmError:
                pass
        try:
            for pipe in await self.pipelines(http, config):
                deal += [{"value": f"{pipe['id']}:{st['id']}", "label": f"{pipe['name']} · {st['label']}"}
                         for st in pipe["stages"]]
        except CrmError:
            pass
        return {"pond": [], "source": [], "stage": stages, "deal": deal, "list": lists}

    async def _contacts_by_id(self, http, ids: list[str]) -> list[dict]:
        rows: list[dict] = []
        for i in range(0, len(ids), 100):
            res = await http.request("POST", "/crm/v3/objects/contacts/batch/read", json={
                "properties": self._SCAN_PROPS, "inputs": [{"id": x} for x in ids[i:i + 100]]})
            rows += res.get("results") or []
        return rows

    async def segment_signals(self, http, config, kind: str, value: str, cap: int = 20000):
        if kind == "list":
            ids, after = [], None
            while len(ids) < cap:
                res = await http.request("GET", f"/crm/v3/lists/{value}/memberships",
                                         params={"limit": 250, **({"after": after} if after else {})})
                ids += [str(m.get("recordId")) for m in res.get("results") or [] if m.get("recordId")]
                after = ((res.get("paging") or {}).get("next") or {}).get("after")
                if not after:
                    break
            rows = await self._contacts_by_id(http, ids[:cap])
        elif kind == "stage":
            prop, _, val = value.partition(":")
            if prop not in ("lifecyclestage", "hs_lead_status") or not val:
                raise CrmError("Choose a lifecycle stage or lead status from the list.")
            rows = await self._search_all(http, [{"propertyName": prop, "operator": "EQ", "value": val}],
                                          ("createdate", "DESCENDING"), min(cap, 10000))
            rows = [r for r in rows if str((r.get("properties") or {}).get(prop) or "") == val]
        elif kind == "deal":
            pipe, _, stage = value.partition(":")
            deal_ids, after = [], None
            while len(deal_ids) < cap:
                body = {"limit": 100, "properties": ["dealstage", "pipeline"],
                        "filterGroups": [{"filters": [{"propertyName": "pipeline", "operator": "EQ", "value": pipe},
                                                      {"propertyName": "dealstage", "operator": "EQ", "value": stage}]}]}
                if after:
                    body["after"] = after
                res = await http.request("POST", "/crm/v3/objects/deals/search", json=body)
                deal_ids += [str(d["id"]) for d in res.get("results") or []]
                after = ((res.get("paging") or {}).get("next") or {}).get("after")
                if not after:
                    break
            ids: list[str] = []
            for i in range(0, len(deal_ids), 100):
                res = await http.request("POST", "/crm/v4/associations/deals/contacts/batch/read",
                                         json={"inputs": [{"id": d} for d in deal_ids[i:i + 100]]})
                for row in res.get("results") or []:
                    for to in row.get("to") or []:
                        cid = str(to.get("toObjectId") or "")
                        if cid and cid not in ids:
                            ids.append(cid)
            rows = await self._contacts_by_id(http, ids[:cap])
        else:
            raise CrmError("HubSpot lists support lists, lifecycle stage / lead status and deal stages.")
        out = []
        for r in rows:
            sig = self._signals(r)
            if sig:
                sig.calls_known = False  # a list, not a scored scan
                out.append(sig)
        return out


# ── Pipedrive ─────────────────────────────────────────────────────────────────


class Pipedrive(Provider):
    key, name = "pipedrive", "Pipedrive"
    description = "Log AI calls as done activities with notes on the person, and import people to call."
    auth_fields = [AuthField("api_key", "API token", help="Pipedrive → Personal preferences → API.")]
    nango_providers = ("pipedrive",)
    docs_url = "https://developers.pipedrive.com/docs/api/v1"

    def native_http(self, secret, config):
        return NativeHttp("https://api.pipedrive.com", params={"api_token": secret})

    async def verify(self, http, config):
        me = (await http.request("GET", "/v1/users/me")).get("data") or {}
        return " · ".join(x for x in (me.get("company_name"), me.get("name")) if x)

    async def find_or_create(self, http, config, c, create):
        for term, fld in ((_digits(c.phone)[-10:], "phone"), (c.email, "email")):
            if not term:
                continue
            res = await http.request("GET", "/v1/persons/search", params={"term": term, "fields": fld, "limit": 1})
            items = ((res.get("data") or {}).get("items")) or []
            if items:
                return str(items[0]["item"]["id"])
        if not create:
            return None
        body: dict = {"name": c.name or c.phone}
        if c.phone:
            body["phone"] = [{"value": c.phone, "primary": True, "label": "mobile"}]
        if c.email:
            body["email"] = [{"value": c.email, "primary": True, "label": "work"}]
        created = await http.request("POST", "/v1/persons", json=body)
        return str(created["data"]["id"])

    pipeline_noun = "deal"

    async def pipelines(self, http, config):
        pipes = (await http.request("GET", "/v1/pipelines")).get("data") or []
        stages = (await http.request("GET", "/v1/stages")).get("data") or []
        out = []
        for p in pipes:
            mine = sorted([st for st in stages if st.get("pipeline_id") == p["id"]], key=lambda st: st.get("order_nr") or 0)
            out.append({"id": str(p["id"]), "name": p.get("name") or "Pipeline",
                        "stages": [{"id": str(st["id"]), "label": st.get("name") or str(st["id"]), "kind": "active"} for st in mine]})
        return out

    async def set_stage(self, http, config, external_id, pipeline, stage_id, *, create, forward_only, name=""):
        stage_ids = {st["id"] for st in pipeline.get("stages") or []}
        deals = (await http.request("GET", f"/v1/persons/{int(external_id)}/deals", params={"status": "open"})).get("data") or []
        mine = [d for d in deals if str(d.get("stage_id")) in stage_ids]
        label = _stage_label(pipeline, stage_id)
        if mine:
            deal = mine[0]
            if not _should_move(pipeline, str(deal.get("stage_id")), stage_id, forward_only):
                return None
            await http.request("PUT", f"/v1/deals/{deal['id']}", json={"stage_id": int(stage_id)})
            return f"Deal moved to {label}"
        if not create:
            return None
        await http.request("POST", "/v1/deals", json={"title": f"{name or 'Contact'} (BlackSync AI)",
                                                     "person_id": int(external_id), "stage_id": int(stage_id)})
        return f"Deal created in {label}"

    can_install = True

    async def install_pipeline(self, http, config, name, stages):
        pipes = (await http.request("GET", "/v1/pipelines")).get("data") or []
        pipe = next((p for p in pipes if (p.get("name") or "").strip().lower() == name.strip().lower()), None)
        if pipe is None:
            pipe = (await http.request("POST", "/v1/pipelines", json={"name": name})).get("data") or {}
        have = {(st.get("name") or "").lower(): st for st in (await http.request(
            "GET", "/v1/stages", params={"pipeline_id": pipe["id"]})).get("data") or []}
        out = []
        for st in stages:
            found = have.get(st["label"].lower())
            if not found:
                found = (await http.request("POST", "/v1/stages", json={"name": st["label"], "pipeline_id": pipe["id"]})).get("data") or {}
            out.append({"id": str(found["id"]), "label": st["label"], "kind": st.get("kind", "active"), "key": st["key"]})
        return {"id": str(pipe["id"]), "name": name, "stages": out}

    async def queued(self, http, config, stage_id, limit=10):
        deals = (await http.request("GET", "/v1/deals", params={"stage_id": int(stage_id), "status": "open", "limit": limit})).get("data") or []
        out = []
        for d in deals:
            pid = d.get("person_id")
            pid = pid.get("value") if isinstance(pid, dict) else pid
            if not pid:
                continue
            person = (await http.request("GET", f"/v1/persons/{int(pid)}")).get("data") or {}
            phones = [x.get("value") for x in person.get("phone") or [] if x.get("value")]
            emails = [x.get("value") for x in person.get("email") or [] if x.get("value")]
            pick = Contact(person.get("name") or "", phones[0], (emails or [""])[0], person.get("org_name") or "", str(pid)) if phones else None
            out.append({"deal_id": str(d["id"]), "external_id": str(pid), "contact": pick})
        return out

    async def move_deal(self, http, config, deal_id, stage_id):
        await http.request("PUT", f"/v1/deals/{int(deal_id)}", json={"stage_id": int(stage_id)})

    async def enqueue(self, http, config, external_id, pipeline, stage_id):
        ids = {st["id"] for st in pipeline.get("stages") or []}
        deals = (await http.request("GET", f"/v1/persons/{int(external_id)}/deals", params={"status": "open"})).get("data") or []
        mine = next((d for d in deals if str(d.get("stage_id")) in ids), None)
        if mine:
            if str(mine.get("stage_id")) != stage_id:
                await self.move_deal(http, config, str(mine["id"]), stage_id)
            return str(mine["id"])
        created = (await http.request("POST", "/v1/deals", json={"title": "BlackSync AI call", "person_id": int(external_id),
                                                               "stage_id": int(stage_id)})).get("data") or {}
        return str(created["id"])

    async def deal_stage(self, http, config, deal_id):
        d = (await http.request("GET", f"/v1/deals/{int(deal_id)}")).get("data") or {}
        return str(d.get("stage_id")) if d.get("stage_id") is not None else None

    async def log_call(self, http, config, external_id, call):
        m, s = divmod(int(call.duration_seconds or 0), 60)
        h, m = divmod(m, 60)
        when = (call.started_at or dt.datetime.now(UTC)).astimezone(UTC)
        await http.request("POST", "/v1/activities", json={
            "subject": f"AI call: {call.outcome_label}", "type": "call", "done": 1, "person_id": int(external_id),
            "due_date": when.strftime("%Y-%m-%d"), "due_time": when.strftime("%H:%M"),
            "duration": f"{h:02d}:{m:02d}", "note": call.note(html=True)})

    async def import_options(self, http, config):
        out = []
        try:
            flt = (await http.request("GET", "/v1/filters", params={"type": "people"})).get("data") or []
            if flt:
                out.append({"key": "filter_id", "label": "Saved filter", "type": "single",
                            "options": [{"value": str(x["id"]), "label": x.get("name") or str(x["id"])} for x in flt]})
        except CrmError:
            pass
        try:
            fields = (await http.request("GET", "/v1/personFields", params={"limit": 200})).get("data") or []
            label = next((x for x in fields if x.get("key") == "label"), None)
            if label and label.get("options"):
                out.append({"key": "label", "label": "Labels", "type": "multi",
                            "options": [{"value": str(o["id"]), "label": o.get("label") or str(o["id"])} for o in label["options"]]})
        except CrmError:
            pass
        try:
            users = (await http.request("GET", "/v1/users")).get("data") or []
            if users:
                out.append({"key": "owner", "label": "Owner", "type": "multi",
                            "options": [{"value": str(u["id"]), "label": u.get("name") or u.get("email", "")} for u in users]})
        except CrmError:
            pass
        return out

    async def list_contacts(self, http, config, limit=500, since=None, filters=None):
        f = filters or {}
        want_label, want_owner = set(f.get("label") or []), set(f.get("owner") or [])
        fid = (f.get("filter_id") or [""])[0] if isinstance(f.get("filter_id"), list) else f.get("filter_id")
        out: list[Contact] = []
        start, pages = 0, 0
        while len(out) < limit and pages < 40:
            params: dict = {"start": start, "limit": 100, "sort": "add_time DESC"}
            if fid:
                params["filter_id"] = fid
            page = await http.request("GET", "/v1/persons", params=params)
            pages += 1
            rows = page.get("data") or []
            stop = False
            for p in rows:
                created = _parse_time(p.get("add_time"))
                if since and created and created <= since:
                    stop = True
                    break
                labels = {str(x) for x in (p.get("label_ids") or ([p["label"]] if p.get("label") else []))}
                if want_label and not want_label & labels:
                    continue
                owner = p.get("owner_id")
                owner = str(owner.get("id") if isinstance(owner, dict) else owner or "")
                if want_owner and owner not in want_owner:
                    continue
                phones = [x.get("value") for x in p.get("phone") or [] if x.get("value")]
                if not phones:
                    continue
                emails = [x.get("value") for x in p.get("email") or [] if x.get("value")]
                org = p.get("org_name") or ((p.get("org_id") or {}).get("name") if isinstance(p.get("org_id"), dict) else "")
                done = p.get("done_activities_count")
                out.append(Contact(p.get("name") or "", phones[0], (emails or [""])[0], org or "", str(p["id"]), created,
                                   contacted=(done > 0) if isinstance(done, int) else None))
            more = ((page.get("additional_data") or {}).get("pagination") or {}).get("more_items_in_collection")
            if stop or not more:
                break
            start += 100
        return out[:limit]


# ── HighLevel (GoHighLevel / LeadConnector) ──────────────────────────────────


class HighLevel(Provider):
    key, name = "highlevel", "GoHighLevel"
    description = "Import contacts by pipeline, stage or tag, fill script variables from any field, give agents the notes, log calls."
    auth_fields = [
        AuthField("api_key", "Private integration token", placeholder="pit-…",
                  help="Sub-account → Settings → Private Integrations. Scopes: contacts read/write, locations read, "
                       "custom fields read, users read, conversations read, conversation messages read, opportunities "
                       "read/write (imports by pipeline and stage, script variables, notes before calls, and Radar)."),
        AuthField("location_id", "Location (sub-account) ID", secret=False, help="Settings → Business Profile → Location ID."),
    ]
    nango_providers = ("highlevel", "highlevel-white-label")
    docs_url = "https://highlevel.stoplight.io/docs/integrations"

    def nango_headers(self):
        return {"Version": "2021-07-28"}

    def native_http(self, secret, config):
        return NativeHttp("https://services.leadconnectorhq.com",
                          headers={"Authorization": f"Bearer {secret}", "Version": "2021-07-28"})

    def _loc(self, config) -> str:
        loc = (config.get("location_id") or "").strip()
        if not loc:
            raise CrmError("Add the HighLevel location ID.")
        return loc

    async def verify(self, http, config):
        loc = await http.request("GET", f"/locations/{self._loc(config)}")
        return ((loc.get("location") or {}).get("name") or "HighLevel location").strip()

    async def find_or_create(self, http, config, c, create):
        loc = self._loc(config)
        if not create:
            res = await http.request("GET", "/contacts/", params={"locationId": loc, "query": c.phone or c.email, "limit": 1})
            rows = res.get("contacts") or []
            return str(rows[0]["id"]) if rows else None
        first, last = split_name(c.name)
        body = {k: v for k, v in {"locationId": loc, "firstName": first, "lastName": last, "phone": c.phone,
                                  "email": c.email, "companyName": c.company, "source": "BlackSync AI"}.items() if v}
        res = await http.request("POST", "/contacts/upsert", json=body)
        return str((res.get("contact") or {})["id"])

    pipeline_noun = "opportunity"

    async def pipelines(self, http, config):
        pipes = (await http.request("GET", "/opportunities/pipelines", params={"locationId": self._loc(config)})).get("pipelines") or []
        return [{"id": p["id"], "name": p.get("name") or "Pipeline",
                 "stages": [{"id": st["id"], "label": st.get("name") or st["id"], "kind": "active"}
                            for st in sorted(p.get("stages") or [], key=lambda st: st.get("position") or 0)]} for p in pipes]

    async def set_stage(self, http, config, external_id, pipeline, stage_id, *, create, forward_only, name=""):
        found = (await http.request("GET", "/opportunities/search", params={
            "location_id": self._loc(config), "contact_id": external_id, "pipeline_id": pipeline["id"]})).get("opportunities") or []
        label = _stage_label(pipeline, stage_id)
        if found:
            opp = found[0]
            if opp.get("status") in ("won", "lost") or not _should_move(pipeline, opp.get("pipelineStageId"), stage_id, forward_only):
                return None
            await http.request("PUT", f"/opportunities/{opp['id']}", json={"pipelineStageId": stage_id})
            return f"Moved to {label}"
        if not create:
            return None
        await http.request("POST", "/opportunities/", json={"pipelineId": pipeline["id"], "locationId": self._loc(config),
                                                            "pipelineStageId": stage_id, "contactId": external_id,
                                                            "name": f"{name or 'Contact'} (BlackSync AI)", "status": "open"})
        return f"Opportunity created in {label}"

    async def log_call(self, http, config, external_id, call):
        await http.request("POST", f"/contacts/{external_id}/notes", json={"body": call.note()})
        tag = {"meeting_booked": "ai-meeting-booked", "interested": "ai-interested", "callback": "ai-callback",
               "not_interested": "ai-not-interested"}.get(call.outcome)
        if tag:
            try:
                await http.request("POST", f"/contacts/{external_id}/tags", json={"tags": [tag]})
            except CrmError:
                pass

    async def import_options(self, http, config):
        out: list[dict] = []
        try:
            pipes = await self.pipelines(http, config)
        except CrmError:
            pipes = []
        opts = [{"value": p["id"], "label": p["name"],
                 "stages": [{"value": st["id"], "label": st["label"], "kind": st.get("kind") or "active"} for st in p["stages"]]}
                for p in pipes if p.get("id")]
        if opts:
            # Pick a pipeline, then any of its stages; no stages = everyone open in the whole pipeline.
            out.append({"key": "pipeline", "label": "Pipeline", "type": "pipeline", "stage_key": "stages", "options": opts})
        try:
            tags = (await http.request("GET", f"/locations/{self._loc(config)}/tags")).get("tags") or []
        except CrmError:
            tags = []
        out.append({"key": "tags", "label": "Tags", "type": "multi", "free": True,
                    "options": [{"value": t["name"], "label": t["name"]} for t in tags if t.get("name")]})
        return out

    async def mark_dnc(self, http, config, external_id):
        await http.request("PUT", f"/contacts/{external_id}", json={"dnd": True})

    # ── Script variables and notes for the agent ({{address}}, custom fields, {{crm_context}}) ──
    can_map_fields = True
    _STANDARD = [
        ("first_name", "First name"), ("last_name", "Last name"), ("full_name", "Full name"), ("email", "Email"),
        ("phone", "Phone"), ("company", "Company"), ("address", "Address (street)"), ("city", "City"),
        ("state", "State"), ("zip", "ZIP"), ("full_address", "Full address"), ("source", "Lead source"),
        ("stage", "Pipeline stage"), ("pipeline", "Pipeline"), ("opportunity_value", "Opportunity value"),
        ("tags", "Tags"), ("assigned_agent", "Assigned user"), ("created", "Date added"),
    ]
    _cache: dict = {}  # (location, what) → (fetched at, rows); custom fields and users rarely change

    async def _cached(self, http, config, what: str, path: str, key: str) -> list[dict]:
        import time

        ck = (self._loc(config), what)
        hit = self._cache.get(ck)
        if hit and time.monotonic() - hit[0] < 600:
            return hit[1]
        try:
            res = await http.request("GET", path, params={"locationId": self._loc(config)} if what in ("users", "pipelines") else None)
        except CrmError:
            return hit[1] if hit else []
        rows = [r for r in (res.get(key) or []) if isinstance(r, dict)]
        self._cache[ck] = (time.monotonic(), rows)
        return rows

    async def _custom_fields(self, http, config) -> list[dict]:
        rows = await self._cached(http, config, "fields", f"/locations/{self._loc(config)}/customFields", "customFields")
        return [r for r in rows if r.get("id") and r.get("name") and (r.get("model") or "contact") == "contact"]

    @staticmethod
    def _slug(label: str) -> str:
        return re.sub(r"[^a-z0-9]+", "_", (label or "").lower()).strip("_")[:48]

    async def field_catalog(self, http, config):
        out = [{"key": k, "label": label} for k, label in self._STANDARD]
        seen = {k for k, _ in self._STANDARD}
        for cf in await self._custom_fields(http, config):
            key = self._slug(cf["name"])
            if key and key not in seen:
                seen.add(key)
                out.append({"key": key, "label": f"{cf['name']} (custom)"})
        return out

    async def _opportunity(self, http, config, external_id) -> tuple[dict | None, dict]:
        """The contact's open opportunity (newest) and stage/pipeline names."""
        try:
            rows = (await http.request("GET", "/opportunities/search", params={
                "location_id": self._loc(config), "contact_id": external_id, "limit": 20})).get("opportunities") or []
        except CrmError:
            return None, {}
        rows = [o for o in rows if isinstance(o, dict)]
        opp = next((o for o in rows if str(o.get("status") or "").lower() == "open"), rows[0] if rows else None)
        if not opp:
            return None, {}
        pipes = await self._cached(http, config, "pipelines", "/opportunities/pipelines", "pipelines")
        pipe = next((p for p in pipes if p.get("id") == opp.get("pipelineId")), None) or {}
        stage = next((st.get("name") or "" for st in pipe.get("stages") or [] if st.get("id") == opp.get("pipelineStageId")), "")
        return opp, {"stage": stage, "pipeline": pipe.get("name") or ""}

    async def person_fields(self, http, config, external_id):
        p = (await http.request("GET", f"/contacts/{external_id}")).get("contact") or {}
        street = p.get("address1") or ""
        full_addr = ", ".join(x for x in (street, p.get("city"), " ".join(y for y in (p.get("state"), p.get("postalCode")) if y)) if x)
        users = {u.get("id"): u.get("name") or " ".join(x for x in (u.get("firstName"), u.get("lastName")) if x)
                 for u in await self._cached(http, config, "users", "/users/", "users")}
        opp, names = await self._opportunity(http, config, external_id)
        value = (opp or {}).get("monetaryValue")
        out = {
            "first_name": p.get("firstName") or "", "last_name": p.get("lastName") or "",
            "full_name": p.get("contactName") or " ".join(x for x in (p.get("firstName"), p.get("lastName")) if x),
            "email": p.get("email") or "", "phone": p.get("phone") or "", "company": p.get("companyName") or "",
            "address": street, "city": p.get("city") or "", "state": p.get("state") or "",
            "zip": p.get("postalCode") or "", "full_address": full_addr, "source": p.get("source") or "",
            "stage": names.get("stage", ""), "pipeline": names.get("pipeline", ""),
            "opportunity_value": f"${value:,.0f}" if isinstance(value, (int, float)) and value else "",
            "tags": ", ".join(t for t in p.get("tags") or [] if isinstance(t, str)),
            "assigned_agent": users.get(p.get("assignedTo")) or "",
            "created": str(p.get("dateAdded") or "")[:10],
        }
        labels = {cf["id"]: self._slug(cf["name"]) for cf in await self._custom_fields(http, config)}
        for cf in p.get("customFields") or []:
            key = labels.get((cf or {}).get("id"))
            v = (cf or {}).get("value") if cf else None
            if key and v not in (None, "", []) and not out.get(key):
                out[key] = ", ".join(map(str, v)) if isinstance(v, list) else str(v)
        return {k: str(v)[:500] for k, v in out.items() if v}

    async def context(self, http, config, external_id):
        """What the agent should know before calling: pipeline stage and the latest notes."""
        bits = []
        opp, names = await self._opportunity(http, config, external_id)
        if names.get("stage"):
            bits.append(f"Pipeline: {names.get('pipeline') or 'pipeline'} › {names['stage']}"
                        + (f" ({opp.get('status')})" if opp and opp.get("status") not in (None, "", "open") else ""))
        try:
            notes = (await http.request("GET", f"/contacts/{external_id}/notes")).get("notes") or []
        except CrmError:
            notes = []
        notes = sorted((n for n in notes if isinstance(n, dict) and (n.get("body") or "").strip()),
                       key=lambda n: str(n.get("dateAdded") or ""), reverse=True)[:5]
        for n in notes:
            body = re.sub(r"<[^>]+>", " ", n["body"])
            body = " ".join(body.split())[:400]
            bits.append(f"Note {str(n.get('dateAdded') or '')[:10]}: {body}")
        return "\n".join(bits)

    async def _stage_contacts(self, http, config, stage_ids: set[str], limit: int) -> list[Contact]:
        """Everyone with an open opportunity in these pipeline stages."""
        loc = self._loc(config)
        try:
            pipes = await self.pipelines(http, config)
        except CrmError:
            pipes = []
        where = {st["id"]: (p["id"], st["label"]) for p in pipes for st in p["stages"] if st["id"] in stage_ids}
        out: list[Contact] = []
        seen: set[str] = set()
        for stage_id, (pipe_id, label) in where.items():
            params: dict = {"location_id": loc, "pipeline_id": pipe_id, "pipeline_stage_id": stage_id,
                            "status": "open", "limit": 100}
            pages = 0
            while len(out) < limit and pages < 40:
                res = await http.request("GET", "/opportunities/search", params=params)
                pages += 1
                rows = [o for o in res.get("opportunities") or [] if isinstance(o, dict)]
                for o in rows:
                    c = o.get("contact") or {}
                    cid = str(o.get("contactId") or c.get("id") or "")
                    if not cid or cid in seen:
                        continue
                    seen.add(cid)
                    phone, tags = c.get("phone"), [t for t in c.get("tags") or [] if isinstance(t, str)]
                    if not phone:  # the opportunity's contact summary can leave the phone out
                        try:
                            full = (await http.request("GET", f"/contacts/{cid}")).get("contact") or {}
                        except CrmError:
                            continue
                        phone, tags = full.get("phone"), [t for t in full.get("tags") or [] if isinstance(t, str)] or tags
                        c = {**c, **{k: v for k, v in full.items() if v}}  # the full record wins
                    if not phone:
                        continue
                    out.append(Contact(c.get("contactName") or c.get("name") or o.get("name") or "", phone,
                                       c.get("email") or "", c.get("companyName") or "", cid,
                                       _parse_time(o.get("createdAt") or c.get("dateAdded")), tags=tags,
                                       dnc=bool(c.get("dnd")) or bool(_DNC_TAGS & {t.lower() for t in tags}),
                                       stage=label))
                meta = res.get("meta") or {}
                if len(rows) < 100 or not (meta.get("startAfterId") or meta.get("nextPage")):
                    break
                params = {**params, "startAfterId": meta.get("startAfterId"), "startAfter": meta.get("startAfter"),
                          "page": meta.get("nextPage") or pages + 1}
        return out

    async def list_contacts(self, http, config, limit=500, since=None, filters=None):
        want_tags = {t.lower() for t in (filters or {}).get("tags") or []}
        stage_ids = {str(x) for x in (filters or {}).get("stages") or []}
        pipe_ids = {str(x) for x in (filters or {}).get("pipeline") or []}
        if pipe_ids and not stage_ids:  # the whole pipeline
            try:
                stage_ids = {st["id"] for p in await self.pipelines(http, config) if p["id"] in pipe_ids for st in p["stages"]}
            except CrmError:
                stage_ids = set()
            if not stage_ids:
                return []
        if stage_ids:
            rows = await self._stage_contacts(http, config, stage_ids, limit)
            rows = [c for c in rows if not (since and c.created_at and c.created_at <= since)
                    and (not want_tags or want_tags & {t.lower() for t in c.tags})]
            return rows[:limit]
        out: list[Contact] = []
        params: dict = {"locationId": self._loc(config), "limit": 100}
        pages = 0
        while len(out) < limit and pages < 40:
            page = await http.request("GET", "/contacts/", params=params)
            pages += 1
            rows = page.get("contacts") or []
            for p in rows:
                created = _parse_time(p.get("dateAdded"))
                if since and created and created <= since:
                    continue
                tags = [t for t in p.get("tags") or [] if isinstance(t, str)]
                if want_tags and not want_tags & {t.lower() for t in tags}:
                    continue
                if not p.get("phone"):
                    continue
                dnd = bool(p.get("dnd")) or str(((p.get("dndSettings") or {}).get("Call") or {}).get("status", "")).lower() == "active"
                name = p.get("contactName") or " ".join(x for x in (p.get("firstName"), p.get("lastName")) if x)
                extra = {k: v for k, v in {"source": p.get("source") or "",
                                            "last_activity_at": _parse_time(p.get("lastActivity"))}.items() if v}
                out.append(Contact(name or "", p["phone"], p.get("email") or "", p.get("companyName") or "", str(p["id"]),
                                   created, tags=tags, dnc=dnd or bool(_DNC_TAGS & {t.lower() for t in tags}),
                                   stage="Customer" if p.get("type") == "customer" else "", extra=extra))
            meta = page.get("meta") or {}
            if len(rows) < 100 or not meta.get("startAfterId"):
                break
            params = {**params, "startAfterId": meta["startAfterId"], "startAfter": meta.get("startAfter")}
        return out[:limit]


    async def contact_history(self, http, config, signals, state: dict) -> None:
        """Radar: calls, texts and emails from HighLevel Conversations, and pipeline stages from Opportunities."""
        if not signals:
            return
        loc = self._loc(config)
        by_id = {s.external_id: s for s in signals}
        warnings = state.setdefault("warnings", [])

        # Pipeline stage per contact (one paged listing for the whole location).
        try:
            names = {st["id"]: st["label"] for p in await self.pipelines(http, config) for st in p["stages"]}
            page, params = 0, {"location_id": loc, "limit": 100}
            while page < 30:
                res = await http.request("GET", "/opportunities/search", params=params)
                page += 1
                rows = res.get("opportunities") or []
                for o in rows:
                    sig = by_id.get(str(o.get("contactId") or (o.get("contact") or {}).get("id") or ""))
                    if sig:
                        _ghl_apply_opportunity(sig, o, names)
                meta = res.get("meta") or {}
                if len(rows) < 100 or not (meta.get("startAfterId") or meta.get("nextPage")):
                    break
                params = {**params, "startAfterId": meta.get("startAfterId"), "startAfter": meta.get("startAfter"),
                          "page": meta.get("nextPage") or page + 1}
        except CrmError as exc:
            warnings.append(f"Couldn't read GoHighLevel opportunities ({exc.status or exc}). "
                            "Reconnect with opportunities read access to see pipeline stages.")

        # Which conversations belong to the scanned contacts (newest first, paged).
        convs: dict[str, list[str]] = {}
        try:
            params, pages, done = {"locationId": loc, "limit": 100, "sort": "desc", "sortBy": "last_message_date"}, 0, False
            while pages < 40 and not done:
                res = await http.request("GET", "/conversations/search", params=params)
                pages += 1
                rows = res.get("conversations") or []
                for c in rows:
                    cid, contact = str(c.get("id") or ""), str(c.get("contactId") or "")
                    if cid and contact in by_id:
                        convs.setdefault(contact, []).append(cid)
                last = rows[-1].get("lastMessageDate") if rows else None
                done = len(rows) < 100 or not last or len(convs) >= len(by_id)
                params = {**params, "startAfterDate": last}
        except CrmError as exc:
            warnings.append(f"Couldn't read GoHighLevel conversations ({exc.status or exc}). Reconnect with "
                            "conversations and conversation messages read access to see who was called or texted.")
            return
        sem = asyncio.Semaphore(8)

        async def one(sig, ids):
            for cid in ids[:3]:
                async with sem:
                    try:
                        res = await http.request("GET", f"/conversations/{cid}/messages", params={"limit": 100})
                    except CrmError:
                        continue
                box = res.get("messages") if isinstance(res, dict) else None
                rows = box.get("messages") if isinstance(box, dict) else box if isinstance(box, list) else []
                _ghl_apply_messages(sig, [m for m in rows or [] if isinstance(m, dict)])

        await asyncio.gather(*(one(by_id[c], ids) for c, ids in convs.items()))
        for sig in signals:
            sig.calls_known = True  # every scanned contact's conversations were looked up: none means no calls
        await self._appointments_and_tasks(http, config, by_id, warnings)

    async def _appointments_and_tasks(self, http, config, by_id: dict, warnings: list) -> None:
        """Radar: no-shows / upcoming appointments from the calendars, overdue follow-ups and callbacks from open
        tasks, interest and consent from tags."""
        import copy

        for sig in by_id.values():
            low = {t.lower() for t in sig.tags}
            sig.interested = sig.interested or bool(low & _GHL_INTERESTED)
            sig.consent = bool(low & _GHL_CONSENT)
        cal_http = copy.copy(http)
        if hasattr(cal_http, "extra_headers"):
            cal_http.extra_headers = {**cal_http.extra_headers, "Version": "2021-04-15"}
        elif hasattr(cal_http, "headers"):
            cal_http.headers = {**cal_http.headers, "Version": "2021-04-15"}
        loc, now = self._loc(config), dt.datetime.now(dt.timezone.utc)
        try:
            cals = (await cal_http.request("GET", "/calendars/", params={"locationId": loc})).get("calendars") or []
            for c in cals[:25]:
                res = await cal_http.request("GET", "/calendars/events", params={
                    "locationId": loc, "calendarId": c.get("id"),
                    "startTime": int((now - dt.timedelta(days=30)).timestamp() * 1000),
                    "endTime": int((now + dt.timedelta(days=60)).timestamp() * 1000)})
                for e in res.get("events") or []:
                    sig = by_id.get(str(e.get("contactId") or ""))
                    start = _parse_time(e.get("startTime"))
                    if not sig or not start:
                        continue
                    status = str(e.get("appointmentStatus") or e.get("appoinmentStatus") or "").lower()
                    if status in ("noshow", "no_show", "cancelled", "canceled") and start <= now:
                        if not sig.missed_appt_at or start > sig.missed_appt_at:
                            sig.missed_appt_at = start
                    elif status not in ("noshow", "no_show", "cancelled", "canceled", "invalid") and start > now:
                        if not sig.next_appt_at or start < sig.next_appt_at:
                            sig.next_appt_at = start
        except CrmError as exc:
            warnings.append(f"Couldn't read GoHighLevel appointments ({exc.status or exc}). Reconnect with calendars "
                            "and calendar events read access to see no-shows.")
        try:
            skip = 0
            for _ in range(20):
                res = await http.request("POST", f"/locations/{loc}/tasks/search",
                                         json={"completed": False, "limit": 100, "skip": skip})
                rows = res.get("tasks") or []
                for t in rows:
                    contact = str(t.get("contactId") or (t.get("contactDetails") or {}).get("id") or "")
                    sig, due = by_id.get(contact), _parse_time(t.get("dueDate"))
                    if not sig or not due or due > now or t.get("completed"):
                        continue
                    title = str(t.get("title") or t.get("body") or "").lower()
                    if "call back" in title or "callback" in title:
                        if not sig.callback_due_at or due < sig.callback_due_at:
                            sig.callback_due_at = due
                    elif not sig.task_overdue_at or due < sig.task_overdue_at:
                        sig.task_overdue_at = due
                if len(rows) < 100:
                    break
                skip += 100
        except CrmError as exc:
            warnings.append(f"Couldn't read GoHighLevel tasks ({exc.status or exc}). Overdue follow-ups aren't shown.")


_GHL_CONNECTED = {"completed", "answered", "in-progress", "connected"}
_GHL_INTERESTED = {"ai-interested", "ai-callback", "interested", "hot lead", "hot-lead", "warm lead"}
_GHL_CONSENT = {"consent", "opt-in", "opted-in", "tcpa-consent", "tcpa consent", "call-consent", "ai-call-consent"}


def _ghl_apply_opportunity(sig, o: dict, names: dict) -> None:
    status = str(o.get("status") or "").lower()
    stage = names.get(o.get("pipelineStageId"), "") or str(o.get("pipelineStageId") or "")
    changed = _parse_time(o.get("lastStageChangeAt") or o.get("lastStatusChangeAt") or o.get("updatedAt"))
    if status == "won":
        won = _parse_time(o.get("lastStatusChangeAt") or o.get("updatedAt"))
        if won and (not sig.won_at or won > sig.won_at):
            sig.won_at = won
        return
    if status in ("lost", "abandoned"):
        if not sig.deal_open:
            sig.status = "Lost"
        return
    if status == "open" and (not sig.deal_updated_at or (changed and changed > sig.deal_updated_at)):
        sig.deal_open, sig.deal_stage, sig.deal_updated_at = True, stage, changed
        if sig.status == "Lost":
            sig.status = ""


def _ghl_apply_messages(sig, rows: list[dict]) -> None:
    """Fold one HighLevel conversation's messages into Radar signals."""
    for m in rows:
        when = _parse_time(m.get("dateAdded") or m.get("dateUpdated"))
        if not when:
            continue
        kind = str(m.get("messageType") or m.get("type") or "").upper()
        if "ACTIVITY" in kind or "NOTE" in kind:
            continue  # pipeline/appointment activity lines and internal notes, not contact with the person
        inbound = str(m.get("direction") or "").lower() == "inbound"
        sig.last_activity_at = max(filter(None, (sig.last_activity_at, when)))
        if "CALL" in kind or kind == "1":
            call = (m.get("meta") or {}).get("call") or {}
            result = str(call.get("status") or m.get("status") or "").lower()
            try:
                seconds = int(float(call.get("duration") or 0))
            except (TypeError, ValueError):
                seconds = 0
            connected = result in _GHL_CONNECTED and seconds >= 20 or seconds >= 45
            if inbound:
                # Calling in counts even when nobody picked up: they were trying to reach you.
                if not sig.last_inbound_at or when > sig.last_inbound_at:
                    sig.last_inbound_at, sig.inbound_kind = when, "Called in" if connected else "Called in (missed)"
            else:
                sig.calls += 1
                if not sig.last_call_at or when > sig.last_call_at:
                    sig.last_call_at = when
                    sig.last_call_result = {"no-answer": "no answer", "voicemail": "voicemail", "busy": "busy",
                                            "failed": "failed", "canceled": "no answer"}.get(result, "" if connected else result)
            if connected:
                sig.connected_calls += 1
                sig.contacted = True
        elif inbound and any(w in kind for w in ("SMS", "EMAIL", "WHATSAPP", "FB", "IG", "GMB", "LIVE_CHAT", "WEBCHAT")):
            if not sig.last_inbound_at or when > sig.last_inbound_at:
                sig.last_inbound_at = when
                sig.inbound_kind = "Emailed" if "EMAIL" in kind else "Texted back" if "SMS" in kind else "Messaged"
            sig.contacted = True

# ── Attio ─────────────────────────────────────────────────────────────────────


class Attio(Provider):
    key, name = "attio", "Attio"
    description = "Create people, add call notes to their record, and import people to call."
    auth_fields = [AuthField("api_key", "API key", help="Attio → Workspace settings → Developers → New access token.")]
    nango_providers = ("attio",)
    docs_url = "https://developers.attio.com"

    def native_http(self, secret, config):
        return NativeHttp("https://api.attio.com", headers={"Authorization": f"Bearer {secret}"})

    async def verify(self, http, config):
        me = await http.request("GET", "/v2/self")
        return me.get("workspace_name") or "Attio workspace"

    async def find_or_create(self, http, config, c, create):
        if c.email:
            res = await http.request("POST", "/v2/objects/people/records/query",
                                     json={"filter": {"email_addresses": c.email}, "limit": 1})
            if res.get("data"):
                return res["data"][0]["id"]["record_id"]
        if c.phone:
            res = await http.request("POST", "/v2/objects/people/records/query",
                                     json={"filter": {"phone_numbers": c.phone}, "limit": 1})
            if res.get("data"):
                return res["data"][0]["id"]["record_id"]
        if not create:
            return None
        first, last = split_name(c.name)
        values: dict = {"name": [{"first_name": first, "last_name": last, "full_name": c.name or c.phone}]}
        if c.phone:
            values["phone_numbers"] = [{"original_phone_number": c.phone}]
        if c.email:
            values["email_addresses"] = [c.email]
        res = await http.request("POST", "/v2/objects/people/records", json={"data": {"values": values}})
        return res["data"]["id"]["record_id"]

    async def log_call(self, http, config, external_id, call):
        await http.request("POST", "/v2/notes", json={"data": {
            "parent_object": "people", "parent_record_id": external_id, "title": f"AI call: {call.outcome_label}",
            "format": "plaintext", "content": call.note()}})

    async def list_contacts(self, http, config, limit=500, since=None, filters=None):
        out: list[Contact] = []
        offset = 0
        while len(out) < limit:
            body: dict = {"limit": 100, "offset": offset, "sorts": [{"attribute": "created_at", "direction": "desc"}]}
            page = await http.request("POST", "/v2/objects/people/records/query", json=body)
            rows = page.get("data") or []
            stop = False
            for r in rows:
                v = r.get("values") or {}
                created = _parse_time(r.get("created_at"))
                if since and created and created <= since:
                    stop = True
                    break
                phones = [x.get("phone_number") or x.get("original_phone_number") for x in v.get("phone_numbers") or []]
                phones = [p for p in phones if p]
                if not phones:
                    continue
                names = v.get("name") or [{}]
                emails = [x.get("email_address") for x in v.get("email_addresses") or [] if x.get("email_address")]
                out.append(Contact(names[0].get("full_name") or "", phones[0], (emails or [""])[0], "",
                                   r["id"]["record_id"], created))
            if stop or len(rows) < 100:
                break
            offset += 100
        return out[:limit]


# ── Salesforce (OAuth via Nango) ──────────────────────────────────────────────


class Salesforce(Provider):
    key, name = "salesforce", "Salesforce"
    description = "Log AI calls as completed tasks on the lead or contact, create leads and import leads to call."
    nango_providers = ("salesforce", "salesforce-sandbox")
    # Self-serve: the customer's admin makes a Connected App with the Client Credentials Flow and pastes these.
    auth_fields = [
        AuthField("domain", "Salesforce domain", secret=False, placeholder="acme.my.salesforce.com",
                  help="Setup → My Domain → Current My Domain URL."),
        AuthField("client_id", "Consumer Key", secret=False, placeholder="3MVG9…",
                  help="Setup → App Manager → New Connected App: enable OAuth (scope 'api') and 'Enable Client "
                       "Credentials Flow', then in Manage → Edit Policies set a Run As user. Copy the Consumer Key "
                       "and Secret from Manage Consumer Details."),
        AuthField("api_key", "Consumer Secret"),
    ]
    docs_url = "https://help.salesforce.com/s/articleView?id=sf.connected_app_client_credentials_setup.htm"
    _v = "/services/data/v60.0"

    def native_http(self, secret, config):
        from app.services.crm.http import SalesforceHttp
        from app.services.crm.salesforce_oauth import org_host

        if not (config.get("client_id") or "").strip():
            raise CrmError("Paste the Consumer Key from your Salesforce Connected App.")
        host = org_host(config.get("domain", ""))
        return SalesforceHttp({"client_id": config["client_id"].strip(), "client_secret": secret},
                              {"instance_url": f"https://{host}"})

    def http(self, secret, config):
        if config.get("sf_native"):  # our own OAuth: secret holds the token pair (JSON)
            import json as _json

            from app.services.crm.http import SalesforceHttp

            return SalesforceHttp(_json.loads(secret or "{}"), config)
        return super().http(secret, config)

    async def verify(self, http, config):
        res = await http.request("GET", f"{self._v}/query", params={"q": "SELECT Name FROM Organization LIMIT 1"})
        rows = res.get("records") or []
        return rows[0].get("Name") if rows else "Salesforce org"

    async def find_or_create(self, http, config, c, create):
        if c.phone:
            q = "FIND {" + _digits(c.phone)[-10:] + "} IN PHONE FIELDS RETURNING Contact(Id), Lead(Id) LIMIT 1"
            res = await http.request("GET", f"{self._v}/search", params={"q": q})
            hits = res.get("searchRecords") or []
            if hits:
                return hits[0]["Id"]
        if c.email:
            safe = c.email.replace("'", "")
            res = await http.request("GET", f"{self._v}/query", params={"q": f"SELECT Id FROM Lead WHERE Email = '{safe}' LIMIT 1"})
            if res.get("records"):
                return res["records"][0]["Id"]
        if not create:
            return None
        first, last = split_name(c.name)
        res = await http.request("POST", f"{self._v}/sobjects/Lead", json={
            "FirstName": first, "LastName": last or c.name or c.phone or "Unknown", "Company": c.company or "Unknown",
            "Phone": c.phone, "Email": c.email or None, "LeadSource": "BlackSync AI"})
        return res["id"]

    async def log_call(self, http, config, external_id, call):
        when = (call.started_at or dt.datetime.now(UTC)).astimezone(UTC)
        await http.request("POST", f"{self._v}/sobjects/Task", json={
            "WhoId": external_id, "Subject": f"AI call: {call.outcome_label}", "Description": call.note()[:32000],
            "Status": "Completed", "TaskSubtype": "Call", "CallType": "Outbound",
            "CallDurationInSeconds": int(call.duration_seconds or 0), "ActivityDate": when.strftime("%Y-%m-%d")})

    async def import_options(self, http, config):
        out = []
        for fld, label in (("Status", "Lead status"), ("LeadSource", "Lead source")):
            try:
                res = await http.request("GET", f"{self._v}/query",
                                         params={"q": f"SELECT {fld} v, COUNT(Id) n FROM Lead WHERE IsConverted = false GROUP BY {fld}"})
                opts = [{"value": r["v"], "label": f"{r['v']} ({r['n']})"} for r in res.get("records") or [] if r.get("v")]
                if opts:
                    out.append({"key": fld, "label": label, "type": "multi", "options": opts})
            except CrmError:
                pass
        return out

    async def mark_dnc(self, http, config, external_id):
        obj = "Lead" if str(external_id).startswith("00Q") else "Contact"
        await http.request("PATCH", f"{self._v}/sobjects/{obj}/{external_id}", json={"DoNotCall": True})

    async def list_contacts(self, http, config, limit=500, since=None, filters=None):
        f = filters or {}

        def quote(v: str) -> str:
            return "'" + str(v).replace("\\", "").replace("'", "\\'") + "'"

        where = ["Phone != null", "IsConverted = false"]
        for fld in ("Status", "LeadSource"):
            if f.get(fld):
                where.append(f"{fld} IN (" + ", ".join(quote(v) for v in f[fld]) + ")")
        if f.get("skip_contacted"):
            where.append("LastActivityDate = null")
        if since:
            where.append(f"CreatedDate > {since.astimezone(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')}")
        q = ("SELECT Id, Name, Phone, Email, Company, CreatedDate, Status, DoNotCall, LastActivityDate FROM Lead WHERE "
             + " AND ".join(where) + f" ORDER BY CreatedDate DESC LIMIT {int(limit)}")
        res = await http.request("GET", f"{self._v}/query", params={"q": q})
        return [Contact(r.get("Name") or "", r["Phone"], r.get("Email") or "", r.get("Company") or "", r["Id"],
                        _parse_time(r.get("CreatedDate")), stage=r.get("Status") or "", dnc=bool(r.get("DoNotCall")),
                        contacted=bool(r.get("LastActivityDate"))) for r in res.get("records") or []]


# ── Zoho CRM (OAuth via Nango) ────────────────────────────────────────────────


class ZohoCrm(Provider):
    key, name = "zoho", "Zoho CRM"
    description = "Log AI calls as notes on the lead, create leads and import leads to call."
    nango_providers = ("zoho-crm",)
    native = False

    async def verify(self, http, config):
        res = await http.request("GET", "/crm/v6/org")
        org = (res.get("org") or [{}])[0]
        return org.get("company_name") or "Zoho CRM"

    async def find_or_create(self, http, config, c, create):
        if c.phone:
            res = await http.request("GET", "/crm/v6/Leads/search", params={"phone": c.phone})
            if res.get("data"):
                return str(res["data"][0]["id"])
        if not create:
            return None
        first, last = split_name(c.name)
        res = await http.request("POST", "/crm/v6/Leads", json={"data": [{
            "First_Name": first, "Last_Name": last or c.name or c.phone, "Phone": c.phone, "Email": c.email or None,
            "Company": c.company or None, "Lead_Source": "BlackSync AI"}]})
        return str(res["data"][0]["details"]["id"])

    async def log_call(self, http, config, external_id, call):
        await http.request("POST", f"/crm/v6/Leads/{external_id}/Notes", json={"data": [{
            "Note_Title": f"AI call: {call.outcome_label}", "Note_Content": call.note()}]})

    async def list_contacts(self, http, config, limit=500, since=None, filters=None):
        res = await http.request("GET", "/crm/v6/Leads", params={
            "fields": "Full_Name,Phone,Mobile,Email,Company,Created_Time", "per_page": min(200, limit),
            "sort_by": "Created_Time", "sort_order": "desc"})
        out = []
        for r in res.get("data") or []:
            created = _parse_time(r.get("Created_Time"))
            phone = r.get("Phone") or r.get("Mobile")
            if not phone or (since and created and created <= since):
                continue
            out.append(Contact(r.get("Full_Name") or "", phone, r.get("Email") or "", r.get("Company") or "", str(r["id"]), created))
        return out


# ── Slack (incoming webhook) ──────────────────────────────────────────────────


class Slack(Provider):
    key, name = "slack", "Slack"
    category = "notify"
    description = "Post a message to a channel when a call finishes — summary, outcome and a link."
    auth_fields = [AuthField("api_key", "Incoming webhook URL", placeholder="https://hooks.slack.com/services/…",
                             help="api.slack.com/apps → your app → Incoming Webhooks → Add New Webhook.")]
    can_import = False
    can_new_leads = False

    def native_http(self, secret, config):
        if not secret.startswith("https://hooks.slack.com/"):
            raise CrmError("Use a Slack incoming webhook URL (https://hooks.slack.com/…).")
        return NativeHttp(secret)

    async def verify(self, http, config):
        await http.request("POST", "", json={"text": "BlackSync is connected. Call results will post here."})
        return "Incoming webhook"

    async def find_or_create(self, http, config, c, create):
        return "slack"

    async def log_call(self, http, config, external_id, call):
        emoji = {"meeting_booked": ":calendar:", "interested": ":fire:", "callback": ":telephone_receiver:"}.get(call.outcome, ":phone:")
        await http.request("POST", "", json={"text": f"{emoji} {call.note()}"})

    async def list_contacts(self, http, config, limit=500, since=None, filters=None):
        return []


# ── HubSpot form (Forms API submission, no CRM access) ───────────────────────


def parse_hubspot_form_link(raw: str) -> tuple[str, str, str]:
    """(portal id, form guid, region) from a share link, an embed snippet or "portalId/formGuid"."""
    import base64
    import uuid as _uuid
    from urllib.parse import urlparse

    raw = (raw or "").strip()
    pair = re.search(r"(\d{3,12})\s*[/,: ]\s*([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", raw, re.I)
    if pair:
        region = "eu1" if "eu1" in raw else "na1"
        return pair.group(1), pair.group(2).lower(), region
    url = urlparse(raw if "://" in raw else "https://" + raw)
    host = (url.hostname or "").lower()
    token = url.path.strip("/").split("/")[0] if url.path else ""
    if not host.endswith("hsforms.com") or len(token) < 23:
        raise CrmError("Paste the form's share link (…hsforms.com/…) or “portalId/formGuid”.")
    try:
        guid = str(_uuid.UUID(bytes=base64.urlsafe_b64decode(token[1:23] + "==")))
    except (ValueError, TypeError) as exc:
        raise CrmError("That form link doesn't look right. Copy the share link from HubSpot again.") from exc
    sub = host.split(".")[0]
    if host.count(".") >= 3 and sub not in ("share", "www"):
        portal = str(int(sub, 36))          # 41dfzc.share-na2.hsforms.com
    elif token[23:]:
        portal = str(int(token[23:], 36))   # share.hsforms.com/1<guid><portal>
    else:
        raise CrmError("Couldn't read the HubSpot account from that link. Paste “portalId/formGuid” instead.")
    return portal, guid, "eu1" if "eu1" in host else ("na2" if "na2" in host else "na1")


_FORM_DEFS: dict[str, tuple[float, dict]] = {}
_IN_PERSON = re.compile(r"in[- ]person|at the (property|house|home)|walk[- ]?through|meet (you )?(there|at)", re.I)


class HubSpotForm(Provider):
    """Submits each qualifying call to a HubSpot form, for accounts that won't share CRM access."""

    key, name = "hubspot_form", "HubSpot form"
    category = "notify"
    description = "Submit each call to a HubSpot form: contact, property, appointment, summary and transcript. No CRM access needed."
    auth_fields = [AuthField("api_key", "Form share link", placeholder="https://…share.hsforms.com/2…",
                             help="HubSpot → Marketing → Forms → your form → Share → copy the link.")]
    can_import = False
    can_new_leads = False

    def native_http(self, secret, config):
        parse_hubspot_form_link(secret)
        http = NativeHttp("")
        http.form_link = secret
        return http

    @staticmethod
    def _ids(http) -> tuple[str, str, str]:
        return parse_hubspot_form_link(getattr(http, "form_link", ""))

    async def definition(self, http) -> dict:
        """{name: {label, type, required, options}} for the form's live fields (cached 10 minutes)."""
        import time

        portal, guid, region = self._ids(http)
        hit = _FORM_DEFS.get(guid)
        if hit and time.monotonic() - hit[0] < 600:
            return hit[1]
        host = "forms.hsforms.com" if region == "na1" else f"forms-{region}.hsforms.com"
        res = await http.request("GET", f"https://{host}/embed/v4/render-definition/{portal}/{guid}")
        fields: dict[str, dict] = {}

        def walk(m):
            if isinstance(m, dict):
                ref = m.get("propertyReference") or ""
                if ref.startswith("0-1/"):
                    fields[ref[4:]] = {"label": m.get("label") or ref[4:], "type": m.get("type"),
                                       "required": bool(m.get("required")),
                                       "options": [o.get("value") for o in m.get("options") or [] if o.get("value")],
                                       "values": m.get("values") or []}
                for v in m.values():
                    walk(v)
            elif isinstance(m, list):
                for v in m:
                    walk(v)

        walk((res or {}).get("form") or {})
        if not fields:
            raise CrmError("HubSpot didn't return that form's fields. Check the link and that the form is published.")
        _FORM_DEFS[guid] = (time.monotonic(), fields)
        return fields

    async def verify(self, http, config):
        portal, _guid, _r = self._ids(http)
        fields = await self.definition(http)
        return f"HubSpot form · account {portal} · {len(fields)} fields"

    async def find_or_create(self, http, config, c, create):
        return "form"

    @staticmethod
    def values(call: CallInfo, fields: dict) -> dict[str, str]:
        """The form's field values for one call. Only fields the form has; dropdowns only with a listed option."""
        c, x = call.contact or {}, call.extracted or {}
        full = (c.get("full_name") or c.get("name") or "").strip()
        first, last = split_name(full)
        if c.get("first_name"):
            first = c["first_name"]
        if c.get("last_name"):
            last = c["last_name"]
        address = c.get("property_address") or x.get("property_address") or x.get("address") or ""
        city = c.get("property_city") or ""
        if address and city and city.lower() not in address.lower():
            address = f"{address}, {city}"
        review = call.response_analysis or {}
        start = call.meeting_start
        talk = " ".join(str(v) for v in (call.meeting_time, call.summary, x.get("meeting_type"), x.get("appointment_type")) if v)
        out = {
            "firstname": first or "Unknown", "lastname": last or "-",
            "email": c.get("email") or "", "phone": normalize_phone(c.get("phone") or call.phone) or "",
            "bsync_phone": normalize_phone(c.get("phone") or call.phone) or call.phone,
            "bsync_property_address": address or "Not provided",
            "bsync_call_result": call.outcome_label,
            "bsync_next_step": (review.get("next_action") or "").replace("_", " ") if review.get("version") == 1 else "",
            "bsync_call_summary": call.summary, "bsync_call_transcript": (call.transcript or "")[:60000],
            "bsync_call_link": call.url,
        }
        if call.outcome == "meeting_booked" or start:
            out["bsync_appointment_type"] = "In-Person" if _IN_PERSON.search(talk) else "Phone Call"
            if start:
                day = dt.datetime(start.year, start.month, start.day, tzinfo=UTC)
                out["bsync_appointment_date__time"] = str(int(day.timestamp() * 1000))
                out["bsync_appointment_time"] = start.strftime("%I:%M %p").lstrip("0") + (f" {start.tzname()}" if start.tzname() else "")
            elif call.meeting_time:
                out["bsync_appointment_time"] = call.meeting_time
            out["bsync_appointment_notes"] = "\n".join(v for v in (call.meeting_time and f"Agreed: {call.meeting_time}",
                                                                   call.meeting_link, call.summary) if v)
        # Dropdowns from the contact's fields when a value matches the form's options exactly.
        guesses = {"lead_type": [c.get("lead_type"), x.get("lead_type")],
                   "lead_source": [c.get("lead_source"), c.get("listing_status"), x.get("lead_source")]}
        for name, vals in guesses.items():
            opts = {o.lower(): o for o in (fields.get(name) or {}).get("options") or []}
            hit = next((opts[str(v).strip().lower()] for v in vals if v and str(v).strip().lower() in opts), None)
            if hit:
                out[name] = hit
        for name, f in fields.items():  # hidden fields keep their fixed value (e.g. lead_source_vendor = BSync)
            if f.get("type") == "hidden" and f.get("values"):
                out[name] = str(f["values"][0])
        return {k: str(v) for k, v in out.items() if k in fields and v not in (None, "")}

    async def log_call(self, http, config, external_id, call):
        if call.outcome == "do_not_call":
            return  # a form submission would add them as a lead
        portal, guid, region = self._ids(http)
        fields = await self.definition(http)
        vals = self.values(call, fields)
        missing = [f["label"] for n, f in fields.items() if f["required"] and n not in vals]
        if missing:
            raise CrmError("Missing required form fields: " + ", ".join(missing))
        api = "api-eu1.hsforms.com" if region == "eu1" else "api.hsforms.com"
        body = {"fields": [{"objectTypeId": "0-1", "name": k, "value": v} for k, v in vals.items()],
                "context": {"pageName": "BlackSync AI call", **({"pageUri": call.url} if call.url else {})}}
        await http.request("POST", f"https://{api}/submissions/v3/integration/submit/{portal}/{guid}", json=body)

    async def list_contacts(self, http, config, limit=500, since=None, filters=None):
        return []


# ── Google Sheets (OAuth via Nango) ───────────────────────────────────────────


class GoogleSheets(Provider):
    key, name = "google_sheets", "Google Sheets"
    category = "sheet"
    description = "Append a row for every call, and import contacts from a sheet (needs a Phone column)."
    nango_providers = ("google-sheet",)
    native = False
    can_new_leads = False
    auth_fields = [AuthField("spreadsheet", "Spreadsheet URL", secret=False,
                             help="Paste the sheet's URL. Call rows go to a tab named “BlackSync calls”.")]

    @staticmethod
    def _sheet_id(config) -> str:
        raw = (config.get("spreadsheet") or "").strip()
        if "/d/" in raw:
            raw = raw.split("/d/", 1)[1].split("/", 1)[0]
        if not raw:
            raise CrmError("Add the spreadsheet URL.")
        return raw

    async def verify(self, http, config):
        res = await http.request("GET", f"/v4/spreadsheets/{self._sheet_id(config)}", params={"fields": "properties.title"})
        return (res.get("properties") or {}).get("title") or "Spreadsheet"

    async def find_or_create(self, http, config, c, create):
        return "sheet"

    async def log_call(self, http, config, external_id, call):
        sid = self._sheet_id(config)
        tab = "BlackSync calls"
        row = [(call.started_at or dt.datetime.now(UTC)).astimezone(UTC).strftime("%Y-%m-%d %H:%M"), call.phone,
               call.outcome_label, int(call.duration_seconds or 0), call.agent_name, call.meeting_time, call.summary, call.url]
        try:
            await http.request("POST", f"/v4/spreadsheets/{sid}/values/'{tab}'!A1:append",
                               params={"valueInputOption": "USER_ENTERED"}, json={"values": [row]})
        except CrmError as exc:
            if exc.status != 400:
                raise
            await http.request("POST", f"/v4/spreadsheets/{sid}:batchUpdate",
                               json={"requests": [{"addSheet": {"properties": {"title": tab}}}]})
            header = ["Time (UTC)", "Phone", "Outcome", "Seconds", "Agent", "Meeting", "Summary", "Link"]
            await http.request("POST", f"/v4/spreadsheets/{sid}/values/'{tab}'!A1:append",
                               params={"valueInputOption": "USER_ENTERED"}, json={"values": [header, row]})

    async def list_contacts(self, http, config, limit=500, since=None, filters=None):
        res = await http.request("GET", f"/v4/spreadsheets/{self._sheet_id(config)}/values/A1:Z{limit + 1}")
        rows = res.get("values") or []
        if not rows:
            return []
        head = [str(h).strip().lower() for h in rows[0]]

        def col(*names):
            return next((i for i, h in enumerate(head) if h in names), None)

        ip, iname, ie, ic = col("phone", "phone number", "mobile", "cell"), col("name", "full name"), col("email"), col("company")
        if ip is None:
            raise CrmError("The sheet needs a Phone column in the first row.")
        out = []
        for i, r in enumerate(rows[1:], start=2):
            get = lambda j: (str(r[j]).strip() if j is not None and j < len(r) else "")  # noqa: E731
            if get(ip):
                out.append(Contact(get(iname), get(ip), get(ie), get(ic), f"row{i}"))
        return out


# ── Real-estate CRMs: BoldTrail / kvCORE, Lofty, Sierra Interactive ───────────


def _digits10(phone: str) -> str:
    d = "".join(ch for ch in phone or "" if ch.isdigit())
    return d[-10:] if len(d) >= 10 else d


class BoldTrail(Provider):
    """kvCORE's public API (BoldTrail is kvCORE's new name). Notes and calls are PUT on singular /contact paths."""

    key, name = "boldtrail", "BoldTrail / kvCORE"
    description = "Log every AI call on the contact with the summary and result, create contacts and import contacts to call."
    auth_fields = [AuthField("api_key", "API token", placeholder="eyJ0eXAi…",
                             help="BoldTrail/kvCORE → Lead Engine → Lead Dropbox → My API Tokens → Generate. Tick Contacts, Calls, Texts and Emails so Radar can read call history.")]
    docs_url = "https://help.insiderealestate.com/en/articles/4263959-boldtrail-api-tokens"
    can_new_leads = False  # no reliable "created since" order in the public API yet

    def native_http(self, secret, config):
        return NativeHttp("https://api.kvcore.com/v2/public", headers={"Authorization": f"Bearer {secret}"})

    async def verify(self, http, config):
        res = await http.request("GET", "/contacts", params={"limit": 1})
        return f"{res.get('total', 0):,} contacts" if isinstance(res, dict) and res.get("total") is not None else "kvCORE account"

    @staticmethod
    def _contact(r: dict) -> Contact | None:
        phone = next((r.get(k) for k in ("cell_phone_1", "cell_phone_2", "home_phone", "work_phone") if r.get(k)), "")
        if not phone:
            return None
        name = r.get("name") or " ".join(x for x in (r.get("first_name"), r.get("last_name")) if x)
        stage = _KV_STATUS.get(_int_or(r.get("status")), "")
        tags = [str(t.get("name") if isinstance(t, dict) else t) for t in (r.get("hashtags") or r.get("tags") or [])
                if t] if isinstance(r.get("hashtags") or r.get("tags"), list) else []

        def latest(*keys):
            return max(filter(None, (_parse_time(r.get(k)) for k in keys)), default=None)

        extra = {
            # Any touch on the record. An old updated date proves nothing has changed since, so it's safe for "quiet".
            "last_activity_at": latest(*_KV_ACTIVITY),
            "last_call_at": latest("last_call", "last_call_date", "last_called", "last_called_at"),
            "won_at": latest("closed_date", "date_closed", "closing_date") if stage == "Closed" else None,
            "source": str(r.get("source") or r.get("lead_source") or r.get("capture_method") or ""),
        }
        return Contact(name or "", str(phone), r.get("email") or "", "", str(r.get("id")),
                       _parse_time(r.get("created_at") or r.get("date_created")), tags=tags,
                       stage=stage, dnc=r.get("phone_on") in (0, False, "0"),
                       contacted=True if stage in _KV_WORKED else False if stage == "New" else None,
                       extra={k: v for k, v in extra.items() if v})

    async def find_or_create(self, http, config, c, create):
        if c.email:
            res = await http.request("GET", "/contacts", params={"filter[email]": c.email, "limit": 1})
            rows = (res or {}).get("data") or []
            if rows:
                return str(rows[0]["id"])
        if not create:
            return None
        first, last = split_name(c.name)
        body = {"first_name": first or c.phone, "last_name": last, "cell_phone_1": _digits10(c.phone),
                "source": "BlackSync AI", "status": 0}
        if c.email:
            body["email"] = c.email
        res = await http.request("POST", "/contact", json=body)
        cid = (res or {}).get("id") or ((res or {}).get("data") or {}).get("id")
        return str(cid) if cid else None

    async def log_call(self, http, config, external_id, call):
        result = 3 if call.connected else 1 if call.outcome == "wrong_number" else 2  # Contacted / Bad number / Not home
        await http.request("PUT", f"/contact/{external_id}/action/call", json={
            "date": (call.started_at or dt.datetime.now(dt.timezone.utc)).isoformat(),
            "direction": "outbound", "result": result, "notes": call.note()})

    async def contact_history(self, http, config, signals, state: dict) -> None:
        """Calls, texts and emails per contact, from whichever kvCORE history paths this account's token can read."""
        if not signals:
            return
        probe, working = {}, []
        sample = signals[0].external_id
        for path in ("/contacts", "/contact/{id}"):  # what the contact record itself carries (field names only)
            try:
                res = await http.request("GET", path.format(id=sample), params={"limit": 1} if path == "/contacts" else None)
                probe[path] = {**_shape(res), "fields": sorted((_rows(res) or [res if isinstance(res, dict) else {}])[0])[:150]}
            except CrmError as exc:
                probe[path] = {"error": exc.status or str(exc)[:60]}
        for path in _KV_HISTORY_PATHS:
            try:
                res = await http.request("GET", path.format(id=sample))
            except CrmError as exc:
                probe[path] = {"error": exc.status or str(exc)[:60]}
                continue
            probe[path] = _shape(res)
            if isinstance(res, (list, dict)) and (_rows(res) or isinstance(res, list) or "data" in (res or {})):
                working.append(path)
        state["probe"] = probe
        rsem = asyncio.Semaphore(5)

        async def record(sig):
            async with rsem:
                try:
                    _kv_apply_record(sig, await http.request("GET", f"/contact/{sig.external_id}"))
                except CrmError:
                    pass

        if "error" not in probe.get("/contact/{id}", {"error": 1}):
            await asyncio.gather(*(record(s) for s in signals))
        calls_path = next((p for p in working if "call" in p or "action" in p or "activit" in p or "timeline" in p), None)
        if not working:
            return
        sem = asyncio.Semaphore(5)

        async def one(sig):
            seen_calls = False
            if calls_path and sig.status not in ("Client", "Closed", "Contract") and sig.contacted is True \
                    and not sig.connected_calls:
                sig.contacted = None  # real call logs replace the stage-based guess
            for path in working:
                async with sem:
                    try:
                        rows = _rows(await http.request("GET", path.format(id=sig.external_id)))
                    except CrmError:
                        continue
                _kv_apply_history(sig, rows, path)
                seen_calls |= path == calls_path
            if seen_calls:
                sig.calls_known = True

        await asyncio.gather(*(one(s) for s in signals))

    async def list_contacts(self, http, config, limit=500, since=None, filters=None):
        out: list[Contact] = []
        page = 1
        while len(out) < limit:
            res = await http.request("GET", "/contacts", params={"page": page, "limit": 100})
            rows = (res or {}).get("data") or []
            for r in rows:
                c = self._contact(r)
                if c and not (since and c.created_at and c.created_at <= since):
                    out.append(c)
            if not rows or page >= int((res or {}).get("last_page") or page):
                break
            page += 1
        return out[:limit]


# kvCORE stages that mean an agent has worked the contact. "New" means nobody has yet.
_KV_WORKED = {"Client", "Closed", "Sphere", "Active", "Contract", "Prospect"}
_KV_ACTIVITY = ("last_activity", "last_activity_date", "last_activity_at", "last_contacted", "last_contacted_date",
                "last_contact_date", "last_touched", "last_touch_date", "last_visit", "last_visit_date", "last_login",
                "updated_at", "date_updated", "modified_at", "date_modified")


def _int_or(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return v


# kvCORE's history endpoints aren't publicly documented: try the likely paths once per scan and use what answers.
_KV_HISTORY_PATHS = ("/contact/{id}/calls", "/contact/{id}/action/call", "/contact/{id}/actions",
                     "/contact/{id}/activities", "/contact/{id}/timeline", "/contact/{id}/history",
                     "/contact/{id}/notes", "/contact/{id}/texts", "/contact/{id}/emails")
_KV_CONNECTED = {"3", "contacted", "connected", "answered", "completed", "talked", "spoke"}
_KV_SHAPE_KEYS = ("type", "action", "action_type", "activity_type", "kind", "direction", "result", "outcome",
                  "status", "disposition", "call_result")


def _rows(res) -> list[dict]:
    if isinstance(res, list):
        return [r for r in res if isinstance(r, dict)]
    if isinstance(res, dict):
        for k in ("data", "results", "items", "calls", "actions", "activities", "notes", "timeline"):
            v = res.get(k)
            if isinstance(v, list):
                return [r for r in v if isinstance(r, dict)]
            if isinstance(v, dict):
                inner = _rows(v)
                if inner:
                    return inner
    return []


def _shape(res) -> dict:
    """Field names and enum-like values of a response, never contact details: enough to map an unknown API."""
    rows = _rows(res)
    first = rows[0] if rows else {}
    return {"top": sorted(res)[:30] if isinstance(res, dict) else type(res).__name__, "rows": len(rows),
            "fields": sorted(first)[:60],
            "enums": {k: sorted({str(r.get(k))[:30] for r in rows if r.get(k) is not None})[:12]
                      for k in _KV_SHAPE_KEYS if any(k in r for r in rows)}}


def _kv_apply_record(sig, rec: dict) -> None:
    """What one full kvCORE contact record says: last call, last website visit, last closing, rating."""
    if not isinstance(rec, dict):
        return
    rec = rec.get("data") if isinstance(rec.get("data"), dict) else rec
    last_call, visit = _parse_time(rec.get("last_call")), _parse_time(rec.get("last_visit"))
    closed = _parse_time(rec.get("last_closing_date"))
    sig.calls_known = True  # kvCORE stamps last_call on every logged call: empty means none logged
    if last_call:
        sig.calls = max(sig.calls, 1)
        sig.last_call_at = max(filter(None, (sig.last_call_at, last_call)))
        if sig.status in ("New", "Prospect", ""):
            # Called, but the contact never moved past a lead stage: treat it as an attempt, not a conversation.
            sig.contacted = None
            sig.last_call_result = sig.last_call_result or "no conversation logged"
        else:
            sig.connected_calls = max(sig.connected_calls, 1)  # an agent called and moved them on
            sig.contacted = True
    elif sig.status not in ("Client", "Closed", "Contract"):
        sig.contacted = None  # no call logged: the stage alone doesn't prove anyone called
    if visit:
        sig.last_activity_at = max(filter(None, (sig.last_activity_at, visit)))
        if not sig.last_inbound_at or visit > sig.last_inbound_at:
            sig.last_inbound_at, sig.inbound_kind = visit, "Visited your website"
    if closed:
        sig.won_at = closed
    if rec.get("rating"):
        sig.extra["rating"] = rec.get("rating")
        sig.tags = [*sig.tags, f"rating {rec.get('rating')}"][:20]
    if rec.get("deal_type"):
        sig.tags = [*sig.tags, str(rec.get("deal_type"))][:20]
    if rec.get("phone_on") in (0, False, "0"):
        sig.dnc = True


def _kv_apply_history(sig, rows: list[dict], path: str) -> None:
    """Fold one contact's kvCORE history rows into Radar signals."""
    for r in rows:
        when = next((t for t in (_parse_time(r.get(k)) for k in (
            "date", "created_at", "date_created", "timestamp", "time", "created", "action_date", "updated_at")) if t), None)
        if not when:
            continue
        kind = " ".join(str(r.get(k) or "") for k in ("type", "action", "action_type", "activity_type", "kind")).lower()
        kind = kind or path.rsplit("/", 1)[-1]
        direction = str(r.get("direction") or "").lower()
        result = str(next((r.get(k) for k in ("result", "outcome", "disposition", "call_result", "status")
                           if r.get(k) is not None), "")).lower()
        inbound = direction.startswith("in") or "inbound" in kind or "received" in kind or "incoming" in kind
        sig.last_activity_at = max(filter(None, (sig.last_activity_at, when)))
        if "call" in kind:
            try:
                long_call = int(float(r.get("duration") or 0)) > 30
            except (TypeError, ValueError):
                long_call = False
            connected = result in _KV_CONNECTED or long_call
            if inbound:
                if connected and (not sig.last_inbound_at or when > sig.last_inbound_at):
                    sig.last_inbound_at, sig.inbound_kind = when, "Called in"
            else:
                sig.calls += 1
                if not sig.last_call_at or when > sig.last_call_at:
                    sig.last_call_at = when
                    sig.last_call_result = {"1": "bad number", "2": "not home", "3": "contacted"}.get(result, result)
            if connected:
                sig.connected_calls += 1
                sig.contacted = True
        elif inbound and any(w in kind for w in ("text", "sms", "email")):
            if not sig.last_inbound_at or when > sig.last_inbound_at:
                sig.last_inbound_at, sig.inbound_kind = when, "Texted back" if ("text" in kind or "sms" in kind) else "Emailed"
            sig.contacted = True


_KV_STATUS = {0: "New", 1: "Client", 2: "Closed", 3: "Sphere", 4: "Active", 5: "Contract", 6: "Archived", 7: "Prospect"}


_LOFTY_OUTCOME = {"voicemail": "VoiceMessage", "no_answer": "NoAnswer", "failed": "BadNumber",
                  "disconnected": "BadNumber", "wrong_number": "BadNumber", "do_not_call": "DNCContact"}


class Lofty(Provider):
    key, name = "lofty", "Lofty"
    description = "Log every AI call on the lead with the summary and result, create leads, import leads and auto-call new ones."
    auth_fields = [AuthField("api_key", "API key", help="Lofty → Settings → Integrations → API → generate a key.")]
    docs_url = "https://developer.lofty.com"

    pipeline_noun = "stage"  # Lofty lead pipeline stages (person stages), set via PUT /v1.0/leads/{id} "stage"

    async def pipelines(self, http, config):
        """The team's lead pipelines and their stages; falls back to distinct stage names seen on
        recent leads when the pipelines endpoint is out of the key's scope."""
        out: list[dict] = []
        try:
            page = await http.request("GET", "/v1.0/teamFeatures/lead-pipelines", params={"currPage": 0, "pageSize": 100})
            for pipe in page.get("pipelines") or []:
                stages = [{"id": str(st.get("id") or st.get("name")), "label": st.get("name") or st.get("stageName") or str(st),
                           "kind": "active"} for st in (pipe.get("stages") or pipe.get("stageList") or []) if st]
                out.append({"id": str(pipe.get("id")), "name": pipe.get("name") or "Pipeline", "stages": stages})
        except CrmError:
            pass
        if not any(p["stages"] for p in out):
            try:
                res = await http.request("GET", "/v1.0/leads", params={"offset": 0, "limit": 100, "sort": "CreateTime", "desc": "true"})
                names = sorted({str(r["stage"]) for r in (res or {}).get("leads") or [] if r.get("stage")})
                if names:
                    out = [{"id": "lofty-stages", "name": "Lead stages",
                            "stages": [{"id": n, "label": n, "kind": "active"} for n in names]}]
            except CrmError:
                pass
        return out

    async def set_stage(self, http, config, external_id, pipeline, stage_id, *, create, forward_only, name=""):
        """Move a Lofty lead to a pipeline stage by name: PUT /v1.0/leads/{leadId} {"stage": name}."""
        stage_label = _stage_label(pipeline, stage_id) if pipeline else stage_id
        if not external_id.isdigit():
            raise CrmError("Choose a valid numeric lead ID from Lofty.")
        res = await http.request("PUT", f"/v1.0/leads/{int(external_id)}", json={"stage": stage_label[:20]})
        if (res or {}).get("leadId") is None and (res or {}).get("code") not in (None, 0):
            raise CrmError(f"Lofty rejected the stage change: {res.get('message') or res}")
        return f"Moved to {stage_label}"

    async def mark_dnc(self, http, config, external_id):
        if not external_id.isdigit():
            raise CrmError("Choose a valid numeric lead ID from Lofty.")
        await http.request("PUT", f"/v1.0/leads/{int(external_id)}", json={"cannotCall": True})

    def native_http(self, secret, config):
        return NativeHttp("https://api.lofty.com", headers={"Authorization": f"token {secret}"})

    async def verify(self, http, config):
        me = await http.request("GET", "/v1.0/me")
        me = (me or {}).get("data", me) or {}
        return " ".join(x for x in (me.get("firstName"), me.get("lastName")) if x) or me.get("email") or "Lofty account"

    @staticmethod
    def _contact(r: dict) -> Contact | None:
        phones = [p for p in r.get("phones") or [] if p]
        if not phones:
            return None
        emails = [e for e in r.get("emails") or [] if e]
        name = " ".join(x for x in (r.get("firstName"), r.get("lastName")) if x)
        tags = [t.get("tagName", "") for t in r.get("tags") or [] if isinstance(t, dict)]
        return Contact(name, str(phones[0]), emails[0] if emails else "", "", str(r.get("leadId")),
                       _parse_time(r.get("createTime")), tags=[t for t in tags if t], stage=r.get("stage") or "",
                       dnc=bool(r.get("cannotCall")))

    async def _find(self, http, **params) -> str | None:
        res = await http.request("GET", "/v1.0/leads", params={**params, "limit": 1, "preciseSearchFlag": "true"})
        leads = (res or {}).get("leads") or []
        return str(leads[0]["leadId"]) if leads else None

    async def find_or_create(self, http, config, c, create):
        found = (c.email and await self._find(http, email=c.email)) or (c.phone and await self._find(http, phone=_digits10(c.phone)))
        if found or not create:
            return found or None
        first, last = split_name(c.name)
        body = {"firstName": first or c.phone, "lastName": last, "phones": [_digits10(c.phone)] if c.phone else [],
                "emails": [c.email] if c.email else [], "source": "BlackSync AI"}
        res = await http.request("POST", "/v1.0/leads", json=body)
        lid = (res or {}).get("leadId") or ((res or {}).get("data") or {}).get("leadId")
        return str(lid) if lid else None

    async def log_call(self, http, config, external_id, call):
        await http.request("POST", "/v1.0/logType", json={
            "leadId": int(external_id), "logType": "logCall", "content": call.note()[:5000],
            "leadPhoneNumber": _digits10(call.phone) or call.phone,
            "callingOutcome": "Talked" if call.connected else _LOFTY_OUTCOME.get(call.outcome or "", "NoAnswer"),
            "outboundOrInbound": "inbound" if call.direction == "inbound" else "outbound", "isPin": False})

    async def list_contacts(self, http, config, limit=500, since=None, filters=None):
        out: list[Contact] = []
        offset = 0
        while len(out) < limit:
            res = await http.request("GET", "/v1.0/leads", params={"offset": offset, "limit": 100,
                                                                    "sort": "CreateTime", "desc": "true"})
            rows = (res or {}).get("leads") or []
            stop = False
            for r in rows:
                c = self._contact(r)
                created = _parse_time(r.get("createTime"))
                if since and created and created <= since:
                    stop = True
                    break
                if c:
                    out.append(c)
            if stop or len(rows) < 100:
                break
            offset += 100
        return out[:limit]

    can_map_fields = True

    can_scan = True
    # Lofty's GET /v1.0/leads sorts by CreateTime on every key's scope (LastActivity can be rejected, 20024).
    # Per lead, GET /v2.0/leads/{id}/activities is the one timeline with calls, texts and emails, each with
    # direction (and the call outcome): it gives call history and inbound signals in a single request.
    # (lead sort, desc?, how many leads per batch)
    _DEPTHS = {"quick": ("CreateTime", "true", 100), "recent": ("CreateTime", "true", 300),
               "old": ("CreateTime", "false", 150)}
    _TALKED = {"talked", "connected", "answered", "spoke", "contacted"}

    @staticmethod
    def _lead_signals(r: dict, c: Contact):
        from app.services.crm.radar import Signals

        return Signals(
            external_id=c.external_id, name=c.name, phone=c.phone, email=c.email,
            created_at=c.created_at, last_activity_at=_parse_time(r.get("lastUpdateTime") or r.get("updateTime")),
            deal_stage=c.stage, status=c.stage, source=r.get("source") or "",
            deal_open=not c.dnc and (c.stage or "").lower() not in ("trash", "closed", "dead", "lost"),
            # Lofty's list gives no stage-entry timestamp, so "stuck" is never fabricated from lastUpdateTime.
            tags=c.tags, dnc=c.dnc, extra={"phones": [str(p) for p in r.get("phones") or [] if p]})

    async def _activities(self, http, lead_id: str) -> list[dict]:
        page = await http.request("GET", f"/v2.0/leads/{int(lead_id)}/activities")
        return (page or {}).get("activities") or [] if isinstance(page, dict) else []

    def _apply_activities(self, s, acts: list[dict]) -> None:
        def kind(a):  # timeline items name their type differently (logged calls, dialer calls, texts, emails)
            return " ".join(str(a.get(k) or "") for k in ("communicationType", "channel", "type", "activityType",
                                                          "logType")).lower()

        calls = [a for a in acts if "call" in kind(a)]
        outbound = [a for a in calls if str(a.get("direction") or a.get("outboundOrInbound") or "outbound")
                    .lower().startswith("out")]
        connected = [a for a in outbound if str(a.get("callingOutcome") or "").lower() in self._TALKED]
        last = max(outbound, key=lambda a: str(a.get("activityTime") or "")) if outbound else None
        s.calls, s.connected_calls, s.calls_known = len(outbound), len(connected), True
        s.last_call_at = _parse_time(last.get("activityTime")) if last else None
        s.last_call_result = str(last.get("callingOutcome") or "") if last else ""
        for a in acts:  # the lead reached out: an inbound call, text or email reply
            if not str(a.get("direction") or "").lower().startswith("in"):
                continue
            when = _parse_time(a.get("activityTime"))
            if when and (not s.last_inbound_at or when > s.last_inbound_at):
                kind = str(a.get("communicationType") or a.get("channel") or "Reached out").lower()
                s.last_inbound_at = when
                s.inbound_kind = "Called you" if "call" in kind else "Texted you" if ("text" in kind or "sms" in kind) \
                    else "Emailed you" if "email" in kind else "Reached out"
        if acts and not s.last_activity_at:
            s.last_activity_at = max((_parse_time(a.get("activityTime")) for a in acts if a.get("activityTime")),
                                     default=None, key=lambda d: d or dt.datetime.min.replace(tzinfo=UTC))

    async def scan_signals(self, http, config, limit=1000, quick=False, depth="", cursor=None, state=None):
        import asyncio

        # quick: the newest leads; recent: a larger newest-first batch; old: oldest first to dig up old leads.
        # Batches continue where the last one stopped (cursor -> state["next"]).
        depth = depth or ("quick" if quick else "recent")
        sort, desc, batch = self._DEPTHS.get(depth, self._DEPTHS["recent"])
        batch = min(batch, limit)
        offset = cursor[0] if cursor else 0
        out = []
        while len(out) < batch:
            params = {"offset": offset, "limit": 100, "sort": sort, "desc": desc}
            res = await http.request("GET", "/v1.0/leads", params=params)
            # Lofty can answer 200 with an error body and no "leads" key — that's a failure, not an empty CRM.
            if isinstance(res, dict) and "leads" not in res and (res.get("code") not in (None, 0) or res.get("error") or res.get("message")):
                raise CrmError(f"Lofty rejected the lead list: {res.get('message') or res.get('error') or res}")
            rows = (res or {}).get("leads") or []
            for r in rows:
                c = self._contact(r)
                if c:
                    out.append(self._lead_signals(r, c))
            offset += len(rows)
            if len(rows) < 100:
                offset = None
                break
        if state is not None:
            state["next"] = [offset, {}] if offset is not None else None
        out = out[:batch]
        gate = asyncio.Semaphore(8)  # a few leads at a time: fast, without tripping Lofty's rate limit

        async def history(s):
            if not s.external_id.isdigit():
                return
            async with gate:
                try:
                    self._apply_activities(s, await self._activities(http, s.external_id))
                except CrmError:
                    s.calls_known = False  # this lead's timeline isn't visible to the key: judge it on the rest
        await asyncio.gather(*(history(s) for s in out))
        return out

    # ── Radar "open a list": ponds, sources and pipeline stages ──
    can_segment = True

    async def segment_options(self, http, config) -> dict:
        ponds, sources, stages = [], [], []
        try:
            for pond in await http.request("GET", "/v1.0/team-features/lead-ponds") or []:
                if pond.get("id") is not None and pond.get("pondName"):
                    ponds.append({"value": str(pond["id"]), "label": pond["pondName"]})
        except CrmError:
            pass
        stage_names: set[str] = set()
        try:
            pipes = (await http.request("GET", "/v1.0/teamFeatures/lead-pipelines",
                                        params={"currPage": 0, "pageSize": 100})).get("pipelines") or []
            for pipe in pipes:
                for st in pipe.get("stages") or pipe.get("stageList") or []:
                    name = st.get("name") or st.get("stageName") if isinstance(st, dict) else str(st)
                    if name:
                        stage_names.add(str(name))
        except CrmError:
            pass
        # distinct lead sources and stages seen on recent leads (the list endpoint supports both filters;
        # this also covers stages when the pipelines endpoint is out of the key's scope)
        try:
            res = await http.request("GET", "/v1.0/leads", params={"offset": 0, "limit": 100, "sort": "CreateTime", "desc": "true"})
            seen = set()
            for r in (res or {}).get("leads") or []:
                if r.get("source") and r["source"] not in seen:
                    seen.add(r["source"])
                    sources.append({"value": r["source"], "label": r["source"]})
                if r.get("stage"):
                    stage_names.add(str(r["stage"]))
        except CrmError:
            pass
        stages = [{"value": n, "label": n} for n in sorted(stage_names)]
        return {"pond": ponds, "source": sources, "stage": stages, "deal": []}

    async def segment_signals(self, http, config, kind: str, value: str, cap: int = 20000):
        from app.services.crm.radar import Signals

        params: dict = {"offset": 0, "limit": min(cap, 100), "sort": "CreateTime", "desc": "true"}
        if kind == "pond":
            params["pondId"] = value
        elif kind == "source":
            params["source"] = value
        elif kind == "stage":
            params["stage"] = value
        else:
            raise CrmError("Lofty lists support pond, source and stage.")
        out: list[Signals] = []
        offset = 0
        while len(out) < cap:
            params["offset"] = offset
            res = await http.request("GET", "/v1.0/leads", params=params)
            rows = (res or {}).get("leads") or []
            for r in rows:
                c = self._contact(r)
                if not c:
                    continue
                if kind == "stage" and (r.get("stage") or "") != value:
                    continue  # the filter may not be applied — check it here too
                if kind == "source" and (r.get("source") or "") != value:
                    continue
                out.append(Signals(
                    external_id=c.external_id, name=c.name, phone=c.phone, email=c.email,
                    created_at=c.created_at, last_activity_at=_parse_time(r.get("lastUpdateTime") or r.get("updateTime")),
                    deal_stage=c.stage, status=c.stage, source=r.get("source") or "",
                    pond=str(r.get("pondId") or ""), tags=c.tags, dnc=c.dnc, calls_known=False))
            if len(rows) < 100 or len(out) >= cap:
                break
            offset += 100
        return out[:cap]

    async def field_catalog(self, http, config):
        return [{"key": k, "label": label} for k, label in (
            ("first_name", "First name"), ("last_name", "Last name"), ("full_name", "Full name"), ("email", "Email"),
            ("address", "Address (street)"), ("city", "City"), ("state", "State"), ("zip", "ZIP"),
            ("full_address", "Full address"), ("price", "Price range"), ("source", "Lead source"),
            ("stage", "Stage"), ("assigned_agent", "Assigned agent"), ("tags", "Tags"))]

    async def person_fields(self, http, config, external_id):
        res = await http.request("GET", f"/v1.0/leads/{int(external_id)}", params={"withTrash": "false"})
        p = (res or {}).get("lead") or (res or {}).get("data") or res or {}
        prop = next(iter(p.get("leadPropertyList") or []), {}) or {}
        inq = p.get("leadInquiry") or {}
        lo, hi = inq.get("priceMin"), inq.get("priceMax")
        price = (f"${int(lo):,}–${int(hi):,}" if lo and hi else f"${int(lo or hi):,}" if (lo or hi) else "")
        out = {
            "first_name": p.get("firstName") or "", "last_name": p.get("lastName") or "",
            "full_name": " ".join(x for x in (p.get("firstName"), p.get("lastName")) if x),
            "email": next(iter(p.get("emails") or []), ""), "phone": next(iter(p.get("phones") or []), ""),
            "address": prop.get("streetAddress") or "", "city": prop.get("city") or "", "state": prop.get("state") or "",
            "zip": prop.get("zipCode") or "",
            "full_address": ", ".join(x for x in (prop.get("streetAddress"), prop.get("city"),
                                                  " ".join(y for y in (prop.get("state"), prop.get("zipCode")) if y)) if x),
            "price": price, "source": p.get("source") or p.get("leadSource") or "", "stage": p.get("stage") or "",
            "assigned_agent": p.get("assignedUser") if isinstance(p.get("assignedUser"), str) else "",
            "tags": ", ".join(t.get("tagName", "") for t in p.get("tags") or [] if isinstance(t, dict))[:300],
        }
        for a in p.get("customAttributes") or []:
            if a.get("attributeName") and a.get("value") not in (None, ""):
                out[FollowUpBoss._slug(a["attributeName"])] = str(a["value"])
        return {k: str(v)[:500] for k, v in out.items() if v not in (None, "")}


class SierraInteractive(Provider):
    key, name = "sierra", "Sierra Interactive"
    description = "Add a note with every AI call's summary and result to the lead, import leads and auto-call new ones."
    auth_fields = [AuthField("api_key", "API key",
                             help="Sierra → gear icon → Integrations → Sierra Interactive → copy the API key (admin access).")]
    docs_url = "https://api.sierrainteractivedev.com"

    def native_http(self, secret, config):
        return NativeHttp("https://api.sierrainteractivedev.com",
                          headers={"Sierra-ApiKey": secret, "Sierra-OriginatingSystemName": "BlackSync AI"})

    @staticmethod
    async def _call(http, method: str, path: str, **kw) -> Any:
        res = await http.request(method, path, **kw)
        if isinstance(res, dict) and res.get("success") is False:
            raise CrmError(res.get("errorMessage") or "The CRM refused the request.")
        return (res or {}).get("data") if isinstance(res, dict) else res

    async def verify(self, http, config):
        data = await self._call(http, "GET", "/users", params={"pageSize": 1})
        recs = (data or {}).get("records") or []
        return (recs[0].get("siteName") if recs else "") or "Sierra account"

    @staticmethod
    def _contact(r: dict) -> Contact | None:
        if not r.get("phone"):
            return None
        name = " ".join(x for x in (r.get("firstName"), r.get("lastName")) if x)
        tags = r.get("tags") or []
        return Contact(name, str(r["phone"]), r.get("email") or "", "", str(r.get("id")), _parse_time(r.get("creationDate")),
                       tags=[t if isinstance(t, str) else t.get("name", "") for t in tags], stage=r.get("leadStatus") or "",
                       dnc=str(r.get("phoneStatus") or "").lower() in ("invalid", "donotcall", "do not call"))

    async def find_or_create(self, http, config, c, create):
        for params in ({"email": c.email} if c.email else None, {"phone": _digits10(c.phone)} if c.phone else None):
            if not params:
                continue
            data = await self._call(http, "GET", "/leads/find", params={**params, "pageSize": 1})
            leads = (data or {}).get("leads") or []
            if leads:
                return str(leads[0]["id"])
        if not create or not c.email:
            return None  # Sierra can't create a lead without an email address
        import secrets

        first, last = split_name(c.name)
        data = await self._call(http, "POST", "/leads", json={
            "email": c.email, "password": secrets.token_urlsafe(12), "firstName": first or c.phone, "lastName": last,
            "phone": _digits10(c.phone), "source": "BlackSync AI", "sendRegistrationEmail": False})
        lid = (data or {}).get("leadId") or (data or {}).get("id")
        return str(lid) if lid else None

    async def log_call(self, http, config, external_id, call):
        # No call-log endpoint in Sierra's API: the call goes on the lead as a note (without pinging the agent).
        await self._call(http, "POST", f"/leads/{external_id}/note",
                         json={"message": f"AI call: {call.outcome_label}\n\n{call.note()}", "shouldNotify": False})

    async def list_contacts(self, http, config, limit=500, since=None, filters=None):
        out: list[Contact] = []
        page = 1
        while len(out) < limit:
            params = {"pageNumber": page, "pageSize": 100, "sortColumn": "RegisteredDate", "sortOrder": "desc",
                      "includeTags": "true"}
            if since:
                params["leadCreationDateFrom"] = since.strftime("%m/%d/%Y")
            data = await self._call(http, "GET", "/leads/find", params=params)
            rows = (data or {}).get("leads") or []
            stop = False
            for r in rows:
                created = _parse_time(r.get("creationDate"))
                if since and created and created <= since:
                    stop = True
                    break
                c = self._contact(r)
                if c:
                    out.append(c)
            if stop or page >= int((data or {}).get("totalPages") or page):
                break
            page += 1
        return out[:limit]

    can_map_fields = True

    async def field_catalog(self, http, config):
        return [{"key": k, "label": label} for k, label in (
            ("first_name", "First name"), ("last_name", "Last name"), ("full_name", "Full name"), ("email", "Email"),
            ("address", "Address (street)"), ("city", "City"), ("state", "State"), ("zip", "ZIP"),
            ("full_address", "Full address"), ("price", "Price range"), ("source", "Lead source"),
            ("stage", "Status"), ("assigned_agent", "Assigned agent"), ("tags", "Tags"))]

    async def person_fields(self, http, config, external_id):
        p = await self._call(http, "GET", f"/leads/get/{external_id}", params={"includeTags": "true"}) or {}
        sp = p.get("searchPreference") or {}
        lo, hi = sp.get("minPrice"), sp.get("maxPrice")
        price = (f"${int(lo):,}–${int(hi):,}" if lo and hi else f"${int(lo or hi):,}" if (lo or hi) else "")
        agent = p.get("assignedTo") or {}
        out = {
            "first_name": p.get("firstName") or "", "last_name": p.get("lastName") or "",
            "full_name": " ".join(x for x in (p.get("firstName"), p.get("lastName")) if x),
            "email": p.get("email") or "", "phone": p.get("phone") or "",
            "address": p.get("streetAddress") or "", "city": p.get("city") or "", "state": p.get("state") or "",
            "zip": p.get("zip") or "",
            "full_address": ", ".join(x for x in (p.get("streetAddress"), p.get("city"),
                                                  " ".join(y for y in (p.get("state"), p.get("zip")) if y)) if x),
            "price": price, "source": p.get("source") or "", "stage": p.get("leadStatus") or "",
            "assigned_agent": " ".join(x for x in (agent.get("agentUserFirstName"), agent.get("agentUserLastName")) if x),
            "tags": ", ".join(t if isinstance(t, str) else t.get("name", "") for t in p.get("tags") or [])[:300],
        }
        return {k: str(v)[:500] for k, v in out.items() if v not in (None, "")}


class OracleSales(Provider):
    key, name = "oracle_sales", "Oracle Sales / Fusion"
    description = "Connect Oracle Sales contacts, import people to call, and save call notes on their records."
    can_new_leads = False
    docs_url = "https://docs.oracle.com/en/cloud/saas/sales/faaps/api-contacts.html"
    auth_fields = [
        AuthField("api_key", "API user password", help="Password for your Fusion REST API user; stored encrypted."),
        AuthField("username", "API username", secret=False),
        AuthField("instance_url", "Fusion instance URL", secret=False, placeholder="https://your-instance.fa.us2.oraclecloud.com"),
    ]
    root = "/crmRestApi/resources/11.13.18.05/contacts"

    def native_http(self, secret, config):
        from urllib.parse import urlsplit
        try:
            u = urlsplit(config.get("instance_url", ""))
            port = u.port
        except ValueError:
            raise CrmError("Enter a valid Oracle Fusion instance URL.") from None
        if (u.scheme != "https" or not u.hostname or not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)*\.oraclecloud\.com", u.hostname)
                or u.username or u.password or port or u.query or u.fragment or u.path not in ("", "/")):
            raise CrmError("Enter your HTTPS Oracle Fusion instance URL, ending in .oraclecloud.com, without a path or port.")
        user = config.get("username", "").strip()
        if not user or ":" in user or any(c in user for c in "\r\n"):
            raise CrmError("Enter a valid Fusion API username.")
        return NativeHttp(f"https://{u.hostname}", basic=(user, secret))

    @staticmethod
    def _contact(r):
        phone = r.get("RawPhoneNumber") or ""
        if not phone:
            phone = "".join(str(r.get(k) or "") for k in ("PhoneCountryCode", "PhoneAreaCode", "PhoneNumber"))
        if not phone or not r.get("PartyNumber"):
            return None
        dnc = any(str(r.get(k, "")).lower() in ("true", "y", "1") for k in
                  ("DoNotCallFlag", "DoNotCallPrimaryPhoneFlag"))
        return Contact(name=r.get("ContactName") or " ".join(filter(None, [r.get("FirstName"), r.get("LastName")])),
                       phone=normalize_phone(str(phone)), email=r.get("EmailAddress") or "",
                       company=r.get("AccountName") or "", external_id=str(r["PartyNumber"]),
                       created_at=_parse_time(r.get("CreationDate")), dnc=dnc)

    async def verify(self, http, config):
        data = await http.request("GET", self.root, params={"limit": 1, "onlyData": "true"})
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise CrmError("Oracle did not return a contacts collection. Check this API user's Sales permissions.")
        return "Oracle Sales · " + config["username"]

    async def list_contacts(self, http, config, limit=500, since=None, filters=None):
        out, offset = [], 0
        while len(out) < limit and offset < 10000:
            data = await http.request("GET", self.root, params={"limit": min(100, limit-len(out)), "offset": offset, "onlyData": "true"})
            rows = data.get("items") if isinstance(data, dict) else None
            if not isinstance(rows, list):
                raise CrmError("Oracle returned an invalid contacts collection.")
            for row in rows:
                c = self._contact(row)
                if c and not (since and c.created_at and c.created_at <= since):
                    out.append(c)
            if not rows or not data.get("hasMore"):
                break
            offset += len(rows)
        return out[:limit]

    async def find_or_create(self, http, config, c, create):
        candidates = {}
        queries = []
        if c.email and re.fullmatch(r"[A-Za-z0-9._+@-]+", c.email):
            queries.append("EmailAddress='" + c.email + "'")
        if _digits(c.phone):
            queries.extend("RawPhoneNumber='" + value + "'" for value in dict.fromkeys([normalize_phone(c.phone), _digits(c.phone)]))
        for query in queries:
            data = await http.request("GET", self.root, params={"q": query, "limit": 100, "onlyData": "true"})
            if not isinstance(data, dict) or not isinstance(data.get("items"), list):
                raise CrmError("Oracle returned an invalid contacts collection; no contact was created.")
            for raw in data["items"]:
                found = self._contact(raw)
                if not found and raw.get("PartyNumber") and c.email and str(raw.get("EmailAddress") or "").lower() == c.email.lower():
                    found = Contact(email=c.email, external_id=str(raw["PartyNumber"]))
                if found and ((_digits(found.phone) == _digits(c.phone) and _digits(c.phone)) or
                              (c.email and found.email.lower() == c.email.lower())):
                    candidates[found.external_id] = found
        if len(candidates) > 1:
            raise CrmError("More than one Oracle contact matches. Link the intended contact before retrying.")
        if candidates:
            return next(iter(candidates))
        if not create:
            return None
        if not c.email or not re.fullmatch(r"[A-Za-z0-9._+@-]+", c.email):
            raise CrmError("Import the existing Oracle contact first, or provide an email before creating one to reduce duplicate-contact risk.")
        first, last = split_name(c.name)
        row = await http.request("POST", self.root, json={"FirstName": first or c.phone, "LastName": last or first or c.phone,
            "ContactPoint": [{"ContactPointType": "PHONE", "PhoneNumber": c.phone}, {"ContactPointType": "EMAIL", "EmailAddress": c.email}]})
        if not isinstance(row, dict) or not row.get("PartyNumber"):
            raise CrmError("Oracle did not confirm a contact number. Review the record before retrying.")
        return str(row["PartyNumber"])

    async def log_call(self, http, config, external_id, call):
        from urllib.parse import quote
        path = self.root + "/" + quote(str(external_id), safe="")
        person = await http.request("GET", path)
        if not isinstance(person, dict) or not person.get("PartyId"):
            raise CrmError("Oracle did not return this contact's ID; no call note was written.")
        note = await http.request("POST", path + "/child/Note", json={"NoteTxt": call.note(), "NoteTypeCode": "GENERAL",
            "SourceObjectCode": "SALES_PARTY_CONTACT", "SourceObjectId": str(person["PartyId"]), "VisibilityCode": "INTERNAL"})
        if not isinstance(note, dict) or not note.get("NoteId"):
            raise CrmError("Oracle did not confirm the note. Review the contact before retrying.")

    async def mark_dnc(self, http, config, external_id):
        from urllib.parse import quote
        await http.request("PATCH", self.root + "/" + quote(str(external_id), safe=""), json={"DoNotCallFlag": True})


class RealGeeks(Provider):
    key, name = "realgeeks", "Real Geeks"
    description = "Create contacts and send call notes through the Real Geeks Incoming Leads API. Registered API access required."
    can_import = False
    can_new_leads = False
    docs_url = "https://developers.realgeeks.com/incoming-leads-api/"
    auth_fields = [
        AuthField("api_key", "Integration API password", help="Use registered Incoming Leads API credentials, not your normal Real Geeks login."),
        AuthField("username", "Integration API username", secret=False),
        AuthField("site_uuid", "Site UUID", secret=False),
        AuthField("verification_lead_id", "Existing lead UUID for connection test", secret=False, help="Read-only verification: use one existing lead on the authorized site. No test lead is created."),
    ]

    @staticmethod
    def _uuid(value):
        import uuid
        try:
            return str(uuid.UUID(str(value)))
        except (ValueError, TypeError, AttributeError):
            raise CrmError("Site and lead identifiers must be valid UUIDs.") from None

    def native_http(self, secret, config):
        self._uuid(config.get("site_uuid"))
        self._uuid(config.get("verification_lead_id"))
        if not config.get("username") or ":" in config["username"] or any(c in config["username"] for c in "\r\n"):
            raise CrmError("Enter the registered integration API username.")
        return NativeHttp("https://receivers.leadrouter.realgeeks.com/rest", basic=(config["username"], secret))

    def _path(self, config, lead_id):
        return f"/sites/{self._uuid(config['site_uuid'])}/leads/{self._uuid(lead_id)}"

    async def verify(self, http, config):
        lead_id = self._uuid(config["verification_lead_id"])
        row = await http.request("GET", self._path(config, lead_id))
        if not isinstance(row, dict) or str(row.get("id", "")) != lead_id:
            raise CrmError("Real Geeks did not confirm this lead. Check the API credentials, site authorization and existing lead UUID.")
        return "Real Geeks · " + self._uuid(config["site_uuid"])

    async def find_or_create(self, http, config, c, create):
        import uuid
        if not _digits(c.phone):
            raise CrmError("A valid contact phone number is required.")
        existing = await http.request("GET", self._path(config, config["verification_lead_id"]))
        if not isinstance(existing, dict) or not existing.get("id"):
            raise CrmError("Real Geeks did not return the verification lead.")
        if c.phone and _digits(existing.get("phone", "")) == _digits(c.phone):
            return self._uuid(existing["id"])
        lead_id = str(uuid.uuid5(uuid.UUID(self._uuid(config["site_uuid"])), normalize_phone(c.phone)))
        try:
            row = await http.request("GET", self._path(config, lead_id))
            if not isinstance(row, dict) or str(row.get("id", "")) != lead_id:
                raise CrmError("Real Geeks returned a different lead. Review the linked record.")
            return lead_id
        except CrmError as exc:
            if exc.status != 404:
                raise
        if not create:
            return None
        first, last = split_name(c.name)
        body = {"id": lead_id, "source": "BlackSync", "first_name": first, "last_name": last, "phone": c.phone}
        if c.email:
            body["email"] = c.email
        await http.request("POST", f"/sites/{self._uuid(config['site_uuid'])}/leads", json=body)
        row = await http.request("GET", self._path(config, lead_id))
        if not isinstance(row, dict) or str(row.get("id", "")) != lead_id:
            raise CrmError("Real Geeks did not confirm the created lead. Review the CRM before retrying.")
        return lead_id

    async def log_call(self, http, config, external_id, call):
        await http.request("POST", self._path(config, external_id) + "/activities", json=[{"type": "note", "description": call.note()}])

    async def list_contacts(self, http, config, limit=500, since=None, filters=None):
        raise CrmError("Real Geeks Incoming Leads API does not list your contacts. Existing lead imports need the separate outgoing webhook integration.")


class Brivity(Provider):
    key, name = "brivity", "Brivity"
    native = True
    can_import = True
    can_new_leads = False
    can_log_calls = False
    description = "Connect with your Brivity API token and import selected people by their Brivity person IDs. Call-note writes and full-account discovery are not supported by the published API."
    docs_url = "https://nvntd.github.io/brivity-core/doc/api/index.html"
    auth_fields = [
        AuthField("api_key", "API token", help="Use your Brivity account API token, not your login password."),
        AuthField("person_ids", "Person IDs to import (optional)", secret=False,
                  placeholder="38732871, 38732872",
                  help="Comma-separated Brivity person IDs. The published API reads individual people; it does not list or search all contacts. Update credentials to change this list."),
    ]

    @staticmethod
    def _ids(config):
        value = (config.get("person_ids") or "").strip()
        if not value:
            return []
        parts = re.split(r"[\s,]+", value)
        if len(parts) > 100 or any(not re.fullmatch(r"[1-9][0-9]{0,18}", x) for x in parts):
            raise CrmError("Enter up to 100 positive numeric Brivity person IDs, separated by commas or spaces.")
        return list(dict.fromkeys(parts))

    def native_http(self, secret, config):
        self._ids(config)
        if not secret or any(c.isspace() or c in '\"\\' for c in secret):
            raise CrmError("Enter the Brivity API token only, without an Authorization header prefix.")
        return NativeHttp("https://api.brivity.com", headers={"Authorization": f"Token token={secret}"})

    async def verify(self, http, config):
        # Read-only: connecting never creates a lead or event subscription.
        rows = await http.request("GET", "/api/v2/roster")
        if not isinstance(rows, list) or any(not isinstance(r, dict) or not isinstance(r.get("user_id"), int) for r in rows):
            raise CrmError("Brivity did not return a valid agent roster. The API token was not verified.")
        owner = next((r for r in rows if r.get("is_owner") is True), rows[0] if rows else {})
        return str(owner.get("team") or owner.get("brokerage") or "Brivity account")

    async def list_contacts(self, http, config, limit=500, since=None, filters=None):
        if since is not None or (filters or {}).get("skip_contacted"):
            raise CrmError("Brivity's published person API does not expose contact history or creation timestamps for these filters.")
        ids = self._ids(config)
        if not ids:
            raise CrmError("Add Brivity person IDs through Update credentials before importing. Full-account contact listing is not documented by Brivity.")
        people = []
        # Fail the whole preview on an inaccessible/malformed record rather than
        # silently presenting a partial import as complete. All requests are reads.
        for person_id in ids[:max(0, min(limit, 100))]:
            rows = await http.request("GET", f"/api/people/{person_id}")
            if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict) or not rows[0].get("account_id"):
                raise CrmError("Brivity did not return the requested person record.")
            row = rows[0]
            phone = normalize_phone(str(row.get("phone_number") or ""))
            if not phone:
                continue
            people.append(Contact(name=" ".join(str(row.get(k) or "") for k in ("first_name", "last_name")).strip(),
                                  phone=phone, email=str(row.get("email_address") or ""), external_id=person_id))
        return people

    async def find_or_create(self, http, config, c, create):
        raise CrmError("Brivity contact search and automatic creation are not enabled. Import existing people by their Brivity person IDs.")

    async def log_call(self, http, config, external_id, call):
        raise CrmError("Brivity call-note writes are not documented and are not enabled.")


class Apollo(Provider):
    key, name = "apollo", "Apollo"
    native = True
    can_import = True
    can_new_leads = False
    can_log_calls = False
    description = "Connect your Apollo API key to import saved contacts with phone numbers, manually or through scheduled sync. This does not search or enrich Apollo's prospect database, enroll sequences, or write call notes."
    docs_url = "https://docs.apollo.io/reference/search-for-contacts"
    auth_fields = [
        AuthField("api_key", "Apollo API key", help="Use a key with saved-contact search access. Availability depends on your Apollo plan and API permissions; never use your login password."),
        AuthField("search", "Saved-contact search (optional)", secret=False, placeholder="Name, company, title or email",
                  help="Limits imported saved contacts using Apollo's keyword search. Leave empty to import saved contacts. You can change this through Update credentials."),
    ]

    def native_http(self, secret, config):
        if not secret or secret != secret.strip() or any(ch.isspace() for ch in secret):
            raise CrmError("Enter the Apollo API key only, without spaces or a header prefix.")
        if len(str(config.get("search") or "")) > 500:
            raise CrmError("Keep the Apollo saved-contact search under 500 characters.")
        return NativeHttp("https://api.apollo.io/api/v1", headers={"X-Api-Key": secret})

    @staticmethod
    def _rows(data):
        if not isinstance(data, dict) or not isinstance(data.get("contacts"), list) or any(not isinstance(row, dict) or not row.get("id") for row in data["contacts"]):
            raise CrmError("Apollo did not return a valid saved-contact response. No contacts were imported.")
        return data["contacts"]

    async def verify(self, http, config):
        health = await http.request("GET", "/auth/health")
        if not isinstance(health, dict) or health.get("is_logged_in") is not True:
            raise CrmError("Apollo did not verify this API key.")
        # Read-only search: also verify the account/key can access saved contacts.
        self._rows(await http.request("POST", "/contacts/search", json={"page": 1, "per_page": 1}))
        return "Apollo account"

    @staticmethod
    def _contact(row):
        numbers = row.get("phone_numbers") or []
        numbers = numbers if isinstance(numbers, list) else []
        candidates = [row.get("direct_phone"), row.get("phone")]
        candidates += [number.get("sanitized_number") or number.get("raw_number") for number in numbers if isinstance(number, dict)]
        phone = next((normalized for value in candidates if isinstance(value, str) and (normalized := normalize_phone(value))), "")
        if not phone:
            return None
        labels = row.get("labels") or []
        tags = [str(label.get("name") or "") if isinstance(label, dict) else str(label) for label in labels] if isinstance(labels, list) else []
        tags += [str(label) for label in row.get("label_names", [])] if isinstance(row.get("label_names"), list) else []
        flagged = any(row.get(key) is True for key in ("do_not_call", "is_dnc", "dnc"))
        flagged = flagged or any(tag.strip().lower() in _DNC_TAGS for tag in tags)
        flagged = flagged or any(isinstance(number, dict) and (number.get("do_not_call") is True or number.get("dnc_status") in (True, "dnc", "do_not_call")) for number in numbers)
        company = row.get("organization_name") or next((value.get("name") for key in ("account", "organization") if isinstance(value := row.get(key), dict) and value.get("name")), "")
        return Contact(name=str(row.get("name") or " ".join(str(row.get(key) or "") for key in ("first_name", "last_name")).strip()),
                       phone=phone, email=str(row.get("email") or ""), company=str(company), external_id=str(row["id"]),
                       created_at=_parse_time(row.get("created_at")), tags=[tag for tag in tags if tag], dnc=flagged)

    async def list_contacts(self, http, config, limit=500, since=None, filters=None):
        if since is not None or (filters or {}).get("skip_contacted"):
            raise CrmError("Apollo imports do not support new-lead timestamps or reliable previous-contact filtering. Turn off 'Skip already contacted' to import saved contacts.")
        if filters:
            raise CrmError("Unsupported Apollo import filters. Use Saved-contact search through Update credentials.")
        limit = max(0, min(int(limit), 2000))
        contacts, seen = [], set()
        for page in range(1, (limit + 99) // 100 + 1):
            per_page = 100  # Fixed page size: changing it on the last page shifts Apollo's offset.
            body = {"page": page, "per_page": per_page, "sort_by_field": "contact_created_at", "sort_ascending": False}
            if config.get("search"):
                body["q_keywords"] = str(config["search"]).strip()
            data = await http.request("POST", "/contacts/search", json=body)
            rows = self._rows(data)
            if len(rows) > per_page:
                raise CrmError("Apollo returned more saved contacts than requested. Import stopped.")
            for row in rows[:limit - (page - 1) * per_page]:
                external_id = str(row["id"])
                if external_id in seen:
                    raise CrmError("Apollo returned repeated contact IDs during pagination. Please retry the import.")
                seen.add(external_id)
                contact = self._contact(row)
                if contact:
                    contacts.append(contact)
            if len(rows) < per_page:
                break
        return contacts

    async def find_or_create(self, http, config, c, create):
        raise CrmError("Apollo contact creation and reverse lookup are not enabled by this saved-contact connector.")

    async def log_call(self, http, config, external_id, call):
        raise CrmError("Apollo call-note writes are not enabled by this saved-contact connector.")


class Rechat(Provider):
    key, name = "rechat", "Rechat"
    native = False
    can_import = False
    can_new_leads = False
    can_log_calls = False
    docs_url = "https://docs.api.rechat.com/master/user.html"
    description = "Rechat API documentation. Direct account connection is not enabled yet."
    setup_required_reason = "Rechat API documentation is linked below. Authentication and server-side contact APIs must be verified before account connection can be enabled."


class BoomTown(Provider):
    key, name = "boomtown", "BoomTown"
    native = False
    can_import = False
    can_new_leads = False
    description = "Direct account connection is awaiting verified BoomTown API documentation and provider access."
    docs_url = "https://developers.boomtownroi.com/"
    setup_required_reason = "BoomTown's API documentation is currently unavailable. This connector cannot be activated until the provider contract is verified."



class Cloze(Provider):
    """Cloze (relationship CRM for real estate and services), built from Cloze's OpenAPI spec
    (api.cloze.com/api-docs/cloze-openapi.json). API key as a Bearer token.

    Cloze returns no id when a person is created: people are identified by their unique ids (email address or
    mobile number), which every endpoint accepts as `id` / reference. So a contact's id here is its email,
    else its phone number. Every response carries errorcode (0 = success)."""

    key, name = "cloze", "Cloze"
    description = "Log every AI call on the contact's timeline, create contacts, import contacts and auto-call new ones."
    auth_fields = [AuthField("api_key", "API key",
                             help="Cloze \u2192 Settings \u2192 Integrations \u2192 API keys (help.cloze.com/article/2176).")]
    docs_url = "https://developer.cloze.com/"

    _OUTCOME = {"voicemail": "leftvm", "no_answer": "noanwser", "failed": "noanwser", "screened": "noanwser"}

    def native_http(self, secret, config):
        return NativeHttp("https://api.cloze.com", headers={"Authorization": f"Bearer {secret}"})

    @staticmethod
    def _cloze_err(res: Any) -> None:
        if isinstance(res, dict) and res.get("errorcode") not in (None, 0):
            raise CrmError(f"Cloze: {str(res.get('message') or res.get('errorcode'))[:300]}")

    async def _call(self, http, method, path, **kw):
        res = await http.request(method, "/v1" + path, **kw)
        self._cloze_err(res)
        return res or {}

    async def verify(self, http, config):
        me = (await self._call(http, "GET", "/user/profile")).get("profile") or {}
        return me.get("name") or " ".join(x for x in (me.get("first"), me.get("last")) if x) or me.get("email") or "Cloze account"

    @staticmethod
    def _values(rows) -> list[str]:
        return [str(x.get("value")) for x in rows or [] if isinstance(x, dict) and x.get("value")]

    @classmethod
    def _key(cls, r: dict) -> str:
        """The id Cloze accepts back for this person: its sync key, else its email, else its phone."""
        return str(r.get("syncKey") or "") or next(iter(cls._values(r.get("emails")) + cls._values(r.get("phones"))), "")

    @staticmethod
    def _who(external_id: str) -> dict:
        """How /people/update finds the person: by sync key, or by the email / phone used as its id."""
        if "@" in external_id:
            return {"emails": [{"value": external_id}]}
        if external_id.startswith("+") or (external_id.isdigit() and len(external_id) >= 10):
            return {"phones": [{"value": external_id}]}
        return {"syncKey": external_id}

    @classmethod
    def _contact(cls, r: dict) -> Contact | None:
        phones, emails = cls._values(r.get("phones")), cls._values(r.get("emails"))
        if not phones and not emails:
            return None
        name = r.get("name") or " ".join(x for x in (r.get("first"), r.get("last")) if x)
        dnc = bool((r.get("doNotContact") or {}).get("no-calls"))
        tags = [str(k.get("name") if isinstance(k, dict) else k) for k in r.get("keywords") or [] if k]
        return Contact(name, phones[0] if phones else "", emails[0] if emails else "", "", cls._key(r), None,
                       tags=tags, stage=r.get("stageName") or r.get("stage") or "", dnc=dnc)

    async def _find(self, http, value: str) -> dict | None:
        res = await self._call(http, "GET", "/people/find", params={"freeformquery": value, "pagesize": 10})
        want = _digits10(value) if "@" not in value else value.lower()
        for r in res.get("people") or []:
            have = [e.lower() for e in self._values(r.get("emails"))] if "@" in value else \
                [_digits10(x) for x in self._values(r.get("phones"))]
            if want in have:
                return r
        return None

    async def find_or_create(self, http, config, c, create):
        for value in (c.email, c.phone):
            if value:
                hit = await self._find(http, value)
                if hit:
                    return self._key(hit)
        if not create:
            return None
        first, last = split_name(c.name)
        body: dict = {"name": c.name or c.phone, "first": first, "last": last}
        if c.email:
            body["emails"] = [{"value": c.email}]
        if c.phone:
            body["phones"] = [{"value": c.phone, "mobile": True}]
        await self._call(http, "POST", "/people/create", json=body)
        # Cloze answers a create with no id: look the person up for their sync key (email/phone also work as an id).
        for value in (c.email, c.phone):
            if value:
                hit = await self._find(http, value)
                if hit:
                    return self._key(hit)
        return c.email or c.phone or None

    async def log_call(self, http, config, external_id, call):
        body = {"style": "call", "direction": "outbound",
                "date": int((call.started_at or dt.datetime.now(UTC)).timestamp() * 1000),
                "duration": round((call.duration_seconds or 0) / 60, 1),  # minutes
                "outcome": "connected" if call.connected else self._OUTCOME.get(call.outcome or "", "noanwser"),
                "subject": f"BlackSync AI call: {call.outcome_label}", "body": call.note()[:5000],
                "references": [{"type": "person", "ids": [external_id]}]}
        if call.phone:
            body["recipients"] = [{"value": call.phone, "role": "to"}]
        await self._call(http, "POST", "/timeline/communication/create", json=body)

    async def _feed(self, http, limit: int, **params) -> list[dict]:
        out: list[dict] = []
        cursor = None
        while len(out) < limit:
            q = {"cursor": cursor} if cursor else {"pagesize": min(1000, max(limit, 1)), **params}
            res = await self._call(http, "GET", "/people/feed", params=q)
            rows = res.get("people") or []
            out += rows
            cursor = res.get("cursor")
            if not rows or not cursor:
                break
        return out[:limit]

    async def list_contacts(self, http, config, limit=500, since=None, filters=None):
        params = {"modifiedafter": int(since.timestamp() * 1000)} if since else {}
        rows = await self._feed(http, limit, **params)
        return [c for c in (self._contact(r) for r in rows) if c][:limit]

    async def contact_count(self, http, config) -> int | None:
        res = await self._call(http, "GET", "/people/find", params={"countonly": "true"})
        total = res.get("availablecount")
        return int(total) if total is not None else None

    can_map_fields = True
    pipeline_noun = "stage"

    async def pipelines(self, http, config):
        res = await self._call(http, "GET", "/user/stages/people")
        stages = [{"id": str(s.get("key") or s.get("name")), "label": s.get("name") or str(s.get("key")),
                   "kind": "lost" if s.get("key") == "out" else "active"} for s in res.get("list") or [] if s.get("key")]
        return [{"id": "cloze-stages", "name": "Contact stages", "stages": stages}] if stages else []

    async def set_stage(self, http, config, external_id, pipeline, stage_id, *, create, forward_only, name=""):
        label = _stage_label(pipeline, stage_id) if pipeline else stage_id
        body = {"stage": stage_id, **self._who(external_id)}
        await self._call(http, "POST", "/people/update", json=body)
        return f"Moved to {label}"

    async def mark_dnc(self, http, config, external_id):
        body = {"doNotContact": {"no-calls": True, "no-texts": True}, **self._who(external_id)}
        await self._call(http, "POST", "/people/update", json=body)

    async def add_note(self, http, external_id, title, text):
        await self._call(http, "POST", "/timeline/content/create", json={
            "style": "note", "source": "blacksync.si", "subject": title[:200], "body": text[:5000],
            "references": [{"type": "person", "ids": [external_id]}]})

    async def field_catalog(self, http, config):
        return [{"key": k, "label": l} for k, l in (
            ("first_name", "First name"), ("last_name", "Last name"), ("full_name", "Full name"),
            ("email", "Email"), ("phone", "Phone"), ("stage", "Stage"), ("segment", "Segment"),
            ("tags", "Keywords"), ("address", "Address (street)"), ("city", "City"), ("state", "State"), ("zip", "ZIP"))]

    async def person_fields(self, http, config, external_id):
        p = (await self._call(http, "GET", "/people/get", params={"id": external_id, "format": "true"})).get("person") or {}
        addr = next(iter(p.get("addresses") or []), {}) or {}
        out = {
            "first_name": p.get("first") or "", "last_name": p.get("last") or "", "full_name": p.get("name") or "",
            "email": next(iter(self._values(p.get("emails"))), ""), "phone": next(iter(self._values(p.get("phones"))), ""),
            "stage": p.get("stageName") or p.get("stage") or "", "segment": p.get("segmentName") or p.get("segment") or "",
            "tags": ", ".join(str(k.get("name") if isinstance(k, dict) else k) for k in p.get("keywords") or [])[:300],
            "address": addr.get("street") or "", "city": addr.get("city") or "", "state": addr.get("region") or "",
            "zip": addr.get("postcode") or "",
        }
        for cf in p.get("customFields") or []:
            if isinstance(cf, dict) and (cf.get("name") or cf.get("id")) and cf.get("value") not in (None, ""):
                out[self._slug(str(cf.get("name") or cf.get("id")))] = str(cf["value"])
        return {k: str(v)[:500] for k, v in out.items() if v not in (None, "")}

    @staticmethod
    def _slug(s: str) -> str:
        return re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_")

    # ── Radar scan ──
    # People records carry no dates, so each person's timeline gives them: POST /people/timeline lists the
    # keys of their calls, texts and emails; POST /messages/get reads those (date, style, direction, outcome)
    # in one batch. The earliest item stands in for "added" (people with no history are of unknown age).
    can_scan = True
    _DEPTHS = {"quick": 100, "recent": 300, "old": 300}
    _TIMELINE = ["call", "sms", "mail", "message", "meeting"]

    async def _history(self, http, key: str) -> list[dict]:
        tl = await self._call(http, "POST", "/people/timeline",
                              json={"id": key, "limit": 30, "filter": self._TIMELINE, "directOnly": True})
        keys = [m.get("key") for m in tl.get("messages") or [] if isinstance(m, dict) and m.get("key")][:30]
        if not keys:
            return []
        got = await self._call(http, "POST", "/messages/get", json={"messages": keys, "wait": 0})
        return [m for m in got.get("messages") or [] if isinstance(m, dict)]

    @staticmethod
    def _apply_history(s, msgs: list[dict]) -> None:
        dated = [(m, _parse_time(m.get("date") if m.get("date") is not None else m.get("changed"))) for m in msgs]
        dated = [(m, d) for m, d in dated if d]
        calls = [(m, d) for m, d in dated if m.get("style") == "call" and str(m.get("direction") or "").lower() != "inbound"]
        connected = [m for m, _ in calls if m.get("outcome") == "connected" or (m.get("duration") or 0) >= 1]
        s.calls, s.connected_calls, s.calls_known = len(calls), len(connected), True
        if calls:
            last, when = max(calls, key=lambda x: x[1])
            s.last_call_at = when
            s.last_call_result = {"connected": "Connected", "leftvm": "Left voicemail", "noanwser": "No answer"}.get(
                str(last.get("outcome") or ""), "")
        for m, when in dated:
            if str(m.get("direction") or "").lower() == "inbound" and (not s.last_inbound_at or when > s.last_inbound_at):
                style = m.get("style")
                s.last_inbound_at = when
                s.inbound_kind = {"call": "Called you", "text": "Texted you", "sms": "Texted you",
                                  "email": "Emailed you", "mail": "Emailed you"}.get(style, "Reached out")
        if dated:
            s.created_at = min(d for _, d in dated)
            s.last_activity_at = max(d for _, d in dated)
        else:
            s.extra["age_unknown"] = True

    async def scan_signals(self, http, config, limit=1000, quick=False, depth="", cursor=None, state=None):
        import asyncio
        from app.services.crm.radar import Signals

        depth = depth or ("quick" if quick else "recent")
        batch = min(self._DEPTHS.get(depth, 300), limit)
        out, next_cursor = [], cursor[0] if cursor else None
        while len(out) < batch:
            q = {"cursor": next_cursor} if next_cursor else {"pagesize": 100}
            res = await self._call(http, "GET", "/people/feed", params=q)
            for r in res.get("people") or []:
                c = self._contact(r)
                if c and c.phone:
                    lost = (r.get("stage") or "") == "out"
                    out.append(Signals(external_id=c.external_id, name=c.name, phone=c.phone, email=c.email,
                                       deal_stage=c.stage, status="Lost" if lost else c.stage, tags=c.tags, dnc=c.dnc,
                                       deal_open=not lost and not c.dnc,
                                       won_at=None))
            next_cursor = res.get("cursor") or None
            if not res.get("people") or not next_cursor:
                next_cursor = None
                break
        if state is not None:
            state["next"] = [next_cursor, {}] if next_cursor else None
        out = out[:batch]
        gate = asyncio.Semaphore(8)

        async def history(s):
            async with gate:
                try:
                    self._apply_history(s, await self._history(http, s.external_id))
                except CrmError:
                    s.calls_known = False
        await asyncio.gather(*(history(s) for s in out))
        return out

    # ── Radar "open a list": everyone in one Cloze stage ──
    can_segment = True

    async def segment_options(self, http, config) -> dict:
        pipes = await self.pipelines(http, config)
        stages = [{"value": st["id"], "label": st["label"]} for st in (pipes[0]["stages"] if pipes else [])]
        return {"pond": [], "source": [], "stage": stages, "deal": []}

    async def segment_signals(self, http, config, kind: str, value: str, cap: int = 20000):
        from app.services.crm.radar import Signals

        if kind != "stage":
            raise CrmError("Cloze lists support stages.")
        out = []
        for r in await self._feed(http, cap, stage=value):
            c = self._contact(r)
            if c and c.phone:
                out.append(Signals(external_id=c.external_id, name=c.name, phone=c.phone, email=c.email,
                                   deal_stage=c.stage, status=c.stage, tags=c.tags, dnc=c.dnc, calls_known=False))
        return out


def _te_phone(phone: str) -> str:
    d = _digits10(phone)
    return f"({d[:3]}){d[3:6]}-{d[6:]}" if len(d) == 10 else phone


class TotalExpert(Provider):
    """Total Expert (mortgage CRM) public API v1. Client ID + secret from Total Expert support; an org-admin
    credential also needs the loan officer (owner) that new contacts and notes belong to."""

    key, name = "totalexpert", "Total Expert"
    description = "Log every AI call as a note on the contact, create contacts and import contacts to call."
    auth_fields = [
        AuthField("client_id", "Client ID", secret=False,
                  help="Ask Total Expert support or your account manager for API client credentials."),
        AuthField("api_key", "Client secret"),
        AuthField("owner", "Loan officer (username or email)", secret=False, placeholder="jane.lo",
                  help="The Total Expert user whose contacts and notes BlackSync creates. API credentials act as "
                       "an organization admin, and Total Expert requires an owner on every new contact and note."),
    ]
    docs_url = "https://documenter.getpostman.com/view/1929166/total-expert-public-api/6Z2RYyU"

    def native_http(self, secret, config):
        from app.services.crm.http import TotalExpertHttp

        if not (config.get("client_id") or "").strip():
            raise CrmError("Paste your Total Expert client ID.")
        return TotalExpertHttp(config["client_id"].strip(), secret)

    @staticmethod
    def _owner(config: dict) -> dict:
        owner = (config.get("owner") or "").strip()
        return {"owner": {"email": owner} if "@" in owner else {"username": owner}} if owner else {}

    @staticmethod
    def _contact(r: dict) -> Contact | None:
        phone = next((r.get(k) for k in ("phone_cell", "phone_home", "phone_office") if r.get(k)), "")
        if not phone:
            return None
        name = " ".join(x for x in (r.get("first_name"), r.get("last_name")) if x)
        return Contact(name, str(phone), r.get("email") or "", r.get("employer_name") or "", str(r.get("id")),
                       _parse_time(r.get("creation_date") or r.get("internal_created_at")),
                       dnc=r.get("ok_to_call") in (False, 0, "0"))

    async def _first(self, http, flt: str) -> str | None:
        try:
            res = await http.request("GET", "/contacts", params={"filter": flt, "page[size]": 1})
        except CrmError as exc:
            if exc.status in (400, 422):  # filter not supported for this field
                return None
            raise
        rows = (res or {}).get("items") or []
        return str(rows[0]["id"]) if rows else None

    async def verify(self, http, config):
        await http.request("GET", "/contacts", params={"page[number]": 1, "page[size]": 1})
        owner = (config.get("owner") or "").strip()
        if not owner:
            raise CrmError("Add the loan officer's Total Expert username or email: Total Expert needs an owner for "
                           "every contact and note BlackSync creates.")
        key = "owner_email" if "@" in owner else "owner_username"
        try:
            await http.request("GET", "/contacts", params={"page[size]": 1, "filter": f"{key}={owner}"})
        except CrmError as exc:
            if exc.status in (400, 404, 422):
                raise CrmError(f"Total Expert doesn't recognize the loan officer \"{owner}\". Check the username or email.")
            raise
        return f"Total Expert ({owner})"

    async def find_or_create(self, http, config, c, create):
        if c.email and (cid := await self._first(http, f"email={c.email}")):
            return cid
        if c.phone:
            for field_name in ("phone_cell", "phone_home"):
                if cid := await self._first(http, f"{field_name}={_te_phone(c.phone)}"):
                    return cid
        if not create:
            return None
        first, last = split_name(c.name)
        body = {"source": "BlackSync AI", "first_name": first or "Unknown", "last_name": last or "Lead",
                "phone_cell": _te_phone(c.phone), **self._owner(config)}
        if c.email:
            body["email"] = c.email
        res = await http.request("POST", "/contacts", json=body)
        cid = (res or {}).get("id")
        return str(cid) if cid else None

    async def log_call(self, http, config, external_id, call):
        await http.request("POST", "/contact-notes", json={
            "title": f"BlackSync AI call: {call.outcome_label}"[:100], "note": call.note(html=True),
            "type_id": 7 if call.connected else 1,  # 7 = Contacted, 1 = General Note
            "contact": {"id": int(external_id)}, **self._owner(config)})

    async def mark_dnc(self, http, config, external_id):
        await http.request("PATCH", f"/contacts/{external_id}", json={"ok_to_call": 0})

    async def list_contacts(self, http, config, limit=500, since=None, filters=None):
        out: list[Contact] = []
        params: dict = {"page[size]": 100, "sort": "-internal_created_at"}
        if since:
            params["filter"] = "internal_created_at_start=" + since.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        page = 1
        while len(out) < limit:
            res = await http.request("GET", "/contacts", params={**params, "page[number]": page})
            rows = (res or {}).get("items") or []
            for r in rows:
                c = self._contact(r)
                if c and not (since and c.created_at and c.created_at <= since):
                    out.append(c)
            if not rows or not ((res or {}).get("links") or {}).get("next"):
                break
            page += 1
        return out[:limit]



class BlackSyncCloud(Provider):
    can_scan = True
    can_segment = True

    async def scan_signals(self, http, config, limit=500, quick=False, depth="", cursor=None, state=None):
        from app.services.crm import cloud_radar
        return await cloud_radar.scan(self, http, config, limit=limit, state=state, depth=depth or ("quick" if quick else "recent"), cursor=cursor)

    async def segment_options(self, http, config):
        from app.services.crm import cloud_radar
        return await cloud_radar.options(self, http, config)

    async def segment_signals(self, http, config, kind, value, cap=500):
        from app.services.crm import cloud_radar
        return await cloud_radar.segment(self, http, config, kind, value)

    key, name = "blacksync_cloud", "BlackSync Cloud"
    # Replaced by BlackSync CRM: not offered for new connections; existing ones keep syncing until moved over.
    retired = True
    description = "Sync completed calls, summaries and transcripts to your BlackSync Cloud CRM contacts."
    can_new_leads = False
    docs_url = "https://blacksync.cloud/landing"
    auth_fields = [
        AuthField("api_key", "CRM API key", help="BlackSync Cloud → Connect & automate → API. Use a role that can read contacts and create notes and note targets."),
        AuthField("instance_url", "CRM workspace URL", secret=False, placeholder="https://your-workspace.blacksync.cloud",
                  help="The HTTPS URL of your CRM workspace, without /rest or /mcp."),
    ]

    def native_http(self, secret, config):
        import ipaddress
        from urllib.parse import urlsplit
        base = str(config.get("instance_url") or "").strip().rstrip("/")
        try:
            url = urlsplit(base)
            valid = url.scheme == "https" and url.hostname and not (url.username or url.password or url.query or url.fragment or url.path)
            if url.port not in (None, 443):
                valid = False
            host = (url.hostname or "").lower()
            if host == "localhost" or "." not in host or host.endswith((".localhost", ".local", ".internal")):
                valid = False
            try:
                if not ipaddress.ip_address(host).is_global:
                    valid = False
            except ValueError:
                pass
        except ValueError:
            valid = False
        if not valid:
            raise CrmError("Enter your public HTTPS BlackSync Cloud workspace URL without a path, credentials or query string.")
        if not secret or secret != secret.strip() or any(c.isspace() for c in secret):
            raise CrmError("Paste only the CRM API key, without a Bearer prefix or spaces.")
        return NativeHttp(base, headers={"Authorization": f"Bearer {secret}"})

    @staticmethod
    def _people(result):
        rows = (result.get("data") or {}).get("people") if isinstance(result, dict) else None
        if not isinstance(rows, list) or any(not isinstance(row, dict) or not row.get("id") for row in rows):
            raise CrmError("The workspace did not return valid BlackSync Cloud contacts. Check the URL and API key permissions.")
        return rows

    async def verify(self, http, config):
        import asyncio
        from app.services.accounts import is_public_url
        if not await asyncio.to_thread(is_public_url, str(config.get("instance_url") or "")):
            raise CrmError("The CRM workspace URL must resolve to a public internet address.")
        self._people(await http.request("GET", "/rest/people", params={"limit": 1}))
        return "BlackSync Cloud workspace"

    @staticmethod
    def _contact(row):
        phones = row.get("phones") or {}
        name = row.get("name") or {}
        return Contact(external_id=str(row["id"]), name=" ".join(filter(None, (name.get("firstName"), name.get("lastName")))),
                       phone=normalize_phone(str(phones.get("primaryPhoneCallingCode") or "") + str(phones.get("primaryPhoneNumber") or "")),
                       email=(row.get("emails") or {}).get("primaryEmail") or "", tags=row.get("tags") or [],
                       created_at=_parse_time(row.get("createdAt")))

    async def find_or_create(self, http, config, c, create):
        import json
        import phonenumbers
        phone = normalize_phone(c.phone)
        try:
            parsed = phonenumbers.parse(phone, None)
        except phonenumbers.NumberParseException:
            raise CrmError("A valid international phone number is required to match the CRM contact.")
        number = str(parsed.national_number)
        result = await http.request("GET", "/rest/people", params={
            "filter": f'phones.primaryPhoneNumber[eq]:{json.dumps(number)}', "limit": 100,
        })
        rows = self._people(result)
        if (result.get("pageInfo") or {}).get("hasNextPage"):
            raise CrmError("Too many CRM phone matches. Import or map the exact contact before syncing calls.")
        matches = [row for row in rows if self._contact(row).phone == phone]
        if len(matches) > 1:
            raise CrmError("More than one CRM contact has this phone number. Import or map the exact contact before syncing calls.")
        if matches:
            return str(matches[0]["id"])
        if not create:
            return None
        first, last = split_name(c.name)
        body = {"name": {"firstName": first, "lastName": last},
                "phones": {"primaryPhoneNumber": number, "primaryPhoneCountryCode": phonenumbers.region_code_for_number(parsed) or "", "primaryPhoneCallingCode": f"+{parsed.country_code}"}}
        if c.email:
            body["emails"] = {"primaryEmail": c.email}
        result = await http.request("POST", "/rest/people", json=body)
        person = (result.get("data") or {}).get("createPerson") or {}
        if not person.get("id"):
            raise CrmError("The CRM did not confirm creation of the contact.")
        return str(person["id"])

    async def log_call(self, http, config, external_id, call):
        outcomes = {"no_answer": "no-answer", "screened": "no-answer", "failed": "failed", "voicemail": "voicemail"}
        if not call.call_id:
            raise CrmError("The saved BlackSync call ID is required for safe delivery retries.")
        # Keep the sales outcome, agent, meeting and source link in the summary;
        # the CRM call outcome describes the telephone connection itself.
        body = {"source": "blacksync-si", "externalId": call.call_id,
                "personId": str(external_id), "phoneNumber": normalize_phone(call.phone),
                "direction": call.direction, "durationSeconds": max(0, int(call.duration_seconds)),
                "outcome": outcomes.get(call.outcome, "answered" if call.duration_seconds > 0 else "no-answer"),
                "summary": call.note()[:20000]}
        if call.transcript:
            body["transcript"] = call.transcript[:100000]
        result = await http.request("POST", "/rest/pulse/calls", json=body)
        if not isinstance(result, dict) or not isinstance(result.get("noteId"), str) or not isinstance(result.get("created"), bool):
            raise CrmError("The CRM did not acknowledge this call. Check that the BlackSync call API is deployed.")

    async def list_contacts(self, http, config, limit=500, since=None, filters=None):
        out, cursor = [], None
        while len(out) < limit:
            params = {"limit": min(100, limit - len(out))}
            if cursor:
                params["starting_after"] = cursor
            if since:
                import json
                params["filter"] = f'createdAt[gt]:{json.dumps(since.isoformat())}'
            result = await http.request("GET", "/rest/people", params=params)
            rows = self._people(result)
            out.extend(self._contact(row) for row in rows)
            page = result.get("pageInfo") or {}
            next_cursor = page.get("endCursor")
            if not page.get("hasNextPage") or not rows:
                break
            if not next_cursor or next_cursor == cursor:
                raise CrmError("The CRM returned an invalid contact pagination cursor.")
            cursor = next_cursor
        return out[:limit]


# ── Business brokerage / M&A CRMs ─────────────────────────────────────────────


def _dc_norm(name: str) -> str:
    """DealCloud field names come as "FirstName", "First_Name" or "66562_First_Name": compare letters only."""
    return re.sub(r"[^a-z]", "", str(name or "").lower())


class DealCloud(Provider):
    """Intapp DealCloud (M&A and investment banking). Every firm's DealCloud is configured differently, so the
    contact entry type and its name, email and phone fields are read from the firm's own schema."""

    key, name = "dealcloud", "Intapp DealCloud"
    description = "Import contacts to call from DealCloud, create contacts, and log every AI call as an interaction."
    docs_url = "https://api.docs.dealcloud.com/docs"
    auth_fields = [
        AuthField("site", "DealCloud site", secret=False, placeholder="yourfirm.dealcloud.com",
                  help="The address you open DealCloud at."),
        AuthField("client_id", "Client ID", secret=False, help="In DealCloud: your profile → API Key."),
        AuthField("api_key", "API key (client secret)"),
    ]
    _CONTACT_TYPES = ("contact", "contacts", "person", "people")
    _FIRST = ("firstname",)
    _LAST = ("lastname",)
    _FULL = ("fullname", "contactname", "name")
    _EMAIL = ("email", "emailaddress", "businessemail", "primaryemail", "workemail")
    _PHONE = ("mobilephone", "mobile", "cellphone", "cell", "directphone", "businessphone", "workphone",
              "phone", "phonenumber", "officephone")
    _COMPANY = ("company", "companyname")

    def native_http(self, secret, config):
        from app.services.crm.http import DealCloudHttp

        site = re.sub(r"^https?://", "", (config.get("site") or "").strip().lower()).rstrip("/")
        if not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)*\.dealcloud\.(?:com|eu)", site):
            raise CrmError("Enter your DealCloud site, like yourfirm.dealcloud.com.")
        client_id = (config.get("client_id") or "").strip()
        if not client_id or not secret:
            raise CrmError("Paste your DealCloud client ID and API key.")
        return DealCloudHttp(site, client_id, secret)

    @staticmethod
    def _pick(fields: list[dict], names: tuple[str, ...], text_only: bool = True) -> str:
        by = {}
        for f in fields:
            if text_only and f.get("fieldType") not in (1, None):
                continue
            by.setdefault(_dc_norm(f.get("apiName") or f.get("name")).lstrip("0123456789"), f.get("apiName") or f.get("name"))
        return next((by[n] for n in names if n in by), "")

    async def _schema(self, http, kind: str = "contact") -> dict:
        cache = getattr(http, "cache", None)
        if cache is None:
            cache = {}
        if kind in cache:
            return cache[kind]
        types = await http.request("GET", "/api/rest/v4/schema/entrytypes")
        if not isinstance(types, list):
            raise CrmError("DealCloud didn't return its entry types. Check the API key has the data scope.")
        wanted = self._CONTACT_TYPES if kind == "contact" else ("interaction", "interactions", "activity", "activities")
        et = next((t for n in wanted for t in types
                   if n in (_dc_norm(t.get("apiName")), _dc_norm(t.get("singularName")))), None)
        if not et:
            raise CrmError(f"No {kind} list was found in this DealCloud site.")
        fields = await http.request("GET", f"/api/rest/v4/schema/entrytypes/{et['id']}/fields")
        if not isinstance(fields, list):
            raise CrmError("DealCloud didn't return the fields of its contact list.")
        out = {"id": et["id"], "entryListId": et.get("entryListId"), "fields": fields}
        if kind == "contact":
            out.update(first=self._pick(fields, self._FIRST), last=self._pick(fields, self._LAST),
                       full=self._pick(fields, self._FULL), email=self._pick(fields, self._EMAIL),
                       phone=self._pick(fields, self._PHONE), company=self._pick(fields, self._COMPANY, text_only=False))
            if not out["phone"]:
                raise CrmError("The DealCloud contact list has no phone field BlackSync can read.")
        cache[kind] = out
        return out

    @staticmethod
    def _val(row: dict, name: str) -> str:
        if not name:
            return ""
        v = row.get(name)
        if v is None:
            v = next((x for k, x in row.items() if _dc_norm(k) == _dc_norm(name)), None)
        if isinstance(v, list):
            v = v[0] if v else None
        if isinstance(v, dict):
            v = v.get("name") or v.get("id")
        return str(v or "").strip()

    def _contact(self, s: dict, row: dict) -> Contact | None:
        phone = self._val(row, s["phone"])
        if not phone or not row.get("EntryId"):
            return None
        name = " ".join(x for x in (self._val(row, s["first"]), self._val(row, s["last"])) if x) or self._val(row, s["full"])
        return Contact(name=name, phone=normalize_phone(phone), email=self._val(row, s["email"]),
                       company=self._val(row, s["company"]), external_id=str(row["EntryId"]),
                       created_at=_parse_time(row.get("CreatedDate")))

    async def _query(self, http, s: dict, query: dict | None, limit: int, skip: int = 0) -> list[dict]:
        body = {"limit": limit, "skip": skip, "wrapIntoArrays": False}
        if query:
            import json as _json
            body["query"] = _json.dumps(query)
        data = await http.request("POST", f"/api/rest/v4/data/entrydata/rows/query/{s['id']}", json=body)
        rows = data.get("rows") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise CrmError("DealCloud returned an invalid list of contacts.")
        return rows

    async def verify(self, http, config):
        s = await self._schema(http)
        await self._query(http, s, None, 1)
        return "DealCloud · " + (config.get("site") or "").strip()

    async def list_contacts(self, http, config, limit=500, since=None, filters=None):
        s = await self._schema(http)
        out, skip = [], 0
        query = {"CreatedDate": {"$gt": since.astimezone(UTC).isoformat()}} if since else None
        while len(out) < limit and skip < 50000:
            rows = await self._query(http, s, query, 1000, skip)
            out.extend(c for c in (self._contact(s, r) for r in rows) if c)
            if len(rows) < 1000:
                break
            skip += len(rows)
        return out[:limit]

    async def find_or_create(self, http, config, c, create):
        s = await self._schema(http)
        found: dict[str, Contact] = {}
        queries = []
        if c.email and s["email"]:
            queries.append({s["email"]: c.email})
        if _digits(c.phone):
            ten = _digits(c.phone)[-10:]
            queries.append({s["phone"]: {"$contains": ten[-7:]}})
        for q in queries:
            for row in await self._query(http, s, q, 50):
                hit = self._contact(s, row)
                if hit and ((_digits(c.phone) and _digits(hit.phone)[-10:] == _digits(c.phone)[-10:]) or
                            (c.email and hit.email.lower() == c.email.lower())):
                    found[hit.external_id] = hit
        if len(found) > 1:
            raise CrmError("More than one DealCloud contact matches. Link the intended contact before retrying.")
        if found:
            return next(iter(found))
        if not create:
            return None
        entry: dict = {"EntryId": -1, s["phone"]: c.phone}
        first, last = split_name(c.name)
        if s["first"] and s["last"]:
            entry.update({s["first"]: first or c.phone, s["last"]: last or ""})
        elif s["full"]:
            entry[s["full"]] = c.name or c.phone
        if c.email and s["email"]:
            entry[s["email"]] = c.email
        rows = await http.request("POST", f"/api/rest/v4/data/entrydata/rows/{s['id']}", json=[entry])
        if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict) or not rows[0].get("EntryId"):
            raise CrmError("DealCloud did not confirm the new contact. Review it before retrying.")
        return str(rows[0]["EntryId"])

    async def log_call(self, http, config, external_id, call):
        contact = await self._schema(http)
        it = await self._schema(http, "interaction")
        fields = it["fields"]
        ref = next((f.get("apiName") for f in fields if f.get("fieldType") == 5 and
                    contact.get("entryListId") in (f.get("entryLists") or [])), "")
        if not ref:
            raise CrmError("The DealCloud interaction list has no field linking it to contacts.")
        entry: dict = {"EntryId": -1, ref: int(external_id) if str(external_id).isdigit() else external_id}
        subject = self._pick(fields, ("subject", "title", "name"))
        notes = self._pick(fields, ("notes", "note", "description", "body", "details", "summary", "comments"))
        date = next((f.get("apiName") for f in fields if f.get("fieldType") == 4 and
                     _dc_norm(f.get("apiName")) in ("date", "interactiondate", "activitydate", "startdate")), "")
        if subject:
            entry[subject] = f"BlackSync AI call: {OUTCOME_LABELS.get(call.outcome, call.outcome or 'call')}"[:250]
        if notes:
            entry[notes] = call.note()[:20000]
        if date:
            entry[date] = (call.started_at or dt.datetime.now(UTC)).astimezone(UTC).isoformat()
        rows = await http.request("POST", f"/api/rest/v4/data/entrydata/rows/{it['id']}", json=[entry])
        if not isinstance(rows, list) or not rows or not (rows[0] or {}).get("EntryId"):
            raise CrmError("DealCloud did not confirm the interaction. Review the contact before retrying.")


class _WebhookCrm(Provider):
    """A CRM with no public API: connected through a webhook URL (its own lead-intake / web-form hook, or a Zapier or
    Make catch hook that writes into it). Every finished call is POSTed there as JSON; contacts come in by CSV."""
    native = True
    can_import = False
    can_new_leads = False
    can_log_calls = True

    def __init__(self, key: str, name: str, url: str):
        self.key, self.name, self.docs_url = key, name, url
        self.description = (f"Send every call to {name}: contact, outcome, summary, appointment and transcript. "
                            f"Connects through {name}'s lead webhook or a Zapier / Make hook.")
        self.setup_required_reason = ""
        self.auth_fields = [AuthField(
            "api_key", "Webhook URL", placeholder="https://hooks.zapier.com/hooks/catch/…",
            help=(f"{name} doesn't publish an API. Paste {name}'s lead / web-form webhook URL, or create a Zapier or "
                  f"Make \"Catch Hook\" and point it at {name}. Contacts import by CSV."))]

    def native_http(self, secret, config):
        url = (secret or "").strip()
        if not url.startswith("https://"):
            raise CrmError("Paste the full webhook URL, starting with https://")
        return NativeHttp(url)

    async def _post(self, http, payload: dict) -> None:
        import asyncio
        from app.services.accounts import is_public_url
        if not await asyncio.to_thread(is_public_url, http.base_url):
            raise CrmError("That webhook URL isn't reachable on the public internet.")
        await http.request("POST", "", json=payload)

    async def verify(self, http, config):
        await self._post(http, {"event": "connected", "source": "BlackSync", "crm": self.name,
                                "message": "BlackSync is connected. Call results will be sent here."})
        return "Webhook"

    async def find_or_create(self, http, config, c, create):
        return c.phone or c.email or "webhook"

    async def log_call(self, http, config, external_id, call):
        contact = call.contact or {}
        await self._post(http, {
            "event": "call.completed", "source": "BlackSync", "crm": self.name,
            "call_id": call.call_id, "direction": call.direction, "outcome": call.outcome,
            "outcome_label": call.outcome_label, "summary": call.summary, "duration_seconds": call.duration_seconds,
            "started_at": call.started_at.isoformat() if call.started_at else None, "agent": call.agent_name,
            "phone": call.phone, "contact": contact, "meeting_time": call.meeting_time or None,
            "meeting_start": call.meeting_start.isoformat() if call.meeting_start else None,
            "meeting_link": call.meeting_link or None, "details": call.extracted or {}, "transcript": call.transcript,
            "url": call.url,
        })

    async def list_contacts(self, http, config, limit=500, since=None, filters=None):
        return []


from app.services.crm.blacksync_crm import BlackSyncCrm  # noqa: E402

PROVIDERS: dict[str, Provider] = {p.key: p for p in (
    BlackSyncCrm(), BlackSyncCloud(), FollowUpBoss(), Close(), HubSpot(), HighLevel(), Pipedrive(), Salesforce(), ZohoCrm(), Attio(),
    BoldTrail(), Lofty(), SierraInteractive(), OracleSales(), RealGeeks(), Brivity(), Apollo(), Rechat(), BoomTown(), TotalExpert(), Cloze(), DealCloud(),
    _WebhookCrm("dealrelations", "DealRelations", "https://www.ibba.org/resource-center/supplier-directory/dealrelations-inc/"),
    _WebhookCrm("dealstudio", "Deal Studio", "https://businessbrokeragepress.com/dealstudio"),
    _WebhookCrm("tupelo", "Tupelo", "https://www.ibba.org/resource-center/supplier-directory/tupelo/"),
    _WebhookCrm("salestream", "SaleStream", "https://salestreamcrm.com"),
    GoogleSheets(), Slack(), HubSpotForm(),
)}


def provider_for_nango(nango_provider: str) -> Provider | None:
    return next((p for p in PROVIDERS.values() if nango_provider in p.nango_providers), None)


def phone_key(phone: str) -> str:
    """Comparable form of a phone number (E.164)."""
    return normalize_phone(phone)


# Call results a pipeline stage can be mapped to, in the order the settings show them.
MAPPABLE_OUTCOMES = [
    ("meeting_booked", "Meeting booked"), ("interested", "Interested"), ("qualified", "Qualified"),
    ("callback", "Callback requested"), ("completed", "Talked, no clear result"), ("voicemail", "Voicemail"),
    ("no_answer", "No answer"), ("not_interested", "Not interested"), ("not_qualified", "Not qualified"),
    ("do_not_call", "Do not call"), ("wrong_number", "Wrong number"),
]

_HINTS = {
    "meeting_booked": ("booked", "discovery", "appointment", "meeting", "demo scheduled", "demo booked", "showing"),
    "interested": ("interested", "engaged", "warm", "hot", "follow up", "needs follow"),
    "qualified": ("qualified", "engaged"),
    "callback": ("follow up", "callback", "call back", "nurture"),
    "potential_follow_up": ("nurture", "long term", "follow up", "future", "watch"),
    "completed": ("contacted", "conversation", "attempted contact", "spoke"),
    "voicemail": ("voicemail", "voice mail", "left message", "vm"),
    "no_answer": ("dialing", "attempted", "no answer", "contact attempted", "attempting"),
    "not_interested": ("not interested", "lost", "nurture", "cold"),
    "not_qualified": ("not a fit", "not qualified", "unqualified", "disqualified", "bad fit"),
    "do_not_call": ("do not call", "dnc", "lost", "trash"),
    "wrong_number": ("bad number", "wrong number", "trash", "lost"),
}


_NEGATIVE = ("not ", "lost", "no show", "trash", "bad ", "unqualified", "disqualified", "dnc")
_POSITIVE_OUTCOMES = {"meeting_booked", "interested", "qualified", "callback", "completed"}


def suggest_mapping(pipeline: dict) -> dict[str, str]:
    """Best-guess outcome → stage map from stage names (never a won stage). The closest name wins:
    an exact match beats a prefix beats a substring, shorter labels beat longer ones."""
    stages = [st for st in pipeline.get("stages") or [] if st.get("kind") != "won"]
    out: dict[str, str] = {}
    for outcome, hints in _HINTS.items():
        pool = stages
        if outcome in _POSITIVE_OUTCOMES:
            pool = [st for st in stages if st.get("kind") != "lost" and not any(n in st["label"].lower() for n in _NEGATIVE)]
        for h in hints:
            scored = []
            for st in pool:
                lab = st["label"].lower().strip()
                if h not in lab:
                    continue
                scored.append((0 if lab == h else 1 if lab.startswith(h) else 2, len(lab), st["id"]))
            if scored:
                out[outcome] = min(scored)[2]
                break
    return out
