"""
BlackSync CRM (crm.blacksync.ai): the native connection between the calling app and BlackSync's own CRM.

It talks to the CRM's integration API at {workspace}/api/blacksync/v1 with a workspace API token (Bearer). The
contract (paths, fields, paging) is written down in docs/blacksync-crm-api.md; the CRM implements that file.

What it does:
- verify the token and name the workspace,
- find or create the called person (by phone, then email),
- log every finished call as a done "call" activity (summary, outcome, transcript, recording link) on the person
  and on their open lead in the mapped pipeline, idempotent on the call id,
- move the person's lead to the stage mapped to the call result (pipelines and stages come from the CRM),
- install a "BlackSync AI" pipeline whose queue stage the agent calls from, and queue people into it,
- mark do-not-call, import people, and feed Radar (people with their call and activity stats).
"""

from __future__ import annotations

import datetime as dt
import ipaddress
from urllib.parse import urlsplit

from app.services.contacts import normalize_phone
from app.services.crm.http import CrmError, NativeHttp
from app.services.crm.providers import AuthField, Contact, Provider, _parse_time, _should_move, _stage_label

UTC = dt.timezone.utc
DEFAULT_URL = "https://crm.blacksync.ai"
API = "/api/blacksync/v1"
SOURCE = "BlackSync AI"


def _kind(stage: dict) -> str:
    code = str(stage.get("code") or "").lower()
    return code if code in ("won", "lost") else "active"


def _person_contact(p: dict) -> Contact:
    phones = [x.get("value") for x in p.get("contact_numbers") or [] if isinstance(x, dict) and x.get("value")]
    emails = [x.get("value") for x in p.get("emails") or [] if isinstance(x, dict) and x.get("value")]
    org = p.get("organization") or {}
    return Contact(name=p.get("name") or "", phone=normalize_phone(phones[0]) if phones else "",
                   email=emails[0] if emails else "", company=org.get("name") or "" if isinstance(org, dict) else "",
                   external_id=str(p["id"]), created_at=_parse_time(p.get("created_at")),
                   tags=[t if isinstance(t, str) else t.get("name", "") for t in p.get("tags") or []],
                   dnc=bool(p.get("do_not_call")),
                   extra={k: p.get(k) for k in ("last_activity_at", "source") if p.get(k)})


RECONNECT = "Reconnect: get a new key in BlackSync CRM → Settings → BlackSync AI."


class _CrmHttp(NativeHttp):
    """A rejected key reads as one plain step to fix it."""

    async def request(self, method, path, *, params=None, json=None):
        try:
            return await super().request(method, path, params=params, json=json)
        except CrmError as exc:
            if exc.status == 401:
                raise CrmError(RECONNECT, 401) from None
            raise


class BlackSyncCrm(Provider):
    key, name = "blacksync_crm", "BlackSync CRM"
    description = "Push every AI call into your BlackSync CRM: the person, their lead's stage, the summary and transcript."
    docs_url = DEFAULT_URL
    can_new_leads = True
    # One field: the key names its workspace, and the CRM always lives at crm.blacksync.ai.
    auth_fields = [
        AuthField("api_key", "API key", placeholder="bsc_…",
                  help="Paste your key from BlackSync CRM → Settings → BlackSync AI → Create API key."),
    ]

    # ── connection ────────────────────────────────────────────────────────────

    @staticmethod
    def base_url(config: dict) -> str:
        base = str((config or {}).get("instance_url") or "").strip().rstrip("/") or DEFAULT_URL
        try:
            url = urlsplit(base)
        except ValueError:
            raise CrmError("Enter the CRM address like https://crm.blacksync.ai.")
        host = (url.hostname or "").lower()
        ok = (url.scheme == "https" and host and "." in host and not (url.username or url.password or url.query
              or url.fragment or url.path) and url.port in (None, 443)
              and not host.endswith((".localhost", ".local", ".internal")))
        try:
            ok = ok and ipaddress.ip_address(host).is_global
        except ValueError:
            pass
        if not ok:
            raise CrmError("Enter the CRM address like https://crm.blacksync.ai (HTTPS, no path).")
        return base

    def native_http(self, secret, config):
        if not secret or secret != secret.strip() or any(c.isspace() for c in secret):
            raise CrmError("Paste only the API key, without 'Bearer' or spaces.")
        return _CrmHttp(self.base_url(config) + API, headers={"Authorization": f"Bearer {secret}"})

    async def verify(self, http, config):
        me = (await http.request("GET", "/me")).get("data") or {}
        ws, user = me.get("workspace") or {}, me.get("user") or {}
        label = " · ".join(x for x in (ws.get("name"), user.get("email") or user.get("name")) if x)
        return label or "BlackSync CRM"

    # ── people ────────────────────────────────────────────────────────────────

    async def _find(self, http, **query) -> dict | None:
        rows = (await http.request("GET", "/persons", params={**query, "limit": 1})).get("data") or []
        return rows[0] if rows else None

    async def find_or_create(self, http, config, c, create):
        phone = normalize_phone(c.phone)
        found = (await self._find(http, phone=phone) if phone else None) or \
                (await self._find(http, email=c.email) if c.email else None)
        if found:
            return str(found["id"])
        if not create:
            return None
        body = {"name": c.name or phone or c.email, "source": SOURCE,
                "contact_numbers": [{"value": phone, "label": "mobile"}] if phone else [],
                "emails": [{"value": c.email, "label": "work"}] if c.email else []}
        if c.company:
            body["organization_name"] = c.company
        created = (await http.request("POST", "/persons", json=body)).get("data") or {}
        if not created.get("id"):
            raise CrmError("BlackSync CRM didn't return the new person.")
        return str(created["id"])

    async def mark_dnc(self, http, config, external_id):
        await http.request("PATCH", f"/persons/{external_id}", json={"do_not_call": True})

    async def list_contacts(self, http, config, limit=500, since=None, filters=None):
        out, cursor = [], None
        params: dict = {"order": "created_at_desc"}
        if since:
            params["created_since"] = since.astimezone(UTC).isoformat()
        f = filters or {}
        for key in ("tag", "pipeline_id", "stage_id"):
            vals = f.get(key)
            if vals:
                params[key] = ",".join(vals) if isinstance(vals, list) else str(vals)
        while len(out) < limit:
            page = await http.request("GET", "/persons", params={**params, "limit": min(100, limit - len(out)),
                                                                 **({"cursor": cursor} if cursor else {})})
            rows = page.get("data") or []
            out += [c for c in (_person_contact(p) for p in rows) if c.phone]
            cursor = (page.get("meta") or {}).get("next_cursor")
            if not rows or not cursor:
                break
        return out[:limit]

    async def import_options(self, http, config):
        opts = []
        tags = (await http.request("GET", "/tags")).get("data") or []
        if tags:
            opts.append({"key": "tag", "label": "Tags", "type": "multi",
                         "options": [{"value": str(t["id"]), "label": t.get("name") or str(t["id"])} for t in tags]})
        pipes = await self.pipelines(http, config)
        stages = [{"value": st["id"], "label": f"{p['name']} · {st['label']}"} for p in pipes for st in p["stages"]]
        if stages:
            opts.append({"key": "stage_id", "label": "Pipeline stage", "type": "multi", "options": stages})
        return opts

    async def context(self, http, config, external_id):
        acts = (await http.request("GET", "/activities", params={"person_id": external_id, "limit": 5})).get("data") or []
        lines = []
        for a in acts:
            when = (_parse_time(a.get("created_at")) or dt.datetime.now(UTC)).strftime("%b %d")
            text = " ".join(str(a.get("comment") or a.get("title") or "").split())[:200]
            if text:
                lines.append(f"{when} {a.get('type') or 'note'}: {text}")
        return "\n".join(lines)

    # ── calls ─────────────────────────────────────────────────────────────────

    async def log_call(self, http, config, external_id, call):
        start = (call.started_at or dt.datetime.now(UTC)).astimezone(UTC)
        end = start + dt.timedelta(seconds=int(call.duration_seconds or 0))
        lead = await self._open_lead(http, external_id)  # the note also shows on their open lead
        await http.request("POST", "/activities", json={
            "type": "call", "external_id": f"blacksync-call-{call.call_id}", "is_done": True,
            "title": f"AI call: {call.outcome_label}", "comment": call.note(),
            "person_id": int(external_id) if str(external_id).isdigit() else external_id,
            "lead_id": lead.get("id") if lead else None,
            "schedule_from": start.isoformat(), "schedule_to": end.isoformat(),
            "additional": {"outcome": call.outcome, "outcome_label": call.outcome_label, "direction": call.direction,
                           "duration_seconds": int(call.duration_seconds or 0), "agent": call.agent_name,
                           "summary": call.summary, "transcript": call.transcript, "call_url": call.url,
                           "recording_url": call.recording_url or None,
                           "meeting_time": call.meeting_time, "meeting_link": call.meeting_link,
                           "connected": call.connected}})

    # ── pipelines ─────────────────────────────────────────────────────────────

    pipeline_noun = "lead"
    can_install = True

    async def pipelines(self, http, config):
        pipes = (await http.request("GET", "/pipelines")).get("data") or []
        return [{"id": str(p["id"]), "name": p.get("name") or "Pipeline",
                 "stages": [{"id": str(st["id"]), "label": st.get("name") or str(st["id"]), "kind": _kind(st)}
                            for st in sorted(p.get("stages") or [], key=lambda s: s.get("sort_order") or 0)]}
                for p in pipes]

    async def _open_lead(self, http, person_id, pipeline_id=None) -> dict | None:
        params = {"person_id": person_id, "status": "open", "limit": 1}
        if pipeline_id:
            params["pipeline_id"] = pipeline_id
        rows = (await http.request("GET", "/leads", params=params)).get("data") or []
        return rows[0] if rows else None

    async def set_stage(self, http, config, external_id, pipeline, stage_id, *, create, forward_only, name=""):
        label = _stage_label(pipeline, stage_id)
        lead = await self._open_lead(http, external_id, pipeline["id"])
        if lead:
            if not _should_move(pipeline, str(lead.get("stage_id")), stage_id, forward_only):
                return None
            await http.request("PATCH", f"/leads/{lead['id']}", json={"stage_id": stage_id})
            return f"Lead moved to {label}"
        if not create:
            return None
        await http.request("POST", "/leads", json={"title": f"{name or 'Contact'} ({SOURCE})", "person_id": external_id,
                                                  "pipeline_id": pipeline["id"], "stage_id": stage_id, "source": SOURCE})
        return f"Lead created in {label}"

    async def install_pipeline(self, http, config, name, stages):
        body = {"name": name, "stages": [{"code": st["key"] if st.get("kind") == "active" else st["kind"],
                                          "name": st["label"]} for st in stages]}
        pipe = (await http.request("PUT", "/pipelines/by-name", json=body)).get("data") or {}
        have = {(st.get("name") or "").lower(): st for st in pipe.get("stages") or []}
        out = []
        for st in stages:
            found = have.get(st["label"].lower())
            if not found:
                raise CrmError(f"BlackSync CRM didn't create the stage {st['label']}.")
            out.append({"id": str(found["id"]), "label": st["label"], "kind": st.get("kind", "active"), "key": st["key"]})
        return {"id": str(pipe["id"]), "name": name, "stages": out}

    async def queued(self, http, config, stage_id, limit=10):
        rows = (await http.request("GET", "/leads", params={"stage_id": stage_id, "status": "open", "limit": limit,
                                                            "include": "person"})).get("data") or []
        out = []
        for lead in rows:
            person = lead.get("person") or {}
            if not person.get("id"):
                continue
            c = _person_contact(person)
            out.append({"deal_id": str(lead["id"]), "external_id": str(person["id"]), "contact": c if c.phone else None})
        return out

    async def move_deal(self, http, config, deal_id, stage_id):
        await http.request("PATCH", f"/leads/{deal_id}", json={"stage_id": stage_id})

    async def enqueue(self, http, config, external_id, pipeline, stage_id):
        lead = await self._open_lead(http, external_id, pipeline["id"])
        if lead:
            if str(lead.get("stage_id")) != stage_id:
                await self.move_deal(http, config, str(lead["id"]), stage_id)
            return str(lead["id"])
        created = (await http.request("POST", "/leads", json={
            "title": f"{SOURCE} call", "person_id": external_id, "pipeline_id": pipeline["id"], "stage_id": stage_id,
            "source": SOURCE})).get("data") or {}
        return str(created["id"])

    async def deal_stage(self, http, config, deal_id):
        lead = (await http.request("GET", f"/leads/{deal_id}")).get("data") or {}
        return str(lead["stage_id"]) if lead.get("stage_id") is not None else None

    # ── Radar ─────────────────────────────────────────────────────────────────

    can_scan = True

    async def scan_signals(self, http, config, limit=1000, quick=False, depth="", cursor=None, state=None):
        from app.services.crm.radar import Signals

        order = "created_at_asc" if depth == "old" else "last_activity_desc"
        out, nxt = [], cursor
        while len(out) < limit:
            page = await http.request("GET", "/persons", params={
                "include": "stats,lead", "order": order, "limit": min(100, limit - len(out)),
                **({"cursor": nxt} if nxt else {})})
            rows = page.get("data") or []
            for p in rows:
                c = _person_contact(p)
                if not c.phone:
                    continue
                st, lead = p.get("stats") or {}, p.get("lead") or {}
                out.append(Signals(
                    external_id=c.external_id, name=c.name, phone=c.phone, company=c.company, email=c.email,
                    created_at=c.created_at, last_activity_at=_parse_time(p.get("last_activity_at")),
                    last_inbound_at=_parse_time(st.get("last_inbound_at")), inbound_kind=st.get("last_inbound_kind") or "",
                    calls=int(st.get("calls") or 0), connected_calls=int(st.get("connected_calls") or 0),
                    last_call_at=_parse_time(st.get("last_call_at")), last_call_result=st.get("last_call_result") or "",
                    deal_stage=lead.get("stage_name") or "", deal_open=lead.get("status") == "open",
                    deal_updated_at=_parse_time(lead.get("updated_at")),
                    won_at=_parse_time(lead.get("closed_at")) if lead.get("status") == "won" else None,
                    source=p.get("source") or "", tags=c.tags, dnc=c.dnc, calls_known="calls" in st))
            nxt = (page.get("meta") or {}).get("next_cursor")
            if not rows or not nxt or quick:
                break
        if state is not None:
            state["next"] = nxt
        return out[:limit]
