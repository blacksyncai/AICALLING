"""GET /api/recordings/{call_id}?exp=&sig= — a signed, expiring link to one call's audio (no sign-in).

The CRM and other tools that receive `recording_url` in a call's data play it in an audio player. The signature
binds the call and its account; each request redirects to a fresh short-lived URL in the private bucket.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse, RedirectResponse

from app.database import AsyncSessionLocal
from app.models.call_log import CallLog
from app.services import recordings

router = APIRouter(tags=["recordings"])


@router.get("/api/recordings/{call_id}")
async def play_recording(call_id: uuid.UUID, exp: int = Query(...), sig: str = Query(..., max_length=100)):
    async with AsyncSessionLocal() as db:
        call = await db.get(CallLog, call_id)
    if not call or not call.org_id or not recordings.link_valid(call, exp, sig):
        return JSONResponse({"error": "not_found", "detail": "This recording link is invalid or has expired."},
                            status_code=404)
    if not call.recording_key:
        return JSONResponse({"error": "no_recording", "detail": "This call has no recording."}, status_code=404)
    url = await recordings.stream_url(call.recording_key)
    if not url:
        return JSONResponse({"error": "processing", "detail": "The recording is still processing. Try again shortly."},
                            status_code=404, headers={"Retry-After": "30", "Cache-Control": "no-store"})
    return RedirectResponse(url, status_code=302, headers={"Cache-Control": "no-store"})
