import time

import pytest
from fastapi.testclient import TestClient

from app import pipeline, review
from app.extract import ExtractionResult
from app.main import app
from app.models import Enrichment, Extracted


@pytest.fixture
def client(monkeypatch):
    enrich_calls = []

    async def fake_extract(text):
        email = "doc.rahul99@gmail.com" if "clinic" in text else "neha@freightpulse.com"
        return ExtractionResult(Extracted(email=email, intent="SALES", summary="s",
                                          confidence_score=0.9).with_missing_fields(), True, [])

    async def fake_enrich(extracted):
        enrich_calls.append(extracted.email)
        free = bool(extracted.email) and extracted.email.endswith("@gmail.com")
        return Enrichment(domain_valid=True, is_free_email=free, website_live=not free), []

    monkeypatch.setattr(pipeline, "extract", fake_extract)
    monkeypatch.setattr(pipeline, "enrich", fake_enrich)
    monkeypatch.setattr(review, "enrich", fake_enrich)
    with TestClient(app) as c:
        c.enrich_calls = enrich_calls
        yield c


_n = iter(range(10_000))


def make_lead(client, kind="clinic"):
    """kind='clinic' -> NEEDS_REVIEW (gmail), anything else -> AUTO_QUALIFIED."""
    text = f"{kind} lead number {next(_n)} {time.time()}"
    resp = client.post("/api/ingest", json={"source": "email", "raw_text": text}).json()
    return resp["lead_id"], resp["status"]


def test_edit_reenriches_and_recomputes_missing_fields(client):
    lead_id, status = make_lead(client)
    assert status == "NEEDS_REVIEW"
    resp = client.patch(f"/api/leads/{lead_id}", json={"email": "Rahul@CityClinic.in", "company_name": "City Clinic"})
    assert resp.status_code == 200
    lead = resp.json()
    assert lead["extracted"]["email"] == "rahul@cityclinic.in"
    assert "company_name" not in lead["extracted"]["missing_fields"]
    assert client.enrich_calls[-1] == "rahul@cityclinic.in"
    assert lead["status"] == "NEEDS_REVIEW"  # edits never change the status by themselves
    steps = [e["detail"] for e in lead["trace"] if e["step"] == "review_edit"]
    assert "'doc.rahul99@gmail.com' -> 'rahul@cityclinic.in'" in steps[0]
    assert "would" not in steps[0] and "routing re-check" in steps[-1]


def test_edit_can_clear_a_field(client):
    lead_id, _ = make_lead(client)
    lead = client.patch(f"/api/leads/{lead_id}", json={"email": None}).json()
    assert lead["extracted"]["email"] is None and "email" in lead["extracted"]["missing_fields"]


@pytest.mark.parametrize("body", [
    {"email": "not-an-email"}, {"company_domain": "localhost"}, {"intent": "BUY"},
    {"status": "APPROVED"}, {"summary": "x" * 501}, [],
])
def test_invalid_edits_are_400(client, body):
    lead_id, _ = make_lead(client)
    assert client.patch(f"/api/leads/{lead_id}", json=body).status_code == 400


def test_approve_then_second_click_conflicts(client):
    lead_id, _ = make_lead(client)
    first = client.post(f"/api/leads/{lead_id}/approve")
    assert first.status_code == 200 and first.json()["status"] == "APPROVED"
    assert first.json()["trace"][-1]["detail"].startswith("reviewer approved")
    assert client.post(f"/api/leads/{lead_id}/approve").status_code == 409
    assert client.post(f"/api/leads/{lead_id}/reject").status_code == 409
    assert client.patch(f"/api/leads/{lead_id}", json={"budget": "$1k"}).status_code == 409


def test_reject(client):
    lead_id, _ = make_lead(client)
    assert client.post(f"/api/leads/{lead_id}/reject").json()["status"] == "REJECTED"


def test_auto_qualified_leads_cannot_be_reviewed(client):
    lead_id, status = make_lead(client, kind="business")
    assert status == "AUTO_QUALIFIED"
    assert client.post(f"/api/leads/{lead_id}/approve").status_code == 409
    assert client.patch(f"/api/leads/{lead_id}", json={"budget": "$1k"}).status_code == 409


def test_unknown_lead_is_404(client):
    assert client.post("/api/leads/nope/approve").status_code == 404
    assert client.patch("/api/leads/nope", json={"budget": "1"}).status_code == 404


def test_validation_message_is_clean(client):
    lead_id, _ = make_lead(client)
    body = client.patch(f"/api/leads/{lead_id}", json={"email": "nope"}).json()
    assert body == {"error": "validation_error", "message": "not a valid email address", "field": "email"}
