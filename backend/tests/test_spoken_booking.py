import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from app.services import calendar
from tests.test_voice_audit import context

ZONE = "America/New_York"
SLOTS = [{"start": f"2030-01-07T{hour}:00:00Z", "label": f"Monday {hour-5}:00", "id": hour}
         for hour in (16, 17, 18)]


@pytest.mark.parametrize("words,index", [("One", 2), ("at one", 2), ("one o’clock", 2), ("1", 2),
    ("Let’s do one.", 2), ("Twelve", 1), ("Let’s do, uh, twelve.", 1), ("The first one", 0)])
def test_recent_slots(words, index):
    earlier = dict(SLOTS[2], start="2030-01-06T18:00:00Z")
    assert calendar.pick_slot([earlier] + SLOTS, words, ZONE, SLOTS) is SLOTS[index]


def test_no_substitution():
    assert not calendar.pick_slot(SLOTS, "one moment", ZONE)
    assert not calendar.pick_slot(SLOTS, "one next week", ZONE)
    assert not calendar.pick_slot(SLOTS + [dict(SLOTS[2], start="2030-01-08T18:00:00Z")], "one", ZONE)
    assert not calendar.pick_slot(SLOTS, "at two", ZONE)


@pytest.mark.asyncio
async def test_replayed_final_distinct_audio_and_interims():
    from app.agent.utterances import distinct_finals
    from livekit.agents.stt import SpeechEventType as T

    async def stream():
        for text in ["Let's", "Let's do", "Let's do, uh"]:
            yield NS(type=T.INTERIM_TRANSCRIPT, alternatives=[NS(text=text)])
        for start, text in [(1, "Let's do, uh, twelve."), (1, "Let's do, uh, twelve."),
                            (3, "Let's do, uh, twelve."), (5, "Actually, one")]:
            yield NS(type=T.FINAL_TRANSCRIPT, alternatives=[NS(start_time=start, end_time=start+1, text=text)])
    events = [e async for e in distinct_finals(stream())]
    assert len(events) == 6
    assert [e.alternatives[0].start_time for e in events if e.type == T.FINAL_TRANSCRIPT] == [1, 3, 5]


@pytest.mark.asyncio
@pytest.mark.parametrize("success", [True, False])
async def test_confirmation_and_close_wait_for_receipt_and_audio(monkeypatch, success):
    import agent_worker as worker
    run = worker._CallRun("unit", "outbound")
    run.slots = run.last_found = SLOTS
    started, release, closing, played = [asyncio.Event() for _ in range(4)]
    lines, writes, closed = [], [], []

    def say(text, **kwargs):
        lines.append(text)
        if len(lines) == 2:
            closing.set()
            return NS(interrupted=False, wait_for_playout=played.wait)
        return NS(interrupted=False, wait_for_playout=AsyncMock())

    async def book(start, *args, **kw):
        writes.append(start)
        started.set()
        await release.wait()
        if not success:
            raise calendar.CalendarUnavailable("timeout")
        return "receipt"

    monkeypatch.setattr(calendar, "fetch_slots", AsyncMock(return_value=SLOTS))
    monkeypatch.setattr(calendar, "create_booking", book)
    # Capture the scheduling boundary before delete_room could touch LiveKit.
    def keep(task):
        closed.append(True)
        task.cancel()
    monkeypatch.setattr(worker, "_keep", keep)
    ref = {"session": NS(say=say)}
    tools = {f.__name__: f for f in worker._build_tools({"enable_booking": True, "calendar_timezone": ZONE},
             run, NS(room=NS(name="unit")), ref, {"email": "a@example.com"})}
    args = ("twelve", "a@example.com", context())
    call = asyncio.create_task(tools["book_appointment"](*args))
    await asyncio.wait_for(started.wait(), 2)
    assert len(lines) == 1 and "five seconds" in lines[0]
    await tools["end_call"]("completed", context())
    duplicate = asyncio.create_task(tools["book_appointment"](*args))
    await asyncio.sleep(0)
    assert not closed and len(lines) == 1
    release.set()
    if success:
        await asyncio.wait_for(closing.wait(), 2)
        assert run.meeting_link == "receipt" and "all set" in lines[-1]
        await tools["end_call"]("meeting_booked", context())
        assert not closed
        played.set()
        await call
        assert closed == [True] and run.outcome == "meeting_booked"
    else:
        assert "not confirmed" in await call
        assert len(lines) == 1 and not closed
    await duplicate
    assert writes == [SLOTS[1]["start"]]
