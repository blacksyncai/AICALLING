"""Deepgram Flux voices (text-to-speech) for the voice worker and voice previews.

Stored on agents as "deepgram:<model>", e.g. "deepgram:flux-bo-zh" (Bo, Mandarin). Audio comes from Deepgram's
/v2/speak endpoint as raw 16-bit PCM at 24 kHz, streamed as it's made (first audio in about half a second).
The account's Deepgram key (settings.deepgram_api_key, the same one used for speech-to-text) pays for it.
"""

from __future__ import annotations

import httpx

from app.agent.mistral_tts import make_chunked_livekit_tts, take_chunk, wav_header  # noqa: F401 (take_chunk re-used)
from app.config import settings

DEEPGRAM_VOICE_PREFIX = "deepgram:"
SPEAK_URL = "https://api.deepgram.com/v2/speak"
SAMPLE_RATE = 24000  # matches mistral_tts.wav_header


def is_deepgram_voice(voice_id: str | None) -> bool:
    return bool(voice_id) and voice_id.startswith(DEEPGRAM_VOICE_PREFIX)


def model_of(voice_id: str) -> str:
    return voice_id[len(DEEPGRAM_VOICE_PREFIX):]


async def iter_pcm16(client: httpx.AsyncClient, voice_id: str, text: str):
    """Yield 16-bit PCM as Deepgram streams it. Raises httpx.HTTPStatusError on API errors."""
    params = {"model": model_of(voice_id), "encoding": "linear16", "sample_rate": SAMPLE_RATE, "container": "none"}
    headers = {"Authorization": f"Token {settings.deepgram_api_key}", "Content-Type": "application/json"}
    async with client.stream("POST", SPEAK_URL, params=params, headers=headers, json={"text": text}) as resp:
        if resp.status_code >= 400:
            await resp.aread()
            resp.raise_for_status()
        carry = b""
        async for chunk in resp.aiter_bytes():
            buf = carry + chunk
            cut = len(buf) - len(buf) % 2
            carry = buf[cut:]
            if cut:
                yield buf[:cut]


async def synthesize_wav(voice_id: str, text: str) -> bytes:
    async with httpx.AsyncClient(timeout=30.0) as client:
        pcm = b"".join([c async for c in iter_pcm16(client, voice_id, text)])
    return wav_header(len(pcm)) + pcm


def make_livekit_tts(voice_id: str):
    return make_chunked_livekit_tts(voice_id, iter_fn=iter_pcm16, sample_rate=SAMPLE_RATE,
                                    model=model_of(voice_id), provider="Deepgram")
