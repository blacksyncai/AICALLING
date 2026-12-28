"""Drop replays of the same timed STT segment, never deduplicate on text alone."""


async def distinct_finals(events):
    from livekit.agents.stt import SpeechEventType

    seen = set()
    async for ev in events:
        if ev.type == SpeechEventType.FINAL_TRANSCRIPT and ev.alternatives:
            alt = ev.alternatives[0]
            if alt.end_time > alt.start_time:
                key = (alt.start_time, alt.end_time, alt.text)
                if key in seen:
                    continue
                seen.add(key)
        yield ev
