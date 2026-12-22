"""Billing "What a call costs": the headline rate is the cheapest model customers can pick."""

from app.config import settings
from app.routers.billing import _lowest_rate
from app.services.billing.settings_store import DEFAULT_MODEL_RATES


def test_lowest_rate_follows_offered_models(monkeypatch):
    monkeypatch.setattr(settings, "gemini_api_key", "")
    without_gemini = _lowest_rate(DEFAULT_MODEL_RATES)
    monkeypatch.setattr(settings, "gemini_api_key", "test-key")
    assert _lowest_rate(DEFAULT_MODEL_RATES) == 0.8  # Gemini 2.5 Flash-Lite
    assert without_gemini >= 0.8
    # Admin-edited rates are what customers see.
    assert _lowest_rate({**DEFAULT_MODEL_RATES, "gemini-2.5-flash-lite": 0.7}) == 0.7


def test_rates_endpoint_has_the_headline(client):
    assert "lowest_credits_per_minute" in client.get("/api/billing/rates").json()
