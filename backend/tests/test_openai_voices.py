"""OpenAI voices (Marin, Cedar) are offered in the picker and spoken through OpenAI, never Cartesia."""

import pytest

from app.agent import openai_tts
from app.agent.expressions import enabled_for
from app.routers.settings import build_catalog


def test_marin_and_cedar_listed_as_openai_voices():
    voices = {v["id"]: v for v in build_catalog([], [], can_preview=True)}
    for vid, name in (("openai:marin", "Marin"), ("openai:cedar", "Cedar")):
        assert voices[vid]["name"] == name and voices[vid]["provider"] == "openai"
        assert voices[vid]["models"] == [openai_tts.MODEL] and voices[vid]["category"] == "standard"
        assert not enabled_for({"voice_id": vid, "voice_tuning": {"expressions_enabled": True}})


def test_voice_ids_are_validated():
    assert openai_tts.provider_voice_id("openai:marin") == "marin"
    with pytest.raises(ValueError):
        openai_tts.provider_voice_id("openai:sol")
    assert not openai_tts.is_openai_voice("97f03c16-fab2-4747-b655-9caefbd68fcf")
