"""
Async SQLAlchemy database setup.

Works with Postgres (asyncpg) in production and SQLite (aiosqlite) for
zero-setup local testing.
"""

import asyncio
import os
from collections.abc import AsyncGenerator

from sqlalchemy import inspect, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.config import settings


def _normalize_url(url: str) -> str:
    # Hosted Postgres providers hand out postgres:// URLs; asyncpg needs the driver prefix.
    if url.startswith("postgres://"):
        return "postgresql+asyncpg://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        return "postgresql+asyncpg://" + url[len("postgresql://"):]
    return url


DATABASE_URL = _normalize_url(settings.database_url)

_engine_kwargs: dict = {"echo": settings.sql_echo, "pool_pre_ping": True}
if os.environ.get("DB_NULL_POOL"):
    from sqlalchemy.pool import NullPool

    _engine_kwargs["poolclass"] = NullPool  # tests on Postgres: each event loop gets its own connections
elif not DATABASE_URL.startswith("sqlite"):
    _engine_kwargs.update(pool_size=10, max_overflow=20)

engine = create_async_engine(DATABASE_URL, **_engine_kwargs)

AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
    autocommit=False,
)


class Base(DeclarativeBase):
    pass


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI dependency that yields an AsyncSession per request."""
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


def _add_missing_columns(sync_conn) -> None:
    """
    Tiny forward-only migration: add any model column that an existing table is
    missing (e.g. a database created before agents became configurable).
    New columns are added as NULLable so existing rows stay valid.
    """
    insp = inspect(sync_conn)
    existing_tables = set(insp.get_table_names())
    for table in Base.metadata.sorted_tables:
        if table.name not in existing_tables:
            continue
        have = {c["name"] for c in insp.get_columns(table.name)}
        for col in table.columns:
            if col.name in have:
                continue
            col_type = col.type.compile(dialect=sync_conn.dialect)
            sync_conn.execute(text(f'ALTER TABLE {table.name} ADD COLUMN "{col.name}" {col_type}'))

    # create_all() only builds indexes together with brand-new tables, so add indexes to existing tables here.
    # Skip ones already there: even CREATE INDEX IF NOT EXISTS locks the table, and on a busy call_logs that
    # deadlocked with the previous instance during a deploy and kept the API from starting.
    for table, name, cols in (
        ("leads", "ix_leads_org_phone", "org_id, phone"),  # caller lookups (inbound callbacks)
        ("email_messages", "ix_email_messages_notification_key", "notification_key"),
        ("call_logs", "ix_call_logs_org_started", "org_id, started_at"),  # reports
        ("call_logs", "ix_call_logs_org_to_started", "org_id, to_phone, started_at"),  # callback recognition
    ):
        if table in existing_tables and name not in {i["name"] for i in insp.get_indexes(table)}:
            sync_conn.execute(text(f"CREATE INDEX IF NOT EXISTS {name} ON {table} ({cols})"))

    # Pre-agent Postgres schemas used native enums + a required lead_id; relax
    # them so web/test calls (no lead) and the new outcome values fit.
    # Only when still needed: each ALTER takes an exclusive table lock, and running them on every boot
    # blocked (and once deadlocked) requests still being served by the previous instance during deploys.
    if sync_conn.dialect.name == "postgresql" and "call_logs" in existing_tables:
        cols = {t: {c["name"]: c for c in insp.get_columns(t)} for t in ("call_logs", "leads", "campaigns")
                if t in existing_tables}

        def is_varchar32(table: str, col: str) -> bool:
            c = cols.get(table, {}).get(col)
            return c is None or (getattr(c["type"], "length", None) == 32 and "CHAR" in str(c["type"]).upper())

        lead_id = cols["call_logs"].get("lead_id")
        if lead_id is not None and not lead_id["nullable"]:
            sync_conn.execute(text("ALTER TABLE call_logs ALTER COLUMN lead_id DROP NOT NULL"))
        for table, col in (("call_logs", "outcome"), ("call_logs", "status"), ("leads", "status"),
                           ("campaigns", "status")):
            if not is_varchar32(table, col):
                sync_conn.execute(text(f"ALTER TABLE {table} ALTER COLUMN {col} TYPE varchar(32) USING {col}::text"))


async def create_all_tables() -> None:
    """Create tables (and add new columns) on startup."""
    # Import models so metadata is populated
    from app.models import white_label  # noqa: F401
    from app.models import account_tree  # noqa: F401
    from app.models import account_voice, number_registration, call_alert, track_desk, account, agent, billing, builder, calendar, call_log, campaign, crm, crm_command, radar_automation, stress_test, terms, email_message, invite, lead, lead_finder, messaging, oauth, playbook, support, voice  # noqa: F401
    # A deploy starts while the previous instance still serves traffic, so a schema lock can deadlock with it:
    # retry instead of letting the API fail to start.
    for attempt in range(5):
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
                await conn.run_sync(_add_missing_columns)
            return
        except DBAPIError as exc:
            if attempt == 4 or "deadlock" not in str(exc).lower():
                raise
            await asyncio.sleep(2 * (attempt + 1))
