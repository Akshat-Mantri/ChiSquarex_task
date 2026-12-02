import json

import pytest
from fastapi.testclient import TestClient

from app import pipeline
from app.extract import ExtractionResult
from app.main import app
from app.models import Enrichment, Extracted

REQUIRED_KEYS = {"lead_id", "status", "extracted", "enrichment", "routing_reason"}
EXTRACTED_KEYS = {"contact_name", "email", "company_name", "company_domain", "intent", "urgency",
                  "budget", "summary", "confidence_score", "missing_fields"}
ENRICHMENT_KEYS = {"domain_valid", "is_free_email", "website_live", "website_status_code",
                   "website_title", "enrichment_errors"}


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture
def calls(monkeypatch):
    """Mock the LLM and enrichment (the app itself always does real lookups)."""
    seen = {"extract": 0, "enrich": 0}

    async def fake_extract(text):
        seen["extract"] += 1
        email = "neha@freightpulse.com" if "neha@" in text else None
        return ExtractionResult(Extracted(
            email=email, company_domain="freightpulse.com" if email else None, intent="SALES",
            urgency="HIGH", summary="wants a call", confidence_score=0.9,
        ).with_missing_fields(), True, [])

    async def fake_enrich(extracted):
        seen["enrich"] += 1
        return Enrichment(domain_valid=True, website_live=True, website_status_code=200), []

    monkeypatch.setattr(pipeline, "extract", fake_extract)
    monkeypatch.setattr(pipeline, "enrich", fake_enrich)
    return seen


def post(client, body):
    data = body if isinstance(body, (str, bytes)) else json.dumps(body)
    return client.post("/api/ingest", content=data, headers={"content-type": "application/json"})


@pytest.mark.parametrize("body", [
    "", "   ", "{bad json", "[]", '"just a string"', "42", "null",
    {}, {"source": "email"}, {"raw_text": None}, {"raw_text": 123}, {"raw_text": ["a"]},
    {"raw_text": {"x": 1}}, {"raw_text": True}, {"raw_text": ""}, {"raw_text": "   \n\t "},
    {"raw_text": "x" * 10_001},
    "[" * 60_000,  # deep nesting: RecursionError inside json.loads
], ids=lambda b: (b if isinstance(b, str) else json.dumps(b))[:30])
def test_bad_input_is_400_with_json_error(client, calls, body):
    resp = post(client, body)
    assert resp.status_code == 400
    assert {"error", "message"} <= resp.json().keys()
    assert calls["extract"] == 0


def test_missing_raw_text_names_the_field(client, calls):
    resp = post(client, {"source": "email"})
    assert resp.json()["field"] == "raw_text"


def test_oversized_body_is_413(client, calls):
    resp = post(client, {"raw_text": "a" * 140_000})
    assert resp.status_code == 413


def test_max_length_escaped_emoji_is_accepted(client, calls):
    body = json.dumps({"raw_text": "😀" * 10_000})  # ensure_ascii: 12 bytes per emoji, ~120 KB
    assert post(client, body).status_code == 201


def test_valid_lead_returns_201_with_required_shape(client, calls):
    resp = post(client, {"source": "email", "raw_text": "Hi, need a call this week. - Neha, neha@freightpulse.com"})
    assert resp.status_code == 201
    body = resp.json()
    assert REQUIRED_KEYS <= body.keys()
    assert set(body["extracted"]) == EXTRACTED_KEYS
    assert set(body["enrichment"]) == ENRICHMENT_KEYS
    assert body["status"] == "AUTO_QUALIFIED"
    assert body["routing_reason"].startswith("Auto-qualified")


def test_unknown_source_is_coerced_not_rejected(client, calls):
    resp = post(client, {"source": 7, "raw_text": "partnership idea for your team, unique text 1"})
    assert resp.status_code == 201


def test_works_without_content_type_header(client, calls):
    resp = client.post("/api/ingest", content=json.dumps({"raw_text": "plain curl lead, unique text 2"}))
    assert resp.status_code == 201


def test_gibberish_rejected_without_llm_call(client, calls):
    resp = post(client, {"raw_text": "!!!! ???? 1234"})
    assert resp.status_code == 201 and resp.json()["status"] == "REJECTED"
    assert calls["extract"] == 0


def test_nul_bytes_and_lone_surrogates_are_stored_safely(client, calls):
    resp = post(client, '{"raw_text": "we need pricing\\u0000 for 5 seats \\ud800 unique text 3"}')
    assert resp.status_code == 201


def test_unicode_and_emoji(client, calls):
    resp = post(client, {"raw_text": "नमस्ते 🙏 we need an AI agent for our clinic, unique text 4"})
    assert resp.status_code == 201


# --- dedupe -------------------------------------------------------------------

def test_same_text_twice_returns_original_without_llm_call(client, calls):
    body = {"source": "email", "raw_text": "Dedupe me please: need a quote. neha@freightpulse.com"}
    first, second = post(client, body), post(client, body)
    assert (first.status_code, second.status_code) == (201, 200)
    assert second.json()["lead_id"] == first.json()["lead_id"]
    assert second.json()["duplicate"] is True and first.json()["duplicate"] is False
    assert calls["extract"] == 1


def test_case_and_whitespace_variants_are_duplicates(client, calls):
    first = post(client, {"raw_text": "Need   a QUOTE for\n10 seats"})
    second = post(client, {"raw_text": "  need a quote for 10 SEATS "})
    assert second.status_code == 200 and second.json()["lead_id"] == first.json()["lead_id"]


def test_same_external_id_is_duplicate(client, calls):
    first = post(client, {"raw_text": "first version of a lead", "external_id": "crm-42"})
    second = post(client, {"raw_text": "edited version of the lead", "external_id": "crm-42"})
    assert second.status_code == 200 and second.json()["lead_id"] == first.json()["lead_id"]


def test_concurrent_duplicate_race_handled(client, calls, monkeypatch):
    body = {"raw_text": "race condition lead, unique text 5"}
    original = post(client, body).json()

    real_find = pipeline.find_duplicate
    state = {"first": True}

    async def miss_once(session, digest, external_id):
        if state["first"]:  # simulate the pre-check running before the other insert committed
            state["first"] = False
            return None
        return await real_find(session, digest, external_id)

    monkeypatch.setattr(pipeline, "find_duplicate", miss_once)
    resp = post(client, body)
    assert resp.status_code == 200 and resp.json()["lead_id"] == original["lead_id"]


def test_lead_detail_has_full_trace(client, calls):
    lead_id = post(client, {"source": "dm", "raw_text": "trace me please, need pricing. neha@freightpulse.com"}).json()["lead_id"]
    detail = client.get(f"/api/leads/{lead_id}").json()
    assert detail["raw_text"].startswith("trace me")
    assert [e["step"] for e in detail["trace"]][:2] == ["received", "prefilter"]
    # The background webhook task may append its own event after "route", so look it up by step.
    route_event = next(e for e in detail["trace"] if e["step"] == "route")
    assert route_event["duration_ms"] is not None
    assert "webhook_status" in detail and detail["webhook_attempts"] == [] and detail["created_at"]
    assert client.get("/api/leads/nope").status_code == 404
