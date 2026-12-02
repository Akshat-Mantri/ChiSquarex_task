"""HTTP API routes."""

import csv
import io
import json
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel, ConfigDict
from fastapi.responses import JSONResponse
from starlette.datastructures import UploadFile  # what request.form() returns (FastAPI's is a subclass)

from app.batch import MAX_FILE_BYTES, CsvError, batch_status, create_batch, parse_csv, worker
from app.models import MAX_TEXT_CHARS, SOURCES, LeadStatus, source_warning
from sqlalchemy import func, or_, select
from sqlalchemy.sql.elements import ColumnElement

from app.db import Lead, SessionLocal
from app.pipeline import process_lead
from app.review import InvalidState, LeadEdit, decide, edit_lead
from app.webhook import deliver, get_webhook_url, mask_url, send_test, set_webhook_url, validate_webhook_url

# 10k characters of JSON-escaped non-ASCII text (e.g. "\ud83d\ude00" = 12 bytes per emoji) is ~120 KB.
MAX_BODY_BYTES = 128 * 1024
MAX_UPLOAD_BYTES = MAX_FILE_BYTES + 64 * 1024  # file plus multipart overhead

router = APIRouter(prefix="/api")


class ApiError(Exception):
    """Rendered by main.py as {"error": code, "message": ..., "field": ...} with the given status."""

    def __init__(self, status: int, code: str, message: str, field: str | None = None, **extra: object):
        self.status, self.code, self.message, self.field, self.extra = status, code, message, field, extra


async def read_json_body(request: Request) -> Any:
    body = bytearray()
    async for chunk in request.stream():  # count while streaming: never buffer a huge body
        body += chunk
        if len(body) > MAX_BODY_BYTES:
            raise ApiError(413, "payload_too_large", f"Request body exceeds {MAX_BODY_BYTES // 1024} KB.")
    if not body.strip():
        raise ApiError(400, "invalid_json", "Request body is empty; expected a JSON object.")
    try:
        return json.loads(body)
    except (ValueError, RecursionError) as e:  # bad JSON, bad encoding, absurd nesting
        detail = e.msg if isinstance(e, json.JSONDecodeError) else type(e).__name__
        raise ApiError(400, "invalid_json", f"Request body is not valid JSON ({detail}).") from None


def validate_ingest(payload: Any) -> tuple[str, str, str | None, tuple[str, ...]]:
    """Return (raw_text, source, external_id, warnings) or raise ApiError(400)."""
    if not isinstance(payload, dict):
        raise ApiError(400, "invalid_body", f"Body must be a JSON object, got {type(payload).__name__}.")

    if "raw_text" not in payload or payload["raw_text"] is None:
        raise ApiError(400, "validation_error", "raw_text is required.", "raw_text")
    raw_text = payload["raw_text"]
    if not isinstance(raw_text, str):
        raise ApiError(400, "validation_error", f"raw_text must be a string, got {type(raw_text).__name__}.", "raw_text")
    if not raw_text.strip():
        raise ApiError(400, "validation_error", "raw_text must not be empty or whitespace.", "raw_text")
    if len(raw_text) > MAX_TEXT_CHARS:
        raise ApiError(400, "validation_error", f"raw_text exceeds {MAX_TEXT_CHARS} characters.", "raw_text")

    # Lenient on the optional fields: a webhook sender should not lose a lead over metadata.
    warnings: list[str] = []
    source = payload.get("source")
    if isinstance(source, str) and source.strip().lower() in SOURCES:
        source = source.strip().lower()
    else:
        warnings.append(source_warning(source))
        source = "unknown"

    external_id = payload.get("external_id")
    if isinstance(external_id, (str, int)) and not isinstance(external_id, bool) and str(external_id).strip():
        external_id = str(external_id).strip()[:200]
    else:
        if external_id is not None:
            warnings.append("external_id ignored: must be a non-empty string or number")
        external_id = None

    return raw_text, source, external_id, tuple(warnings)


@router.post("/ingest")
async def ingest(request: Request) -> JSONResponse:
    raw_text, source, external_id, warnings = validate_ingest(await read_json_body(request))
    lead, duplicate = await process_lead(
        raw_text=raw_text, source=source, channel="webhook", external_id=external_id, warnings=warnings
    )
    return JSONResponse(lead.to_out(duplicate).model_dump(mode="json"), status_code=200 if duplicate else 201)


@router.post("/batches", status_code=202)
async def upload_batch(request: Request) -> dict[str, Any]:
    # Check the declared size before parsing: Starlette would otherwise spool any size to disk.
    length = request.headers.get("content-length", "")
    if not length.isdigit():
        raise ApiError(411, "length_required", "Content-Length header is required for uploads.")
    if int(length) > MAX_UPLOAD_BYTES:
        raise ApiError(413, "payload_too_large", f"CSV files are limited to {MAX_FILE_BYTES // 1000} KB.")
    try:
        form = await request.form(max_files=1, max_fields=5)
    except Exception:  # not multipart, malformed multipart, too many parts
        raise ApiError(400, "invalid_upload", "Expected multipart/form-data with a CSV in the 'file' field.") from None
    upload = form.get("file")
    if not isinstance(upload, UploadFile):
        raise ApiError(400, "invalid_upload", "Expected multipart/form-data with a CSV in the 'file' field.", "file")

    data = await upload.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise ApiError(413, "payload_too_large", f"CSV files are limited to {MAX_FILE_BYTES // 1000} KB.")
    try:
        rows, notes = parse_csv(data)
    except CsvError as e:
        raise ApiError(400, "invalid_csv", str(e), "file", **e.extra) from None

    batch, pending = await create_batch((upload.filename or "upload.csv")[:255], rows, notes)
    worker.enqueue(pending)
    return {"batch_id": batch.id, "total_rows": batch.total_rows, "queued_rows": len(pending),
            "notes": notes, "status_url": f"/api/batches/{batch.id}"}


@router.get("/batches/{batch_id}")
async def get_batch(batch_id: str) -> dict[str, Any]:
    status = await batch_status(batch_id)
    if status is None:
        raise ApiError(404, "not_found", "Batch not found.")
    return status


# --- dashboard list + export (registered before /leads/{lead_id} so "export.csv" isn't taken as an id) ---

MAX_EXPORT_ROWS = 5000
EXPORT_COLUMNS = [
    "lead_id", "created_at", "status", "source", "channel", "external_id", "contact_name", "email",
    "company_name", "company_domain", "intent", "urgency", "budget", "confidence_score", "missing_fields",
    "domain_valid", "is_free_email", "website_live", "website_status_code", "website_title",
    "enrichment_errors", "routing_reason", "webhook_status", "summary", "raw_text",
]


def lead_filters(status: str, q: str | None) -> list[ColumnElement[bool]]:
    filters: list[ColumnElement[bool]] = []
    status = status.strip().upper()
    if status != "ALL":
        if status not in LeadStatus.__members__:
            raise ApiError(400, "validation_error", f"status must be ALL or one of {', '.join(LeadStatus)}.", "status")
        filters.append(Lead.status == status)
    if q and q.strip():
        escaped = q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pattern = f"%{escaped}%"
        filters.append(or_(Lead.raw_text.ilike(pattern, escape="\\"), Lead.routing_reason.ilike(pattern, escape="\\"),
                           Lead.id.ilike(pattern, escape="\\")))
    return filters


def lead_summary(lead: Lead) -> dict[str, Any]:
    e = lead.extracted
    return {
        "lead_id": lead.id, "created_at": lead.created_at.isoformat(), "status": lead.status,
        "source": lead.source, "channel": lead.channel, "contact_name": e.get("contact_name"),
        "email": e.get("email"), "company_name": e.get("company_name"), "intent": e.get("intent"),
        "urgency": e.get("urgency"), "confidence_score": e.get("confidence_score"),
        "webhook_status": lead.webhook_status, "summary": e.get("summary"),
    }


@router.get("/leads")
async def list_leads(
    status: str = "ALL",
    q: str | None = Query(default=None, max_length=200),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    filters = lead_filters(status, q)
    search_only = lead_filters("ALL", q)  # tab counts ignore the status filter
    async with SessionLocal() as session:
        leads = (await session.execute(
            select(Lead).where(*filters).order_by(Lead.created_at.desc(), Lead.id).limit(limit).offset(offset)
        )).scalars().all()
        total = (await session.execute(select(func.count()).select_from(Lead).where(*filters))).scalar_one()
        by_status = (await session.execute(
            select(Lead.status, func.count()).where(*search_only).group_by(Lead.status)
        )).all()
    counts = {s.value: 0 for s in LeadStatus}
    counts.update({status_: n for status_, n in by_status})
    counts["ALL"] = sum(counts.values())
    return {"items": [lead_summary(lead) for lead in leads], "total": total, "limit": limit, "offset": offset,
            "counts": counts}


def csv_safe(value: Any) -> str:
    """Neutralise spreadsheet formula injection (cells starting with = + - @ tab CR)."""
    if value is None:
        return ""
    text = "; ".join(map(str, value)) if isinstance(value, list) else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


@router.get("/leads/export.csv")
async def export_leads(status: str = "ALL", q: str | None = Query(default=None, max_length=200)) -> Response:
    filters = lead_filters(status, q)
    async with SessionLocal() as session:
        leads = (await session.execute(
            select(Lead).where(*filters).order_by(Lead.created_at.desc()).limit(MAX_EXPORT_ROWS)
        )).scalars().all()

    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(EXPORT_COLUMNS)
    for lead in leads:
        flat = {**lead.extracted, **lead.enrichment, **lead_summary(lead), "external_id": lead.external_id,
                "routing_reason": lead.routing_reason, "raw_text": lead.raw_text}
        writer.writerow([csv_safe(flat.get(col)) for col in EXPORT_COLUMNS])
    filename = f"leads-{status.strip().lower() or 'all'}-{datetime.now(timezone.utc):%Y%m%d-%H%M}.csv"
    return Response("\ufeff" + out.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


async def load_lead(lead_id: str) -> Lead:
    async with SessionLocal() as session:
        lead = await session.get(Lead, lead_id)
    if lead is None:
        raise ApiError(404, "not_found", "Lead not found.")
    return lead


@router.get("/leads/{lead_id}")
async def get_lead(lead_id: str) -> dict[str, Any]:
    return (await load_lead(lead_id)).to_detail().model_dump(mode="json")


@router.patch("/leads/{lead_id}")
async def patch_lead(lead_id: str, edit: LeadEdit) -> dict[str, Any]:
    try:
        lead = await edit_lead(lead_id, edit)
    except InvalidState as e:
        raise ApiError(409, "invalid_state", str(e)) from None
    if lead is None:
        raise ApiError(404, "not_found", "Lead not found.")
    return lead.to_detail().model_dump(mode="json")


@router.post("/leads/{lead_id}/approve")
async def approve_lead(lead_id: str) -> dict[str, Any]:
    return await _decide(lead_id, approve=True)


@router.post("/leads/{lead_id}/reject")
async def reject_lead(lead_id: str) -> dict[str, Any]:
    return await _decide(lead_id, approve=False)


async def _decide(lead_id: str, approve: bool) -> dict[str, Any]:
    try:
        lead = await decide(lead_id, approve)
    except InvalidState as e:
        raise ApiError(409, "invalid_state", str(e)) from None
    if lead is None:
        raise ApiError(404, "not_found", "Lead not found.")
    return lead.to_detail().model_dump(mode="json")


@router.post("/leads/{lead_id}/webhook/retry")
async def retry_webhook(lead_id: str) -> dict[str, Any]:
    lead = await load_lead(lead_id)
    if lead.status not in (LeadStatus.AUTO_QUALIFIED, LeadStatus.APPROVED):
        raise ApiError(409, "invalid_state", f"Only AUTO_QUALIFIED or APPROVED leads are sent; this one is {lead.status}.")
    if not await get_webhook_url():
        raise ApiError(400, "webhook_not_configured", "Set a webhook URL in Settings first.")
    attempt = await deliver(lead_id, trigger="manual_retry")
    lead = await load_lead(lead_id)
    return {"webhook_status": lead.webhook_status, "attempt": attempt}


# --- settings ---------------------------------------------------------------------

class SettingsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    webhook_url: str | None = None


async def settings_out() -> dict[str, Any]:
    url = await get_webhook_url()
    return {"webhook_configured": url is not None, "webhook_url_masked": mask_url(url) if url else None}


@router.get("/settings")
async def get_settings_endpoint() -> dict[str, Any]:
    return await settings_out()


@router.put("/settings")
async def put_settings(body: SettingsIn) -> dict[str, Any]:
    url = (body.webhook_url or "").strip() or None
    if url:
        try:
            url = await validate_webhook_url(url)
        except ValueError as e:
            raise ApiError(400, "invalid_webhook_url", str(e), "webhook_url") from None
    await set_webhook_url(url)
    return await settings_out()


@router.post("/settings/webhook/test")
async def test_webhook() -> dict[str, Any]:
    url = await get_webhook_url()
    if not url:
        raise ApiError(400, "webhook_not_configured", "Set a webhook URL in Settings first.")
    return await send_test(url)
