"""
Customer-provided model keys (Mistral), per account.

Every live-call model is reached through an OpenAI-compatible chat-completions endpoint (app/agent/models.py), with
streaming and tool calling, so an account's own Mistral key drops in with no change to latency or tool behaviour:
the voice worker uses it for that account's agents whose model is a Mistral model. The key is stored encrypted,
checked against Mistral before it's saved, never sent to the browser, and only travels to the voice worker over the
private /internal API (never in room metadata). If the account's key fails on a call (revoked, out of quota), the
worker switches to the explicitly configured fallback model on BlackSync's own key for the rest of that reply.
"""

from __future__ import annotations

import datetime as dt
import uuid

import httpx

from app.agent.models import MISTRAL_BASE_URL, MISTRAL_MODELS, llm_endpoint
from app.services import secret_store

FALLBACKS = ("gpt-4.1-mini", "gpt-4.1-nano", "mistral-small-latest")
DEFAULT_FALLBACK = "gpt-4.1-mini"


async def check_mistral_key(key: str) -> tuple[bool, str]:
    """(ok, message). Reads the model list: nothing is billed."""
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(f"{MISTRAL_BASE_URL}/models", headers={"Authorization": f"Bearer {key}"})
    except httpx.HTTPError:
        return False, "Couldn't reach Mistral. Try again."
    if resp.status_code in (401, 403):
        return False, "Mistral didn't accept that key."
    if resp.status_code >= 400:
        return False, f"Mistral answered {resp.status_code}."
    return True, "Key works."


def public(settings: dict | None) -> dict:
    s = settings or {}
    return {"mistral_key_set": bool(s.get("mistral_key_enc")), "key_hint": s.get("key_hint") or None,
            "fallback_model": s.get("fallback_model") or DEFAULT_FALLBACK, "checked_at": s.get("checked_at"),
            "fallback_choices": list(FALLBACKS), "applies_to_models": sorted(MISTRAL_MODELS)}


async def save(org, key: str | None, fallback_model: str | None) -> dict:
    s = dict(org.llm_settings or {})
    if key:
        ok, message = await check_mistral_key(key)
        if not ok:
            raise ValueError(message)
        s.update(mistral_key_enc=secret_store.encrypt_value(key), key_hint=f"…{key[-4:]}",
                 checked_at=dt.datetime.now(dt.timezone.utc).isoformat())
    if fallback_model:
        if fallback_model not in FALLBACKS:
            raise ValueError("Pick one of: " + ", ".join(FALLBACKS))
        if not llm_endpoint(fallback_model)[0]:
            raise ValueError(f"{fallback_model} isn't available on this server.")
        s["fallback_model"] = fallback_model
    org.llm_settings = s
    return public(s)


async def runtime_llm(db, org_id: uuid.UUID, model: str) -> dict:
    """Extra runtime config for a call: the account's own key when the agent's model is one it covers."""
    from app.models.account import Organization

    if model not in MISTRAL_MODELS:
        return {}
    org = await db.get(Organization, org_id)
    s = (org.llm_settings if org else None) or {}
    key = secret_store.decrypt_value(s.get("mistral_key_enc")) if s.get("mistral_key_enc") else ""
    if not key:
        return {}
    return {"llm_api_key": key, "llm_key_source": "account", "llm_fallback_model": s.get("fallback_model") or DEFAULT_FALLBACK}
