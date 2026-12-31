"""
Lead sources: a private URL per account and source (Zillow, Zillow Home Loans, Realtor.com, any other) that a lead
provider, or a Zapier / Make step, posts new leads to. Each lead becomes a contact and gets a call from the source's
agent (through call triggers, so calling hours, do-not-call and duplicate checks all apply).
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


def _now() -> datetime:
    return datetime.now(timezone.utc)


class LeadSource(Base):
    __tablename__ = "lead_sources"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False)  # zillow | zillow_mortgage | realtor | other
    name: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    # The secret in the URL. Anyone with the URL can add leads, so it's long and can be replaced.
    token: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    agent_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("agents.id", ondelete="SET NULL"), nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    received: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_now)
