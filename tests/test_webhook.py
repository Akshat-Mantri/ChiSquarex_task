import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app import enrich, pipeline, webhook
from app.extract import ExtractionResult
from app.main import app
from app.models import Enrichment, Extracted

HOOK = "https://hooks.example.com/services/T000/B000/secrettoken"


@pytest.fixture
def receiver(monkeypatch):
    """Fake webhook receiver + fake DNS (public IP) so the SSRF guard passes offline."""
    state = {"status": 200, "received": []}

    async def public_dns(host, port):
        if host.replace(".", "").isdigit():  # IP literals resolve to themselves
            return [host]
        return ["10.0.0.1"] if host == "internal.example.com" else ["93.184.215.14"]

    def handler(request):
        state["received"].append((dict(request.headers), json.loads(request.content)))
        if state["status"] == "timeout":
            raise httpx.ReadTimeout("slow receiver")
        return httpx.Response(state["status"], text="ok")

    real_client = httpx.AsyncClient
    monkeypatch.setattr(enrich, "_resolve_host", public_dns)
    monkeypatch.setattr(webhook.httpx, "AsyncClient",
                        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
    return state


@pytest.fixture
def client(monkeypatch, receiver):
    async def fake_extract(text):
        intent = "SUPPORT" if "support" in text else "SALES"
        return ExtractionResult(Extracted(email="neha@freightpulse.com", company_name="FreightPulse",
                                          intent=intent, summary=text, confidence_score=0.9,
                                          ).with_missing_fields(), True, [])

    async def fake_enrich(extracted):
        if "gmail" in extracted.summary:  # lets a test create a NEEDS_REVIEW lead
            return Enrichment(domain_valid=True, is_free_email=True), []
        return Enrichment(domain_valid=True, website_live=True, website_status_code=200), []

    monkeypatch.setattr(pipeline, "extract", fake_extract)
    monkeypatch.setattr(pipeline, "enrich", fake_enrich)
    with TestClient(app) as c:
        c.put("/api/settings", json={"webhook_url": None})
        yield c


def ingest(client, text):
    return client.post("/api/ingest", json={"source": "email", "raw_text": text}).json()["lead_id"]


def wait_webhook(client, lead_id, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        lead = client.get(f"/api/leads/{lead_id}").json()
        if lead["webhook_status"] not in ("NONE", "PENDING"):
            return lead
        time.sleep(0.05)
    raise AssertionError("webhook never finished")


def test_settings_masks_secret_url(client):
    resp = client.put("/api/settings", json={"webhook_url": HOOK})
    assert resp.status_code == 200
    assert resp.json() == {"webhook_configured": True, "webhook_url_masked": "https://hooks.example.com/…oken"}
    assert "secrettoken" not in client.get("/api/settings").text


@pytest.mark.parametrize("url", ["http://127.0.0.1/hook", "http://169.254.169.254/", "ftp://example.com/x",
                                 "https://internal.example.com/hook", "https://example.com:8443/x", "not a url"])
def test_unsafe_webhook_urls_rejected(client, url):
    resp = client.put("/api/settings", json={"webhook_url": url})
    assert resp.status_code == 400 and resp.json()["field"] == "webhook_url"


def test_settings_body_validation_is_400(client):
    assert client.put("/api/settings", json={"webhook_url": 5}).status_code == 400
    assert client.put("/api/settings", json={"url": HOOK}).status_code == 400
    assert client.put("/api/settings", content="{bad").status_code == 400


def test_auto_qualified_lead_is_delivered(client, receiver):
    client.put("/api/settings", json={"webhook_url": HOOK})
    lead = wait_webhook(client, ingest(client, "deliver me: need a call this week"))
    assert lead["webhook_status"] == "DELIVERED"
    headers, body = receiver["received"][-1]
    assert body["event"] == "lead.auto_qualified" and body["lead_id"] == lead["lead_id"]
    assert {"status", "extracted", "enrichment", "routing_reason", "timestamp", "text"} <= body.keys()
    assert headers["idempotency-key"] == f"{lead['lead_id']}:lead.auto_qualified"
    attempt = lead["webhook_attempts"][0]
    assert attempt["ok"] and attempt["status_code"] == 200 and "secrettoken" not in attempt["url"]
    assert lead["trace"][-1]["step"] == "webhook"


def test_not_configured_is_recorded(client):
    lead = wait_webhook(client, ingest(client, "no hook configured lead"))
    assert lead["webhook_status"] == "NOT_CONFIGURED"


def test_failed_delivery_then_manual_retry(client, receiver):
    client.put("/api/settings", json={"webhook_url": HOOK})
    receiver["status"] = 500
    lead = wait_webhook(client, ingest(client, "receiver is down lead"))
    assert lead["webhook_status"] == "FAILED" and "HTTP 500" in lead["webhook_attempts"][0]["error"]

    receiver["status"] = 200
    resp = client.post(f"/api/leads/{lead['lead_id']}/webhook/retry")
    assert resp.status_code == 200 and resp.json()["webhook_status"] == "DELIVERED"
    attempts = client.get(f"/api/leads/{lead['lead_id']}").json()["webhook_attempts"]
    assert [a["trigger"] for a in attempts] == ["auto", "manual_retry"]


def test_timeout_is_logged_not_raised(client, receiver):
    client.put("/api/settings", json={"webhook_url": HOOK})
    receiver["status"] = "timeout"
    lead = wait_webhook(client, ingest(client, "slow receiver lead"))
    assert lead["webhook_status"] == "FAILED" and "timed out" in lead["webhook_attempts"][0]["error"]


def test_retry_rejected_for_leads_that_are_not_sendable(client):
    client.put("/api/settings", json={"webhook_url": HOOK})
    lead_id = ingest(client, "support: my export is broken")
    assert client.post(f"/api/leads/{lead_id}/webhook/retry").status_code == 409


def test_send_test_message(client, receiver):
    assert client.post("/api/settings/webhook/test").status_code == 400  # nothing configured yet
    client.put("/api/settings", json={"webhook_url": HOOK})
    resp = client.post("/api/settings/webhook/test")
    assert resp.status_code == 200 and resp.json()["ok"] is True
    assert receiver["received"][-1][1]["event"] == "test"


def test_approving_a_reviewed_lead_fires_lead_approved(client, receiver):
    client.put("/api/settings", json={"webhook_url": HOOK})
    lead_id = ingest(client, "gmail sender wants pricing")
    assert client.get(f"/api/leads/{lead_id}").json()["status"] == "NEEDS_REVIEW"
    client.post(f"/api/leads/{lead_id}/approve")
    lead = wait_webhook(client, lead_id)
    assert lead["webhook_status"] == "DELIVERED"
    assert receiver["received"][-1][1]["event"] == "lead.approved"
    assert receiver["received"][-1][1]["status"] == "APPROVED"


def test_unquoted_json_value_gives_clear_error(client):
    resp = client.put("/api/settings", content='{"webhook_url": https://webhook.site/x}',
                      headers={"content-type": "application/json"})
    assert resp.status_code == 400
    assert resp.json() == {"error": "invalid_json", "message": "Request body is not valid JSON (problem at character 16)."}
