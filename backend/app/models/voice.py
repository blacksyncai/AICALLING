"""An account's own carrier: its calls leave over its trunk instead of BlackSync's."""

import uuid
from datetime import datetime, timezone

from sqlalchemy import DateTime, ForeignKey, JSON, String, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


def _now() -> datetime:
    return datetime.now(timezone.utc)


class VoiceConnection(Base):
    __tablename__ = "voice_connections"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("organizations.id", ondelete="CASCADE"),
                                              nullable=False, unique=True, index=True)
    provider: Mapped[str] = mapped_column(String(16), nullable=False)  # twilio | sip
    # Twilio Account SID (shown masked). Empty for a generic SIP provider.
    account_sid: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    # Fernet-encrypted Twilio auth token or SIP password. Never returned by the API.
    secret_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    sip_password_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    # SIP host calls are sent to: acme.pstn.twilio.com or sip.telnyx.com.
    address: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    auth_username: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    # The LiveKit outbound trunk this account dials through.
    trunk_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    # The account's own numbers it may call from over this trunk (E.164).
    numbers: Mapped[list | None] = mapped_column(JSON, nullable=True)
    account_label: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)
