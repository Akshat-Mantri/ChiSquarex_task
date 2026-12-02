"""process_lead(): the single code path shared by the form, CSV batches and the webhook."""

import hashlib
import logging
import time
import unicodedata
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import Lead, SessionLocal
from app.enrich import enrich
from app.extract import extract
from app.models import Enrichment, Extracted, Intent, LeadDetail, LeadOut, trace_event
from app.route import gibberish_reason, route

log = logging.getLogger(__name__)

MAX_TRACE_EVENTS = 200  # stops repeated duplicate submissions from growing a trace forever


def clean_text(text: str) -> str:
    """Make arbitrary input safe to store: Postgres TEXT rejects NUL, UTF-8 rejects lone surrogates."""
    text = text.replace("\x00", "")
    return text.encode("utf-8", "replace").decode("utf-8").strip()


def content_hash(text: str) -> str:
    """Same lead => same hash, regardless of case, spacing or unicode form."""
    normalized = " ".join(unicodedata.normalize("NFKC", text).lower().split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


async def find_duplicate(session: AsyncSession, digest: str, external_id: str | None) -> Lead | None:
    match = Lead.content_hash == digest
    if external_id:
        match = or_(match, Lead.external_id == external_id)
    return (await session.execute(select(Lead).where(match).limit(1))).scalar_one_or_none()


async def record_duplicate(session: AsyncSession, lead: Lead, channel: str, external_id: str | None) -> None:
    if len(lead.trace) < MAX_TRACE_EVENTS:
        detail = f"same lead submitted again via {channel}" + (f" (external_id={external_id})" if external_id else "")
        lead.trace = [*lead.trace, trace_event("duplicate", "warn", detail)]  # reassign so the JSON column is saved
        await session.commit()


async def process_lead(
    *, raw_text: str, source: str, channel: str, external_id: str | None = None,
    warnings: tuple[str, ...] = (), origin: str | None = None,
) -> tuple[Lead, bool]:
    """Run the whole pipeline and persist the lead. Returns (lead, is_duplicate). Never raises on bad input."""
    started = time.monotonic()
    raw_text = clean_text(raw_text)
    trace: list[dict[str, Any]] = [
        trace_event("received", "ok", f"via {channel}, source={source}, {len(raw_text)} chars"
                                      + (f", external_id={external_id}" if external_id else "")
                                      + (f", {origin}" if origin else "")),
        *(trace_event("received", "warn", w) for w in warnings),
    ]
    digest = content_hash(raw_text)

    # Dedupe before spending an LLM call.
    async with SessionLocal() as session:
        existing = await find_duplicate(session, digest, external_id)
        if existing:
            await record_duplicate(session, existing, channel, external_id)
            return existing, True

    gibberish = gibberish_reason(raw_text)
    if gibberish:
        trace.append(trace_event("prefilter", "error", f"looks like gibberish ({gibberish}); LLM and enrichment skipped"))
        extracted = Extracted(summary="Rejected by pre-filter: input looks like gibberish.").with_missing_fields()
        enrichment = Enrichment(enrichment_errors=["skipped: input rejected by pre-filter"])
        llm_ok = False
    else:
        trace.append(trace_event("prefilter", "ok", "input looks like text"))
        result = await extract(raw_text)
        trace += result.events
        extracted, llm_ok = result.extracted, result.llm_ok
        if extracted.intent == Intent.SPAM:
            enrichment = Enrichment(enrichment_errors=["skipped: classified as SPAM"])
            trace.append(trace_event("enrichment", "skipped", "classified as SPAM, no lookups made"))
        else:
            enrichment, events = await enrich(extracted)
            trace += events

    status, reason = route(extracted, enrichment, llm_ok=llm_ok, gibberish=gibberish)
    # duration_ms here is the whole pipeline, received -> routed.
    trace.append(trace_event("route", "ok", f"{status}: {reason}", int((time.monotonic() - started) * 1000)))

    lead = Lead(
        source=source, channel=channel, external_id=external_id, raw_text=raw_text, content_hash=digest,
        status=status, extracted=extracted.model_dump(mode="json"), enrichment=enrichment.model_dump(mode="json"),
        routing_reason=reason, llm_ok=llm_ok, trace=trace,
    )
    async with SessionLocal() as session:
        session.add(lead)
        try:
            await session.commit()
        except IntegrityError:
            # Lost a race with an identical concurrent submission: return the winner.
            await session.rollback()
            existing = await find_duplicate(session, digest, None)
            if existing is None:
                raise
            await record_duplicate(session, existing, channel, external_id)
            return existing, True
    log.info("lead %s processed via %s: %s", lead.id, channel, status)
    return lead, False


def to_lead_out(lead: Lead, duplicate: bool = False) -> LeadOut:
    return LeadOut(
        lead_id=lead.id, status=lead.status, extracted=Extracted(**lead.extracted),
        enrichment=Enrichment(**lead.enrichment), routing_reason=lead.routing_reason, duplicate=duplicate,
    )


def to_lead_detail(lead: Lead) -> LeadDetail:
    return LeadDetail(
        **to_lead_out(lead).model_dump(), source=lead.source, channel=lead.channel, external_id=lead.external_id,
        raw_text=lead.raw_text, llm_ok=lead.llm_ok, created_at=lead.created_at, updated_at=lead.updated_at,
        trace=lead.trace, webhook_status=lead.webhook_status, webhook_attempts=lead.webhook_attempts,
    )
