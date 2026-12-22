from types import SimpleNamespace

from app.services.call_review import _seconds_until_next_run, review_call


def call(transcript, outcome="completed", meeting_link=None, metrics=None):
    return SimpleNamespace(transcript=transcript, outcome=outcome, meeting_link=meeting_link, metrics=metrics)


def issues(c):
    return {f["issue"] for f in review_call(c)}


def A(t):
    return {"role": "assistant", "text": t}


def U(t):
    return {"role": "user", "text": t}


def T(name, success=True, result=None):
    return {"role": "tool", "tool": name, "success": success, "result": result}


def test_lead_correcting_email_after_hang_up_is_flagged_once_thanks_is_not():
    # The Linwood call (Dec 22): booked, ended, then he spelled his name again and the agent ended twice.
    c = call([A("What's the best email to send the details to?"), U("Linwood G. Burns at Gmail dot com."),
              T("book_appointment", result={"booked": "Wed 10:30"}), T("end_call"), A("You're all set"),
              U("Lynwood G. Burns."), U("Okay. Thank you."), A("Good catch, let me fix"), U("Thank you."),
              T("end_call"), A("You're all set for tomorrow.")], outcome="meeting_booked", meeting_link="x")
    found = issues(c)
    assert "ended_twice" in found and "hung_up_on_lead" in found
    assert "booking_claim_without_booking" not in found


def test_a_clean_goodbye_is_not_flagged():
    c = call([A("Hey, is this Sam?"), U("Yes it is, who's this?"), A("Maya with BlackSync. Not a fit? No worries."),
              U("Not interested, thanks."), A("No problem, have a great day!"), T("end_call"), U("Thanks, bye.")],
             outcome="not_interested")
    assert issues(c) == set()


def test_hearing_check_right_after_a_real_answer():
    c = call([A("Hey, this is Linwood, right?"), U("Yes this is him"), A("Hello? Can you hear me okay?")])
    assert "hearing_check_after_answer" in issues(c)
    # After silence (no lead turn in between) it's the expected check-in.
    assert "hearing_check_after_answer" not in issues(call([A("Hey, is this Sam?"), A("Can you hear me okay?")]))


def test_booking_claim_without_a_booking_and_failed_tools():
    c = call([A("I've got Tuesday at 2."), T("check_availability", result={"slots": ["Tue 2"]}), U("Tuesday works"),
              T("book_appointment", success=False, result={"error": "slot taken"}), A("Great, you're all set for Tuesday!")])
    found = issues(c)
    assert {"booking_claim_without_booking", "booking_failed"} <= found
    t = call([U("Can I talk to a person?"), T("transfer_call", success=False, result={"status": "no_answer"})])
    assert "transfer_failed" in issues(t)


def test_loops_email_asks_internal_text_and_slow_replies():
    line = "Would it be worth a quick ten-minute walkthrough with our team?"
    c = call([A(line), U("what"), A(line), A("What's the best email?"), U("uh"), A("Sorry, what's your email?"),
              U("j at"), A("What is your email again?"), A("Summary: lead asked for info.")],
             metrics={"avg_turn_gap": 3.4})
    assert {"repeated_line", "email_asked_3x", "spoke_internal_text", "slow_replies"} <= issues(c)


def test_no_answer_calls_are_skipped():
    assert issues(call([A("Hey, is this Sam?")], outcome="no_answer")) == set()


def test_nightly_schedule():
    from datetime import datetime, timezone

    assert _seconds_until_next_run(datetime(2026, 12, 22, 8, 0, tzinfo=timezone.utc)) == 3600
    assert _seconds_until_next_run(datetime(2026, 12, 22, 10, 0, tzinfo=timezone.utc)) == 23 * 3600


def test_admin_endpoint_scans_every_account_and_reports_dial_health(client, make_client):
    import asyncio
    import uuid
    from datetime import datetime, timezone

    from app.database import AsyncSessionLocal
    from app.models.call_log import CallLog
    from tests.test_phone_numbers import _account

    a, owner = _account(client, make_client, "Review A")

    async def add(outcome, transcript, summary=None, extracted=None):
        async with AsyncSessionLocal() as db:
            db.add(CallLog(id=uuid.uuid4(), org_id=uuid.UUID(a["id"]), call_type="outbound", to_phone="+14155550100",
                           livekit_room_name=f"rv-{uuid.uuid4().hex[:8]}", status="completed", outcome=outcome,
                           transcript=transcript, summary=summary, extracted_data=extracted,
                           started_at=datetime.now(timezone.utc)))
            await db.commit()

    async def seed():
        await add("not_interested", [A("Hey, is this Sam?"), U("Yes this is Sam"), A("Hello? Can you hear me okay?")])
        await add("meeting_booked", [A("Is this Kim?"), U("Yes"), T("end_call"), U("wait my email is wrong it's kim at")])
        for _ in range(4):
            await add("failed", None, "Call failed — the call couldn't be placed.",
                      {"_dial_error": "Bandwidth call failed (429): Too many requests to +14155550100"})
    asyncio.run(seed())

    assert owner.get("/api/admin/call-review?hours=1").status_code in (401, 403)
    r = client.get(f"/api/admin/call-review?hours=1&org_id={a['id']}").json()
    kinds = {i["issue"]: i for i in r["issues"]}
    assert {"hearing_check_after_answer", "hung_up_on_lead"} <= set(kinds)
    ex = kinds["hung_up_on_lead"]["examples"][0]
    assert ex["account"] == "Review A" and ex["url"].endswith(ex["call_id"]) and "kim at" in ex["quote"]
    d = r["dial_health"]
    assert d["placed"] == 6 and d["failed"] == 4
    assert d["top_failure_reasons"][0] == {"reason": "the call couldn't be placed.", "count": 4}
    assert d["campaigns"][0]["failed_rate"] == round(4 / 6, 3)
    assert d["carrier_errors"][0]["count"] == 4 and "+1415" not in str(d["carrier_errors"])
    # The raw carrier error is internal: the customer's call page doesn't list it as extracted data.
    failed = next(c for c in owner.get("/api/calls/?page_size=50").json()["items"] if c["outcome"] == "failed")
    detail = owner.get(f"/api/calls/{failed['id']}").json()
    assert "_dial_error" in detail["extracted_data"]  # hidden by the "_" prefix in the UI, kept for admins
