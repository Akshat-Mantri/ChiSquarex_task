"""Database models and async session factory (Postgres in prod, SQLite in tests)."""

import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy import JSON, Boolean, DateTime, String, Text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.config import get_settings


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

    webhook_status: Mapped[str] = mapped_column(String(20), default="NOT_CONFIGURED")
    webhook_attempts: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)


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
