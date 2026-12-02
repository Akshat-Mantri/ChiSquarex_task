"""Human review: edit extracted fields, approve or reject. Only NEEDS_REVIEW leads can change."""

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select, update

from app.db import Lead, SessionLocal
from app.domains import EMAIL_RE, normalize_domain
from app.enrich import enrich
from app.models import Enrichment, Extracted, Intent, LeadStatus, Urgency, trace_event
from app.route import route
from app.webhook import schedule_delivery


class InvalidState(Exception):
    """The lead is not in NEEDS_REVIEW (rendered as 409)."""


class LeadEdit(BaseModel):
    """Fields a reviewer may change. Only the fields present in the request are applied."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    contact_name: str | None = Field(default=None, max_length=200)
    email: str | None = Field(default=None, max_length=254)
    company_name: str | None = Field(default=None, max_length=200)
    company_domain: str | None = Field(default=None, max_length=253)
    intent: Intent | None = None
    urgency: Urgency | None = None
    budget: str | None = Field(default=None, max_length=100)
    summary: str | None = Field(default=None, max_length=500)

    @field_validator("contact_name", "company_name", "budget", "summary", "email", "company_domain")
    @classmethod
    def _blank_to_none(cls, v: str | None) -> str | None:
        return v or None

    @field_validator("email")
    @classmethod
    def _valid_email(cls, v: str | None) -> str | None:
        if v is not None and not EMAIL_RE.fullmatch(v):
            raise ValueError("not a valid email address")
        return v.lower() if v else v

    @field_validator("company_domain")
    @classmethod
    def _valid_domain(cls, v: str | None) -> str | None:
        if v is None:
            return None
        domain = normalize_domain(v)
        if domain is None:
            raise ValueError("not a valid domain")
        return domain


async def edit_lead(lead_id: str, edit: LeadEdit) -> Lead | None:
    async with SessionLocal() as session:
        lead = await session.get(Lead, lead_id)
        if lead is None:
            return None
        if lead.status != LeadStatus.NEEDS_REVIEW:
            raise InvalidState(f"Only NEEDS_REVIEW leads can be edited; this one is {lead.status}.")
        current = Extracted(**lead.extracted)
        requested = edit.model_dump(include=edit.model_fields_set)
        changes = {k: v for k, v in requested.items() if getattr(current, k) != v}
        if not changes:
            return lead
        updated = current.model_copy(update=changes).with_missing_fields()
        lead.extracted = updated.model_dump(mode="json")
        diff = ", ".join(f"{k}: {getattr(current, k)!r} -> {v!r}" for k, v in changes.items())
        lead.trace = [*lead.trace, trace_event("review_edit", "ok", f"reviewer edited {diff}")]
        await session.commit()

    enrichment = Enrichment(**lead.enrichment)
    events: list[dict[str, Any]] = []
    if {"email", "company_domain"} & changes.keys():
        enrichment, events = await enrich(updated)  # real lookups again, outside any DB session
    status, reason = route(updated, enrichment, llm_ok=True)
    events.append(trace_event("review_edit", "ok", f"routing re-check (informational, status unchanged): {status}: {reason}"))

    async with SessionLocal() as session:
        lead = await session.get(Lead, lead_id)
        lead.enrichment = enrichment.model_dump(mode="json")
        lead.trace = [*lead.trace, *events]
        await session.commit()
    return lead


async def decide(lead_id: str, approve: bool) -> Lead | None:
    new_status = LeadStatus.APPROVED if approve else LeadStatus.REJECTED
    async with SessionLocal() as session:
        # Conditional update: of two concurrent clicks exactly one wins, the other gets a 409.
        result = await session.execute(
            update(Lead).where(Lead.id == lead_id, Lead.status == LeadStatus.NEEDS_REVIEW).values(status=new_status)
        )
        lead = (await session.execute(select(Lead).where(Lead.id == lead_id))).scalar_one_or_none()
        if lead is None:
            return None
        if result.rowcount == 0:
            raise InvalidState(f"Only NEEDS_REVIEW leads can be approved or rejected; this one is {lead.status}.")
        verb = "approved" if approve else "rejected"
        lead.trace = [*lead.trace, trace_event("review", "ok", f"reviewer {verb} the lead -> {new_status}")]
        await session.commit()
    if approve:
        schedule_delivery(lead_id)
    return lead
