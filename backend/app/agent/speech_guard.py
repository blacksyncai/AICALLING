"""
Stops model "leaks" from being spoken.

Reasoning models (gpt-oss on Cerebras) sometimes stream their private notes and imagined next turns into
the reply: "...for the invite?We need to capture email then book.Sure, you can send it to tony@...{ "slot":
... }". Everything after the first sign of that is dropped — never spoken, never kept in the call's history.

Signs: a sentence running straight into the next with no space ("invite?We"), braces (JSON), stage directions
in square brackets ("[Call ended]"), and note / role markers. Tool calls in the same stream still go through.
"""

from __future__ import annotations

import re

_SEAM = re.compile(r"(?<=[a-z0-9][.?!])(?=[A-Z])"  # "invite?We" — two messages glued together
                   # The same seam hidden behind an expression tag: 'right?<emotion value="happy"/>Great, you're
                   # booked' is the model asking, then answering for the caller and carrying on.
                   r"|(?<=[a-z0-9]\?)(?=<emotion[^>]*>\s*[A-Z])")
# Saying the meeting is booked (or the invite is coming). Only true once the booking tool has confirmed it.
BOOKING_CLAIM = re.compile(
    r"\b(?:you(?:['’]re| are) (?:all )?(?:booked|set for|confirmed for|scheduled)"
    r"|(?:i['’]ve|i have|we['’]ve|we have)(?: got you)? (?:booked|scheduled)|got you (?:booked|scheduled|down for)"
    r"|booked you|(?:it['’]s|that['’]s|you['’]re) (?:all )?booked"
    r"|(?:i['’]ll|i will|we['’]ll) send (?:you |over )?(?:the|an|a|your)(?: calendar)? invite"
    r"|invite is on (?:its|the) way|(?:i['’]ve |just )sent (?:you )?(?:the|an|a)(?: calendar)? invite)\b", re.IGNORECASE)
# The same glued seam behind an ellipsis: "Do you have a quick minute?...We need to get email." (Dec 23, Nexlink),
# or a whole reply that is a note: "...We should wait for them to answer."
_ELLIPSIS_SEAM = re.compile(r"(?:(?<=[a-z0-9.?!])|^\s*)(?:\.{2,}|…)\s*(?=[A-Z])")
# Planning said as a sentence of its own: the model talking to itself about the caller ("We need to get email.
# Let's ask.", "We should wait for them to answer", "The caller hasn't said"). People on the phone say "I" and "you".
_PLANNING = re.compile(
    r"(?:^|(?<=[.!?]\s)|(?<=[.!?])|(?<=\n))\s*(?:"
    r"We (?:should|need to|must|have to|will need to|'ll need to) (?:now )?(?:wait|ask|get|capture|collect|confirm"
    r"|check|respond|answer|move on|end the call|book|keep|follow|note|record|clarify|acknowledge|offer|transfer|stay)"
    r"(?! (?:you|your|with|back|in touch|a time|that over)\b)"
    r"|Let's (?:ask|wait|confirm|respond|check|move on|end|note|record|clarify|acknowledge|offer|capture|collect|get (?!you\b))"
    r"|(?:Now |So )?(?:[Tt]he )?(?:caller|contact|lead|customer|prospect|user|receptionist) (?:said|says|asked|asks|wants|is|isn't|has|hasn't|didn't|needs|seems)\b"
    r"|(?:Wait|Waiting) for (?:them|the (?:caller|contact|user|receptionist)) to\b)")
_MARKERS = re.compile(r"[{}\[\]→]|\((?:Note|wait|waiting|pause|stop)|\bNote:|"
r"<\||\b(?:assistant|user|system)\s*:|\bThe (?:assistant|user) (?:should|is|wants|said)",
                      re.IGNORECASE)
# Call notes read out loud as a labelled line at the start of a sentence: "Summary:", "Call summary -",
# "Outcome:", "Disposition:" (Dec 22). Case-sensitive, so "here's the outcome:" in conversation is fine.
_NOTES = re.compile(r"(?:^|(?<=[.!?]\s)|(?<=\n))(?:Call )?(?:[Ss]ummary|Outcome|Disposition|Call notes|Internal notes|"
                    r"Next action|Lead intent|Booking status)\s*[:\-–—]\s")
# Internal names that must never be read out (tool calls / outcome codes written as text).
_INTERNAL_NAMES = re.compile(r"\b(?:end_call|check_availability|book_appointment|transfer_call|meeting_booked|"
                             r"not_interested|not_qualified|no_answer|do_not_call|wrong_number|connect_to_caller|decline_transfer|"
                             r"voicemail_detected|connect[ _]underscore)\b|\bfunctions\.")
_HOLD = 24  # keep this much unspoken until more arrives, so a marker split across chunks is still caught


class SpeechGuard:
    def __init__(self, expressions: bool = False, *, allow_laughter: bool = True, no_booking_yet: bool = False) -> None:
        # True while a booking agent hasn't booked anything on this call: it may not say that it has.
        self.no_booking_yet = no_booking_yet
        self.claim_cut = False
        from app.agent.expressions import MarkupParser
        self.markup = MarkupParser(expressions, stage_directions=True, allow_laughter=allow_laughter)
        self.expressions = expressions
        self.buffer = ""
        self.sent = 0
        self.cut_at: int | None = None

    @property
    def cut(self) -> bool:
        return self.cut_at is not None

    def _find_cut(self) -> int | None:
        markers = self.buffer.replace("[laughter]", " " * 10) if self.expressions else self.buffer
        hits = [m.start() for m in (_SEAM.search(self.buffer), _MARKERS.search(markers),
                                    _INTERNAL_NAMES.search(self.buffer), _NOTES.search(self.buffer),
                                    _ELLIPSIS_SEAM.search(self.buffer), _PLANNING.search(self.buffer)) if m]
        claim = BOOKING_CLAIM.search(self.buffer) if self.no_booking_yet else None
        if claim:
            # Drop the whole sentence that makes the claim (and everything after it).
            ends = [m.end() for m in re.finditer(r"[.!?][\"']?\s*(?:<emotion[^>]*>\s*)?", self.buffer[:claim.start()])]
            start = ends[-1] if ends else 0
            if not hits or start <= min(hits):
                self.claim_cut = True
            hits.append(start)
        return min(hits) if hits else None

    def feed(self, text: str) -> str:
        """New model text in; the part that's safe to speak now out."""
        text = self.markup.feed(text).replace("*", "")  # markdown emphasis ("**937-555-0142**") would be read out
        if self.cut:
            self.buffer += text  # kept only for the log
            return ""
        self.buffer += text
        cut = self._find_cut()
        if cut is not None:
            self.cut_at = cut
            out = self.buffer[self.sent:cut]
            self.sent = cut
            return out
        safe = max(self.sent, len(self.buffer) - _HOLD)
        # A completed sentence cannot be the unfinished prefix of any of the
        # protected internal markers. Release it now instead of waiting for
        # another 24 characters (or the end of the model's reply). Retain full
        # text for cross-chunk seam detection such as "Question?We need...".
        boundaries = list(re.finditer(r"[.!?][\"']?(?=\s)|[!?][\"']?$", self.buffer[self.sent:]))
        if boundaries:
            safe = max(safe, self.sent + boundaries[-1].end())
        out = self.buffer[self.sent:safe]
        self.sent = safe
        return out

    def flush(self) -> str:
        self.buffer += self.markup.flush()
        if self.cut:
            return ""
        out = self.buffer[self.sent:]
        self.sent = len(self.buffer)
        return out

    @property
    def dropped(self) -> str:
        return self.buffer[self.cut_at:] if self.cut else ""


def clean(text: str, *, expressions: bool = False, allow_laughter: bool = True) -> str:
    """Whole-text version (for checks and tests)."""
    g = SpeechGuard(expressions, allow_laughter=allow_laughter)
    return (g.feed(text) + g.flush()).strip()


async def guarded(stream, on_cut=None, *, expressions: bool = False, allow_laughter: bool = True,
                  no_booking_yet: bool = False, on_claim=None):
    """Wrap an LLM node stream (str or ChatChunk items): speak only the clean part, keep tool calls.
    `no_booking_yet`: also drop "you're booked" style claims; `on_claim(spoken)` is told what was said before it."""
    guard = SpeechGuard(expressions, allow_laughter=allow_laughter, no_booking_yet=no_booking_yet)
    tool_called = False
    async for chunk in stream:
        if isinstance(chunk, str):
            out = guard.feed(chunk)
            if out:
                yield out
            continue
        delta = getattr(chunk, "delta", None)
        if delta is not None and delta.content:
            out = guard.feed(delta.content)
            chunk = chunk.model_copy(update={"delta": delta.model_copy(update={"content": out or None})})
            if not out and not delta.tool_calls and not getattr(chunk, "usage", None):
                continue
        if delta is not None and delta.tool_calls:
            tool_called = True
        yield chunk
    tail = guard.flush()
    if tail:
        yield tail
    if guard.cut and on_cut:
        on_cut(guard.dropped)
    if guard.claim_cut and on_claim and not tool_called:
        on_claim(guard.buffer[:guard.cut_at])
