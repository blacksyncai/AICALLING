"""Prospector: saved B2B people searches ("lead agents") that find new people on a schedule, and the people found."""
import uuid
from datetime import datetime, timezone

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


def _now() -> datetime:
    return datetime.now(timezone.utc)


class ProspectAgent(Base):
    __tablename__ = "prospect_agents"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), index=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    name: Mapped[str] = mapped_column(String(120), default="")
    # Who to find, in plain words ("CFOs at logistics companies in Texas, 200-1,000 employees").
    query: Mapped[str] = mapped_column(Text, default="")
    want_email: Mapped[bool] = mapped_column(Boolean, default=True)
    want_phone: Mapped[bool] = mapped_column(Boolean, default=True)
    # once | daily | weekly
    schedule: Mapped[str] = mapped_column(String(16), default="once")
    per_run: Mapped[int] = mapped_column(Integer, default=25)
    # Most this agent may spend in a calendar month (cents); 0 = only the account-wide cap applies.
    monthly_cap_cents: Mapped[int] = mapped_column(Integer, default=0)
    campaign_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("campaigns.id", ondelete="SET NULL"), nullable=True)
    push_to_crm: Mapped[bool] = mapped_column(Boolean, default=False)
    tags: Mapped[list] = mapped_column(JSON, default=list)
    # active | paused
    status: Mapped[str] = mapped_column(String(16), default="active")
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_result: Mapped[dict] = mapped_column(JSON, default=dict)
    # Where the provider's results left off, so the next run continues instead of starting over.
    cursor: Mapped[str | None] = mapped_column(Text, nullable=True)
    found_total: Mapped[int] = mapped_column(Integer, default=0)
    spent_cents: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class Prospect(Base):
    """One person Prospector delivered to an account. person_key keeps the same person from being bought twice."""
    __tablename__ = "prospects"
    __table_args__ = (UniqueConstraint("org_id", "person_key", name="uq_prospect_org_person"),)
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), index=True)
    agent_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("prospect_agents.id", ondelete="SET NULL"),
                                                       nullable=True, index=True)
    person_key: Mapped[str] = mapped_column(String(255))
    name: Mapped[str] = mapped_column(String(200), default="")
    title: Mapped[str] = mapped_column(String(200), default="")
    company: Mapped[str] = mapped_column(String(200), default="")
    company_domain: Mapped[str] = mapped_column(String(200), default="")
    location: Mapped[str] = mapped_column(String(200), default="")
    linkedin_url: Mapped[str] = mapped_column(String(300), default="")
    email: Mapped[str] = mapped_column(String(320), default="")
    phone: Mapped[str] = mapped_column(String(40), default="")
    details: Mapped[dict] = mapped_column(JSON, default=dict)
    contact_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    charged_cents: Mapped[int] = mapped_column(Integer, default=0)
    free: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, index=True)
