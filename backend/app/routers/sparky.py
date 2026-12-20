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
import time
import uuid
from collections import defaultdict, deque

import structlog
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.config import settings
from app.connector.tools import TOOLS, Session, ToolError
from app.services.auth import CtxDep, DbDep

log = structlog.get_logger(__name__)
router = APIRouter(prefix="/api/sparky", tags=["sparky"])

# What Sparky may use. Everything else the connector offers (account creation, CRM setup, ...) stays out.
SPARKY_TOOLS = (
    "get_started", "list_agents", "get_agent", "list_calls", "get_call", "get_analytics",
    "list_contacts", "get_contact", "add_contacts", "import_contacts_csv", "update_contact", "bulk_update_contacts",
    "list_campaigns", "get_campaign", "create_campaign", "update_campaign", "start_campaign", "pause_campaign",
    "list_campaign_contacts", "call_campaign_contacts", "list_phone_numbers", "search_phone_numbers",
    "buy_phone_number", "get_billing", "list_meetings", "search",
)
MAX_STEPS = 8            # model turns per request
MAX_RESULT_CHARS = 8000  # one tool result, as the model sees it
MAX_HISTORY = 60
MAX_FILE_CHARS = 5_000_000

SYSTEM = """You are Sparky, BlackSync's campaign assistant. BlackSync runs AI phone agents that call leads.
You act inside the user's own BlackSync account through tools. Be brief, warm and concrete: short sentences,
bullets for lists, no filler. Never invent numbers, names or results: look them up with tools.

How to work:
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

Recommendations (when reviewing calls or results, offer them proactively, as a short "I'd recommend" list):
- Pickup rate under ~20%, or more than ~60 calls per number per day: recommend buying more local numbers
  (search_phone_numbers in the leads' area codes) and turning on number rotation, so each number dials less and
  stays off spam lists. Say how many numbers you'd add and why.
- Many no-answers: retries at a different time of day (e.g. morning and late afternoon) from a different number.
- Lots of voicemails/screened calls: spread retries over days, keep calling hours 9-11 and 4-7 local.
- Hot leads (interested, callback requested): point them out by name so the user can follow up.

Today is {today}. The account is "{org}". Times are in the campaign's time zone."""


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
    primary = settings.sparky_model or ("mistral-medium-latest" if settings.mistral_api_key else "gpt-4.1-mini")
    backup = "gpt-4.1-mini" if primary.startswith(("mistral", "ministral")) else (
        "mistral-small-latest" if settings.mistral_api_key else "gpt-4.1-mini")
    return [primary] if backup == primary else [primary, backup]


def tool_specs() -> list[dict]:
    specs = []
    for name in SPARKY_TOOLS:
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


def needs_approval(name: str) -> bool:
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


async def _complete(messages: list[dict]) -> dict:
    from app.services.llm import LLMNotConfigured, _chat

    last = None
    for model in models():
        sendable = [{k: v for k, v in m.items() if not (m["role"] == "tool" and k == "name")} for m in messages]
        payload = {"model": model, "messages": sendable, "tools": tool_specs(), "tool_choice": "auto",
                   "temperature": 0.3, "max_tokens": 1200, "parallel_tool_calls": False}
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
    if t is None or name not in SPARKY_TOOLS:
        return {"error": f"Unknown tool {name}."}
    if name == "import_contacts_csv":
        wanted = str(args.pop("file", "") or "").strip().lower()
        match = next((f for f in files if f.name.lower() == wanted), None) or (files[0] if len(files) == 1 else None)
        if match is None:
            return {"error": "That file isn't attached. Ask the user to attach the spreadsheet again."}
        args = {**args, "csv": match.text}
    try:
        data = await t.handler(Session(user=ctx.user, db=db, ctx=ctx), args)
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


async def _loop(db, ctx, history: list[dict], files: list[FileIn]) -> dict:
    from datetime import date

    system = {"role": "system", "content": SYSTEM.format(today=date.today().isoformat(), org=ctx.org.name)}
    steps: list[dict] = []  # what the UI shows: tool activity
    for _ in range(MAX_STEPS):
        msg = await _complete([system, *history])
        calls = [{"id": uuid.uuid4().hex[:9], "type": "function",  # 9 letters/digits: every provider accepts it
                  "function": {"name": str((c.get("function") or {}).get("name") or ""),
                               "arguments": (c.get("function") or {}).get("arguments") or "{}"}}
                 for c in (msg.get("tool_calls") or []) if isinstance(c, dict)]
        history.append({"role": "assistant", "content": msg.get("content") or "",
                        **({"tool_calls": calls} if calls else {})})
        if not calls:
            return {"messages": history, "steps": steps, "pending": None}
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
                steps.append({"tool": name, "title": TOOLS[name].title if name in TOOLS else name,
                              "ok": "error" not in data})
            history.append(_result_msg(call.get("id"), name, data))
        if pending:
            return {"messages": history, "steps": steps, "pending": pending}
    history.append({"role": "assistant", "content": "That took more steps than I expected. Tell me what to do next."})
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
    return {"model": models()[0], "name": "Sparky", "user": (ctx.user.full_name or "").split(" ")[0] or None,
            "org": ctx.org.name}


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
    out["ran"] = {"tool": name, "title": TOOLS[name].title if name in TOOLS else name, "approved": body.approve,
                  "ok": "error" not in data}
    return out

