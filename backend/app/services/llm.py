"""
OpenAI helpers: the text playground (same prompt + tools as the voice agent)
and post-call analysis (summary, outcome, sentiment, extracted fields).
"""

from __future__ import annotations

import json
from contextvars import ContextVar

import httpx
import structlog

from app.agent.runtime import (
    build_instructions, email_was_given, normalize_email, render_vars, strip_tool_mentions,
)
from app.config import settings
from app.models.call_log import CALL_OUTCOMES
from app.services import calendar

log = structlog.get_logger(__name__)

STANDARD_EXTRACTION_FIELDS = (
    {"name": "lead_intent", "description": "What the contact wants or intends (e.g. buy, sell, book, just browsing)"},
    {"name": "timeline", "description": "When the contact plans to act, in their words"},
    {"name": "key_objections", "description": "Main concerns or objections the contact raised"},
    {"name": "next_action", "description": "The agreed or recommended next step"},
)


class LLMNotConfigured(RuntimeError):
    pass


class LLMRequestError(RuntimeError):
    """Structured provider failure without retaining its potentially sensitive response text."""
    def __init__(self, status_code: int, error_code: str | None = None):
        self.status_code = status_code
        self.error_code = error_code if isinstance(error_code, str) and error_code.isascii() and error_code.replace('_', '').isalnum() and len(error_code) <= 80 else None
        super().__init__(f"LLM error {status_code}" + (f": {self.error_code}" if self.error_code else ""))


# Optional token meter: set it (a dict) around a block of calls to add up what they used, per model.
usage_meter: ContextVar[dict | None] = ContextVar("usage_meter", default=None)


def _meter(model: str | None, data: dict) -> None:
    meter = usage_meter.get()
    usage = data.get("usage") if isinstance(data, dict) else None
    if meter is None or not isinstance(usage, dict):
        return
    row = meter.setdefault(model or "unknown", {"input": 0, "output": 0, "calls": 0})
    row["input"] += int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
    row["output"] += int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
    row["calls"] += 1


async def _chat(payload: dict, timeout: float = 45.0) -> dict:
    from app.agent.models import llm_endpoint

    api_key, base_url, sends_temperature = llm_endpoint(payload.get("model"))
    if not api_key:
        raise LLMNotConfigured("No API key is set on the backend for this model.")
    if not sends_temperature:
        payload = {k: v for k, v in payload.items() if k != "temperature"}
    from app.agent.models import GROQ_MODELS

    if payload.get("model") in GROQ_MODELS:
        payload = {**payload, "reasoning_effort": "none"}  # no hidden thinking: it's only latency here
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(
            f"{base_url.rstrip('/')}/chat/completions",
            headers={"Authorization": f"Bearer {api_key}"},
            json=payload,
        )
        if resp.status_code >= 400:
            try:
                error = resp.json().get("error") or {}
                code = (error.get("code") or error.get("type")) if isinstance(error, dict) else None
            except (ValueError, AttributeError):
                code = None
            raise LLMRequestError(resp.status_code, code)
        data = resp.json()
        _meter(payload.get("model"), data)
        return data


def _tool_specs(cfg: dict) -> list[dict]:
    outcomes = list(CALL_OUTCOMES)
    tools = [{
        "type": "function",
        "function": {
            "name": "end_call",
            "description": "Hang up after saying goodbye.",
            "parameters": {
                "type": "object",
                "properties": {"outcome": {"type": "string", "enum": outcomes}},
                "required": ["outcome"],
            },
        },
    }]
    if cfg.get("enable_booking"):
        tools += [
            {
                "type": "function",
                "function": {
                    "name": "check_availability",
                    "description": "Get open appointment times. Call again for other options — each call returns "
                                   "times not offered yet.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "preferred_date": {"type": "string", "description": "YYYY-MM-DD, empty for the soonest"},
                            "time_of_day": {"type": "string", "enum": ["", "morning", "afternoon", "evening"]},
                            "time": {"type": "string", "description": "A specific time asked about, 24h HH:MM"},
                        },
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "book_appointment",
                    "description": "Book one of the slots returned by check_availability.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "slot": {"type": "string", "description": "'first', 'second', or the slot label"},
                            "email": {"type": "string", "description": "Exactly as the contact said it. Never guess."},
                        },
                        "required": ["slot", "email"],
                    },
                },
            },
        ]
    return tools


async def playground_reply(cfg: dict, variables: dict, history: list[dict], state: dict,
                           channel: str = "chat") -> dict:
    """
    One assistant turn for the text playground.
    history: [{"role": "user"|"assistant", "content": str}]
    state:   opaque dict round-tripped by the client (offered slots etc.)
    Returns {"reply", "tool_events", "ended", "outcome", "state"}.
    """
    messages: list[dict] = [{"role": "system", "content": build_instructions(cfg, variables, channel=channel)}]
    first = render_vars(cfg.get("first_message", ""), variables).strip()
    opening = ""
    if first and (not history or history[0].get("role") != "assistant"):
        messages.append({"role": "assistant", "content": first})
        opening = first
    if not history and opening:
        # Nothing said yet: the saved opening is the agent's first turn.
        return {"reply": "", "opening": opening, "tool_events": [], "ended": False, "outcome": None, "state": state}
    messages += [{"role": m["role"], "content": m["content"]} for m in history if m.get("content")]

    tool_events: list[dict] = []
    ended, outcome = False, None
    tools = _tool_specs(cfg)

    for _ in range(4):  # allow a few tool round-trips
        data = await _chat({
            "model": cfg.get("llm_model") or settings.llm_model,
            "temperature": cfg.get("temperature", 0.5),
            "messages": messages,
            "tools": tools,
        })
        msg = data["choices"][0]["message"]
        calls = msg.get("tool_calls") or []
        if not calls:
            return {"reply": strip_tool_mentions(msg.get("content") or ""), "tool_events": tool_events,
                    "ended": ended, "outcome": outcome, "state": state}

        msg_index = len(messages)
        messages.append(msg)
        spoken = strip_tool_mentions(msg.get("content") or "")
        failed = False
        for call in calls:
            name = call["function"]["name"]
            try:
                args = json.loads(call["function"].get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            if name == "end_call":
                if args.get("outcome") == "meeting_booked" and not state.get("booked"):
                    result = "Not ended: no meeting is booked yet. Finish booking first, or pick another outcome."
                else:
                    ended, outcome = True, args.get("outcome", "completed")
                    result = "Call ended."
            elif name == "check_availability":
                slots = await calendar.fetch_slots(
                    args.get("preferred_date", ""), cfg.get("calcom_event_type_id"), cfg.get("calcom_api_key"),
                    cfg.get("calendar_timezone"), time_of_day=args.get("time_of_day", ""), time=args.get("time", ""),
                    exclude={x["start"] for x in state.get("slots") or []}, allow_mock=True,
                    provider=cfg.get("calendar_provider"))
                state["slots"] = calendar.remember_slots(state.get("slots") or [], slots)
                if slots:
                    state["last_found"] = slots
                result = ("Open: " + calendar.spoken_offer(slots, cfg.get("calendar_timezone"))
                          + ". Offer them like that: day and time only. To book, pass one of these labels: "
                          + "; ".join(s["label"] for s in slots)) if slots else \
                    "No new openings for that. Offer a different day or time of day."
            elif name == "book_appointment":
                slot = calendar.pick_slot(state.get("slots") or [], args.get("slot", ""), cfg.get("calendar_timezone"),
                                          state.get("last_found"))
                user_turns = [m["content"] for m in history if m.get("role") == "user"]
                if not state.get("slots"):
                    result = "No slots offered yet — call check_availability first."
                elif not slot:
                    result = ("Which slot? Offered: " + "; ".join(x["label"] for x in state["slots"])
                              + ". Ask the contact to pick one, then pass its exact label.")
                elif not email_was_given(args.get("email", ""), user_turns, variables.get("email", "")):
                    result = ("Not booked: the contact hasn't given their email yet. "
                              "Ask for it and have them confirm the spelling — never guess it.")
                else:
                    link = await calendar.create_booking(slot["start"], normalize_email(args.get("email", "")),
                                                         variables.get("full_name") or variables.get("name", ""),
                                                         cfg.get("calcom_event_type_id"),
                                                         cfg.get("calcom_api_key"), cfg.get("calendar_timezone"), allow_mock=True,
                                                         provider=cfg.get("calendar_provider"), phone=variables.get("phone", ""))
                    if link:
                        state["booked"] = slot["label"]
                        result = f"Booked {slot['label']}. Confirm exactly this time with the contact. Link: {link}"
                    else:
                        result = "Not booked: no confirmation received. Do not claim success."
            else:
                result = "Unknown tool."
            failed = failed or result.startswith(("Not ", "Which slot", "No slots", "Unknown"))
            tool_events.append({"tool": name, "args": args, "result": result})
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": result})
        # Text written alongside a failed tool call may claim success; let the model
        # answer the real result instead.
        if failed:
            messages[msg_index] = {**msg, "content": None}
        elif ended:
            return {"reply": spoken, "tool_events": tool_events, "ended": True, "outcome": outcome, "state": state}
        # Loop again so the model can speak after the tool result.

    return {"reply": "", "tool_events": tool_events, "ended": ended, "outcome": outcome, "state": state}


def _transcript_text(transcript: list[dict]) -> str:
    lines = []
    for t in transcript or []:
        role = t.get("role")
        if role in ("assistant", "agent"):
            lines.append(f"AGENT: {t.get('text', '')}")
        elif role in ("user", "caller"):
            lines.append(f"CONTACT{' [recorded voicemail greeting]' if t.get('voicemail_greeting') else ''}: {t.get('text', '')}")
        elif role == "tool":
            lines.append(f"[tool {t.get('tool')}: {json.dumps(t.get('args', {}))}]")
    return "\n".join(lines)


# How the last call analysis went, per provider: shown (without secrets) on /health so a dead key or an
# exhausted quota is visible instead of silently leaving calls without a summary.
ANALYSIS_STATUS: dict = {"ok": None, "model": None, "error": None, "at": None}
# After-call review runs on the cheapest model that does it well (Mistral Small); the account's analysis model and
# the others are only tried if it fails. Only models whose provider has a key are used. Never Cerebras: that key is
# for the live conversation only (reviewing calls on it cost far more than the job needs).
ANALYSIS_PRIMARY = "mistral-small-latest"
ANALYSIS_BACKUPS = ("qwen/qwen3.8-27b",)
# Real conversations (a live person spoke) decide the lead's next step, so they get a stronger reviewer; the many
# voicemail / no-answer calls stay on the cheap one.
CONVERSATION_MODELS = ("gpt-4.1", "gpt-4.1-mini", "gemini-3.1-flash-lite")


def _short_error(exc: Exception) -> str:
    """'LLM error 429 insufficient_quota': status and the provider's error code, never the message body."""
    import re as _re

    text = str(exc)
    status = _re.search(r"LLM error (\d{3})", text)
    code = _re.search(r'"(?:code|type)"\s*:\s*"([a-z_]{3,40})"', text)
    if status:
        return f"LLM error {status.group(1)}" + (f" {code.group(1)}" if code else "")
    return type(exc).__name__


async def _analysis_json(prompt: str, conversation: bool = False) -> dict | None:
    """The analysis as JSON from the main model, or the first backup provider that answers."""
    from datetime import datetime, timezone

    from app.agent.models import llm_endpoint

    first_error = None
    from app.agent.models import CEREBRAS_MODELS

    order = (*CONVERSATION_MODELS, ANALYSIS_PRIMARY) if conversation else (ANALYSIS_PRIMARY, settings.analysis_model)
    for model in dict.fromkeys((*order, *ANALYSIS_BACKUPS)):
        if model in CEREBRAS_MODELS or not llm_endpoint(model)[0]:
            continue
        try:
            data = await _chat({"model": model, "temperature": 0, "response_format": {"type": "json_object"},
                                "messages": [{"role": "user", "content": prompt}]}, timeout=60.0)
            content = data["choices"][0]["message"]["content"] or ""
            start, end = content.find("{"), content.rfind("}")
            result = json.loads(content[start:end + 1])
            if not isinstance(result, dict):
                raise ValueError("analysis wasn't a JSON object")
            ANALYSIS_STATUS.update(ok=True, model=model, at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                   error=first_error)  # the main model's error stays visible while a backup covers
            return result
        except Exception as exc:
            first_error = first_error or f"{model}: {_short_error(exc)}"
            log.warning("call_analysis_failed", model=model, error=str(exc)[:300])
    ANALYSIS_STATUS.update(ok=False, model=None, error=first_error or "no provider key configured",
                           at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    return None


async def analyze_call(transcript: list[dict], extraction_fields: list[dict] | None,
                       success_criteria: str = "", language: str | None = None) -> dict | None:
    """Summarize a finished call. Returns None when there's nothing to analyze or no key."""
    if not settings.openai_api_key or not transcript:
        return None
    text = _transcript_text(transcript)
    if not text.strip():
        return None

    # Every call yields these standard fields, plus whatever the agent asks for.
    fields = list(STANDARD_EXTRACTION_FIELDS)
    seen = {f["name"] for f in fields}
    for f in extraction_fields or []:
        if f.get("name") and f["name"] not in seen:
            fields.append(f)
            seen.add(f["name"])
    field_spec = "\n".join(f'- "{f.get("name")}": {f.get("description", "")}' for f in fields if f.get("name"))
    from app.agent.runtime import contact_turns, person_answered, reconcile_outcome

    answered = person_answered(transcript)
    facts = (f"FACTS: the contact spoke {len(contact_turns(transcript))} time(s); "
             + ("a live person answered, so the outcome can NOT be no_answer or voicemail."
                if answered else "no live conversation was detected."))
    from app.agent.models import LANGUAGES

    lang = (language or "en").split("-")[0]
    if lang not in ("en", "multi"):
        name = next((x["label"] for x in LANGUAGES if x["code"] == lang), lang)
        facts += (f" The agent calls in {name}: the contact answering in {name} (or a dialect of it) is the expected"
                  f" language, never a language barrier. Transcripts in {name} can be rough; judge intent from what"
                  " is clear.")
    prompt = f"""Analyze this phone call transcript between an AI agent and a contact.

{facts}

Outcome definitions (pick the single best one):
- meeting_booked: a meeting/appointment time was confirmed.
- qualified: the contact meets the agent's criteria but nothing was booked yet.
- interested: the contact responded positively to what the agent offered: said yes, wanted to hear more,
  asked how it works / what it costs / next steps, or agreed to receive details ("yeah, send me that", "sure,
  I'd like a valuation", "how much is it?", "sounds good, tell me more"). NOT interested: only confirming who
  they are, asking who's calling or why, or answering a question before the offer was even made.
- callback: requires evidence of a live contact requesting another conversation or deferring this one.
  A greeting saying "leave your name and reason for calling and I will return your call" or
  "please leave a message and I will call you back" is voicemail, NEVER callback or qualified.
  An agent offering a callback alone is not a contact request. Require a live request or agreement to talk again.
  Busy/driving alone is busy. Wanting to think is no_decision unless a next conversation was agreed.
  Requests for text/email information are information_requested, with send_information as the next action.
- potential_follow_up: not now, but not a permanent no: their plans are paused, on hold or later ("it's on pause",
  "not right now", "maybe next year", "not yet", "after the holidays", "we're waiting a few months"), even if they
  also said "no" to doing it today. Also when the call never got going (cut off, garbled or muffled audio) but the
  contact said they need help, are looking or are interested ("I kinda need help", "yeah I'm looking"). Worth a
  future follow-up. Sentiment is neutral unless they were hostile.
- not_interested: explicitly rejected the ACTUAL OFFER or service, for good (not "on pause" or "not right now"). Quote the refusal and mark response_scope=offer.
  A no to hearing the introduction is declined_conversation; a no to a meeting alone is not rejecting the offer.
- declined_conversation: explicitly declined permission to explain the reason for calling; interest in the offer is unknown.
- busy: bad timing / unavailable now, without a request or agreement to another call. Never assume callback permission.
- information_requested: explicitly agreed to receive information by text/email, even if they declined a meeting.
- no_decision: a meaningful exchange happened without a clear decision about the offer or an agreed next step.
  Questions such as "Is this a solicitation?" and confusion about the caller are not rejections.
- insufficient_conversation: only a greeting, a polite acknowledgment, a fragment, silence or too little speech to know.
- not_qualified: doesn't fit (wrong size, budget, area, etc.).
- do_not_call: asked to never be called again / remove them from the list.
- wrong_number: the person isn't who the agent was trying to reach.
- language_barrier: a live person answered but couldn't follow or reply in the agent's language (answered in
  another language, said they don't speak it, or clearly couldn't understand). Use this instead of
  not_interested when the "no" was really about language.
- hung_up: a live person answered and hung up during or right after the agent's opening, before responding to
  what the agent was calling about. Not when they declined first (not_interested) or talked for a while (completed).
- transferred: handed to a human.
- voicemail: a voicemail greeting/recording answered and no live person ever replied to the agent. This
  includes personal recorded greetings ("Hey, it's Sam, can't talk right now, I'll call you back / text me")
  — that is voicemail, NOT callback. Signs: the contact's only words are one monologue right after pickup
  that doesn't respond to anything the agent said.
- no_answer: ONLY when nobody answered at all; never when the contact said anything.
- completed: a live conversation happened but the contact never reacted to what the agent was calling about
  (e.g. the call dropped mid-pitch) and none of the above fits.

- screened: a call-screening assistant (Google Call Screen, iPhone screening) answered — it asks the caller's
  name or "the purpose of this call", says "if you don't mind" / "if that's okay", "please stay on the line" or "I'll
  see if this person is available" — and the actual person never came on. Not a refusal and not declined_conversation.

How to read the call (these come up constantly):
- Judge what the contact MEANT, not only exact words. Transcripts are messy speech-to-text; read through
  stutters, repeats and mis-heard words.
- "Still interested in selling", "yes it's still available and I'd consider it", "if the numbers make sense I'd
  consider it", "I'm still looking", naming their price: that's interested, even if no meeting was set.
- They agree to talk with the team at a day/time but nothing was booked on a calendar: callback (quote it).
  "Call me anytime" / "give me a call when you have a buyer" is callback or potential_follow_up, never not_interested.
- A clear brush-off is not_interested even when it's rude or conditional: "waste of time", "I ain't got time for
  you", "not interested unless you bring a buyer", "I already have an agent" (reason working_with_agent).
- Asking who's calling, why, how they got the number, or "are you trying to list it?" is a question, not a refusal.
  If the call ends there, it's no_decision.
- Someone else answers live (spouse, parent, assistant) and says the owner isn't there or to call another number:
  wrong_number if the owner can't be reached there, otherwise busy. Never voicemail: a live person spoke.
- Ignore background speech that wasn't said to the agent (TV, kids, someone else in the room).
- Pranks, nonsense or crude jokes with no real answer: no_decision, sentiment negative.

No decision is a valid result. Never force an uncertain exchange into interested, callback or not_interested.
Permission to hear a pitch is not product interest. A refusal of a meeting can coexist with interest in information.
Callback requires an explicit live request or agreement to another conversation, not merely "busy" or "maybe".
Keep sentiment independent of intent: a polite refusal is still a refusal; skepticism is not a refusal.

Return JSON with keys:
- "response_analysis": object with:
  "evidence_quote": exact LIVE CONTACT words supporting the response, null if insufficient;
  "response_scope": offer | permission_to_speak | meeting | timing | unknown (what they were responding to);
  "certainty": clear | ambiguous | insufficient;
  "next_action": none_agreed | callback_requested | send_information | meeting_booked | human_review;
  "next_action_quote": exact LIVE CONTACT words requesting or agreeing to that action, null if none;
  "channel": phone | email | text | null; "timeline": their words, or null;
  "meeting_response": accepted | declined | not_discussed | unclear;
  "reason": ONLY when the outcome is not_interested, declined_conversation, not_qualified or do_not_call: why they
    said no, one of already_sold | already_bought | working_with_agent | not_owner | renting_out | not_selling |
    not_looking | has_provider | cost | price_value | timing | no_need | privacy | other (e.g. "My house already
    sold" = already_sold; "I have a realtor" = working_with_agent). null for every other outcome, and null when
    their words leave the door open ("I'm still thinking", "not sure", "maybe later", "I need to consult"): those
    are no_decision or potential_follow_up, never not_looking or not_selling;
  "reason_quote": the exact LIVE CONTACT words giving that reason, null if none.
  Evidence must not come from the agent, a recorded greeting, a screener, or an invented suggestion.
- "summary": 2-3 sentence summary of what happened.
- "outcome": one of {list(CALL_OUTCOMES)}.
- "callback_request": for callback, an exact quote of the LIVE CONTACT words requesting or agreeing to
  another conversation, in the original language; null otherwise. Never quote the agent or a recorded greeting.
- "sentiment": one of ["positive", "neutral", "negative"] (the contact's attitude).
- "successful": true/false. {('Success criteria: ' + success_criteria) if success_criteria else ''}
- "extracted": object with these keys (null when not mentioned):
{field_spec or '  (none)'}

TRANSCRIPT:
{text}"""
    try:
        result = await _analysis_json(prompt, conversation=answered)
        if result is None:
            return None
        if result.get("outcome") not in CALL_OUTCOMES:
            result["outcome"] = "completed"
        result["outcome"] = reconcile_outcome(result["outcome"], transcript,
                                              callback_request=result.get("callback_request"))
        from app.services.response_review import review_response
        return review_response(result, transcript)
    except Exception as exc:
        log.warning("call_analysis_failed", error=str(exc))
        return None
