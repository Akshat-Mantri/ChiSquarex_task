import csv
import io
import uuid

import pytest
from fastapi.testclient import TestClient

from app import pipeline
from app.api import csv_safe
from app.extract import ExtractionResult
from app.main import app
from app.models import Enrichment, Extracted


@pytest.fixture
def client(monkeypatch):
    async def fake_extract(text):
        intent = "SPAM" if "spam" in text else "SALES"
        return ExtractionResult(Extracted(email="neha@freightpulse.com", intent=intent, summary=text[:50],
                                          confidence_score=0.9).with_missing_fields(), True, [])

    async def fake_enrich(extracted):
        return Enrichment(domain_valid=True), []

    monkeypatch.setattr(pipeline, "extract", fake_extract)
    monkeypatch.setattr(pipeline, "enrich", fake_enrich)
    with TestClient(app) as c:
        yield c


def ingest(client, text):
    return client.post("/api/ingest", json={"source": "dm", "raw_text": text}).json()


def test_filter_search_and_counts(client):
    tag = uuid.uuid4().hex[:8]
    ingest(client, f"{tag} real lead wants pricing")
    ingest(client, f"{tag} spam buy followers")
    resp = client.get("/api/leads", params={"q": tag}).json()
    assert resp["total"] == 2 and resp["counts"]["ALL"] == 2
    assert resp["counts"]["AUTO_QUALIFIED"] == 1 and resp["counts"]["REJECTED"] == 1
    rejected = client.get("/api/leads", params={"q": tag, "status": "rejected"}).json()
    assert [i["intent"] for i in rejected["items"]] == ["SPAM"]
    assert rejected["counts"]["ALL"] == 2  # tab counts ignore the status filter


def test_search_treats_wildcards_literally(client):
    assert client.get("/api/leads", params={"q": "%_%"}).json()["total"] == 0


def test_pagination(client):
    tag = uuid.uuid4().hex[:8]
    for i in range(3):
        ingest(client, f"{tag} paged lead {i}")
    page = client.get("/api/leads", params={"q": tag, "limit": 2, "offset": 2}).json()
    assert page["total"] == 3 and len(page["items"]) == 1


@pytest.mark.parametrize("params", [{"status": "WON"}, {"limit": 0}, {"limit": 500}, {"offset": -1},
                                    {"limit": "ten"}, {"q": "x" * 201}])
def test_bad_query_params_are_400(client, params):
    assert client.get("/api/leads", params=params).status_code == 400


def test_export_matches_filtered_view_and_blocks_formulas(client):
    tag = uuid.uuid4().hex[:8]
    ingest(client, f"=HYPERLINK(\"http://evil\") {tag} lead")
    ingest(client, f"{tag} spam spam")
    resp = client.get("/api/leads/export.csv", params={"q": tag, "status": "AUTO_QUALIFIED"})
    assert resp.status_code == 200 and resp.headers["content-type"].startswith("text/csv")
    assert "attachment" in resp.headers["content-disposition"]
    rows = list(csv.DictReader(io.StringIO(resp.text.lstrip("﻿"))))
    assert len(rows) == 1 and rows[0]["status"] == "AUTO_QUALIFIED"
    assert rows[0]["raw_text"].startswith("'=HYPERLINK")
    assert rows[0]["summary"].startswith("'=")


@pytest.mark.parametrize(("value", "expected"), [
    ("=1+1", "'=1+1"), ("+cmd", "'+cmd"), ("-2", "'-2"), ("@SUM(A1)", "'@SUM(A1)"), ("\tx", "'\tx"),
    ("hello", "hello"), (None, ""), (["a", "b"], "a; b"), (0.9, "0.9"),
])
def test_csv_safe(value, expected):
    assert csv_safe(value) == expected
