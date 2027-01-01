"""Deploy-time check of new LLMs: one streamed, voice-style reply with a tool available, timed.

Results go to the admin action log (tool "model_check:<id>"), readable with admin_activity. Places no calls and
touches no agent.
"""

from __future__ import annotations

import json
import time

import httpx
import structlog

from app.agent.models import llm_endpoint

log = structlog.get_logger(__name__)

MODELS = ("mistral-5-nano", "mistral-5-flash")
_PROMPT = [
    {"role": "system", "content": "You are Sam, a friendly assistant calling about a home-value report. "
                                  "Keep replies to one or two short spoken sentences."},
    {"role": "user", "content": "Hi, who is this?"},
]
_TOOLS = [{"type": "function", "function": {"name": "end_call", "description": "Hang up when the person says bye.",
                                            "parameters": {"type": "object", "properties": {}}}}]


async def _one(client: httpx.AsyncClient, model: str, effort: str | None = None) -> dict:
    key, base, temp = llm_endpoint(model)
    if not key:
        return {"ok": False, "error": "no API key"}
    body = {"model": model, "messages": _PROMPT, "tools": _TOOLS, "stream": True, "max_tokens": 80}
    if temp:
        body["temperature"] = 0.6
    if effort:
        body["reasoning_effort"] = effort
    t0 = time.perf_counter()
    first, first_any, text, thinking, sample = None, None, "", 0, []
    try:
        async with client.stream("POST", f"{base}/chat/completions", json=body,
                                 headers={"Authorization": f"Bearer {key}"}) as r:
            if r.status_code >= 400:
                return {"ok": False, "status": r.status_code, "error": (await r.aread()).decode()[:300]}
            async for line in r.aiter_lines():
                if not line.startswith("data:") or line.strip() == "data: [DONE]":
                    continue
                try:
                    delta = json.loads(line[5:])["choices"][0]["delta"]
                except (ValueError, KeyError, IndexError):
                    continue
                content = delta.get("content")
                if len(sample) < 4 and content:
                    sample.append(content if isinstance(content, str) else [
                        {k: (v[:40] if isinstance(v, str) else v) for k, v in part.items()}
                        if isinstance(part, dict) else part for part in content])
                if content and first_any is None:
                    first_any = time.perf_counter()
                if isinstance(content, list):  # Mistral 5: [{"type": "thinking", ...}, {"type": "text", "text": ...}]
                    piece = "".join(p.get("text") or "" for p in content if isinstance(p, dict) and p.get("type") == "text")
                    thinking += sum(1 for p in content if isinstance(p, dict) and p.get("type") == "thinking")
                else:
                    piece = content or ""
                if piece and first is None:
                    first = time.perf_counter()
                text += piece
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:200]}"}
    end = time.perf_counter()
    return {"ok": bool(text), "first_spoken_word_ms": round((first - t0) * 1000) if first else None,
            "first_chunk_ms": round((first_any - t0) * 1000) if first_any else None,
            "total_ms": round((end - t0) * 1000), "thinking_chunks": thinking, "reply": text[:200], "sample": sample}


async def run() -> dict:
    from app.database import AsyncSessionLocal
    from app.models.oauth import AdminMcpAction

    out = {}
    async with httpx.AsyncClient(timeout=30) as client:
        for model in MODELS:
            out[model] = {}
            for effort in ("low",):
                runs = [await _one(client, model, effort) for _ in range(3)]  # the first warms the connection
                out[model][effort] = runs
    async with AsyncSessionLocal() as db:
        for model, res in out.items():
            ok = any(all(r.get("ok") for r in runs) for runs in res.values())
            db.add(AdminMcpAction(tool=f"model_check:{model}", read_only=True, ok=ok,
                                  arguments="startup check", error=json.dumps(res)[:4000]))
        await db.commit()
    log.info("model_check", models=list(out))
    return out
