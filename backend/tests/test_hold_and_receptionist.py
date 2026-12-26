"""Dec 23 (Nexlink): receptionists hung up on as voicemail, the agent talking into holds and recordings."""
from app.agent.runtime import (
    back_from_hold, hold_recording, live_business_greeting, number_greeting_match, put_on_hold,
    recorded_announcement, voicemail_greeting_match,
)
from app.agent.voice_tuning import voice_tuning


def test_receptionist_greeting_is_live_not_voicemail():
    for t in ["Thank you for calling Altorfer.", "for calling altorfer.", "Foley, how can I help you?",
              "Thank you for calling Foley Incorporated Piscataway location.", "Sales, this is Mike."]:
        assert live_business_greeting(t)
        assert number_greeting_match(t) is None
        assert voicemail_greeting_match(t) is None
    assert not live_business_greeting("Hello?")
    # A business mailbox still counts once it says a mailbox phrase.
    assert voicemail_greeting_match("Thank you for calling Sloan. We're sorry we missed your call. Please leave us a message")


def test_put_on_hold_and_back():
    for t in ["Yep. One minute.", "Let me put you on hold.", "Hold on, let me grab him.", "Let me see if he's in.",
              "Let me transfer you to sales."]:
        assert put_on_hold(t), t
    for t in ["I think so.", "Yes, it's still available.", "We use Cat Financial.", "Hold on, what company is this?"]:
        assert not put_on_hold(t), t
    for t in ["This call is being recorded for quality assurance training, and learning purposes.",
              "Thank you for holding, your call is important to us.", "Here at TruckPaper we carry a wide range of trucks."]:
        assert hold_recording(t) and not back_from_hold(t), t
    for t in ["Hello?", "This is Mike.", "Sorry about that, what was it?", "Used truck sales, this is Dana."]:
        assert back_from_hold(t), t


def test_recorded_announcement_vs_person():
    assert recorded_announcement("This call is being recorded for quality assurance training, and learning purposes.")
    assert recorded_announcement("Please continue to hold.")
    assert not recorded_announcement("I was on hold forever")
    assert not recorded_announcement("Thank you for calling Altorfer.")
    assert not recorded_announcement("Who's calling?")


def test_reply_delay_seconds():
    assert voice_tuning({})["min_delay"] == 0.35
    assert voice_tuning({"responsiveness": 0.6})["min_delay"] == 0.47
    t = voice_tuning({"reply_delay_seconds": 0.8, "responsiveness": 0.9})
    assert t["min_delay"] == 0.8 and t["max_delay"] >= 2.3
    assert voice_tuning({"reply_delay_seconds": 9})["min_delay"] == 2.0


def test_outbound_calls_get_the_call_handling_block():
    from app.agent.runtime import build_instructions

    cfg = {"system_prompt": "Pitch financing.", "business_name": "Acme"}
    assert "# WHO PICKED UP" in build_instructions(cfg, {}, channel="phone", call_type="outbound")
    assert "# WHO PICKED UP" not in build_instructions(cfg, {}, channel="phone", call_type="inbound")
    assert "# WHO PICKED UP" not in build_instructions(cfg, {}, channel="web")


def test_dec23_pacific_live_test_calls():
    """Tom's Truck Center: the line's recording is a queue, not voicemail. Chuck: "Hi. If you" is half a sentence."""
    from app.agent.runtime import (live_business_greeting, recorded_announcement, unfinished_sentence,
                                   voicemail_greeting_match)

    toms = "Thank you for calling. To ensure the highest level of customer care, this call may be recorded."
    assert live_business_greeting(toms) and recorded_announcement(toms)
    assert voicemail_greeting_match(toms) is None
    assert not recorded_announcement("Thanks for calling Foley, this call may be recorded, how can I help you?")
    assert not recorded_announcement("Thank you for calling Altorfer.")

    assert unfinished_sentence("Hi. If you") and unfinished_sentence("Hi. If you.")
    assert unfinished_sentence("Yeah, so the thing is")
    for done in ["Hello?", "Yes, this is Chuck.", "Speaking.", "Hi.", "Not interested.", "Sure, go ahead."]:
        assert not unfinished_sentence(done)
