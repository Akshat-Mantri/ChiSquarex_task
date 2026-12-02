"""Outbound webhook: settings, delivery with an attempt log, retry, fire-and-forget scheduling."""

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

import httpx
from sqlalchemy import select

from app.db import AppSetting, Lead, SessionLocal
from app.enrich import UnsafeURLError, assert_public_url
from app.models import LeadStatus, trace_event

log = logging.getLogger(__name__)

WEBHOOK_TIMEOUT_S = 5.0
MAX_RESPONSE_BYTES = 2048
MAX_URL_LENGTH = 2000
EVENT_FOR_STATUS = {LeadStatus.AUTO_QUALIFIED: "lead.auto_qualified", LeadStatus.APPROVED: "lead.approved"}


# --- settings ---------------------------------------------------------------------

async def get_webhook_url() -> str | None:
    async with SessionLocal() as session:
        setting = await session.get(AppSetting, "webhook_url")
    return setting.value if setting and setting.value else None


async def set_webhook_url(url: str | None) -> None:
    async with SessionLocal() as session:
        setting = await session.get(AppSetting, "webhook_url")
        if setting is None:
            session.add(AppSetting(key="webhook_url", value=url))
        else:
            setting.value = url
        await session.commit()


async def validate_webhook_url(url: str) -> str:
    """Return the cleaned URL or raise ValueError with a user-facing reason."""
    url = url.strip()
    if len(url) > MAX_URL_LENGTH:
        raise ValueError(f"URL is longer than {MAX_URL_LENGTH} characters")
    try:
        await assert_public_url(url)
    except UnsafeURLError as e:
        raise ValueError(f"URL rejected: {e}") from None
    return url


def mask_url(url: str) -> str:
    """Webhook URLs often embed a secret token (Slack, Discord): never show it in full."""
    parts = urlsplit(url)
    tail = parts.path.rstrip("/")[-4:]
    return f"{parts.scheme}://{parts.netloc}/" + (f"…{tail}" if tail else "")


# --- delivery -----------------------------------------------------------------------

def build_payload(lead: Lead, event: str) -> dict[str, Any]:
    body = lead.to_out().model_dump(mode="json")
    body.pop("duplicate")
    e = body["extracted"]
    who = e["contact_name"] or e["email"] or "unknown contact"
    company = f" ({e['company_name']})" if e["company_name"] else ""
    summary = f"[{lead.status}] {who}{company}: {e['intent']}, urgency {e['urgency']}. {e['summary']}"[:1900]
    # text/content give Slack and Discord a readable message; other receivers get the structured fields.
    return {"event": event, "timestamp": datetime.now(timezone.utc).isoformat(), **body,
            "text": summary, "content": summary}


async def post_json(url: str, payload: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
    """POST once. Never raises: returns an attempt record."""
    started = time.monotonic()
    attempt: dict[str, Any] = {"ts": datetime.now(timezone.utc).isoformat(), "url": mask_url(url),
                               "status_code": None, "ok": False, "error": None}
    try:
        await assert_public_url(url)  # re-checked on every send: DNS may have changed since it was saved
        async with httpx.AsyncClient(timeout=WEBHOOK_TIMEOUT_S, follow_redirects=False, trust_env=False) as client:
            async with client.stream("POST", url, json=payload,
                                     headers={"User-Agent": "LeadTriage-Webhook/1.0", **headers}) as resp:
                body = b""
                async for chunk in resp.aiter_bytes():
                    body += chunk
                    if len(body) >= MAX_RESPONSE_BYTES:
                        break
        attempt["status_code"] = resp.status_code
        attempt["ok"] = 200 <= resp.status_code < 300
        if not attempt["ok"]:
            attempt["error"] = f"HTTP {resp.status_code}: {body[:200].decode('utf-8', 'replace')}"
    except UnsafeURLError as e:
        attempt["error"] = f"blocked: {e}"
    except httpx.TimeoutException:
        attempt["error"] = f"timed out after {WEBHOOK_TIMEOUT_S:g}s"
    except httpx.HTTPError as e:
        attempt["error"] = f"request failed ({type(e).__name__})"
    attempt["duration_ms"] = int((time.monotonic() - started) * 1000)
    return attempt


async def deliver(lead_id: str, trigger: str = "auto") -> dict[str, Any] | None:
    """Send the lead to the configured URL and record the attempt. Returns the attempt (None if skipped)."""
    url = await get_webhook_url()
    async with SessionLocal() as session:
        lead = await session.get(Lead, lead_id)
        if lead is None or lead.status not in EVENT_FOR_STATUS:
            return None
        event = EVENT_FOR_STATUS[LeadStatus(lead.status)]
        if not url:
            lead.webhook_status = "NOT_CONFIGURED"
            lead.trace = [*lead.trace, trace_event("webhook", "skipped", f"{event}: no webhook URL configured")]
            await session.commit()
            return None
        lead.webhook_status = "PENDING"
        await session.commit()
        payload = build_payload(lead, event)

    attempt = await post_json(url, payload, {"X-Lead-Id": lead_id, "Idempotency-Key": f"{lead_id}:{event}"})
    attempt.update(event=event, trigger=trigger)

    async with SessionLocal() as session:
        # Row lock (Postgres) so a manual retry racing an automatic send can't drop an attempt.
        lead = (await session.execute(select(Lead).where(Lead.id == lead_id).with_for_update())).scalar_one()
        lead.webhook_status = "DELIVERED" if attempt["ok"] else "FAILED"
        lead.webhook_attempts = [*lead.webhook_attempts, attempt]
        detail = f"{event} ({trigger}) to {attempt['url']}: " + (
            f"HTTP {attempt['status_code']}" if attempt["ok"] else f"failed, {attempt['error']}")
        lead.trace = [*lead.trace, trace_event("webhook", "ok" if attempt["ok"] else "error", detail,
                                               attempt["duration_ms"])]
        await session.commit()
    return attempt


async def send_test(url: str) -> dict[str, Any]:
    payload = {"event": "test", "timestamp": datetime.now(timezone.utc).isoformat(),
               "text": "Test message from the Lead Triage pipeline.",
               "content": "Test message from the Lead Triage pipeline."}
    return await post_json(url, payload, {})


# --- fire and forget -----------------------------------------------------------------

_background: set[asyncio.Task[Any]] = set()  # strong refs: the event loop only keeps weak ones


def schedule_delivery(lead_id: str, trigger: str = "auto") -> None:
    task = asyncio.create_task(_deliver_safely(lead_id, trigger))
    _background.add(task)
    task.add_done_callback(_background.discard)


async def drain_deliveries(timeout: float = 5.0) -> None:
    """On shutdown (e.g. a redeploy's SIGTERM) let in-flight sends finish instead of cutting them off.
    Anything still unfinished stays PENDING and is resumed on the next start."""
    if _background:
        await asyncio.wait(set(_background), timeout=timeout)


async def _deliver_safely(lead_id: str, trigger: str) -> None:
    try:
        await deliver(lead_id, trigger)
    except Exception:
        log.exception("webhook delivery for lead %s crashed", lead_id)


async def resume_pending_deliveries() -> int:
    """Deliveries interrupted by a restart are left PENDING: send them again."""
    async with SessionLocal() as session:
        ids = (await session.execute(select(Lead.id).where(Lead.webhook_status == "PENDING"))).scalars().all()
    for lead_id in ids:
        schedule_delivery(lead_id, trigger="startup_resume")
    return len(ids)
