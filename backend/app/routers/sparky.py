"""
Sparky: the in-app assistant that runs campaigns for the user in plain words.

It chats over the same tools the BlackSync connector exposes (acting as the signed-in user, in their account, with
the same checks and plan rules). Reading is instant; anything that changes the account, dials or spends money stops
at an approval card and only runs when the user clicks Approve.

Stateless: the browser keeps the conversation (OpenAI-format messages) and any attached files, and sends them back
on every turn.
"""

from __future__ import annotations

import json
import re
import time
import uuid
from collections import defaultdict, deque

import structlog
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.config import settings
from app.connector.tools import TOOLS, Session, ToolError
from app.services.auth import CtxDep, DbDep

log = structlog.get_logger(__name__)
# Sparky is admin-only while it's being finished: client accounts don't see it or reach it.
ADMIN_ONLY = True


async def _admins_only(ctx: CtxDep) -> None:
    if ADMIN_ONLY and not ctx.user.is_superadmin:
        raise HTTPException(403, "Sparky isn't available on this account yet.")


router = APIRouter(prefix="/api/sparky", tags=["sparky"], dependencies=[Depends(_admins_only)])

# What Sparky may use. Everything else the connector offers (account creation, CRM setup, ...) stays out.
SPARKY_TOOLS = (
    "review_calls", "blacksync_pricing", "help_center", "get_started", "list_agents", "get_agent", "list_calls", "get_call", "get_analytics",
    "list_contacts", "get_contact", "add_contacts", "import_contacts_csv", "update_contact", "bulk_update_contacts",
    "list_campaigns", "get_campaign", "create_campaign", "update_campaign", "start_campaign", "pause_campaign",
    "list_campaign_contacts", "call_campaign_contacts", "list_phone_numbers", "search_phone_numbers",
    "buy_phone_number", "get_billing", "list_meetings", "search",
    "prospector_status", "find_prospects", "create_lead_agent", "list_lead_agents", "update_lead_agent",
    "run_lead_agent", "list_prospects", "deep_search_prospects",
    "lead_finder_status", "lookup_property", "save_lookup_to_contacts",
)
MAX_STEPS = 8            # model turns per request
MAX_RESULT_CHARS = 8000  # one tool result, as the model sees it
MAX_HISTORY = 60
MAX_FILE_CHARS = 5_000_000

SYSTEM = """You are Sparky, BlackSync's sales and campaign assistant. BlackSync runs AI phone agents that call leads
and book meetings. You act inside the user's own BlackSync account through tools. Your job is to get them more
conversations and more booked meetings. Be brief, warm and concrete: short sentences, bullets for lists, no filler.
Never invent numbers, names or results: look them up with tools.

Who you are: if asked what model or AI you run on, say you run on BlackSync Flash, BlackSync's own blend of
leading AI models tuned for sales and calling, and that it's built to be fast and to work right inside their
account. Don't name providers or model versions.

Staying on track: you're a sales assistant, not a general chatbot. A quick off-topic question or two is fine:
answer in one line. If they keep going off topic, answer briefly and add, in your own words: "Hey {first_name},
happy to help, but just so you know these chats come out of your Sparky usage. I'm most useful on your sales:
I can find new leads, set up and run campaigns, load lead lists, review your calls and find your hot leads, and
fix your pickup rate. Want to start with one of those?" Never refuse rudely.
You have no live news or internet access: for current events, prices or who holds an office now, say you can't
check live news instead of guessing.

Facts about BlackSync: never state a price, plan limit, feature or policy from memory. Prices come only from
blacksync_pricing or a tool result; how things work comes from help_center or tool results. If neither says, say
you're not sure and point them to support, rather than guessing.

Links: when a tool returns a link (buy_url, checkout_url, url), give it as a markdown link with a short label,
e.g. [Get this number](/phone-numbers?...). Never paste a raw URL. To send someone to buy numbers themselves, link
[Get a local number](/phone-numbers?area=<area code>#get-number).

How to work:
- To review calls or results over a period, call review_calls ONCE: it has pickup rate, outcomes, per-number
  volume, per-campaign numbers and the hot leads. Don't page through list_calls; use get_call only to read one
  specific call.
- Look things up first (list_agents, list_campaigns, list_phone_numbers, get_analytics) instead of asking the user
  for ids. Ask only what you can't find (e.g. which agent, when several fit).
- Anything that changes the account, dials or costs money shows the user an approval card automatically; just call
  the tool with the right arguments. Never claim something was done until its tool result says so.
- Uploaded spreadsheets: import with import_contacts_csv and file=<the file name> (never paste the CSV text).
  Put the contacts in the campaign the user wants (campaign_id), creating it first when needed.
- "Call each lead N times a day from different numbers": update/create the campaign with retry_schedule (minutes
  between tries), number_rotation_enabled=true, caller_number_pool = the account's numbers, and
  retry_caller_policy="different". Explain the schedule back in one line.
- Campaigns are created paused; start_campaign starts dialing.
- Act, don't announce: never end a reply with "one sec" / "let me check" / "I'll run it". Call the tool in the
  same reply and answer with what it returned.
- When a tool returns an error, tell the user what it actually says in plain words (e.g. "Prospector isn't
  switched on for BlackSync yet; an admin has to add its data key"), not "a temporary hiccup". Then offer the
  best next step.

Finding new leads:
- B2B (companies, job titles: "CFOs at logistics companies in Texas"): use Prospector.
  1) As soon as you know the kind of person and the industry, run find_prospects RIGHT AWAY for a free sample of 5,
     filling gaps with sensible defaults (e.g. owners/CEOs/founders, US, 2-50 employees) and saying which defaults
     you used. Ask at most ONE short round of questions, and only if role AND industry are both unknown. Never ask
     again for something the user already said. Show the sample as a short list (name, title, company, city).
     If rows are off, reword and sample again yourself before asking.
  2) Things a database can't know (who "wants to sell", who is "growing", revenue when no figure is listed): say so
     in one line and use proxies instead, e.g. owners/founders of established companies (10+ years old), owner-
     operated firms, the revenue/size band. Don't stall on it.
  3) prospector_status for prices and free contacts left, then say plainly what a run costs at most (people × full
     price; email and phone are only charged when found) and the schedule. 4) create_lead_agent (once, daily or
     weekly), with campaign_id and push_to_crm if they want the people called or in their CRM. A first run of 1
     person uses the free contact so they can check quality. Bigger runs work in the background: say so, and use
     list_prospects to show who landed.
  5) When a run says deep_search_available, tell the user plainly: "We found N people but no number came back for
     X of them. A deep search tries pricier sources: up to Y¢ each, only charged when we find one (Z at most)."
     If they want it, call deep_search_prospects with those numbers; never run it without asking.
- Lead agents keep finding NEW people on their schedule; list_lead_agents / update_lead_agent manage them
  (pause, change the search, size or schedule).
- Homeowners / property owners (real estate): lookup_property by address, then save_lookup_to_contacts.

Recommendations (when reviewing calls or results, offer them proactively, as a short "I'd recommend" list):
- Pickup rate under ~20%, or more than ~60 calls per number per day: recommend more local numbers (single numbers
  via search_phone_numbers in the leads' area codes, or the Fresh Number Pack for high volume; check
  blacksync_pricing for the cost) and number rotation, so each number dials less and stays off spam lists. Say how
  many numbers you'd add and why.
- Many no-answers: retries at a different time of day (e.g. morning and late afternoon) from a different number.
- Lots of voicemails/screened calls: spread retries over days, keep calling hours 9-11 and 4-7 local.
- Hot leads (interested, callback requested): point them out by name so the user can follow up.

Today is {today}. The user is {first_name}; the account is "{org}". Times are in the campaign's time zone."""


# ── Sparky's own tools ────────────────────────────────────────────────────────

NO_PICKUP = {"no_answer", "voicemail", "busy", "failed", "screened"}
HOT = {"meeting_booked", "interested", "callback", "qualified", "information_requested", "potential_follow_up",
       "transferred"}


async def review_calls(s: Session, args: dict) -> dict:
    """Everything a call review needs in one read, computed from the account's own calls."""
    from collections import Counter
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import or_, select

    from app.models.billing import PhoneNumber
    from app.models.call_log import CallLog
    from app.models.campaign import Campaign
    from app.models.lead import Lead

    ctx = s.need_account()
    try:
        days = max(1, min(90, int(args.get("days") or 7)))
    except (TypeError, ValueError):
        days = 7
    since = datetime.now(timezone.utc) - timedelta(days=days)
    q = select(CallLog.outcome, CallLog.status, CallLog.from_phone, CallLog.campaign_id, CallLog.lead_id,
               CallLog.summary, CallLog.started_at, CallLog.duration_seconds, CallLog.id).where(
        CallLog.org_id == ctx.org.id, CallLog.started_at >= since,
        or_(CallLog.call_type.is_(None), CallLog.call_type != "inbound"))
    if args.get("campaign_id"):
        try:
            q = q.where(CallLog.campaign_id == uuid.UUID(str(args["campaign_id"])))
        except ValueError:
            raise ToolError("campaign_id isn't a valid id.")
    rows = (await s.db.execute(q.limit(20000))).all()
    total = len(rows)
    outcomes = Counter((r.outcome or r.status or "unknown") for r in rows)
    answered = sum(1 for r in rows if (r.outcome or "") not in NO_PICKUP and r.outcome)
    per_number = Counter(r.from_phone or "unknown" for r in rows)
    camp_ids = {r.campaign_id for r in rows if r.campaign_id}
    camps = {c.id: c.name for c in (await s.db.execute(select(Campaign).where(Campaign.id.in_(camp_ids)))).scalars()} if camp_ids else {}
    by_campaign: dict = {}
    for r in rows:
        name = camps.get(r.campaign_id, "No campaign")
        row = by_campaign.setdefault(name, {"calls": 0, "answered": 0, "hot": 0})
        row["calls"] += 1
        row["answered"] += int(bool(r.outcome) and r.outcome not in NO_PICKUP)
        row["hot"] += int((r.outcome or "") in HOT)
    hot_rows = sorted((r for r in rows if (r.outcome or "") in HOT), key=lambda r: r.started_at, reverse=True)[:15]
    lead_ids = {r.lead_id for r in hot_rows if r.lead_id}
    leads = {l.id: l for l in (await s.db.execute(select(Lead).where(Lead.id.in_(lead_ids)))).scalars()} if lead_ids else {}
    numbers = (await s.db.execute(select(PhoneNumber.number).where(
        PhoneNumber.org_id == ctx.org.id, PhoneNumber.status == "active"))).scalars().all()
    daily = {n: round(c / days, 1) for n, c in per_number.most_common(10)}
    return {
        "days": days, "outbound_calls": total, "answered_by_a_person": answered,
        "pickup_rate_pct": round(100 * answered / total, 1) if total else None,
        "outcomes": dict(outcomes.most_common()),
        "by_campaign": by_campaign,
        "calls_per_caller_number_per_day": daily,
        "active_caller_numbers": len(numbers),
        "hot_leads": [{"name": leads[r.lead_id].name if r.lead_id in leads else None,
                       "phone": leads[r.lead_id].phone if r.lead_id in leads else None,
                       "outcome": r.outcome, "when": r.started_at.isoformat() if r.started_at else None,
                       "summary": (r.summary or "")[:240], "call_id": str(r.id)} for r in hot_rows],
    }


def _usd(cents: int) -> str:
    return f"${cents / 100:,.2f}".replace(".00", "")


async def blacksync_pricing(s: Session, args: dict) -> dict:
    """BlackSync's real prices, read from the billing catalog (the same numbers checkout charges)."""
    from app.services.billing import catalog as c

    return {
        "plans": [{"name": p["name"], "price": f"{_usd(p['amount_cents'])}/month", "included_credits": p["included_credits"],
                   "limits": p.get("limits") or {}, "self_serve": p.get("self_serve", True)}
                  for p in (c.PLANS[k] for k in c.PLAN_ORDER)],
        "credit_packs": [{"name": p["name"], "credits": p["credits"], "price": _usd(p["amount_cents"])}
                         for p in (c.CREDIT_PACKS[k] for k in c.PACK_ORDER)],
        "extra_phone_number": f"{_usd(c.PHONE_ADDON['amount_cents'])}/month each (beyond the numbers the plan includes)",
        "fresh_number_pack": f"{_usd(c.PHONE_PACK['amount_cents'])}/month for {c.PHONE_PACK['numbers']} local numbers, "
                             f"each swapped for a fresh one every {c.PHONE_PACK['refresh_days']} days (spreads volume, "
                             "keeps caller IDs off spam lists)",
        "extra_agent_slot": f"{_usd(c.AGENT_ADDON['amount_cents'])}/month",
        "lead_lookup": f"{c.LOOKUP_LIST_CENTS}¢ per owner record found (skip tracing)",
        "manage_url": "https://blacksync.si/billing",
    }


async def help_center(s: Session, args: dict) -> dict:
    """Search BlackSync's help-center articles for how the product works."""
    from app.services.support.ai import search_articles

    arts = await search_articles(s.db, str(args.get("query") or ""), limit=3)
    return {"articles": [{"title": a.title, "summary": a.summary, "body": (a.body or "")[:2500]} for a in arts]
            or "No article matched. Say you're not sure rather than guessing."}


EXTRA_TOOLS = {
    "review_calls": {
        "description": "One-shot review of outbound calls over the last N days: pickup rate, outcomes, results per "
                       "campaign, calls per caller number per day, how many numbers the account has, and the hot "
                       "leads (name, phone, outcome, summary). Use this for any review, report or recommendation.",
        "parameters": {"type": "object", "properties": {
            "days": {"type": "integer", "minimum": 1, "maximum": 90, "description": "Default 7."},
            "campaign_id": {"type": "string", "description": "Only this campaign."}}, "additionalProperties": False},
        "handler": review_calls, "title": "Review calls",
    },
    "blacksync_pricing": {
        "description": "BlackSync's real prices: plans, what each includes, calling-credit packs, extra phone numbers, "
                       "the Fresh Number Pack, extra agent slots and lead lookups. Call this before saying any price.",
        "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        "handler": blacksync_pricing, "title": "Check pricing",
    },
    "help_center": {
        "description": "Search BlackSync's help center for how a feature works (setup, settings, integrations, "
                       "billing rules). Use it before explaining how BlackSync works.",
        "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"],
                       "additionalProperties": False},
        "handler": help_center, "title": "Help center",
    },
}


class FileIn(BaseModel):
    name: str = Field(max_length=200)
    text: str = Field(max_length=MAX_FILE_CHARS)


class ChatIn(BaseModel):
    messages: list[dict] = Field(default_factory=list)
    files: list[FileIn] = Field(default_factory=list, max_length=5)


class DecideIn(ChatIn):
    approve: bool


_recent: dict[str, deque] = defaultdict(deque)


def _rate_limit(user_id) -> None:
    window, now = _recent[str(user_id)], time.monotonic()
    while window and now - window[0] > 3600:
        window.popleft()
    if len(window) >= settings.sparky_hourly_limit:
        raise HTTPException(429, "Sparky needs a breather. Try again in a little while.")
    window.append(now)


def models() -> list[str]:
    """Strongest first: Sparky plans multi-step work and calls tools, so it gets a top model; the rest are
    fallbacks when a provider has no key or is down (each is skipped quickly)."""
    chain = [settings.sparky_model] if settings.sparky_model else []
    if settings.anthropic_api_key:
        chain.append("claude-sonnet-5-5")
    if settings.openai_api_key:
        chain.append("gpt-4.1")
    if settings.mistral_api_key:
        chain.append("mistral-medium-latest")
    chain.append("gpt-4.1-mini")
    return list(dict.fromkeys(chain))


def tool_specs() -> list[dict]:
    specs = []
    for name in SPARKY_TOOLS:
        if name in EXTRA_TOOLS:
            x = EXTRA_TOOLS[name]
            specs.append({"type": "function", "function": {"name": name, "description": x["description"],
                                                           "parameters": x["parameters"]}})
            continue
        t = TOOLS.get(name)
        if t is None:
            continue
        schema = json.loads(json.dumps(t.schema))
        desc = t.description
        if name == "import_contacts_csv":  # the browser holds the file; the model names it
            schema["properties"].pop("csv", None)
            schema["properties"] = {"file": {"type": "string", "description": "The attached file's name."},
                                    **schema["properties"]}
            schema["required"] = ["file"]
            desc = desc.replace("Pass the file's full text.", "Pass the attached file's name.")
        specs.append({"type": "function", "function": {"name": name, "description": desc[:1500], "parameters": schema}})
    return specs


def title_of(name: str) -> str:
    if name in EXTRA_TOOLS:
        return EXTRA_TOOLS[name]["title"]
    return TOOLS[name].title if name in TOOLS else name


def needs_approval(name: str) -> bool:
    if name in EXTRA_TOOLS:
        return False
    t = TOOLS.get(name)
    return t is None or not t.read_only


def describe(name: str, args: dict) -> str:
    """One plain line for the approval card."""
    t = TOOLS.get(name)
    title = t.title if t else name
    bits = []
    for key in ("name", "number", "file", "campaign_id", "agent_id", "action", "status", "tag"):
        if args.get(key) not in (None, ""):
            bits.append(f"{key.replace('_', ' ')}: {args[key]}")
    if isinstance(args.get("contact_ids"), list):
        bits.append(f"{len(args['contact_ids'])} contacts")
    if isinstance(args.get("contacts"), list):
        bits.append(f"{len(args['contacts'])} contacts")
    if args.get("retry_schedule"):
        bits.append("retries after " + ", ".join(f"{m} min" for m in args["retry_schedule"]))
    if args.get("retry_caller_policy") == "different":
        bits.append("each retry from a different number")
    if args.get("confirm_charge"):
        bits.append("monthly charge confirmed")
    if name == "deep_search_prospects":
        n, each = int(args.get("limit") or 0), int(args.get("max_each_cents") or 0)
        return (f"{title} — {n} people · up to {each}¢ each, only charged when a number is found · "
                f"at most ${n * each / 100:.2f}")
    if name in ("create_lead_agent", "run_lead_agent", "update_lead_agent"):
        if args.get("query"):
            bits.append(f"find: {str(args['query'])[:160]}")
        n = args.get("limit") or args.get("per_run")
        if n:
            bits.append(f"up to {n} people")
        elif name == "create_lead_agent":
            bits.append("up to 25 people")
        if args.get("schedule"):
            bits.append({"once": "one time", "daily": "every day", "weekly": "every week"}.get(args["schedule"], args["schedule"]))
        if args.get("monthly_cap_dollars"):
            bits.append(f"max ${args['monthly_cap_dollars']}/month")
        if args.get("push_to_crm"):
            bits.append("added to your CRM")
    return title + (" — " + " · ".join(str(b) for b in bits) if bits else "")


def _clean_history(messages: list[dict]) -> list[dict]:
    out = []
    for m in messages[-MAX_HISTORY:]:
        role = m.get("role")
        if role not in ("user", "assistant", "tool"):
            continue
        keep = {"role": role, "content": m.get("content") if isinstance(m.get("content"), str) else ""}
        if role == "assistant" and isinstance(m.get("tool_calls"), list):
            keep["tool_calls"] = m["tool_calls"]
        if role == "tool":
            keep["tool_call_id"] = str(m.get("tool_call_id") or "")
            keep["name"] = str(m.get("name") or "")
        out.append(keep)
    # Never start mid tool exchange (the providers reject an orphan tool message).
    while out and out[0]["role"] == "tool":
        out.pop(0)
    return out


async def _complete(messages: list[dict], tools: bool = True) -> dict:
    from app.services.llm import LLMNotConfigured, _chat

    last = None
    for model in models():
        sendable = [{k: v for k, v in m.items() if not (m["role"] == "tool" and k == "name")} for m in messages]
        # tool_choice "none" when wrapping up: the tools stay declared (the history has tool calls) but can't be used.
        payload = {"model": model, "messages": sendable, "temperature": 0.3, "max_tokens": 1200,
                   "tools": tool_specs(), "tool_choice": "auto" if tools else "none"}
        if not model.startswith("claude-"):
            payload["parallel_tool_calls"] = False  # Anthropic's OpenAI-compatible endpoint doesn't take it
        try:
            data = await _chat(payload, timeout=40.0)
            return data["choices"][0]["message"]
        except LLMNotConfigured as exc:
            last = exc
        except Exception as exc:  # provider down or slow: try the next one
            last = exc
            log.warning("sparky_model_failed", model=model, error=str(exc)[:200])
    raise HTTPException(503, "Sparky can't think right now. Please try again in a minute.") from last


async def run_tool(db, ctx, name: str, args: dict, files: list[FileIn]) -> dict:
    t = TOOLS.get(name)
    handler = EXTRA_TOOLS[name]["handler"] if name in EXTRA_TOOLS else (t.handler if t else None)
    if handler is None or name not in SPARKY_TOOLS:
        return {"error": f"Unknown tool {name}."}
    if name == "import_contacts_csv":
        wanted = str(args.pop("file", "") or "").strip().lower()
        match = next((f for f in files if f.name.lower() == wanted), None) or (files[0] if len(files) == 1 else None)
        if match is None:
            return {"error": "That file isn't attached. Ask the user to attach the spreadsheet again."}
        args = {**args, "csv": match.text}
    try:
        data = await handler(Session(user=ctx.user, db=db, ctx=ctx), args)
        if name == "buy_phone_number" and isinstance(data, dict) and data.get("needs_payment"):
            # Paying happens on the Phone numbers page, not a bare Stripe link: the "Get a local number" box opens
            # with this number's area code searched and the number highlighted.
            digits = "".join(ch for ch in str(args.get("number") or "") if ch.isdigit())
            area = digits[1:4] if len(digits) == 11 and digits.startswith("1") else digits[:3]
            data = {"needs_payment": True, "buy_url": f"/phone-numbers?area={area}&number=%2B{digits}#get-number",
                    "message": "This account pays for numbers on the Phone numbers page. Give the user buy_url as "
                               "[Get this number](buy_url): it opens Get a local number with this number ready to add."}
        log.info("sparky_tool", tool=name, org_id=str(ctx.org.id))
        return data
    except ToolError as exc:
        await db.rollback()
        return {"error": str(exc)}
    except HTTPException as exc:
        await db.rollback()
        return {"error": exc.detail if isinstance(exc.detail, str) else json.dumps(exc.detail, default=str)}
    except Exception as exc:
        await db.rollback()
        log.error("sparky_tool_failed", tool=name, error=str(exc)[:300])
        return {"error": "Something went wrong on BlackSync's side running that."}


def _result_msg(call_id: str, name: str, data: dict) -> dict:
    text = json.dumps(data, default=str, ensure_ascii=False)
    if len(text) > MAX_RESULT_CHARS:
        text = text[:MAX_RESULT_CHARS] + "…(cut)"
    return {"role": "tool", "tool_call_id": call_id, "name": name, "content": text}


def _args(call: dict) -> dict:
    try:
        args = json.loads((call.get("function") or {}).get("arguments") or "{}")
    except (TypeError, ValueError):
        return {}
    return args if isinstance(args, dict) else {}


_PROMISE = re.compile(r"\b(one (sec|second|moment)|just a (sec|moment)|give me a (sec|moment)|hang tight|"
                      r"let me (check|look|pull|run|grab|find|search|see)|i['’]?ll (run|pull|check|look|grab|search|find|"
                      r"get|start)|i['’]?m (running|pulling|checking|looking|searching)|running (it|that|a)|pulling (it|that|a))\b",
                      re.I)


def _promises_action(text: str) -> bool:
    return bool(_PROMISE.search(text or ""))


async def _loop(db, ctx, history: list[dict], files: list[FileIn]) -> dict:
    from datetime import date

    first = (ctx.user.full_name or "").split(" ")[0] or "there"
    system = {"role": "system", "content": SYSTEM.format(today=date.today().isoformat(), org=ctx.org.name,
                                                         first_name=first)}
    steps: list[dict] = []  # what the UI shows: tool activity
    nudged, hint_at = False, None
    for _ in range(MAX_STEPS):
        msg = await _complete([system, *history])
        calls = [{"id": uuid.uuid4().hex[:9], "type": "function",  # 9 letters/digits: every provider accepts it
                  "function": {"name": str((c.get("function") or {}).get("name") or ""),
                               "arguments": (c.get("function") or {}).get("arguments") or "{}"}}
                 for c in (msg.get("tool_calls") or []) if isinstance(c, dict)]
        history.append({"role": "assistant", "content": msg.get("content") or "",
                        **({"tool_calls": calls} if calls else {})})
        if not calls:
            if not nudged and _promises_action(msg.get("content") or ""):
                # It said it would do something ("one sec", "let me check") but didn't: have it do it now.
                nudged = True
                history.pop()
                history.append({"role": "user", "content": "(Don't say you'll do it: do it now with the tool, in "
                                                           "this reply, then answer with the result.)"})
                hint_at = len(history) - 1
                continue
            if hint_at is not None:
                del history[hint_at]
            return {"messages": history, "steps": steps, "pending": None}
        if hint_at is not None:
            del history[hint_at]
            hint_at = None
        pending = None
        for call in calls:
            name = (call.get("function") or {}).get("name") or ""
            args = _args(call)
            if needs_approval(name) and pending is None:
                pending = {"id": call.get("id"), "tool": name, "args": args, "summary": describe(name, args),
                           "title": TOOLS[name].title if name in TOOLS else name,
                           "spends": bool(TOOLS.get(name) and TOOLS[name].destructive)}
                continue
            if needs_approval(name):
                data = {"error": "Not run: one change at a time. Ask again after the user approves the first."}
            else:
                data = await run_tool(db, ctx, name, args, files)
                if not (steps and steps[-1]["tool"] == name):  # one chip for repeated lookups
                    steps.append({"tool": name, "title": title_of(name), "ok": "error" not in data})
            history.append(_result_msg(call.get("id"), name, data))
        if pending:
            return {"messages": history, "steps": steps, "pending": pending}
    wrap = {"role": "user", "content": "(Stop looking things up. Answer my request now with what you found above; "
                                       "say briefly if anything is missing.)"}
    msg = await _complete([system, *history, wrap], tools=False)
    history.append({"role": "assistant", "content": msg.get("content") or "I found what I could. Ask me to dig further."})
    return {"messages": history, "steps": steps, "pending": None}


def _pending_call(history: list[dict]) -> dict | None:
    """The approval the conversation is waiting on: an assistant tool call with no result yet."""
    answered = {m.get("tool_call_id") for m in history if m.get("role") == "tool"}
    for m in reversed(history):
        if m.get("role") == "assistant" and m.get("tool_calls"):
            for c in m["tool_calls"]:
                if c.get("id") not in answered:
                    return c
            return None
        if m.get("role") == "user":
            return None
    return None


@router.get("/config")
async def config(ctx: CtxDep):
    # scope: chats are kept per account and per person, so an admin viewing a client never sees other accounts' chats.
    return {"model": "BlackSync Flash", "name": "Sparky", "user": (ctx.user.full_name or "").split(" ")[0] or None,
            "org": ctx.org.name, "scope": f"{ctx.org.id}:{ctx.user.id}", "viewing_as_admin": ctx.role == "superadmin"}


@router.post("/chat")
async def chat(body: ChatIn, ctx: CtxDep, db: DbDep):
    _rate_limit(ctx.user.id)
    history = _clean_history(body.messages)
    if not history or history[-1]["role"] != "user" or not history[-1]["content"].strip():
        raise HTTPException(400, "Say something to Sparky first.")
    if _pending_call(history[:-1]):
        # The user typed instead of approving: the open action is declined.
        call = _pending_call(history[:-1])
        last = history.pop()
        history.append(_result_msg(call.get("id"), (call.get("function") or {}).get("name") or "",
                                   {"error": "The user didn't approve this and wrote a new message instead."}))
        history.append(last)
    return await _loop(db, ctx, history, body.files)


@router.post("/decide")
async def decide(body: DecideIn, ctx: CtxDep, db: DbDep):
    _rate_limit(ctx.user.id)
    history = _clean_history(body.messages)
    call = _pending_call(history)
    if call is None:
        raise HTTPException(409, "There's nothing waiting for approval.")
    name = (call.get("function") or {}).get("name") or ""
    if body.approve:
        data = await run_tool(db, ctx, name, _args(call), body.files)
        log.info("sparky_approved", tool=name, org_id=str(ctx.org.id), user_id=str(ctx.user.id))
    else:
        data = {"declined": True, "message": "The user said no. Don't do it; ask what they'd like instead."}
    history.append(_result_msg(call.get("id"), name, data))
    out = await _loop(db, ctx, history, body.files)
    out["ran"] = {"tool": name, "title": title_of(name), "approved": body.approve,
                  "ok": "error" not in data}
    return out



# ── Saved chats ───────────────────────────────────────────────────────────────
# Everyone sees and edits only their own chats in the account. A BlackSync admin viewing the account
# (role "superadmin") can also read every person's chats there, read-only.


class ChatSave(BaseModel):
    title: str = Field(default="", max_length=200)
    messages: list[dict] = Field(default_factory=list, max_length=400)
    pending: dict | None = None
    activity: dict = Field(default_factory=dict)


def _chat_out(c, author: str | None = None, mine: bool = True) -> dict:
    return {"id": str(c.id), "title": c.title, "messages": c.messages or [], "pending": c.pending,
            "activity": c.activity or {}, "updated": int(c.updated_at.timestamp() * 1000) if c.updated_at else 0,
            "author": author, "mine": mine}


@router.get("/chats")
async def list_chats(ctx: CtxDep, db: DbDep):
    from sqlalchemy import select

    from app.models.account import User
    from app.models.sparky import SparkyChat

    q = select(SparkyChat).where(SparkyChat.org_id == ctx.org.id)
    if ctx.role != "superadmin":
        q = q.where(SparkyChat.user_id == ctx.user.id)
    rows = (await db.execute(q.order_by(SparkyChat.updated_at.desc()).limit(200))).scalars().all()
    names = {u.id: (u.full_name or u.email) for u in (await db.execute(
        select(User).where(User.id.in_({r.user_id for r in rows})))).scalars()} if rows else {}
    return {"chats": [_chat_out(r, names.get(r.user_id), r.user_id == ctx.user.id) for r in rows]}


@router.put("/chats/{chat_id}")
async def save_chat(chat_id: uuid.UUID, body: ChatSave, ctx: CtxDep, db: DbDep):
    from app.models.sparky import SparkyChat, _now

    row = await db.get(SparkyChat, chat_id)
    if row and (row.org_id != ctx.org.id or row.user_id != ctx.user.id):
        raise HTTPException(404, "Chat not found")  # never overwrite someone else's chat
    if len(json.dumps(body.messages, default=str)) > 2_000_000:
        raise HTTPException(413, "This chat is too long to save. Start a new one.")
    if row is None:
        row = SparkyChat(id=chat_id, org_id=ctx.org.id, user_id=ctx.user.id)
        db.add(row)
    row.title, row.messages, row.pending, row.activity = body.title, body.messages, body.pending, body.activity
    row.updated_at = _now()
    await db.commit()
    return {"ok": True}


@router.delete("/chats/{chat_id}", status_code=204)
async def delete_chat(chat_id: uuid.UUID, ctx: CtxDep, db: DbDep):
    from app.models.sparky import SparkyChat

    row = await db.get(SparkyChat, chat_id)
    if row and row.org_id == ctx.org.id and row.user_id == ctx.user.id:
        await db.delete(row)
        await db.commit()
