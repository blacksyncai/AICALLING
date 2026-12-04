"""OpenAI's built-in voices (gpt-4o-mini-tts), namespaced "openai:<voice>" so they never reach Cartesia."""
from __future__ import annotations

import io
import wave

import httpx

from app.config import settings

MODEL = "gpt-4o-mini-tts"
PREFIX = "openai:"
VOICES = {"alloy", "ash", "ballad", "coral", "echo", "fable", "nova", "onyx", "sage", "shimmer", "verse",
          "marin", "cedar"}
# Steers delivery: this model reads instructions, so keep it on a natural phone voice.
INSTRUCTIONS = "Speak naturally and conversationally, like a friendly person on a phone call. Don't sound like you're reading."


def is_openai_voice(voice_id) -> bool:
    return bool(voice_id and voice_id.startswith(PREFIX))


def provider_voice_id(voice_id: str) -> str:
    value = voice_id.removeprefix(PREFIX)
    if not is_openai_voice(voice_id) or value not in VOICES:
        raise ValueError("Invalid OpenAI voice")
    return value


def _speed(speed: float) -> float:
    return max(0.25, min(4.0, float(speed or 1.0)))


def make_livekit_tts(voice_id: str, *, speed: float = 1.0):
    from livekit.plugins import openai

    if not settings.openai_api_key:
        raise ValueError("OpenAI API key is not configured")
    return openai.TTS(model=MODEL, voice=provider_voice_id(voice_id), speed=_speed(speed),
                      instructions=INSTRUCTIONS, api_key=settings.openai_api_key)


async def synthesize_wav(voice_id: str, text: str, *, speed: float = 1.0) -> bytes:
    if not settings.openai_api_key:
        raise ValueError("OpenAI API key is not configured")
    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.post(
            "https://api.openai.com/v1/audio/speech", headers={"Authorization": f"Bearer {settings.openai_api_key}"},
            json={"model": MODEL, "voice": provider_voice_id(voice_id), "input": text, "speed": _speed(speed),
                  "instructions": INSTRUCTIONS, "response_format": "pcm"})
        response.raise_for_status()
    if not response.content or len(response.content) % 2:
        raise ValueError("Invalid OpenAI audio response")
    output = io.BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setnchannels(1); wav.setsampwidth(2); wav.setframerate(24000)
        wav.writeframes(response.content)
    return output.getvalue()
