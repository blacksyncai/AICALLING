"""
Google Gemini on the BlackSync Admin connector: gemini_ask, gemini_models and gemini_analyze_url.

Platform admins only (they ride on the admin connector's sign-in and audit log). Needs GEMINI_API_KEY on the
server (a Google AI Studio key). Nothing is stored: each call goes to Google's Gemini API and the answer comes back.
"""

from __future__ import annotations

import base64

import httpx

from app.config import settings
from app.connector.admin_tools import admin_tool
from app.connector.tools import STR, Session, ToolError

API = "https://generativelanguage.googleapis.com/v1beta"
MAX_FILE_BYTES = 15 * 1024 * 1024  # inline data limit is ~20 MB per request


def _public(url: str) -> None:
    """Only public internet files: never the server's own network (localhost, private or link-local addresses)."""
    import ipaddress
    import socket
    from urllib.parse import urlparse

    host = urlparse(url).hostname or ""
    try:
        addrs = {i[4][0] for i in socket.getaddrinfo(host, 443)}
    except OSError:
        raise ToolError("Couldn't find that host.")
    for a in addrs:
        ip = ipaddress.ip_address(a)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            raise ToolError("That URL points at a private address.")


def _key() -> str:
    from app.agent.models import gemini_key

    key = gemini_key()
    if not key:
        raise ToolError("Gemini isn't set up on the server: add GEMINI_API_KEY (a Google AI Studio key) "
                        "to the backend's environment and redeploy.")
    return key


def _model(args: dict) -> str:
    model = str(args.get("model") or settings.gemini_model or "gemini-3.8-flash").strip()
    return model.removeprefix("models/")


def _answer(data: dict) -> dict:
    cands = data.get("candidates") or []
    if not cands:
        reason = (data.get("promptFeedback") or {}).get("blockReason") or "no answer"
        raise ToolError(f"Gemini returned no answer ({reason}).")
    parts = (cands[0].get("content") or {}).get("parts") or []
    text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
    usage = data.get("usageMetadata") or {}
    out = {"text": text, "finish_reason": cands[0].get("finishReason"),
           "tokens": {"input": usage.get("promptTokenCount"), "output": usage.get("candidatesTokenCount")}}
    sources = [{"title": (c.get("web") or {}).get("title"), "url": (c.get("web") or {}).get("uri")}
               for c in ((cands[0].get("groundingMetadata") or {}).get("groundingChunks") or []) if c.get("web")]
    if sources:
        out["sources"] = sources
    return out


async def _generate(model: str, parts: list[dict], args: dict) -> dict:
    body: dict = {"contents": [{"role": "user", "parts": parts}], "generationConfig": {}}
    if args.get("system"):
        body["systemInstruction"] = {"parts": [{"text": str(args["system"])}]}
    if args.get("temperature") is not None:
        body["generationConfig"]["temperature"] = float(args["temperature"])
    if args.get("max_output_tokens"):
        body["generationConfig"]["maxOutputTokens"] = int(args["max_output_tokens"])
    if args.get("json_output"):
        body["generationConfig"]["responseMimeType"] = "application/json"
    if args.get("google_search"):
        body["tools"] = [{"google_search": {}}]
    async with httpx.AsyncClient(timeout=180) as client:
        r = await client.post(f"{API}/models/{model}:generateContent", json=body,
                              headers={"x-goog-api-key": _key()})
    if r.status_code >= 400:
        try:
            msg = r.json().get("error", {}).get("message") or r.text
        except Exception:
            msg = r.text
        raise ToolError(f"Gemini error {r.status_code}: {str(msg)[:400]}")
    return {"model": model, **_answer(r.json())}


OPTIONS = {
    "model": {"type": "string", "description": "Gemini model id, e.g. gemini-3.8-flash (default) or gemini-3.1-flash-lite. "
                                               "gemini_models lists them."},
    "system": {"type": "string", "description": "Optional system instruction."},
    "temperature": {"type": "number", "minimum": 0, "maximum": 2},
    "max_output_tokens": {"type": "integer", "minimum": 1, "maximum": 65536},
    "json_output": {"type": "boolean", "description": "Ask for a JSON answer."},
    "google_search": {"type": "boolean", "description": "Let Gemini search Google and cite its sources."},
}


@admin_tool("gemini_ask", "Ask Google Gemini",
            """Send a prompt to Google's Gemini and get its answer (text, optionally JSON, optionally grounded in
Google Search with sources). Good for a second opinion, long documents, or anything Gemini does well.""",
            {"prompt": STR, **OPTIONS}, ["prompt"], open_world=True)
async def gemini_ask(s: Session, args: dict) -> dict:
    prompt = str(args.get("prompt") or "").strip()
    if not prompt:
        raise ToolError("Give a prompt.")
    return await _generate(_model(args), [{"text": prompt}], args)


@admin_tool("gemini_analyze_url", "Gemini: analyze a file from a URL",
            """Download an image, PDF, audio or video file (up to 15 MB) from a public URL and ask Gemini about it,
e.g. transcribe a call recording, describe an image, or summarize a PDF.""",
            {"url": STR, "prompt": STR, **OPTIONS}, ["url", "prompt"], open_world=True)
async def gemini_analyze_url(s: Session, args: dict) -> dict:
    url, prompt = str(args.get("url") or "").strip(), str(args.get("prompt") or "").strip()
    if not url.startswith("https://") or not prompt:
        raise ToolError("Give an https URL and a prompt.")
    _public(url)
    async with httpx.AsyncClient(timeout=60, follow_redirects=True) as client:
        r = await client.get(url)
    if r.status_code >= 400:
        raise ToolError(f"Couldn't download that file ({r.status_code}).")
    if len(r.content) > MAX_FILE_BYTES:
        raise ToolError("That file is over 15 MB.")
    mime = (r.headers.get("content-type") or "application/octet-stream").split(";")[0].strip()
    parts = [{"inline_data": {"mime_type": mime, "data": base64.b64encode(r.content).decode()}}, {"text": prompt}]
    return {**await _generate(_model(args), parts, args), "file": {"mime_type": mime, "bytes": len(r.content)}}


@admin_tool("gemini_models", "List Gemini models",
            "The Gemini models this key can use (id, name, input/output token limits).", {})
async def gemini_models(s: Session, args: dict) -> dict:
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.get(f"{API}/models", params={"pageSize": 200}, headers={"x-goog-api-key": _key()})
    if r.status_code >= 400:
        raise ToolError(f"Gemini error {r.status_code}: {r.text[:300]}")
    models = [m for m in r.json().get("models", []) if "generateContent" in (m.get("supportedGenerationMethods") or [])]
    return {"default": settings.gemini_model, "models": [
        {"id": m["name"].removeprefix("models/"), "name": m.get("displayName"),
         "input_tokens": m.get("inputTokenLimit"), "output_tokens": m.get("outputTokenLimit")} for m in models]}


@admin_tool("admin_set_gemini_key", "Turn on Gemini (Google AI Studio key)",
            """Saves the Google AI Studio key that powers the Gemini agent brain and the gemini_* tools, for every
account. The key is checked with Google first, stored encrypted and never shown again. Audited.""",
            {"api_key": {"type": "string", "description": "The Google AI Studio (Gemini API) key."}}, ["api_key"],
            read_only=False)
async def admin_set_gemini_key(s: Session, args: dict) -> dict:
    from app.models.billing import BillingAudit
    from app.services import secret_store

    key = str(args.get("api_key") or "").strip()
    if len(key) < 20 or any(c.isspace() for c in key):
        raise ToolError("That doesn't look like a Gemini API key.")
    if settings.gemini_api_key:
        raise ToolError("The key is set by the GEMINI_API_KEY environment variable: change it there.")
    if not secret_store.available():
        raise ToolError("Secure storage isn't set up on the server (SECRETS_ENCRYPTION_KEY).")
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.get(f"{API}/models", params={"pageSize": 1}, headers={"x-goog-api-key": key})
    except httpx.HTTPError:
        raise ToolError("Google didn't answer. Try again in a minute.")
    if r.status_code != 200:
        raise ToolError(f"Google rejected that key (HTTP {r.status_code}).")
    await secret_store.put(s.db, "gemini_api_key", key)
    hint = f"…{key[-4:]}"
    s.db.add(BillingAudit(admin_id=s.user.id, target="pricing", previous="", adjustment="gemini_connected",
                          new=hint, reason="Gemini API key saved"))
    await s.db.commit()
    return {"connected": True, "key_hint": hint,
            "note": "Gemini 3.1 Flash-Lite is now offered as an agent brain; new calls pick the key up on their own."}
