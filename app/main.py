"""FastAPI entry point: one service serves both the JSON API and the static dashboard."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from app.api import ApiError, router
from app.batch import requeue_unfinished, worker
from app.config import get_settings
from app.db import engine, init_db
from app.webhook import drain_deliveries, resume_pending_deliveries

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("app")


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    await init_db()
    worker.start(get_settings().batch_concurrency)
    requeued = await requeue_unfinished()
    if requeued:
        log.info("re-queued %d unfinished CSV rows after restart", requeued)
    resumed = await resume_pending_deliveries()
    if resumed:
        log.info("resuming %d webhook deliveries interrupted by restart", resumed)
    yield
    await worker.stop()
    await drain_deliveries()
    await engine.dispose()


app = FastAPI(title="Lead Intake & Triage Pipeline", lifespan=lifespan)
app.include_router(router)

# The dashboard only loads its own files; lead text is rendered as text, and CSP is a second line of defence.
CSP = "default-src 'self'; img-src 'self' data:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"


@app.middleware("http")
async def security_headers(request: Request, call_next):  # type: ignore[no-untyped-def]
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Frame-Options"] = "DENY"
    if not request.url.path.startswith(("/docs", "/redoc")):  # Swagger UI loads assets from a CDN
        response.headers["Content-Security-Policy"] = CSP
    return response


def error_response(status: int, code: str, message: str, field: str | None = None, **extra: object) -> JSONResponse:
    body: dict[str, object] = {"error": code, "message": message}
    if field:
        body["field"] = field
    return JSONResponse({**body, **extra}, status_code=status)


@app.exception_handler(ApiError)
async def api_error_handler(_: Request, exc: ApiError) -> JSONResponse:
    return error_response(exc.status, exc.code, exc.message, exc.field, **exc.extra)


@app.exception_handler(RequestValidationError)
async def validation_error_handler(_: Request, exc: RequestValidationError) -> JSONResponse:
    # FastAPI's default is 422; the assignment asks for 400 on bad input.
    first = exc.errors()[0] if exc.errors() else {}
    if first.get("type") == "json_invalid":  # loc holds a character position, not a field name
        position = first.get("loc", ("body", "?"))[-1]
        return error_response(400, "invalid_json", f"Request body is not valid JSON (problem at character {position}).")
    field = ".".join(str(p) for p in first.get("loc", ()) if p != "body") or None
    message = first.get("msg", "Invalid request.").removeprefix("Value error, ")  # Pydantic's prefix for custom checks
    return error_response(400, "validation_error", message, field)


@app.exception_handler(Exception)
async def unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
    log.exception("unhandled error on %s %s", request.method, request.url.path)
    return error_response(500, "internal_error", "Unexpected server error. It has been logged.")


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    # Kept cheap on purpose: an external pinger hits this every few minutes.
    return {"status": "ok"}


# Mounted last so API routes registered above take precedence over static files.
app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
