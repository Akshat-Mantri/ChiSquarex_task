"""Database models and async session factory (Postgres in prod, SQLite in tests)."""

import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.config import get_settings
from app.models import Enrichment, Extracted, LeadDetail, LeadOut


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_id() -> str:
    return uuid.uuid4().hex


class Base(DeclarativeBase):
    pass


class Lead(Base):
    __tablename__ = "leads"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    source: Mapped[str] = mapped_column(String(20))
    channel: Mapped[str] = mapped_column(String(20))  # form | csv | webhook
    external_id: Mapped[str | None] = mapped_column(String(200), index=True)
    raw_text: Mapped[str] = mapped_column(Text)
    content_hash: Mapped[str] = mapped_column(String(64), unique=True)

    status: Mapped[str] = mapped_column(String(20), index=True)
    extracted: Mapped[dict[str, Any]] = mapped_column(JSON)
    enrichment: Mapped[dict[str, Any]] = mapped_column(JSON)
    routing_reason: Mapped[str] = mapped_column(Text)
    llm_ok: Mapped[bool] = mapped_column(Boolean)

    # Ordered list of {ts, step, status, detail, duration_ms}. Always reassign a
    # new list (never mutate in place) so SQLAlchemy detects the change.
    trace: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)

    # NONE (nothing due) | NOT_CONFIGURED | PENDING | DELIVERED | FAILED
    webhook_status: Mapped[str] = mapped_column(String(20), default="NONE")
    webhook_attempts: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)

    def to_out(self, duplicate: bool = False) -> LeadOut:
        """The response shape required by the assignment."""
        return LeadOut(
            lead_id=self.id, status=self.status, extracted=Extracted(**self.extracted),
            enrichment=Enrichment(**self.enrichment), routing_reason=self.routing_reason, duplicate=duplicate,
        )

    def to_detail(self) -> LeadDetail:
        return LeadDetail(
            **self.to_out().model_dump(), source=self.source, channel=self.channel, external_id=self.external_id,
            raw_text=self.raw_text, llm_ok=self.llm_ok, created_at=self.created_at, updated_at=self.updated_at,
            trace=self.trace, webhook_status=self.webhook_status, webhook_attempts=self.webhook_attempts,
        )


class Batch(Base):
    __tablename__ = "batches"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    filename: Mapped[str] = mapped_column(String(255))
    total_rows: Mapped[int] = mapped_column(Integer)
    notes: Mapped[list[str]] = mapped_column(JSON, default=list)  # file-level warnings


class BatchRow(Base):
    """One CSV record. Stored (with its text) before processing so it survives restarts."""

    __tablename__ = "batch_rows"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    batch_id: Mapped[str] = mapped_column(ForeignKey("batches.id"), index=True)
    row_number: Mapped[int] = mapped_column(Integer)  # as a spreadsheet would show it (header = 1)
    source: Mapped[str] = mapped_column(String(20))
    raw_text: Mapped[str] = mapped_column(Text)
    external_id: Mapped[str | None] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(20), index=True)  # PENDING|PROCESSING|DONE|DUPLICATE|FAILED
    error: Mapped[str | None] = mapped_column(Text)
    warnings: Mapped[list[str]] = mapped_column(JSON, default=list)
    duplicate_of_row: Mapped[int | None] = mapped_column(Integer)
    lead_id: Mapped[str | None] = mapped_column(String(32))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class AppSetting(Base):
    """Small key/value store for runtime settings edited from the UI (e.g. the webhook URL)."""

    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str | None] = mapped_column(Text)


def normalize_db_url(url: str) -> str:
    """Turn a provider URL (e.g. Neon's) into one SQLAlchemy's asyncpg dialect accepts."""
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        url = "postgresql+asyncpg://" + url[len("postgresql://"):]
    if not url.startswith("postgresql+asyncpg://"):
        return url

    parts = urlsplit(url)
    params = []
    for key, value in parse_qsl(parts.query):
        if key == "sslmode":  # libpq name -> asyncpg name
            params.append(("ssl", value))
        elif key != "channel_binding":  # libpq-only option asyncpg rejects
            params.append((key, value))
    return urlunsplit(parts._replace(query=urlencode(params)))


def make_engine(url: str) -> AsyncEngine:
    url = normalize_db_url(url)
    if url.startswith("sqlite"):
        return create_async_engine(url)
    # Neon suspends idle compute, so pooled connections can go stale.
    return create_async_engine(url, pool_pre_ping=True, pool_recycle=300, pool_size=5, max_overflow=5)


engine = make_engine(get_settings().database_url)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False)


async def init_db() -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


async def get_session() -> AsyncIterator[AsyncSession]:
    async with SessionLocal() as session:
        yield session
