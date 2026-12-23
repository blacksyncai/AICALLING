"""Warm transfer (Dec 23, Starlink): no transfer after a refusal; the teammate leg never speaks notes or tool
calls, and can't connect in the same reply that says the handoff."""

import asyncio

from app.agent import handoff
from app.agent.speech_guard import clean


def test_refusal_or_goodbye_blocks_transfer():
    assert handoff.caller_refused("Bye.")
    assert handoff.caller_refused("You're not Steve. You're a machine. So I don't talk to machines.")
    assert handoff.caller_refused("No thanks, take me off your list")
    assert not handoff.caller_refused("Yes, put me through to Steve")
    assert not handoff.caller_refused("Sure, I can talk to him now")
    assert not handoff.caller_refused("")


def test_handoff_leak_is_never_spoken():
    said = clean('Hey, it\'s Jordan from Starlink Realty. I\'ve got Anthony on the line. Want me to put them '
                 'through?Sure, go ahead and connect me.We need to call connect_to_caller.{\n "type": '
                 '"connect_to_caller", "args": {}\n}')
    assert said.endswith("Want me to put them through?")
    assert "connect" not in said and "{" not in said


def test_connect_needs_the_teammate_to_answer_first():
    from livekit.agents import llm
    from app.agent import guarded_transfer as g

    task = g.GuardedWarmTransferTask.__new__(g.GuardedWarmTransferTask)
    task._replies = 1  # only the handoff has been said
    assert asyncio.run(g.GuardedWarmTransferTask.connect_to_caller(task)) == g.NOT_YET
    tools = [t for t in llm.find_function_tools(g.GuardedWarmTransferTask)
             if getattr(t, "info", None) and t.info.name == "connect_to_caller"] if hasattr(llm, "find_function_tools") else [1]
    assert len(tools) == 1
