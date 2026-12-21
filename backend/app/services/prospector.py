"""
Prospector — find B2B people (titles, industries, company size, place) and their work email and direct phone.

Data comes through Treg (treg.to): people search on Crustdata (a ranked, plain-language search over professional
profiles), then Treg's routed email and phone finders, each checked (email deliverability, phone owner's name).

Customers pay from the Lead Finder lookup balance, per person delivered: a profile price, plus the email and phone
prices only when one is found. Every account gets a few free contacts once. A run holds the worst case first, then
keeps what was actually delivered and gives the rest back, the same way property lookups do.

A "lead agent" (ProspectAgent) is a saved search that runs once, daily or weekly and only ever delivers people the
account hasn't had before. People with a phone become contacts (optionally in a campaign and the connected CRMs).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import re
import time
import uuid
from collections import defaultdict, deque

import httpx
import structlog
from sqlalchemy import func, or_, select

from app.config import settings
from app.models.account import Organization
from app.models.billing import LookupBalanceTransaction
from app.models.lead import Lead
from app.models.prospector import Prospect, ProspectAgent
from app.services import secret_store
from app.services.billing import lookups as pay
from app.services.billing import settings_store

log = structlog.get_logger(__name__)

BASE = "https://treg.to"
SEARCH_TOOL = "crustdata.people.search"
EMAIL_TOOL = "treg.people.email.find"
PHONE_TOOL = "treg.people.phone.find"
# Most a single lookup may cost us. Treg tries cheap providers first and climbs to pricier ones while they miss;
# without a low cap one hard-to-find person can cost 20¢+ (seen: Limadata at $0.20 when no LinkedIn URL was known).
PHONE_MAX_USD = 0.06
EMAIL_MAX_USD = 0.03
SCHEDULES = ("once", "daily", "weekly")
PREVIEW_MAX = 5
PREVIEWS_PER_DAY = 40          # free sample searches per account per day (they cost us ~1¢ a row)
_FIT_OK = {"strong", "good", "moderate", "medium", "partial", None, ""}


class ProspectorError(Exception):
    """A problem to show the user in plain words."""


def api_key() -> str:
    return (settings.treg_api_key or secret_store.get("treg_api_key") or "").strip()


def enabled() -> bool:
    return bool(api_key())


# ── Treg ──────────────────────────────────────────────────────────────────────


async def _call(tool_id: str, body: dict, *, max_cost_usd: float | None = None, timeout: float = 60.0) -> tuple[dict, int]:
    """POST one Treg catalog tool. Returns (json, cost in micro-dollars)."""
    key = api_key()
    if not key:
        raise ProspectorError("Prospector isn't set up yet. A BlackSync admin needs to add the data key.")
    headers = {"X-Treg-Token": key, "content-type": "application/json"}
    if max_cost_usd is not None:
        headers["X-Treg-Route-Max-Cost"] = f"{max_cost_usd:.2f}"
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            r = await client.post(f"{BASE}/call/{tool_id}", json=body, headers=headers)
    except httpx.HTTPError as exc:
        log.warning("treg_unreachable", tool=tool_id, error=type(exc).__name__)
        raise ProspectorError("The lead data service didn't answer. Try again in a minute.") from exc
    cost = int(r.headers.get("x-treg-cost-micro") or 0)
    if r.status_code in (401, 403):
        log.error("treg_auth_failed", status=r.status_code)
        raise ProspectorError("Prospector's data key was refused. A BlackSync admin needs to update it.")
    if r.status_code == 402:
        log.error("treg_out_of_funds")
        raise ProspectorError("Prospector is temporarily out of data credit. BlackSync has been told; try again later.")
    if r.status_code == 451:
        return {}, cost  # the person opted out of being looked up
    if r.status_code >= 400:
        log.warning("treg_call_failed", tool=tool_id, status=r.status_code, body=r.text[:300])
        raise ProspectorError("The lead data service had a problem with that search. Try again or reword it.")
    try:
        return r.json(), cost
    except ValueError:
        return {}, cost


def _clean(s) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip()


def person_key(row: dict) -> str:
    url = (row.get("linkedin_url") or "").lower().rstrip("/")
    m = re.search(r"linkedin\.com/in/([^/?#]+)", url)
    if m:
        return f"li:{m.group(1)}"[:255]
    return f"nc:{_clean(row.get('name')).lower()}|{_clean(row.get('company')).lower()}"[:255]


def _domain(url: str) -> str:
    d = re.sub(r"^https?://", "", (url or "").strip().lower()).split("/")[0]
    return d[4:] if d.startswith("www.") else d


def normalize(profile: dict) -> dict:
    """One Crustdata profile as the row Prospector keeps (no contact details yet)."""
    b = profile.get("basic_profile") or {}
    jobs = ((profile.get("experience") or {}).get("employment_details") or {}).get("current") or [{}]
    job = next((j for j in jobs if j.get("is_default")), jobs[0]) or {}
    loc = b.get("location") or {}
    social = (profile.get("social_handles") or {}).get("professional_network_identifier") or {}
    row = {
        "name": _clean(b.get("name")),
        "title": _clean(b.get("current_title") or job.get("title")),
        "company": _clean(job.get("name")),
        "company_domain": _domain(job.get("company_website") or ""),
        "location": _clean(loc.get("full_location") or loc.get("raw")),
        "linkedin_url": _clean(social.get("profile_url")),
        "headcount": job.get("company_headcount_latest"),
        "industry": ((job.get("company_industries") or [None])[0]) or job.get("company_professional_network_industry"),
        "company_hq": job.get("company_hq_location"),
        "fit": profile.get("fit"),
    }
    row["key"] = person_key(row)
    return row


async def search(query: str, limit: int, cursor: str | None = None) -> tuple[list[dict], str | None, int]:
    body: dict = {"search": {"query": query[:500]}, "limit": max(1, min(int(limit), 100))}
    if cursor:
        body["cursor"] = cursor
    data, cost = await _call(SEARCH_TOOL, body, timeout=90.0)
    rows = [normalize(p) for p in (data.get("profiles") or []) if isinstance(p, dict)]
    rows = [r for r in rows if r["name"] and (r.get("fit") in _FIT_OK)]
    return rows, data.get("next_cursor") or None, cost


def _identity(row: dict) -> dict:
    body = {}
    if row.get("linkedin_url"):
        body["linkedin_url"] = row["linkedin_url"]
    if row.get("name"):
        body["full_name"] = row["name"]
    if row.get("company_domain"):
        body["domain"] = row["company_domain"]
    return body


async def find_email(row: dict) -> tuple[str, int]:
    body = _identity(row)
    if not (body.get("linkedin_url") or (body.get("domain") and body.get("full_name"))):
        return "", 0
    data, cost = await _call(EMAIL_TOOL, body, max_cost_usd=EMAIL_MAX_USD)
    out = data.get("output") or {}
    email = _clean(out.get("email"))
    verdict = ((data.get("_treg") or {}).get("verification") or {}).get("verdict")
    if verdict in ("invalid", "undeliverable"):
        email = ""
    return (email if "@" in email else ""), cost


async def find_phone(row: dict, max_usd: float | None = None) -> tuple[str, int]:
    from app.services.contacts import normalize_phone

    body = _identity(row)
    if not (body.get("linkedin_url") or (body.get("domain") and body.get("full_name"))):
        return "", 0
    data, cost = await _call(PHONE_TOOL, body, max_cost_usd=max_usd or PHONE_MAX_USD)
    raw = _clean((data.get("output") or {}).get("phone"))
    verdict = ((data.get("_treg") or {}).get("verification") or {}).get("verdict")
    if not raw or verdict in ("mismatch", "dead", "no_match"):
        return "", cost
    phone = normalize_phone(raw)
    return (phone if len(phone) >= 11 else ""), cost


# ── Pricing and limits ────────────────────────────────────────────────────────


async def prices(db) -> dict:
    cfg = await settings_store.get_all(db)
    return {"profile_cents": int(cfg["prospect_profile_cents"]), "email_cents": int(cfg["prospect_email_cents"]),
            "phone_cents": int(cfg["prospect_phone_cents"]), "free_contacts": int(cfg["prospect_free_contacts"]),
            "max_per_run": int(cfg["prospect_max_per_run"]), "monthly_cap_cents": int(cfg["prospect_monthly_cap_cents"]),
            "deep_max_cents": int(cfg["prospect_deep_max_cents"]), "deep_markup_cents": int(cfg["prospect_deep_markup_cents"])}


def unit_max(p: dict, want_email: bool, want_phone: bool) -> int:
    return p["profile_cents"] + (p["email_cents"] if want_email else 0) + (p["phone_cents"] if want_phone else 0)


def _month_start(now: dt.datetime | None = None) -> dt.datetime:
    now = now or dt.datetime.now(dt.timezone.utc)
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


async def spent_this_month(db, org_id, agent_id=None) -> int:
    q = select(func.coalesce(func.sum(Prospect.charged_cents), 0)).where(
        Prospect.org_id == org_id, Prospect.created_at >= _month_start())
    if agent_id is not None:
        q = q.where(Prospect.agent_id == agent_id)
    return int((await db.execute(q)).scalar_one() or 0)


async def free_left(db, org_id, p: dict) -> int:
    used = (await db.execute(select(func.count()).select_from(Prospect).where(
        Prospect.org_id == org_id, Prospect.free.is_(True)))).scalar_one()
    return max(0, p["free_contacts"] - int(used or 0))


async def status(db, org: Organization) -> dict:
    p = await prices(db)
    await db.refresh(org, ["lookup_balance_cents"])
    return {"enabled": enabled(), "balance_cents": org.lookup_balance_cents or 0,
            "free_contacts_left": await free_left(db, org.id, p),
            "spent_this_month_cents": await spent_this_month(db, org.id),
            "monthly_cap_cents": p["monthly_cap_cents"], "max_per_run": p["max_per_run"],
            "price_cents": {"profile": p["profile_cents"], "email": p["email_cents"], "phone": p["phone_cents"],
                            "full_contact": unit_max(p, True, True)},
            "charged_when": "Per person delivered: the profile price always, email and phone only when found.",
            "deep_search": {"max_each_cents": p["deep_max_cents"] + p["deep_markup_cents"],
                            "how": f"For people the standard lookup found no number for: our data cost + "
                                   f"{p['deep_markup_cents']}¢, only when a number is found."},
            "deep_search_waiting": await deep_waiting(db, org.id)}


_previews: dict[str, deque] = defaultdict(deque)


def _preview_allowed(org_id) -> bool:
    q, now = _previews[str(org_id)], time.monotonic()
    while q and now - q[0] > 86400:
        q.popleft()
    if len(q) >= PREVIEWS_PER_DAY:
        return False
    q.append(now)
    return True


async def preview(db, org: Organization, query: str, limit: int = PREVIEW_MAX) -> dict:
    """A free look at who a search finds (no email or phone), to tune the search before paying."""
    query = _clean(query)
    if len(query) < 6:
        raise ProspectorError("Describe who to find: role, industry, company size and place.")
    if not _preview_allowed(org.id):
        raise ProspectorError("That's a lot of sample searches today. Save the search as a lead agent to run it.")
    rows, _, cost = await search(query, max(1, min(limit, PREVIEW_MAX)))
    log.info("prospector_preview", org_id=str(org.id), rows=len(rows), cost_micro=cost)
    known = await _known_keys(db, org.id, [r["key"] for r in rows])
    return {"people": [{k: r.get(k) for k in ("name", "title", "company", "company_domain", "location", "industry",
                                               "headcount", "linkedin_url")} | {"already_yours": r["key"] in known}
                       for r in rows],
            "note": "Sample only: email and phone are found when the search runs as a lead agent."}


async def _known_keys(db, org_id, keys: list[str]) -> set[str]:
    if not keys:
        return set()
    return set((await db.execute(select(Prospect.person_key).where(
        Prospect.org_id == org_id, Prospect.person_key.in_(keys)))).scalars().all())


# ── Running an agent ──────────────────────────────────────────────────────────


def next_run(schedule: str, after: dt.datetime) -> dt.datetime | None:
    return {"daily": after + dt.timedelta(days=1), "weekly": after + dt.timedelta(days=7)}.get(schedule)


_run_locks: dict = {}


async def run(db, agent: ProspectAgent, *, limit: int | None = None, user_id=None) -> dict:
    """Find up to `limit` (default agent.per_run) new people, charge for them and deliver them. Commits."""
    lock = _run_locks.setdefault(agent.id, asyncio.Lock())
    if lock.locked():
        return {"status": "already_running"}
    async with lock:
        return await _run(db, agent, limit=limit, user_id=user_id)


async def _run(db, agent: ProspectAgent, *, limit: int | None, user_id) -> dict:
    org = await db.get(Organization, agent.org_id)
    p = await prices(db)
    want = max(1, min(int(limit or agent.per_run or 25), p["max_per_run"]))
    unit = unit_max(p, agent.want_email, agent.want_phone)
    free = await free_left(db, org.id, p)

    # Budget: the account-wide monthly cap, the agent's own cap, and the lookup balance.
    budget = p["monthly_cap_cents"] - await spent_this_month(db, org.id) if p["monthly_cap_cents"] else 10**9
    if agent.monthly_cap_cents:
        budget = min(budget, agent.monthly_cap_cents - await spent_this_month(db, org.id, agent.id))
    await db.refresh(org, ["lookup_balance_cents"])
    balance = org.lookup_balance_cents or 0
    paid = 0 if unit == 0 else max(0, min(want - min(free, want), budget // unit, balance // unit))
    target = min(want, free + paid)
    if target <= 0:
        reason = ("monthly_cap" if budget < unit else "insufficient_balance")
        msg = ("This month's Prospector spending limit is reached." if reason == "monthly_cap" else
               "The lead balance is too low. Add funds under Billing & Usage → Lead lookups.")
        agent.last_result = {"status": reason, "message": msg, "at": dt.datetime.now(dt.timezone.utc).isoformat()}
        agent.last_run_at = dt.datetime.now(dt.timezone.utc)
        agent.next_run_at = next_run(agent.schedule, agent.last_run_at)
        await db.commit()
        return {"status": reason, "message": msg, "balance_cents": balance, "price_per_contact_cents": unit}
    held = paid * unit
    if held:
        await pay.hold_cents(db, org, held)

    delivered: list[Prospect] = []
    our_cost = 0
    charged = 0
    try:
        candidates, cursor, cost = await _new_people(db, org.id, agent, target)
        our_cost += cost
        sem = asyncio.Semaphore(5)

        async def enrich(row: dict) -> dict:
            nonlocal our_cost
            async with sem:
                email = phone = ""
                if agent.want_email:
                    try:
                        email, c = await find_email(row)
                        our_cost += c
                    except ProspectorError:
                        pass
                if agent.want_phone:
                    try:
                        phone, c = await find_phone(row)
                        our_cost += c
                    except ProspectorError:
                        pass
                return {**row, "email": email, "phone": phone}

        rows = await asyncio.gather(*(enrich(r) for r in candidates[:target]))
        free_now = free
        for r in rows:
            is_free = free_now > 0
            price = 0 if is_free else (p["profile_cents"] + (p["email_cents"] if r["email"] else 0)
                                       + (p["phone_cents"] if r["phone"] else 0))
            if is_free:
                free_now -= 1
            charged += price
            pr = Prospect(org_id=org.id, agent_id=agent.id, person_key=r["key"], name=r["name"][:200],
                          title=(r.get("title") or "")[:200], company=(r.get("company") or "")[:200],
                          company_domain=(r.get("company_domain") or "")[:200], location=(r.get("location") or "")[:200],
                          linkedin_url=(r.get("linkedin_url") or "")[:300], email=r["email"][:320], phone=r["phone"][:40],
                          details={**{k: r.get(k) for k in ("industry", "headcount", "company_hq", "fit")},
                                   **({"deep": "available"} if agent.want_phone and not r["phone"]
                                      and (r.get("linkedin_url") or r.get("company_domain")) else {})},
                          charged_cents=price, free=is_free)
            db.add(pr)
            delivered.append(pr)
        await db.flush()
        await _to_contacts(db, org.id, agent, delivered)
    except Exception:
        await db.rollback()
        if held:
            await pay.release_cents(db, org, held)
            await db.commit()
        raise

    if held - charged > 0:
        await pay.release_cents(db, org, held - charged)
    if charged:
        await db.flush()
        bal = (await db.execute(select(Organization.lookup_balance_cents).where(Organization.id == org.id))).scalar_one() or 0
        db.add(LookupBalanceTransaction(org_id=org.id, amount_cents=-charged, balance_after_cents=bal, kind="prospect",
                                        note=f"Prospector: {len(delivered)} people ({agent.name})"[:500],
                                        created_by=user_id))
    now = dt.datetime.now(dt.timezone.utc)
    agent.cursor = cursor
    agent.last_run_at = now
    agent.next_run_at = next_run(agent.schedule, now) if agent.status == "active" else None
    agent.found_total = (agent.found_total or 0) + len(delivered)
    agent.spent_cents = (agent.spent_cents or 0) + charged
    result = {"status": "ok", "found": len(delivered), "with_phone": sum(1 for d in delivered if d.phone),
              "with_email": sum(1 for d in delivered if d.email), "charged_cents": charged,
              "free_used": sum(1 for d in delivered if d.free), "added_to_contacts": sum(1 for d in delivered if d.contact_id),
              "at": now.isoformat()}
    deep_n = sum(1 for d in delivered if (d.details or {}).get("deep") == "available")
    if deep_n:
        each = p["deep_max_cents"] + p["deep_markup_cents"]
        result["deep_search_available"] = {
            "people": deep_n, "max_each_cents": each, "max_total_cents": deep_n * each,
            "note": f"No number came back from the standard lookup for {deep_n}. A deep search can try pricier sources: "
                    f"up to {each}¢ each, charged only when a number is found. Ask the user before running it."}
    if not delivered:
        result["message"] = "No new people matched this time. Try a broader search."
    agent.last_result = result
    agent.updated_at = now
    await db.commit()
    log.info("prospector_run", org_id=str(org.id), agent_id=str(agent.id), found=len(delivered),
             charged_cents=charged, our_cost_micro=our_cost)
    return {**result, "people": [prospect_out(d) for d in delivered]}


# ── Deep search: pricier sources for people the standard lookup found no number for ──


async def deep_waiting(db, org_id, agent_id=None) -> int:
    return len(await _deep_rows(db, org_id, agent_id, 1000))


async def _deep_rows(db, org_id, agent_id, limit: int) -> list[Prospect]:
    q = select(Prospect).where(Prospect.org_id == org_id, Prospect.phone == "")
    if agent_id:
        q = q.where(Prospect.agent_id == agent_id)
    rows = (await db.execute(q.order_by(Prospect.created_at.desc()).limit(2000))).scalars().all()
    return [r for r in rows if (r.details or {}).get("deep") == "available"][:limit]


async def deep_search(db, org: Organization, *, agent_id=None, limit: int = 25, max_each_cents: int,
                      user_id=None) -> dict:
    """Try pricier sources for people with no number yet. Each found number costs our data cost (rounded up to a
    cent) + the markup, never more than `max_each_cents` (what the user approved); nothing when none is found."""
    p = await prices(db)
    cap_cents = min(p["deep_max_cents"], max(0, max_each_cents - p["deep_markup_cents"]))
    if cap_cents <= 0:
        raise ProspectorError("That price is too low for a deep search.")
    each = cap_cents + p["deep_markup_cents"]
    rows = await _deep_rows(db, org.id, agent_id, max(1, min(limit, 100)))
    if not rows:
        return {"status": "nothing_to_search", "message": "Everyone already has a number or was already deep-searched."}
    await db.refresh(org, ["lookup_balance_cents"])
    n = min(len(rows), (org.lookup_balance_cents or 0) // each)
    if n <= 0:
        return {"status": "insufficient_balance", "needed_cents": each,
                "message": "The lead balance is too low. Add funds under Billing & Usage → Lead lookups."}
    rows = rows[:n]
    held = n * each
    await pay.hold_cents(db, org, held)
    charged = our_cost = 0
    found: list[Prospect] = []
    sem = asyncio.Semaphore(5)

    async def look(pr: Prospect) -> tuple[Prospect, str, int]:
        async with sem:
            row = {"name": pr.name, "linkedin_url": pr.linkedin_url, "company_domain": pr.company_domain}
            try:
                phone, c = await find_phone(row, max_usd=cap_cents / 100)
            except ProspectorError:
                phone, c = "", 0
            return pr, phone, c

    try:
        for pr, phone, c in await asyncio.gather(*(look(r) for r in rows)):
            our_cost += c
            details = dict(pr.details or {})
            if phone:
                price = min(each, -(-c // 10_000) + p["deep_markup_cents"])
                pr.phone, pr.charged_cents = phone[:40], (pr.charged_cents or 0) + price
                details["deep"] = "found"
                charged += price
                found.append(pr)
            else:
                details["deep"] = "not_found"
            pr.details = details
        await db.flush()
        by_agent: dict = {}
        for pr in found:
            by_agent.setdefault(pr.agent_id, []).append(pr)
        for aid, people in by_agent.items():
            agent = await db.get(ProspectAgent, aid) if aid else None
            if agent:
                await _to_contacts(db, org.id, agent, [x for x in people if not x.contact_id])
    except Exception:
        await db.rollback()
        await pay.release_cents(db, org, held)
        await db.commit()
        raise
    if held - charged > 0:
        await pay.release_cents(db, org, held - charged)
    if charged:
        await db.flush()
        bal = (await db.execute(select(Organization.lookup_balance_cents).where(Organization.id == org.id))).scalar_one() or 0
        db.add(LookupBalanceTransaction(org_id=org.id, amount_cents=-charged, balance_after_cents=bal, kind="prospect",
                                        note=f"Prospector deep search: {len(found)} numbers found"[:500], created_by=user_id))
    await db.commit()
    log.info("prospector_deep_search", org_id=str(org.id), tried=n, found=len(found), charged_cents=charged,
             our_cost_micro=our_cost)
    return {"status": "ok", "searched": n, "found": len(found), "charged_cents": charged,
            "people": [prospect_out(x) for x in found]}


async def _new_people(db, org_id, agent: ProspectAgent, target: int) -> tuple[list[dict], str | None, int]:
    """Search pages until `target` people the account hasn't had yet (or 4 pages)."""
    out: list[dict] = []
    seen: set[str] = set()
    cursor, cost = agent.cursor, 0
    for _ in range(4):
        rows, nxt, c = await search(agent.query, min(100, max(10, (target - len(out)) * 2)), cursor)
        cost += c
        known = await _known_keys(db, org_id, [r["key"] for r in rows])
        for r in rows:
            if r["key"] in known or r["key"] in seen:
                continue
            seen.add(r["key"])
            out.append(r)
        cursor = nxt
        if len(out) >= target or not nxt:
            break
    return out[:target], cursor, cost


async def _to_contacts(db, org_id, agent: ProspectAgent, people: list[Prospect]) -> None:
    """People with a phone become contacts (no duplicates), in the agent's campaign and CRMs when set."""
    from app.models.campaign import Campaign

    campaign = None
    if agent.campaign_id:
        campaign = await db.get(Campaign, agent.campaign_id)
        if campaign is None or campaign.org_id != org_id:
            campaign = None
    tags = ["Prospector", *[str(t)[:40] for t in (agent.tags or [])]]
    if agent.name:
        tags.append(agent.name[:40])
    new_leads: list[Lead] = []
    for pr in people:
        if not pr.phone:
            continue
        existing = (await db.execute(select(Lead).where(Lead.org_id == org_id, or_(
            Lead.phone == pr.phone)).limit(1))).scalar_one_or_none()
        if existing:
            pr.contact_id = existing.id
            continue
        lead = Lead(id=uuid.uuid4(), org_id=org_id, name=pr.name or pr.phone, phone=pr.phone, company=pr.company,
                    email=pr.email, role=pr.title, tags=list(dict.fromkeys(tags)), intent_source="prospector",
                    status="new", campaign_id=campaign.id if campaign else None,
                    custom_fields={k: v for k, v in {"title": pr.title, "company": pr.company, "location": pr.location,
                                                      "linkedin": pr.linkedin_url,
                                                      "industry": str((pr.details or {}).get("industry") or "")}.items() if v})
        db.add(lead)
        pr.contact_id = lead.id
        new_leads.append(lead)
        if campaign:
            campaign.total_targets = (campaign.total_targets or 0) + 1
    await db.flush()
    if agent.push_to_crm and new_leads:
        await _push_crm(db, org_id, new_leads)


async def _push_crm(db, org_id, leads: list[Lead]) -> None:
    from app.models.crm import CrmConnection
    from app.services.crm.providers import Contact
    from app.services.crm.sync import http_for

    conns = (await db.execute(select(CrmConnection).where(CrmConnection.org_id == org_id))).scalars().all()
    for conn in conns:
        try:
            p, http = http_for(conn)
        except Exception as exc:
            log.warning("prospector_crm_unavailable", provider=conn.provider, error=str(exc)[:200])
            continue
        for lead in leads:
            try:
                ref = await p.find_or_create(http, conn.config or {}, Contact(
                    name=lead.name, phone=lead.phone, email=lead.email or "", company=lead.company or "",
                    tags=["BlackSync Prospector"]), True)
                if ref:
                    lead.crm_refs = {**(lead.crm_refs or {}), conn.provider: str(ref)}
            except Exception as exc:
                log.warning("prospector_crm_push_failed", provider=conn.provider, error=str(exc)[:200])


def prospect_out(pr: Prospect) -> dict:
    return {"id": str(pr.id), "name": pr.name, "title": pr.title, "company": pr.company, "location": pr.location,
            "email": pr.email or None, "phone": pr.phone or None, "linkedin_url": pr.linkedin_url or None,
            "contact_id": str(pr.contact_id) if pr.contact_id else None, "charged_cents": pr.charged_cents,
            "free": pr.free}


def agent_out(a: ProspectAgent) -> dict:
    return {"id": str(a.id), "name": a.name, "query": a.query, "want_email": a.want_email, "want_phone": a.want_phone,
            "schedule": a.schedule, "per_run": a.per_run, "monthly_cap_cents": a.monthly_cap_cents,
            "campaign_id": str(a.campaign_id) if a.campaign_id else None, "push_to_crm": a.push_to_crm,
            "status": a.status, "next_run_at": a.next_run_at.isoformat() if a.next_run_at else None,
            "last_run_at": a.last_run_at.isoformat() if a.last_run_at else None, "last_result": a.last_result or {},
            "found_total": a.found_total or 0, "spent_cents": a.spent_cents or 0}


# ── Scheduler ─────────────────────────────────────────────────────────────────


async def tick() -> int:
    from app.database import AsyncSessionLocal

    if not enabled():
        return 0
    now = dt.datetime.now(dt.timezone.utc)
    ran = 0
    async with AsyncSessionLocal() as db:
        due = (await db.execute(select(ProspectAgent.id).where(
            ProspectAgent.status == "active", ProspectAgent.next_run_at.is_not(None),
            ProspectAgent.next_run_at <= now).order_by(ProspectAgent.next_run_at).limit(20))).scalars().all()
    for agent_id in due:
        async with AsyncSessionLocal() as db:
            agent = await db.get(ProspectAgent, agent_id)
            if agent is None or agent.status != "active":
                continue
            try:
                await run(db, agent)
                ran += 1
            except Exception as exc:
                await db.rollback()
                agent = await db.get(ProspectAgent, agent_id)
                if agent:
                    # Try again later instead of every tick.
                    agent.next_run_at = now + dt.timedelta(hours=1 if agent.schedule == "once" else 6)
                    agent.last_result = {"status": "error", "message": str(exc)[:300] if isinstance(exc, ProspectorError)
                                         else "Something went wrong; it will try again.", "at": now.isoformat()}
                    await db.commit()
                log.warning("prospector_run_failed", agent_id=str(agent_id), error=str(exc)[:300])
    return ran


def start_worker() -> asyncio.Task:
    async def loop():
        await asyncio.sleep(60)
        while True:
            try:
                await tick()
            except Exception as exc:
                log.warning("prospector_worker_failed", error=str(exc)[:200])
            await asyncio.sleep(300)

    return asyncio.create_task(loop())


def kick(agent_id) -> None:
    """Run one agent now in the background (its own database session)."""
    from app.database import AsyncSessionLocal

    async def go():
        async with AsyncSessionLocal() as db:
            agent = await db.get(ProspectAgent, agent_id)
            if agent is None:
                return
            try:
                await run(db, agent)
            except Exception as exc:
                await db.rollback()
                agent = await db.get(ProspectAgent, agent_id)
                if agent:
                    agent.last_result = {"status": "error", "message": str(exc)[:300] if isinstance(exc, ProspectorError)
                                         else "Something went wrong.", "at": dt.datetime.now(dt.timezone.utc).isoformat()}
                    await db.commit()
                log.warning("prospector_kick_failed", agent_id=str(agent_id), error=str(exc)[:300])

    asyncio.create_task(go())
