"""Gemini tools on the BlackSync Admin connector (Google's API mocked)."""
import asyncio

import httpx
import pytest


def test_gemini_tools_registered_and_call_the_api(monkeypatch):
    from app.config import settings
    from app.connector import gemini_tools
    from app.connector.admin_tools import ADMIN_TOOLS
    from app.connector.tools import ToolError

    assert {"gemini_ask", "gemini_models", "gemini_analyze_url"} <= set(ADMIN_TOOLS)
    monkeypatch.setattr(settings, "gemini_api_key", "", raising=False)
    with pytest.raises(ToolError, match="GEMINI_API_KEY"):
        asyncio.run(gemini_tools.gemini_ask(None, {"prompt": "hi"}))

    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["url"], seen["key"], seen["body"] = str(req.url), req.headers.get("x-goog-api-key"), req.content
        if req.url.path.endswith("/models"):
            return httpx.Response(200, json={"models": [
                {"name": "models/gemini-2.5-pro", "displayName": "Gemini 2.5 Pro", "inputTokenLimit": 1048576,
                 "outputTokenLimit": 65536, "supportedGenerationMethods": ["generateContent"]},
                {"name": "models/embedding-001", "supportedGenerationMethods": ["embedContent"]}]})
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "Hello from Gemini"}]},
                                                         "finishReason": "STOP"}],
                                         "usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 4}})

    real = httpx.AsyncClient
    monkeypatch.setattr(gemini_tools.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **{k: v for k, v in kw.items() if k != "transport"}))
    monkeypatch.setattr(settings, "gemini_api_key", "test-key", raising=False)
    out = asyncio.run(gemini_tools.gemini_ask(None, {"prompt": "hi", "model": "gemini-2.5-flash", "google_search": True}))
    assert out["text"] == "Hello from Gemini" and out["model"] == "gemini-2.5-flash"
    assert "gemini-2.5-flash:generateContent" in seen["url"] and seen["key"] == "test-key"
    assert b"google_search" in seen["body"]
    models = asyncio.run(gemini_tools.gemini_models(None, {}))
    assert [m["id"] for m in models["models"]] == ["gemini-2.5-pro"]
    with pytest.raises(ToolError, match="private"):
        asyncio.run(gemini_tools.gemini_analyze_url(None, {"url": "https://localhost/x.png", "prompt": "what"}))


def test_gemini_models_for_agents(monkeypatch):
    from app.agent import models
    from app.config import settings

    monkeypatch.setattr(settings, "gemini_api_key", "", raising=False)
    assert not {"gemini-3.1-flash-lite"} & {m["id"] for m in models.model_catalog()}
    monkeypatch.setattr(settings, "gemini_api_key", "g-key", raising=False)
    catalog = {m["id"]: m for m in models.model_catalog()}
    assert catalog["gemini-3.1-flash-lite"]["provider"] == "Google"
    key, base, temp = models.llm_endpoint("gemini-3.1-flash-lite")
    assert key == "g-key" and base.startswith("https://generativelanguage.googleapis.com/") and temp
    assert models.reasoning_effort_for("gemini-3.1-flash-lite") == "none"
    assert "gemini-3.1-flash-lite" in models.NEEDS_USER_TURN


def test_gemini_key_saved_in_portal_turns_on_the_brain(monkeypatch):
    from app.agent import models
    from app.config import settings
    from app.services import secret_store

    monkeypatch.setattr(settings, "gemini_api_key", "", raising=False)
    monkeypatch.setitem(secret_store._cache, "gemini_api_key", "stored-key")
    assert models.gemini_key() == "stored-key"
    assert "gemini-3.1-flash-lite" in {m["id"] for m in models.model_catalog()}
    assert models.llm_endpoint("gemini-3.1-flash-lite")[0] == "stored-key"
    monkeypatch.setattr(settings, "gemini_api_key", "env-key", raising=False)
    assert models.gemini_key() == "env-key"  # the environment variable always wins


def test_set_gemini_key_refuses_bad_input(monkeypatch):
    import asyncio

    import pytest

    from app.config import settings
    from app.connector import gemini_tools
    from app.connector.tools import ToolError

    with pytest.raises(ToolError):
        asyncio.run(gemini_tools.admin_set_gemini_key(None, {"api_key": "short"}))
    monkeypatch.setattr(settings, "gemini_api_key", "env-key", raising=False)
    with pytest.raises(ToolError, match="environment variable"):
        asyncio.run(gemini_tools.admin_set_gemini_key(None, {"api_key": "x" * 40}))
