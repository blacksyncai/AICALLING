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
    assert _lowest_rate({**DEFAULT_MODEL_RATES, "gemini-3.1-flash-lite": 0.7}) == 0.7


def test_rates_endpoint_has_the_headline(client):
    assert "lowest_credits_per_minute" in client.get("/api/billing/rates").json()


def test_gpt_41_mini_is_0_8_and_nothing_else_moved():
    from app.services.billing import settings_store as st

    rates = st._current("model_credit_rates", None) or st.DEFAULT_MODEL_RATES
    assert st.rate_for(rates, 0.0, "gpt-4.1-mini", False) == 0.8
    # A saved copy of the old 0.9 default follows the new default; a deliberate admin price is kept.
    assert st._current("model_credit_rates", {"gpt-4.1-mini": 0.9})["gpt-4.1-mini"] == 0.8
    assert st._current("model_credit_rates", {"gpt-4.1-mini": 0.85})["gpt-4.1-mini"] == 0.85
    # Agents with no model (or an unknown one) still pay 0.9, as before.
    assert st.rate_for(rates, 0.0, None, False) == 0.9 and st.rate_for(rates, 0.0, "mystery-model", False) == 0.9
    assert {k: v for k, v in st.DEFAULT_MODEL_RATES.items() if k != "gpt-4.1-mini"}["claude-haiku-5-5"] == 0.9
