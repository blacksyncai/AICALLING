"""
CRM and app connections (Close, Follow Up Boss, HubSpot, Pipedrive, HighLevel, Salesforce…).

A connection is either native (the account pastes an API key, stored Fernet-encrypted)
or through Nango (OAuth handled by Nango; we keep only the Nango connection id).
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import JSON, DateTime, ForeignKey, String, Text, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


def _now() -> datetime:
    return datetime.now(timezone.utc)


class CrmConnection(Base):
    __tablename__ = "crm_connections"
    __table_args__ = (UniqueConstraint("org_id", "provider", name="uq_crm_org_provider"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    # "api_key" (native) | "nango" (OAuth via Nango) | "webhook" (e.g. Slack incoming webhook)
    method: Mapped[str] = mapped_column(String(16), nullable=False, default="api_key")
    # Fernet-encrypted API key / webhook URL. Never returned by the API.
    secret_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Non-secret connection details: {"location_id", "nango_connection_id", "nango_integration", "spreadsheet_id"…}
    config: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Who/what it's connected as ("Acme Realty · jo@acme.com").
    account_label: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    # {"log_calls": bool, "create_contacts": bool, "only_connected": bool,
    #  "speed_to_lead_agent_id": str|None, "speed_to_lead_since": iso str}
    settings: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="connected")  # connected | error
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_now)


class CrmSyncLog(Base):
    """One line per push/import/lead event, shown on the integration's activity list."""

    __tablename__ = "crm_sync_logs"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    connection_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("crm_connections.id", ondelete="CASCADE"), nullable=False, index=True
    )
    call_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)  # call | import | new_lead | test
    status: Mapped[str] = mapped_column(String(16), nullable=False)  # ok | error
    message: Mapped[str] = mapped_column(Text, nullable=False, default="")
    external_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_now, index=True)


class CrmScan(Base):
    """A Radar scan of a connected CRM: people grouped into plays (see services/crm/radar.py)."""

    __tablename__ = "crm_scans"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    connection_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("crm_connections.id", ondelete="CASCADE"), nullable=False, index=True
    )
    result: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_now, index=True)


class CrmTranscriptDelivery(Base):
    """Durable per-part receipt; uncertain writes are never blindly repeated."""
    __tablename__ = "crm_transcript_deliveries"
    __table_args__ = (UniqueConstraint("connection_id", "call_id", "external_id", "content_hash", "part"),)
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    connection_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("crm_connections.id", ondelete="CASCADE"), nullable=False)
    call_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("call_logs.id", ondelete="CASCADE"), nullable=False)
    external_id: Mapped[str] = mapped_column(String(128), nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    part: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    note_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_now)


class CrmCallDelivery(Base):
    """Durable BlackSync Cloud receipt; retrying uses the same upstream call ID."""

    __tablename__ = "crm_call_deliveries"
    __table_args__ = (UniqueConstraint("connection_id", "call_id", name="uq_crm_call_delivery"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    connection_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("crm_connections.id", ondelete="CASCADE"), index=True)
    call_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("call_logs.id", ondelete="CASCADE"), index=True)
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    attempts: Mapped[int] = mapped_column(default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, index=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class CallTrigger(Base):
    """A request from a GoHighLevel workflow or an external AI agent to have an agent call someone
    (POST /api/v1/triggers). One row per idempotency key per account, so a repeated webhook never calls twice."""

    __tablename__ = "call_triggers"
    __table_args__ = (UniqueConstraint("org_id", "idem_key", name="uq_call_trigger_key"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), index=True)
    idem_key: Mapped[str] = mapped_column(String(128), nullable=False)
    event: Mapped[str] = mapped_column(String(32), nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="api")  # ghl | api | mcp
    agent_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    lead_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    call_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    # scheduled (waiting for its time / calling hours) | calling | failed | skipped | cancelled
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="scheduled", index=True)
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_now, index=True)
    attempts: Mapped[int] = mapped_column(default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    payload: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_now)


class CrmSyncRetry(Base):
    """A finished call whose CRM update failed, waiting to be tried again (with backoff, up to a few times).
    Each try and the final give-up show in the connection's activity log."""

    __tablename__ = "crm_sync_retries"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    connection_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("crm_connections.id", ondelete="CASCADE"), index=True)
    call_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    data: Mapped[dict] = mapped_column(JSON, nullable=False)
    attempts: Mapped[int] = mapped_column(default=0)
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)  # pending | done | gave_up
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, index=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_now)
