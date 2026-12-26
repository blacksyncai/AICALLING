"""Deepgram: call keyterms for every agent, hidden card and SSN numbers, Flux as an option, and the Bo voice."""
import asyncio

import httpx

from app.agent.runtime import call_keyterms, redact_sensitive_text, redact_transcript


def test_keyterms_come_from_each_calls_own_details():
    cfg = {"business_name": "Nexlink", "persona_name": "Jennifer",
           "fact_card": {"company_name": "Acme Capital Investments", "short_name": "ACI"},
           "voice_tuning": {"keyterms": ["Peterbilt 567"], "pronunciations": [{"word": "Altorfer", "say": "all torfer"}]}}
    variables = {"full_name": "Stacy Van Horn", "name": "Stacy", "company": "JX Truck Center", "phone": "+17345550100",
                 "email": "a@b.co", "equipment": "Caterpillar D6K LGP", "notes": "call after 5", "first_name": "there"}
    terms = call_keyterms(cfg, variables)
    for want in ["Peterbilt 567", "Nexlink", "Jennifer", "ACI", "Stacy Van Horn", "Horn", "JX Truck Center",
                 "Altorfer", "Caterpillar D6K LGP"]:
        assert want in terms
    assert "+17345550100" not in terms and "a@b.co" not in terms and "call after 5" not in terms
    many = call_keyterms({"voice_tuning": {"keyterms": [f"Term {i}" for i in range(80)]}}, {})
    assert len(many) == 50


def test_card_and_ssn_numbers_are_hidden_but_phone_numbers_stay():
    assert redact_sensitive_text("My card number is 4111 1111 1111 1111, expires 12/28.") == \
        "My card number is [card number], expires 12/28."
    assert redact_sensitive_text("card is four one one one one one one one one one one one one one one one") == \
        "card is [card number]"
    assert redact_sensitive_text("my ssn is 123-45-6789") == "my ssn is [social security number]"
    for keep in ["Call me at 734 883 7156.", "The price is 125,000 and the zip is 48104.", "Order 4111111111111112"]:
        assert redact_sensitive_text(keep) == keep
    turns = redact_transcript([{"role": "user", "text": "social is 123 45 6789"}, {"role": "tool", "tool": "x"}])
    assert turns[0]["text"] == "social is [social security number]" and turns[1] == {"role": "tool", "tool": "x"}


def test_stt_choice(monkeypatch):
    import agent_worker
    from app.config import settings

    monkeypatch.setattr(settings, "deepgram_api_key", "test-key")
    stt, flux = agent_worker._call_stt({"business_name": "Acme"}, "en", {"full_name": "Jo Smith"})
    assert flux and type(stt).__name__ == "STTv2"  # BSA is the default for English
    stt, flux = agent_worker._call_stt({"business_name": "Acme", "voice_tuning": {"bsa_stt": False}}, "en",
                                       {"full_name": "Jo Smith"})
    assert not flux and "Acme" in stt._opts.keyterm and stt._opts.redact == ["pci", "ssn"]
    stt, flux = agent_worker._call_stt({"voice_tuning": {"live_number_hiding": True}}, "en", {})
    assert not flux and stt._opts.redact == ["pci", "ssn"]
    stt, flux = agent_worker._call_stt({"redact_sensitive": False, "voice_tuning": {"stt_model": "nova-3"}}, "en", {})
    assert not flux and not stt._opts.redact
    stt, flux = agent_worker._call_stt({"business_name": "Acme"}, "zh", {})
    assert not flux and not stt._opts.keyterm and not stt._opts.redact  # Flux and hints are English-only


def test_bo_voice_streams_pcm_from_deepgram(monkeypatch):
    from app.agent import deepgram_tts
    from app.agent.mistral_tts import take_chunk
    from app.agent.voices import FEATURED_VOICES

    assert any(v["id"] == "deepgram:flux-bo-zh" and v["language"] == "zh" for v in FEATURED_VOICES)
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return httpx.Response(200, content=b"\x01\x00" * 100 + b"\x02")

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return b"".join([c async for c in deepgram_tts.iter_pcm16(client, "deepgram:flux-bo-zh", "你好")])

    pcm = asyncio.run(run())
    assert len(pcm) % 2 == 0 and "v2/speak" in seen["url"] and "model=flux-bo-zh" in seen["url"]
    assert take_chunk("您好，我是博。请问您现在方便吗？我们", final=False, first=True)[0] == "您好，我是博。请问您现在方便吗？"


def test_zane_voices_start_louder():
    from app.agent.voices import FEATURED_VOICES, default_volume

    zane = [v["id"] for v in FEATURED_VOICES if v.get("family") == "Zane"]
    assert len(zane) == 3 and all(default_volume(v) == 1.4 for v in zane)
    assert default_volume("97f03c16-fab2-4747-b655-9caefbd68fcf") is None
