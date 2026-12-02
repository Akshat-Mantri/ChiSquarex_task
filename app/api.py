"""HTTP API routes."""

import json
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.models import SOURCES
from app.pipeline import process_lead, to_lead_out

MAX_BODY_BYTES = 64 * 1024
MAX_TEXT_CHARS = 10_000

router = APIRouter(prefix="/api")


class ApiError(Exception):
    """Rendered by main.py as {"error": code, "message": ..., "field": ...} with the given status."""

    def __init__(self, status: int, code: str, message: str, field: str | None = None):
        self.status, self.code, self.message, self.field = status, code, message, field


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
        warnings.append(f"source {str(source)[:40]!r} not recognised; stored as 'unknown'")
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
    return JSONResponse(to_lead_out(lead, duplicate).model_dump(mode="json"), status_code=200 if duplicate else 201)
