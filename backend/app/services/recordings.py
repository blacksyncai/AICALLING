"""
Call recordings — LiveKit egress records the room's audio into one two-channel OGG file (the agent on
one side, the caller on the other) and uploads it straight to an S3-compatible bucket (Railway Buckets,
Cloudflare R2, AWS S3…). Playback uses short-lived presigned URLs, so the bucket
stays private and every request goes through the account check first.
"""

from __future__ import annotations

import asyncio
import uuid

import structlog

from app.config import settings
from app.models.agent import Agent

log = structlog.get_logger(__name__)

URL_TTL_SECONDS = 15 * 60
# Stable links to a call's audio (GET /api/recordings/{call_id}?exp=&sig=): signed for one call of one account,
# they redirect to a fresh presigned URL each time they're played. Reads (API, MCP) get a week; payloads a CRM or
# webhook consumer stores once (call.completed, CRM call activities) get a year.
LINK_TTL_SECONDS = 7 * 86400
STORED_LINK_TTL_SECONDS = 365 * 86400


def enabled_for(agent: Agent | None) -> bool:
    return settings.recordings_ready and (agent is None or agent.record_calls is not False)


def key_for(org_id: uuid.UUID, call_id: uuid.UUID) -> str:
    return f"recordings/{org_id}/{call_id}.ogg"


async def start(room_name: str, key: str) -> str:
    """Start recording the room; returns the egress ID."""
    from livekit import api

    from app.services.outbound_call import _lk

    s3 = api.S3Upload(
        access_key=settings.recordings_s3_access_key,
        secret=settings.recordings_s3_secret_key,
        region=settings.recordings_s3_region or "auto",
        endpoint=settings.recordings_s3_endpoint,
        bucket=settings.recordings_s3_bucket,
        force_path_style=settings.recordings_s3_force_path_style,
    )
    lk = _lk()
    try:
        info = await lk.egress.start_room_composite_egress(api.RoomCompositeEgressRequest(
            room_name=room_name,
            audio_only=True,
            # Agent and caller on separate channels: Radar re-checks voicemail greetings on the caller's side.
            audio_mixing=api.AudioMixing.DUAL_CHANNEL_AGENT,
            file_outputs=[api.EncodedFileOutput(file_type=api.EncodedFileType.OGG, filepath=key, s3=s3)],
        ))
    finally:
        await lk.aclose()
    log.info("recording_started", room=room_name, egress_id=info.egress_id, key=key)
    return info.egress_id


def _s3():
    import boto3
    from botocore.config import Config

    return boto3.client(
        "s3",
        endpoint_url=settings.recordings_s3_endpoint or None,
        region_name=settings.recordings_s3_region or "auto",
        aws_access_key_id=settings.recordings_s3_access_key,
        aws_secret_access_key=settings.recordings_s3_secret_key,
        config=Config(signature_version="s3v4",
                      s3={"addressing_style": "path" if settings.recordings_s3_force_path_style else "auto"}),
    )


def _exists(key: str) -> bool:
    try:
        _s3().head_object(Bucket=settings.recordings_s3_bucket, Key=key)
        return True
    except Exception:
        return False


def _presign(key: str) -> str:
    return _s3().generate_presigned_url(
        "get_object",
        Params={"Bucket": settings.recordings_s3_bucket, "Key": key, "ResponseContentType": "audio/mpeg" if key.endswith(".mp3") else "audio/ogg"},
        ExpiresIn=URL_TTL_SECONDS,
    )


async def playback_url(key: str) -> str | None:
    """A presigned URL once the file has landed in the bucket, else None (still processing)."""
    if not settings.recordings_ready or not key:
        return None
    if not await asyncio.to_thread(_exists, key):
        return None
    return await asyncio.to_thread(_presign, key)


# ── Download as MP3 ──────────────────────────────────────────────────────────


def mp3_key(key: str) -> str:
    return key if key.endswith(".mp3") else key.rsplit(".", 1)[0] + ".mp3"


def _to_mp3(data: bytes) -> bytes:
    """Any recording (OGG/Opus from browser tests or older egress files) → MP3, keeping its channels."""
    import io

    import av

    src = av.open(io.BytesIO(data))
    ain = src.streams.audio[0]
    out_buf = io.BytesIO()
    dst = av.open(out_buf, mode="w", format="mp3")
    layout = "stereo" if (ain.codec_context.channels or 1) > 1 else "mono"
    aout = dst.add_stream("libmp3lame", rate=44100, layout=layout)
    aout.bit_rate = 96_000
    resampler = av.AudioResampler(format=aout.codec_context.format, layout=layout, rate=44100)
    for frame in src.decode(ain):
        for rf in resampler.resample(frame):
            for pkt in aout.encode(rf):
                dst.mux(pkt)
    for rf in resampler.resample(None):
        for pkt in aout.encode(rf):
            dst.mux(pkt)
    for pkt in aout.encode(None):
        dst.mux(pkt)
    dst.close()
    src.close()
    return out_buf.getvalue()


def _ensure_mp3(key: str) -> str | None:
    """The MP3 copy of a recording (converted and stored next to it the first time). None if there's no file."""
    target = mp3_key(key)
    if _exists(target):
        return target
    if target == key:
        return None
    try:
        body = _s3().get_object(Bucket=settings.recordings_s3_bucket, Key=key)["Body"].read()
    except Exception:
        return None
    _s3().put_object(Bucket=settings.recordings_s3_bucket, Key=target, Body=_to_mp3(body), ContentType="audio/mpeg")
    return target


def _presign_download(key: str, filename: str) -> str:
    return _s3().generate_presigned_url(
        "get_object",
        Params={"Bucket": settings.recordings_s3_bucket, "Key": key, "ResponseContentType": "audio/mpeg",
                "ResponseContentDisposition": f'attachment; filename="{filename}"'},
        ExpiresIn=URL_TTL_SECONDS,
    )


async def download_url(key: str, filename: str) -> str | None:
    """A short-lived link that downloads the recording as an MP3 file (None while it's still processing)."""
    if not settings.recordings_ready or not key:
        return None
    target = await asyncio.to_thread(_ensure_mp3, key)
    if not target:
        return None
    return await asyncio.to_thread(_presign_download, target, filename)


# ── Trimming (admin corrections) ──────────────────────────────────────────────

def _ogg_crc(page: bytes) -> int:
    crc = 0
    for byte in page:
        crc ^= byte << 24
        for _ in range(8):
            crc = ((crc << 1) ^ 0x04C11DB7) if crc & 0x80000000 else (crc << 1)
            crc &= 0xFFFFFFFF
    return crc


def trim_ogg(data: bytes, seconds: float) -> bytes:
    """An Ogg Opus recording cut after `seconds` (at the next page boundary), with a proper end-of-stream page.
    No re-encoding, so the audio up to the cut is unchanged."""
    import struct

    if seconds <= 0:
        raise ValueError("Keep at least a moment of audio.")
    pages, pos, pre_skip = [], 0, 0
    while pos < len(data):
        if data[pos:pos + 4] != b"OggS":
            raise ValueError("This recording isn't an Ogg file.")
        nsegs = data[pos + 26]
        body = sum(data[pos + 27:pos + 27 + nsegs])
        end = pos + 27 + nsegs + body
        pages.append(bytearray(data[pos:end]))
        pos = end
    for page in pages[:1]:
        payload = bytes(page[27 + page[26]:])
        if payload.startswith(b"OpusHead"):
            pre_skip = struct.unpack("<H", payload[10:12])[0]
    cutoff = pre_skip + int(seconds * 48000)
    out = []
    for i, page in enumerate(pages):
        out.append(page)
        granule = struct.unpack("<q", bytes(page[6:14]))[0]
        if i >= 2 and granule >= cutoff:
            break
    last = out[-1]
    last[5] |= 0x04  # end of stream
    for page in out:
        page[22:26] = b"\0\0\0\0"
        page[22:26] = struct.pack("<I", _ogg_crc(bytes(page)))
    return b"".join(bytes(p) for p in out)


async def replace_with_trimmed(key: str, seconds: float) -> str:
    """Trim the stored recording in place, keeping the untouched original next to it. Returns the original's key."""
    import asyncio

    def go() -> str:
        s3 = _s3()
        bucket = settings.recordings_s3_bucket
        original = key.rsplit(".", 1)[0] + ".original." + key.rsplit(".", 1)[-1]
        try:
            s3.head_object(Bucket=bucket, Key=original)  # already trimmed once: always cut from the original
        except Exception:
            s3.copy_object(Bucket=bucket, Key=original, CopySource={"Bucket": bucket, "Key": key})
        data = s3.get_object(Bucket=bucket, Key=original)["Body"].read()
        s3.put_object(Bucket=bucket, Key=key, Body=trim_ogg(data, seconds), ContentType="audio/ogg")
        return original

    return await asyncio.to_thread(go)


# ── Signed playback links (CRM, API, webhooks) ───────────────────────────────


def _link_sig(org_id, call_id, exp: int) -> str | None:
    import base64
    import hashlib
    import hmac

    from app.services.auth import _key

    try:
        key = _key()
    except RuntimeError:
        return None
    mac = hmac.new(key, f"recording:{org_id}:{call_id}:{exp}".encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac).decode().rstrip("=")


def link_for(call, ttl: int = LINK_TTL_SECONDS) -> str | None:
    """A playable, expiring link to the call's recording, or None when the call has no recording."""
    import time

    if not (settings.recordings_ready and getattr(call, "recording_key", None) and call.org_id):
        return None
    exp = int(time.time()) + ttl
    exp -= exp % 3600  # stable within the hour, so repeated reads don't churn the URL
    sig = _link_sig(call.org_id, call.id, exp)
    if not sig:
        return None
    base = (settings.app_url or "https://blacksync.si").rstrip("/")
    return f"{base}/api/recordings/{call.id}?exp={exp}&sig={sig}"


def link_valid(call, exp: int, sig: str) -> bool:
    import hmac
    import time

    if exp < time.time():
        return False
    want = _link_sig(call.org_id, call.id, exp)
    return bool(want and sig and hmac.compare_digest(want, sig))


def _presign_inline(key: str) -> str:
    return _s3().generate_presigned_url(
        "get_object",
        Params={"Bucket": settings.recordings_s3_bucket, "Key": key, "ResponseContentType": "audio/mpeg",
                "ResponseContentDisposition": "inline"},
        ExpiresIn=URL_TTL_SECONDS,
    )


async def stream_url(key: str) -> str | None:
    """A short-lived MP3 link that plays in any browser (OGG is converted once); None while processing."""
    if not settings.recordings_ready or not key:
        return None
    target = await asyncio.to_thread(_ensure_mp3, key)
    if target:
        return await asyncio.to_thread(_presign_inline, target)
    return await playback_url(key)
