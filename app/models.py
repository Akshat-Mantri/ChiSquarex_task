"""Pydantic schemas: the public API shapes and the strict parser for LLM output."""

import math
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator


class Intent(StrEnum):
    SALES = "SALES"
    PARTNERSHIP = "PARTNERSHIP"
    SUPPORT = "SUPPORT"
    SPAM = "SPAM"
    UNKNOWN = "UNKNOWN"


class Urgency(StrEnum):
    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    LOW = "LOW"


class LeadStatus(StrEnum):
    AUTO_QUALIFIED = "AUTO_QUALIFIED"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    REJECTED = "REJECTED"
    APPROVED = "APPROVED"


SOURCES = ("email", "form", "dm", "transcript")
MAX_TEXT_CHARS = 10_000


def source_warning(source: object) -> str:
    if source is None:
        return "source missing; stored as 'unknown'"
    return f"source {str(source)[:40]!r} not recognised; stored as 'unknown'"

# Fields that count towards missing_fields when null.
OPTIONAL_FIELDS = ("contact_name", "email", "company_name", "company_domain", "budget")

# Values models commonly emit instead of a real null.
_NULL_LIKE = {"", "null", "none", "n/a", "na", "unknown", "not provided", "not stated", "-"}


def trace_event(step: str, status: str, detail: str, duration_ms: int | None = None) -> dict[str, Any]:
    """One audit-trail entry. status is ok | warn | error | skipped."""
    return {
        "ts": datetime.now(timezone.utc).isoformat(),
        "step": step,
        "status": status,
        "detail": detail,
        "duration_ms": duration_ms,
    }


class Extracted(BaseModel):
    contact_name: str | None = None
    email: str | None = None
    company_name: str | None = None
    company_domain: str | None = None
    intent: Intent = Intent.UNKNOWN
    urgency: Urgency = Urgency.LOW
    budget: str | None = None
    summary: str = ""
    confidence_score: float = Field(default=0.0, ge=0.0, le=1.0)
    missing_fields: list[str] = Field(default_factory=list)

    def with_missing_fields(self) -> "Extracted":
        """Recompute missing_fields from the actual values (never trust the model's list)."""
        missing = [f for f in OPTIONAL_FIELDS if getattr(self, f) is None]
        return self.model_copy(update={"missing_fields": missing})


class LLMExtraction(BaseModel):
    """Parser for raw model output. Lenient on formatting, strict on structure.

    Extra keys are ignored; missing keys or out-of-vocabulary enums raise, which
    triggers a retry in extract.py.
    """

    model_config = ConfigDict(extra="ignore")

    contact_name: str | None
    email: str | None
    company_name: str | None
    company_domain: str | None
    intent: Intent
    urgency: Urgency
    budget: str | None
    summary: str
    confidence_score: float

    @field_validator("contact_name", "email", "company_name", "company_domain", "budget", mode="before")
    @classmethod
    def _null_like_to_none(cls, v: Any) -> Any:
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            v = str(v)  # e.g. budget: 8000
        if isinstance(v, str):
            v = v.strip()
            if v.lower() in _NULL_LIKE:
                return None
        return v

    @field_validator("intent", "urgency", mode="before")
    @classmethod
    def _upper_enum(cls, v: Any) -> Any:
        return v.strip().upper() if isinstance(v, str) else v

    @field_validator("summary", mode="before")
    @classmethod
    def _summary_str(cls, v: Any) -> Any:
        return v.strip()[:500] if isinstance(v, str) else v

    @field_validator("confidence_score", mode="after")
    @classmethod
    def _clamp(cls, v: float) -> float:
        if math.isnan(v):
            return 0.0
        return min(1.0, max(0.0, v))


class Enrichment(BaseModel):
    domain_valid: bool = False
    is_free_email: bool = False
    website_live: bool = False
    website_status_code: int | None = None
    website_title: str | None = None
    enrichment_errors: list[str] = Field(default_factory=list)


class LeadOut(BaseModel):
    """Response of POST /api/ingest (the shape required by the assignment)."""

    lead_id: str
    status: LeadStatus
    extracted: Extracted
    enrichment: Enrichment
    routing_reason: str
    duplicate: bool = False


class LeadDetail(LeadOut):
    """Everything about one lead, including its audit trace (GET /api/leads/{id})."""

    source: str
    channel: str
    external_id: str | None
    raw_text: str
    llm_ok: bool
    created_at: datetime
    updated_at: datetime
    trace: list[dict[str, Any]]
    webhook_status: str
    webhook_attempts: list[dict[str, Any]]
