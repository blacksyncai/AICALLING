"""Pausing an agent stops CRM-triggered calls (speed to lead), and the same person is never redialed in a loop."""

import asyncio
import datetime as dt
import types

import pytest

from app.services.crm import sync


def test_paused_agent_never_dials_and_recent_lead_is_not_redialed(monkeypatch):
    calls = []

    class Svc:
        async def dispatch_call(self, lead, db, agent=None):
            calls.append(lead.phone)
            return types.SimpleNamespace(id="c1")

    monkeypatch.setattr("app.services.outbound_call.call_service", Svc())
    lead = types.SimpleNamespace(name="Margoux", phone="+18084441245", last_called_at=None)
    paused = types.SimpleNamespace(name="Maya", status="paused")
    with pytest.raises(ValueError, match="paused"):
        asyncio.run(sync._call_lead(None, None, paused, lead))
    active = types.SimpleNamespace(name="Maya", status="active")
    asyncio.run(sync._call_lead(None, None, active, lead))
    lead.last_called_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=1)
    with pytest.raises(ValueError, match="just called"):
        asyncio.run(sync._call_lead(None, None, active, lead))
    assert calls == ["+18084441245"]
