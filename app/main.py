"""FastAPI entry point: one service serves both the JSON API and the static dashboard."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.db import init_db

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    await init_db()
    yield


app = FastAPI(title="Lead Intake & Triage Pipeline", lifespan=lifespan)


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    # Kept cheap on purpose: an external pinger hits this every few minutes.
    return {"status": "ok"}


# Mounted last so API routes registered above take precedence over static files.
app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
