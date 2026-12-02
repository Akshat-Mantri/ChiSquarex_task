import asyncio
import codecs
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import pipeline
from app.batch import MAX_ROWS, CsvError, parse_csv
from app.extract import ExtractionResult
from app.main import app
from app.models import Enrichment, Extracted

FIXTURE = Path(__file__).parent / "fixtures" / "messy_leads.csv"


# --- parse_csv ------------------------------------------------------------------

def test_bom_and_messy_headers_normalised():
    rows, notes = parse_csv(codecs.BOM_UTF8 + b" Source ,RAW TEXT,External-ID\nemail,hello there,42\n")
    assert rows[0].source == "email" and rows[0].raw_text == "hello there" and rows[0].external_id == "42"
    assert notes == []


@pytest.mark.parametrize("data", [b"name,text\nbob,hi\n", b"source\nemail\n", b"raw_text\nhi\n"])
def test_missing_required_headers_lists_expected_and_found(data):
    with pytest.raises(CsvError) as exc:
        parse_csv(data)
    assert "expected" in exc.value.extra and "found" in exc.value.extra


@pytest.mark.parametrize(("data", "message"), [
    (b"", "empty"), (b"   \n\n", "empty"), (b"\n\n,,\n", "no header"),
    (b"source,raw_text\n", "no data rows"), (b"source,raw_text\n\n\n", "no data rows"),
    (b"source,raw_text,raw_text\nemail,a,b\n", "Duplicate column"),
])
def test_unusable_files(data, message):
    with pytest.raises(CsvError, match=message):
        parse_csv(data)


def test_row_limit():
    data = b"source,raw_text\n" + b"email,lead text\n" * (MAX_ROWS + 1)
    with pytest.raises(CsvError, match="Too many rows"):
        parse_csv(data)


def test_quoted_newlines_commas_and_quotes():
    rows, _ = parse_csv(b'source,raw_text\ntranscript,"line one, with comma\nline ""two"""\n')
    assert rows[0].raw_text == 'line one, with comma\nline "two"'


def test_extra_columns_ignored_with_note():
    rows, notes = parse_csv(b"source,raw_text,notes,\nemail,hi team,internal,\n")
    assert rows[0].error is None and "ignored extra column" in notes[0]


def test_row_level_problems_are_isolated():
    rows, _ = parse_csv(b"source,raw_text\nemail,good lead\nemail,\ndm,a,b,c\nemail\nfax,another good lead\n")
    errors = {r.row_number: r.error for r in rows}
    assert errors[2] is None and errors[6] is None
    assert "empty" in errors[3] and "cells" in errors[4] and "empty" in errors[5]
    assert rows[-1].source == "unknown" and "not recognised" in rows[-1].warnings[0]


def test_too_long_row_fails_alone():
    rows, _ = parse_csv(b"source,raw_text\nemail," + b"a" * 10_001 + b"\nemail,short one\n")
    assert "max 10000" in rows[0].error and rows[1].error is None


def test_latin1_and_utf16_decoding():
    rows, notes = parse_csv("source,raw_text\nemail,Café Olé\n".encode("latin-1"))
    assert rows[0].raw_text == "Café Olé" and "Latin-1" in notes[0]
    rows, _ = parse_csv("source,raw_text\nemail,नमस्ते team\n".encode("utf-16"))
    assert rows[0].raw_text == "नमस्ते team"


def test_nul_bytes_do_not_break_parsing():
    rows, _ = parse_csv(b"source,raw_text\nemail,hel\x00lo there\n")
    assert rows[0].raw_text == "hello there"


def test_fixture_parses_into_expected_rows():
    rows, _ = parse_csv(FIXTURE.read_bytes())
    assert len(rows) == 30  # 31 non-blank records minus nothing: blank line skipped
    assert sum(r.error is not None for r in rows) == 4


# --- end to end through the API and the background worker -------------------------

@pytest.fixture
def client(monkeypatch):
    async def fake_extract(text):
        await asyncio.sleep(0.01)
        if "billing bug" in text:
            raise RuntimeError("simulated crash in one row")
        return ExtractionResult(Extracted(intent="SALES", summary="s", confidence_score=0.9).with_missing_fields(),
                                True, [])

    async def fake_enrich(extracted):
        return Enrichment(), []

    monkeypatch.setattr(pipeline, "extract", fake_extract)
    monkeypatch.setattr(pipeline, "enrich", fake_enrich)
    with TestClient(app) as c:
        yield c


def wait_for(client, batch_id, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = client.get(f"/api/batches/{batch_id}").json()
        if status["finished"]:
            return status
        time.sleep(0.05)
    raise AssertionError("batch did not finish")


def test_messy_fixture_end_to_end(client):
    resp = client.post("/api/batches", files={"file": ("messy.csv", FIXTURE.read_bytes(), "text/csv")})
    assert resp.status_code == 202
    status = wait_for(client, resp.json()["batch_id"])

    by_row = {r["row_number"]: r for r in status["rows"]}
    assert status["counts"]["FAILED"] == 5  # 4 malformed rows + 1 row whose processing crashed
    assert by_row[6]["status"] == "FAILED" and "RuntimeError" in by_row[6]["error"]
    # In-file duplicates (same text, same external_id) point at the original's lead.
    for dup, original in [(12, 2), (13, 2), (30, 4)]:
        assert by_row[dup]["status"] == "DUPLICATE" and by_row[dup]["duplicate_of_row"] == original
        assert by_row[dup]["lead_id"] == by_row[original]["lead_id"]
    assert all(r["lead_id"] for r in status["rows"] if r["status"] == "DONE")
    assert by_row[15]["lead_status"] == "REJECTED"  # gibberish pre-filter


def test_reuploading_same_file_marks_everything_duplicate(client):
    data = b"source,raw_text\nemail,reupload lead A\nform,reupload lead B\n"
    wait_for(client, client.post("/api/batches", files={"file": ("a.csv", data)}).json()["batch_id"])
    again = wait_for(client, client.post("/api/batches", files={"file": ("a.csv", data)}).json()["batch_id"])
    assert again["counts"]["DUPLICATE"] == 2


def test_upload_errors(client):
    assert client.post("/api/batches", json={"a": 1}).status_code == 400
    bad = client.post("/api/batches", files={"file": ("x.csv", b"name,text\nbob,hi\n")})
    assert bad.status_code == 400 and bad.json()["found"] == ["name", "text"]
    big = client.post("/api/batches", files={"file": ("x.csv", b"source,raw_text\n" + b"a" * 1_100_000)})
    assert big.status_code == 413
    assert client.get("/api/batches/does-not-exist").status_code == 404
