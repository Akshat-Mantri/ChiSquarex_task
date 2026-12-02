"""process_lead(): the single code path shared by the form, CSV batches and the webhook."""

import hashlib
import logging
import unicodedata
from typing import Any

from app.db import Lead, SessionLocal
from app.enrich import enrich
from app.extract import extract
from app.models import Enrichment, Extracted, Intent, LeadOut, trace_event
from app.route import gibberish_reason, route

log = logging.getLogger(__name__)


def clean_text(text: str) -> str:
    """Make arbitrary input safe to store: Postgres TEXT rejects NUL, UTF-8 rejects lone surrogates."""
    text = text.replace("\x00", "")
    return text.encode("utf-8", "replace").decode("utf-8").strip()


def content_hash(text: str) -> str:
    """Same lead => same hash, regardless of case, spacing or unicode form."""
    normalized = " ".join(unicodedata.normalize("NFKC", text).lower().split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


async def process_lead(
    *, raw_text: str, source: str, channel: str, external_id: str | None = None, warnings: tuple[str, ...] = ()
) -> tuple[Lead, bool]:
    """Run the whole pipeline and persist the lead. Returns (lead, is_duplicate). Never raises on bad input."""
    raw_text = clean_text(raw_text)
    trace: list[dict[str, Any]] = [
        trace_event("received", "ok", f"via {channel}, source={source}, {len(raw_text)} chars"
                                      + (f", external_id={external_id}" if external_id else "")),
        *(trace_event("received", "warn", w) for w in warnings),
    ]
    digest = content_hash(raw_text)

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
    trace.append(trace_event("route", "ok", f"{status}: {reason}"))

    lead = Lead(
        source=source, channel=channel, external_id=external_id, raw_text=raw_text, content_hash=digest,
        status=status, extracted=extracted.model_dump(mode="json"), enrichment=enrichment.model_dump(mode="json"),
        routing_reason=reason, llm_ok=llm_ok, trace=trace,
    )
    async with SessionLocal() as session:
        session.add(lead)
        await session.commit()
    log.info("lead %s processed via %s: %s", lead.id, channel, status)
    return lead, False


def to_lead_out(lead: Lead, duplicate: bool = False) -> LeadOut:
    return LeadOut(
        lead_id=lead.id, status=lead.status, extracted=Extracted(**lead.extracted),
        enrichment=Enrichment(**lead.enrichment), routing_reason=lead.routing_reason, duplicate=duplicate,
    )
