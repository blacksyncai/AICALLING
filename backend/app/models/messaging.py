"""
An account's own texting (SMS) provider: Twilio or Telnyx credentials the customer pastes in, so their
agents can send texts from the customer's own number and sender registration.
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Index, Integer, String, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


def _now() -> datetime:
    return datetime.now(timezone.utc)


class MessagingConnection(Base):
    __tablename__ = "messaging_connections"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, unique=True, index=True
    )
    provider: Mapped[str] = mapped_column(String(16), nullable=False)  # twilio | telnyx
    # Twilio Account SID (not secret, shown masked). Empty for Telnyx.
    account_sid: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    # Fernet-encrypted Twilio auth token / Telnyx API key. Never returned by the API.
    secret_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    from_number: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    messaging_profile_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")  # Telnyx, optional
    account_label: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Secret in the reply webhook's URL (/api/texting/inbound/<token>): replies and STOPs come back to this account.
    inbound_token: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)


class TextAutomation(Base):
    """A texting rule: when to text (during a call, after a call, or when nobody picks up), for which agent,
    and the message(s) to send. Several steps with waits in between make a sequence."""
    __tablename__ = "text_automations"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), index=True)
    agent_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)  # None: every agent
    name: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    trigger: Mapped[str] = mapped_column(String(16), nullable=False)  # during_call | after_call | no_answer
    outcomes: Mapped[list | None] = mapped_column(JSON, nullable=True)  # after_call: only these results (empty: any conversation)
    when: Mapped[str] = mapped_column(Text, nullable=False, default="")  # during_call: when the agent should send it
    steps: Mapped[list] = mapped_column(JSON, nullable=False, default=list)  # [{"delay_minutes": int, "body": str}]
    once_per_contact: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    stop_on_reply: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)


class TextBlast(Base):
    """A one-off text to a list of contacts (a calling campaign's contacts, a tag, or everyone)."""
    __tablename__ = "text_blasts"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    body: Mapped[str] = mapped_column(Text, nullable=False, default="")
    audience: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # {"campaign_id"?, "tag"?}
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="sending")  # sending | done | cancelled
    total: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class TextMessage(Base):
    """One text, sent or received. Outgoing ones wait in the queue (status queued) until send_at."""
    __tablename__ = "text_messages"
    __table_args__ = (Index("ix_text_messages_due", "status", "send_at"),
                      Index("ix_text_messages_org_created", "org_id", "created_at"))

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("organizations.id", ondelete="CASCADE"))
    lead_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True, index=True)
    phone: Mapped[str] = mapped_column(String(32), nullable=False, default="")  # the contact's number
    direction: Mapped[str] = mapped_column(String(8), nullable=False, default="out")  # out | in
    body: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # queued | sent | failed | cancelled | received
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="queued")
    send_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    automation_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True, index=True)
    step: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    blast_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True, index=True)
    call_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    agent_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    provider_message_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)  # a person replied from the inbox
    seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)  # replies: opened
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
