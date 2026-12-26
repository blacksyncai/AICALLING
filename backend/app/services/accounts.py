"""
Account services — startup bootstrap, creating organizations, the credit
ledger, and outgoing webhook delivery.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import secrets
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import structlog
from sqlalchemy import delete as sa_delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.account import CreditTransaction, Membership, Organization, User, WebhookDelivery, WebhookEndpoint
from app.models.agent import Agent
from app.models.call_log import CallLog
from app.models.campaign import Campaign
from app.models.lead import Lead
from app.services.auth import generate_password, hash_password, normalize_email

log = structlog.get_logger(__name__)


# ── Bootstrap ─────────────────────────────────────────────────────────────────


async def bootstrap(db: AsyncSession) -> None:
    """
    First boot of a multi-account database: create the platform super-admin
    (AUTH_EMAIL / AUTH_PASSWORD) and a house organization, and move any data
    created before accounts existed into it.
    """
    users = (await db.execute(select(func.count()).select_from(User))).scalar_one()
    if users == 0:
        email = normalize_email(settings.auth_email) or "admin@example.com"
        password = settings.auth_password or generate_password()
        has_agents = (await db.execute(select(func.count()).select_from(Agent))).scalar_one() > 0
        if has_agents:  # upgrading: existing agents move into the house account below
            org = Organization(id=uuid.uuid4(), name=settings.house_org_name or "BlackSync")
            db.add(org)
            await db.flush()
        else:
            org = await create_organization(db, settings.house_org_name or "BlackSync")
        org.unlimited_credits = True
        admin = User(
            id=uuid.uuid4(), email=email, first_name="Admin", password_hash=hash_password(password),
            is_superadmin=True, active_org_id=org.id,
        )
        db.add(admin)
        await db.flush()
        db.add(Membership(user_id=admin.id, org_id=org.id, role="owner"))
        await db.commit()
        if settings.auth_password:
            log.info("bootstrap_admin_created", email=email)
        else:
            # No AUTH_PASSWORD configured — print the generated one once so it can be used.
            log.warning("bootstrap_admin_created_with_generated_password", email=email, password=password)

    # Rows from before accounts existed belong to the oldest organization.
    house = (await db.execute(select(Organization).order_by(Organization.created_at).limit(1))).scalar_one_or_none()
    if house:
        for model in (Agent, Campaign, Lead, CallLog):
            await db.execute(update(model).where(model.org_id.is_(None)).values(org_id=house.id))
        await db.commit()


async def create_organization(db: AsyncSession, name: str, *, credits: int = 0,
                              created_by: uuid.UUID | None = None) -> Organization:
    """New sub-account with a ready-to-test agent."""
    from app.routers.agents import new_agent_from_template

    org = Organization(id=uuid.uuid4(), name=name.strip() or "New account")
    db.add(org)
    await db.flush()
    agent = new_agent_from_template("welcome_demo")  # Synchro, the BlackSync welcome guide
    agent.org_id = org.id
    db.add(agent)
    if credits:
        from app.services.billing.credits import add_lot

        await add_lot(db, org, credits, source="grant", kind="grant", note="Starting credits", created_by=created_by)
    return org


# ── Credits ───────────────────────────────────────────────────────────────────


class InsufficientCredits(Exception):
    pass


def has_credits(org: Organization) -> bool:
    return org.unlimited_credits or (org.credits_balance or 0) > 0


def ensure_can_call(org: Organization) -> None:
    if org.status == "suspended":
        raise InsufficientCredits("This account is suspended — contact support to re-enable calling.")
    if not has_credits(org):
        raise InsufficientCredits("You're out of calling credits. Contact your admin to add more.")


async def adjust_credits(db: AsyncSession, org: Organization, amount: int, *, kind: str, note: str = "",
                         call_id: uuid.UUID | None = None, created_by: uuid.UUID | None = None) -> CreditTransaction:
    """Atomically change the balance and record it in the ledger (caller commits)."""
    await db.execute(
        update(Organization).where(Organization.id == org.id)
        .values(credits_balance=Organization.credits_balance + amount)
    )
    await db.refresh(org, ["credits_balance"])
    tx = CreditTransaction(
        org_id=org.id, amount=amount, balance_after=org.credits_balance, kind=kind, note=note,
        amount_milli=amount * 1000,
        balance_after_milli=max(0, (org.credits_balance or 0) * 1000 - (org.credit_carry_milli or 0)),
        call_id=call_id, created_by=created_by,
    )
    db.add(tx)
    return tx


async def charge_call(db: AsyncSession, call: CallLog) -> None:
    """Bill a finished phone call once — per second at the agent's credit rate (see billing/credits.py)."""
    from app.services.billing.credits import charge_call as _charge

    await _charge(db, call)
    if call.org_id and call.credits_charged:
        from app.services.billing.recharge import schedule_check

        schedule_check(call.org_id)


# ── Outgoing webhooks ─────────────────────────────────────────────────────────

_BACKGROUND: set = set()


def sign(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def new_webhook_secret() -> str:
    return "whsec_" + secrets.token_hex(16)


def is_public_url(url: str) -> bool:
    """Webhooks may only target the public internet — never this server or a private network."""
    import ipaddress
    import socket
    from urllib.parse import urlparse

    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return False
        for info in socket.getaddrinfo(parsed.hostname, parsed.port or 443, proto=socket.IPPROTO_TCP):
            ip = ipaddress.ip_address(info[4][0])
            if not ip.is_global:
                return False
        return True
    except Exception:
        return False


# Waits before each retry of a failed delivery (network error, 429 or 5xx): about 6 minutes in all.
RETRY_DELAYS = (10, 60, 300)
# A claimed delivery is left alone this long; if the process dies mid-send, the sweeper resends it after.
CLAIM_SECONDS = 120
# Finished deliveries are kept this long (for support), then deleted.
KEEP_DAYS = 7


def _event_body(event: str, data: dict) -> tuple[str, bytes]:
    event_id = f"evt_{uuid.uuid4().hex}"
    return event_id, json.dumps({"id": event_id, "event": event, "created_at": datetime.now(timezone.utc).isoformat(),
                                 "data": data}, default=str).encode()


async def _post(ep: WebhookEndpoint, event: str, event_id: str, body: bytes, attempt: int) -> tuple[int | None, str | None, bool]:
    """One HTTP attempt: (status, error, retryable)."""
    if not await asyncio.to_thread(is_public_url, ep.url):
        return None, "URL must point to a public internet address", False
    try:
        # No redirects: a public URL must not bounce the request somewhere internal.
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
            resp = await client.post(ep.url, content=body, headers={
                "Content-Type": "application/json",
                "User-Agent": "BlackSync-Webhooks/1.0",
                "X-BlackSync-Event": event,
                "X-BlackSync-Delivery": event_id,
                "X-BlackSync-Attempt": str(attempt),
                "X-BlackSync-Signature": sign(ep.secret, body),
            })
    except Exception as exc:
        return None, str(exc)[:300] or exc.__class__.__name__, True
    if resp.status_code >= 400:
        code = resp.status_code
        return code, resp.text[:300] or f"HTTP {code}", code == 429 or code >= 500
    return resp.status_code, None, False


async def deliver(endpoint_id: uuid.UUID, event: str, data: dict) -> tuple[int | None, str | None]:
    """Send one event once, right now, and record the result (the "Send test" button). No queue, no retries."""
    from app.database import AsyncSessionLocal

    event_id, body = _event_body(event, data)
    async with AsyncSessionLocal() as db:
        ep = await db.get(WebhookEndpoint, endpoint_id)
        if not ep:
            return None, "Endpoint not found"
        status, error, _ = await _post(ep, event, event_id, body, 1)
        ep.last_status, ep.last_error, ep.last_sent_at = status, error, datetime.now(timezone.utc)
        await db.commit()
    log.info("webhook_test_sent", endpoint=str(endpoint_id), webhook_event=event, status=status, error=error)
    return status, error


async def attempt_delivery(delivery_id: uuid.UUID) -> str | None:
    """Claim one due delivery and send it once. Returns its new status, or None if it wasn't due (or another
    worker has it). Retryable failures are rescheduled after RETRY_DELAYS; the rest end as failed."""
    from app.database import AsyncSessionLocal

    now = datetime.now(timezone.utc)
    async with AsyncSessionLocal() as db:
        claimed = await db.execute(
            update(WebhookDelivery)
            .where(WebhookDelivery.id == delivery_id, WebhookDelivery.status == "pending",
                   WebhookDelivery.next_attempt_at <= now)
            .values(next_attempt_at=now + timedelta(seconds=CLAIM_SECONDS)))
        await db.commit()
        if claimed.rowcount != 1:
            return None
        d = await db.get(WebhookDelivery, delivery_id)
        ep = await db.get(WebhookEndpoint, d.endpoint_id)
        if not ep or not ep.active:
            d.status, d.last_error = "failed", "Webhook removed or turned off"
            await db.commit()
            return d.status
        d.attempts += 1
        status, error, retryable = await _post(ep, d.event, d.event_id, d.body.encode(), d.attempts)
        done = datetime.now(timezone.utc)
        d.last_status, d.last_error = status, error
        if error is None:
            d.status = "delivered"
        elif retryable and d.attempts <= len(RETRY_DELAYS):
            d.next_attempt_at = done + timedelta(seconds=RETRY_DELAYS[d.attempts - 1])
        else:
            d.status = "failed"
        ep.last_status, ep.last_error, ep.last_sent_at = status, error, done
        result = d.status
        await db.commit()
        log.info("webhook_delivered", endpoint=str(ep.id), webhook_event=d.event, status=status, error=error,
                 attempt=d.attempts, result=result)
        return result


def _spawn(coro) -> None:
    task = asyncio.create_task(coro)
    _BACKGROUND.add(task)
    task.add_done_callback(_BACKGROUND.discard)


async def emit_event(org_id: uuid.UUID | None, event: str, data: dict) -> None:
    """Queue an event for the org's active endpoints subscribed to it and try each right away.
    Failed tries are retried by the sweeper (run_due_deliveries), which survives restarts."""
    for did in await queue_event(org_id, event, data):
        _spawn(attempt_delivery(did))


async def queue_event(org_id: uuid.UUID | None, event: str, data: dict) -> list[uuid.UUID]:
    """Store one pending delivery per subscribed, active endpoint (sent by attempt_delivery)."""
    if not org_id:
        return []
    from app.database import AsyncSessionLocal

    ids: list[uuid.UUID] = []
    async with AsyncSessionLocal() as db:
        endpoints = (await db.execute(
            select(WebhookEndpoint).where(WebhookEndpoint.org_id == org_id, WebhookEndpoint.active.is_(True))
        )).scalars().all()
        for ep in endpoints:
            if ep.events and event not in ep.events:
                continue
            event_id, body = _event_body(event, data)
            d = WebhookDelivery(id=uuid.uuid4(), endpoint_id=ep.id, org_id=org_id, event=event, event_id=event_id,
                                body=body.decode(), status="pending", attempts=0,
                                next_attempt_at=datetime.now(timezone.utc))
            db.add(d)
            ids.append(d.id)
        if ids:
            await db.commit()
    return ids


async def run_due_deliveries(limit: int = 100) -> int:
    """Send every pending delivery whose retry time has come (including ones a restart interrupted)."""
    from app.database import AsyncSessionLocal

    now = datetime.now(timezone.utc)
    async with AsyncSessionLocal() as db:
        due = (await db.execute(
            select(WebhookDelivery.id)
            .where(WebhookDelivery.status == "pending", WebhookDelivery.next_attempt_at <= now)
            .order_by(WebhookDelivery.next_attempt_at).limit(limit))).scalars().all()
        await db.execute(sa_delete(WebhookDelivery).where(
            WebhookDelivery.status != "pending", WebhookDelivery.created_at < now - timedelta(days=KEEP_DAYS)))
        await db.commit()
    sent = 0
    for did in due:
        if await attempt_delivery(did) is not None:
            sent += 1
    return sent


async def _webhook_loop(interval: float) -> None:
    while True:
        try:
            await run_due_deliveries()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("webhook_sweep_failed", error=str(exc)[:300])
        await asyncio.sleep(interval)


def start_webhook_worker(interval: float = 15.0) -> asyncio.Task:
    task = asyncio.create_task(_webhook_loop(interval))
    _BACKGROUND.add(task)
    task.add_done_callback(_BACKGROUND.discard)
    return task
