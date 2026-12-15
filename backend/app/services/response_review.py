"""Evidence-bound post-call decisions; never schedules or sends a follow-up."""

import re

from app.agent.runtime import _live_contact_turns, reconcile_outcome

RESPONSE_OUTCOMES = (
    "no_decision",
    "insufficient_conversation",
    "busy",
    "information_requested",
    "declined_conversation",
    "potential_follow_up",
)
NEXT_ACTIONS = (
    "none_agreed",
    "callback_requested",
    "send_information",
    "meeting_booked",
    "human_review",
)
SCOPES = ("offer", "permission_to_speak", "meeting", "timing", "unknown")


def _normalized(text):
    return " ".join(str(text or "").casefold().replace("’", "'").split()).strip(" .!?")


def _words(text):
    return re.findall(r"[a-z0-9']+", _normalized(text))


def quote_from_contact(quote, transcript):
    """The quote, when the live contact really said it. Speech-to-text and the reviewer both paraphrase a little
    (a dropped "uh", a repeated word), so a quote whose words nearly all appear in what the contact said counts."""
    if not isinstance(quote, str) or not quote.strip():
        return None
    needle = _normalized(quote)
    turns = _live_contact_turns(transcript)
    if not needle or not turns:
        return None
    if any(needle in _normalized(t) for t in turns):
        return quote.strip()[:1200]
    words = _words(quote)
    if len(words) < 3:
        return None  # a one- or two-word quote must match exactly
    said = set(_words(" ".join(turns)))
    return quote.strip()[:1200] if sum(w in said for w in words) / len(words) >= 0.85 else None


def unresolved(transcript):
    turns = _live_contact_turns(transcript)
    words = re.findall(r"\w+", " ".join(turns))
    return "insufficient_conversation" if len(words) <= 3 else "no_decision"


def action_quote_from_contact(quote, action, transcript):
    grounded = quote_from_contact(quote, transcript)
    if not grounded:
        return None
    words = re.findall(r"\w+", _normalized(grounded))
    if set(words) <= {"thanks", "thank", "you"}:
        return None
    affirmations = {
        "yes",
        "yeah",
        "yep",
        "sure",
        "okay",
        "ok",
        "that",
        "works",
        "sounds",
        "good",
        "please",
        "do",
        "fine",
        "perfect",
    }
    if not set(words) <= affirmations:
        return grounded
    proposal = ""
    pattern = (
        r"\b(?:(?:call|catch|reach|phone) you|call (?:back|again)|another (?:time|day)|talk (?:later|tomorrow)|can we (?:speak|talk))\b"
        if action == "callback_requested"
        else r"\b(?:send|shoot|email|text)\b.{0,80}\b(?:you|email|text|information|details|link|valuation)\b"
    )
    for turn in transcript or []:
        if turn.get("role") in ("assistant", "agent"):
            proposal = _normalized(turn.get("text"))
        elif (
            turn.get("role") in ("user", "caller")
            and _normalized(grounded) in _normalized(turn.get("text"))
            and re.search(pattern, proposal)
        ):
            return grounded
    return None


# "It's on pause", "not right now", "maybe next year": a no for now, not for good.
_LATER = re.compile(
    r"\b(?:on (?:pause|hold)|paused|put (?:it )?on hold|not (?:right )?now|not (?:at )?this time|not yet|"
    r"maybe (?:later|next (?:year|month|spring|summer|fall))|next (?:year|spring|summer|fall)|"
    r"in a (?:few|couple(?: of)?) (?:months|weeks)|after the (?:holidays|new year)|down the road|"
    r"waiting (?:a (?:few|couple)|until|till)|(?:later|early) (?:this|next) year|not ready yet|"
    # "We're not considering selling yet", "still thinking", "I need to consult my wife": undecided, not a no.
    r"(?:selling|buying|moving|ready|decided|considering|considered|thinking|looking)\b.{0,20}\byet|"
    r"still (?:thinking|deciding|considering)|(?:need|have|got) to (?:consult|think|talk (?:it over|to|with)|discuss)|"
    r"let me (?:think|talk to|discuss)|haven't decided)\b")
# Words that show someone answered the phone or asked who's calling, not that they want the offer.
_NOT_INTEREST = re.compile(
    r"^(?:(?:hello|hi|hey|yes|yeah|yep|sure|okay|ok|speaking|go ahead|uh|um|mhm+)[\s,.!?]*)*"
    r"(?:(?:what|who|how)\b.{0,40}\b(?:can i do for you|help you|is this|this is about|calling about|you want|you"
    r" wanna talk about|are you)|who(?:'s| is) (?:this|calling))?[\s,.!?]*$")
# A call that never got going but where the person signalled a need or interest ("I kinda need help",
# "yeah I'm looking", "I'm interested"): worth a follow-up, not "no decision".
_INTEREST = re.compile(
    r"\b(?:need(?:s|ed)? (?:some |a little )?(?:help|to help)|need to (?:sell|buy|move)|(?:i'm|i am|we're|we are|still) "
    r"(?:looking|interested|thinking about)|yes,? (?:i'm|we're|i am|we are) (?:looking|interested)|"
    r"(?:want|wanted|planning) to (?:sell|buy|move)|interested in)\b")
_NOT_INTERESTED = re.compile(r"\b(?:not|no longer|never|don't|do not) (?:looking|interested|need|want)|not anymore\b")
_FOR_GOOD = re.compile(r"\b(?:don't call|do not call|stop calling|remove me|remove my (?:number|name)|take me off|"
                       r"take my (?:number|name) off|lose my number|calling me over and over|never|not interested at all)\b")


def _answers(transcript):
    """Live contact turns that reply to a question the agent just asked (not background talk or asides)."""
    live = {_normalized(t) for t in _live_contact_turns(transcript)}
    out, asked = [], False
    for turn in transcript or []:
        if turn.get("role") in ("assistant", "agent"):
            asked = "?" in (turn.get("text") or "")
        elif turn.get("role") in ("user", "caller"):
            text = turn.get("text") or ""
            if asked and _normalized(text) in live:
                out.append(text)
            asked = False
    return out


def later_quote(transcript):
    """The live contact's answer saying "not now, maybe later", unless they also refused for good."""
    turns = _live_contact_turns(transcript)
    if any(_FOR_GOOD.search(_normalized(t)) for t in turns):
        return None
    return next((t.strip()[:1200] for t in _answers(transcript) if _LATER.search(_normalized(t))), None)


def interest_quote(transcript):
    """The live contact's words signalling a need or interest, unless they also turned it down."""
    turns = _live_contact_turns(transcript)
    if any(_NOT_INTERESTED.search(_normalized(t)) or _FOR_GOOD.search(_normalized(t)) for t in turns):
        return None
    return next((t.strip()[:1200] for t in turns if _INTEREST.search(_normalized(t))), None)


def review_response(result, transcript):
    raw = result.get("response_analysis")
    if not isinstance(raw, dict):
        return result  # compatibility with older analyzers and stored reports
    out = dict(result)
    quote = quote_from_contact(raw.get("evidence_quote"), transcript)
    action_quote = quote_from_contact(raw.get("next_action_quote"), transcript)
    scope = (
        raw.get("response_scope") if raw.get("response_scope") in SCOPES else "unknown"
    )
    certainty = (
        raw.get("certainty")
        if raw.get("certainty") in ("clear", "ambiguous", "insufficient")
        else "ambiguous"
    )
    action = (
        raw.get("next_action")
        if raw.get("next_action") in NEXT_ACTIONS
        else "none_agreed"
    )
    if action in ("callback_requested", "send_information"):
        action_quote = action_quote_from_contact(
            raw.get("next_action_quote"), action, transcript
        )
    if action == "callback_requested" and action_quote:
        # Availability alone is not consent to another conversation. Other
        # languages retain the model's interpretation of a grounded quotation.
        timing_only = re.search(
            r"\b(busy|driving|no time|don't have time|can't talk|cannot talk)\b",
            _normalized(action_quote),
        )
        explicit = re.search(
            r"\b(?:(?:call|ring|phone|catch|reach|try) (?:me|us)|call (?:back|again|tomorrow|later)|another time|can we (?:talk|speak)|can you .{0,30}call)\b",
            _normalized(action_quote),
        )
        agreed = False
        proposal = ""
        for turn in transcript or []:
            if turn.get("role") in ("assistant", "agent"):
                proposal = _normalized(turn.get("text"))
            elif turn.get("role") in ("user", "caller") and _normalized(
                action_quote
            ) in _normalized(turn.get("text")):
                agreed = bool(
                    re.search(
                        r"\b(yes|yeah|sure|okay|ok|please do|that works)\b",
                        _normalized(action_quote),
                    )
                    and re.search(
                        r"\b(call you|call back|another time|talk tomorrow|can we talk)\b",
                        proposal,
                    )
                )
                if agreed:
                    break
        negated = re.search(
            r"\b(don't call|do not call|stop calling)\b", _normalized(action_quote)
        )
        if negated or (timing_only and not explicit and not agreed):
            action, action_quote = "none_agreed", None
    outcome = out.get("outcome")
    technical = (
        "no_answer",
        "voicemail",
        "screened",
        "failed",
        "wrong_number",
        "language_barrier",
    )
    protected = ("meeting_booked", "transferred", "do_not_call")
    if outcome not in (*technical, *protected):
        invalid_refusal = outcome == "not_interested" and (
            scope != "offer"
            or _normalized(quote)
            in ("thank you", "thanks", "hello", "hi", "sure", "okay")
        )
        invalid_interest = outcome in ("interested", "qualified") and (
            scope != "offer"
            # The only evidence is a greeting or "who is this?", or the contact's own refusal.
            or bool(quote) and (_NOT_INTEREST.match(_normalized(quote)) is not None
                                or _NOT_INTERESTED.search(_normalized(quote)) is not None))
        if invalid_refusal and quote and certainty == "clear" and scope == "timing":
            outcome = "busy"
        elif (
            invalid_refusal
            and quote
            and certainty == "clear"
            and scope == "permission_to_speak"
            and re.search(r"\b(no|decline|not interested)\b", _normalized(quote))
        ):
            outcome = "declined_conversation"
        elif (
            not quote
            or certainty != "clear"
            or invalid_refusal
            or invalid_interest
            or outcome == "declined_conversation"
            and scope != "permission_to_speak"
            or outcome == "completed"
        ):
            outcome = unresolved(transcript)
        if outcome == "callback" and (
            action != "callback_requested" or not action_quote
        ):
            outcome = "busy" if scope == "timing" and quote else unresolved(transcript)
    outcome = reconcile_outcome(
        outcome,
        transcript,
        callback_request=action_quote if action == "callback_requested" else None,
    )
    if action in ("callback_requested", "send_information") and not action_quote:
        action = "none_agreed"
    if (
        action == "send_information"
        and action_quote
        and outcome
        not in (*technical, *protected, "not_interested", "declined_conversation")
    ):
        outcome, quote, scope = "information_requested", action_quote, "offer"
    if outcome in technical or outcome in (
        "not_interested",
        "declined_conversation",
        "do_not_call",
    ):
        action, action_quote = "none_agreed", None
    if outcome == "meeting_booked":
        action = "meeting_booked"
    elif action == "meeting_booked":
        action, action_quote = "human_review", None
    if outcome == "callback" and action != "callback_requested":
        outcome = unresolved(transcript)
    if outcome in ("not_interested", "no_decision", "busy", "insufficient_conversation", "potential_follow_up"):
        later = later_quote(transcript)
        if later and outcome == "not_interested" and quote and certainty == "clear":
            # A clear no stays a no, unless "not right now" is that answer or clarifies it afterwards.
            turns = [_normalized(t) for t in _live_contact_turns(transcript)]
            at = lambda q: next((i for i, t in enumerate(turns) if _normalized(q)[:60] in t), -1)
            if at(later) < at(quote):
                later = None
        if later:
            outcome, quote, scope, certainty = "potential_follow_up", later, "timing", "clear"
            if out.get("sentiment") == "negative":
                out["sentiment"] = "neutral"  # "on pause" isn't a hostile reaction
        elif outcome in ("no_decision", "insufficient_conversation") and interest_quote(transcript):
            # The call never got anywhere (cut off, garbled audio), but they said they need help / are looking.
            outcome, quote, scope, certainty = "potential_follow_up", interest_quote(transcript), "offer", "clear"
        elif outcome == "potential_follow_up" and not quote:
            outcome = unresolved(transcript)
    out["outcome"] = outcome
    out["response_analysis"] = {
        "version": 1,
        "response": outcome,
        "evidence_quote": quote,
        "response_scope": scope,
        "certainty": certainty,
        "next_action": action,
        "next_action_quote": action_quote,
        "channel": raw.get("channel")
        if action in ("callback_requested", "send_information")
        and raw.get("channel") in ("phone", "email", "text")
        else None,
        "timeline": quote_from_contact(raw.get("timeline"), transcript)
        if action_quote and raw.get("timeline")
        else None,
        "meeting_response": raw.get("meeting_response")
        if raw.get("meeting_response")
        in ("accepted", "declined", "not_discussed", "unclear")
        else "not_discussed",
    }
    from app.services.call_reasons import applies

    if applies(outcome):
        from app.services.call_reasons import decide

        reason, reason_quote = decide(raw.get("reason"), raw.get("reason_quote"), _live_contact_turns(transcript))
        if reason:
            out["response_analysis"]["reason"] = reason
            out["response_analysis"]["reason_quote"] = reason_quote
    return out


def routing_outcome(call):
    outcome = getattr(call, "outcome", "")
    review = getattr(call, "response_analysis", None) or {}
    if outcome not in (
        "do_not_call",
        "not_interested",
        "declined_conversation",
        "voicemail",
        "screened",
        "no_answer",
        "failed",
        "meeting_booked",
        "transferred",
    ) and (
        review.get("version") == 1
        and review.get("next_action") == "callback_requested"
        and review.get("next_action_quote")
    ):
        return "callback"
    return outcome
