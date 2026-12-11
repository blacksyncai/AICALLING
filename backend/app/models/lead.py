"""
Lead model — a prospect sourced from Orange Slice or a webhook intent trigger.
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Index, Integer, String, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


def _now() -> datetime:
    return datetime.now(timezone.utc)


class Lead(Base):
    __tablename__ = "leads"
    __table_args__ = (Index("ix_leads_org_phone", "org_id", "phone"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)

    # Owning organization (sub-account).
    org_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=True, index=True
    )


    # ── Contact ───────────────────────────────────────────────────────────────
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    company: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    phone: Mapped[str] = mapped_column(String(50), nullable=False)  # the primary number (first in `phones`)
    # Every number on file, in call order, with each one's status (see app/services/lead_phones.py).
    # NULL = just `phone`.
    phones: Mapped[list | None] = mapped_column(JSON, nullable=True)
    email: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    role: Mapped[str] = mapped_column(String(255), nullable=True)

    # ── Status ────────────────────────────────────────────────────────────────
    # new | queued | calling | qualified | not_qualified | meeting_booked
    # | interested | not_interested | callback | completed | no_answer | failed
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="new")

    # ── Qualification ─────────────────────────────────────────────────────────
    qualification_score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    pain_points: Mapped[list | None] = mapped_column(JSON, nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Arbitrary extra CSV columns — usable as {{variables}} in agent prompts.
    custom_fields: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    tags: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # Provenance of enriched data, e.g. {"source": "dataskip", "lookup_id", "looked_up_at",
    # "phones": [{"number", "type", "dnc"}], "emails": [...], "property": {...}, "mailing": {...}}.
    enrichment: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    last_called_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Ids of this contact in connected CRMs, e.g. {"close": "lead_abc", "followupboss": "123"}.
    crm_refs: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    # ── Dialing rules (NULL = default) ───────────────────────────────────────
    # Campaign call attempts so far (NULL = 0) and when the next retry is due.
    attempts: Mapped[int | None] = mapped_column(Integer, nullable=True, default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Never dial this contact (NULL = False).
    do_not_call: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=False)
    # Replied STOP to a text: never texted again (calls are separate; do_not_call covers those).
    sms_opt_out: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=False)

    # ── Source ────────────────────────────────────────────────────────────────
    intent_source: Mapped[str] = mapped_column(
        String(100), nullable=False, default="orange_slice"
    )
    lead_token: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)

    # ── Campaign FK ───────────────────────────────────────────────────────────
    campaign_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid,
        ForeignKey("campaigns.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    # ── Timestamps ────────────────────────────────────────────────────────────
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now, onupdate=_now
    )

    # ── Relationships ─────────────────────────────────────────────────────────
    campaign = relationship("Campaign", back_populates="leads", lazy="noload")
    call_logs = relationship(
        "CallLog", back_populates="lead", lazy="noload", cascade="all, delete-orphan"
    )

    def __repr__(self) -> str:
        return f"<Lead id={self.id} name={self.name!r} status={self.status!r}>"
