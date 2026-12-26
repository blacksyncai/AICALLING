"""
Apps connected through Nango that aren't CRMs: calendars (Google, Outlook, Calendly), email (Gmail, Outlook)
and Zoom. One connection per app per account; we keep only Nango's connection id, never tokens.
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import JSON, DateTime, ForeignKey, String, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


def _now() -> datetime:
    return datetime.now(timezone.utc)


class AppConnection(Base):
    __tablename__ = "app_connections"
    __table_args__ = (UniqueConstraint("org_id", "app", name="uq_app_org_app"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True)
    app: Mapped[str] = mapped_column(String(32), nullable=False)  # google_calendar | outlook | calendly | gmail | zoom
    nango_integration: Mapped[str] = mapped_column(String(100), nullable=False)
    nango_connection_id: Mapped[str] = mapped_column(String(200), nullable=False)
    account_label: Mapped[str] = mapped_column(String(255), nullable=False, default="")  # the signed-in email
    # Calendars: {"calendar_id", "minutes", "start_hour", "end_hour", "days": [0..6], "zoom": bool}
    # Email: {"send_followups": bool}
    settings: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="connected")
    connected_by: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_now)
