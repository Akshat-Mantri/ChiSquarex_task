"""Bulk CSV intake: parsing/validation and batch creation."""

import codecs
import csv
import io
from dataclasses import dataclass, field

from app.db import Batch, BatchRow, SessionLocal
from app.models import MAX_TEXT_CHARS, SOURCES
from app.pipeline import clean_text, content_hash

MAX_FILE_BYTES = 1_000_000
MAX_ROWS = 200
REQUIRED_HEADERS = ("source", "raw_text")
OPTIONAL_HEADERS = ("external_id",)

csv.field_size_limit(MAX_FILE_BYTES + 1)  # the default (128 KB) could raise mid-file


class CsvError(Exception):
    """The file as a whole is unusable (bad headers, too many rows...). Rendered as a 400."""

    def __init__(self, message: str, **extra: object):
        super().__init__(message)
        self.extra = extra


@dataclass
class ParsedRow:
    row_number: int
    source: str
    raw_text: str
    external_id: str | None
    error: str | None = None
    warnings: list[str] = field(default_factory=list)


def decode(data: bytes) -> tuple[str, str | None]:
    """Return (text, warning). Handles UTF-8 with/without BOM, UTF-16 (Excel), else Latin-1."""
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return data.decode("utf-16"), None
    try:
        return data.decode("utf-8-sig"), None
    except UnicodeDecodeError:
        return data.decode("latin-1"), "file is not valid UTF-8; decoded as Latin-1"


def normalize_header(name: str) -> str:
    return name.replace("﻿", "").strip().lower().replace(" ", "_").replace("-", "_")


def parse_csv(data: bytes) -> tuple[list[ParsedRow], list[str]]:
    """Validate the file and return (rows, file-level notes). Row problems are kept per row."""
    if not data.strip():
        raise CsvError("The file is empty.")
    text, warning = decode(data)
    notes = [warning] if warning else []

    records = list(csv.reader(io.StringIO(text.replace("\x00", ""), newline="")))
    header_at = next((i for i, rec in enumerate(records) if any(c.strip() for c in rec)), None)
    if header_at is None:
        raise CsvError("The file has no header row.")

    headers = [normalize_header(h) for h in records[header_at]]
    missing = [h for h in REQUIRED_HEADERS if h not in headers]
    if missing:
        raise CsvError(
            f"Missing required column(s): {', '.join(missing)}.",
            expected=[*REQUIRED_HEADERS, *(f"{h} (optional)" for h in OPTIONAL_HEADERS)],
            found=headers,
        )
    duplicated = sorted({h for h in headers if h and headers.count(h) > 1})
    if duplicated:
        raise CsvError(f"Duplicate column(s): {', '.join(duplicated)}.", found=headers)
    ignored = [h for h in headers if h not in (*REQUIRED_HEADERS, *OPTIONAL_HEADERS)]
    if ignored:
        notes.append(f"ignored extra column(s): {', '.join(h or '(blank)' for h in ignored)}")

    col = {h: headers.index(h) for h in (*REQUIRED_HEADERS, *OPTIONAL_HEADERS) if h in headers}
    rows: list[ParsedRow] = []
    for index in range(header_at + 1, len(records)):
        cells = records[index]
        if not any(c.strip() for c in cells):
            continue  # blank line
        if len(rows) == MAX_ROWS:
            raise CsvError(f"Too many rows: the limit is {MAX_ROWS} per file.")

        def cell(name: str) -> str:
            i = col.get(name)
            return cells[i].strip() if i is not None and i < len(cells) else ""

        row = ParsedRow(row_number=index + 1, source="unknown", raw_text=clean_text(cell("raw_text")),
                        external_id=cell("external_id")[:200] or None)
        source = cell("source").lower()
        if source in SOURCES:
            row.source = source
        else:
            row.warnings.append(f"source {source[:40]!r} not recognised; stored as 'unknown'")

        if len(cells) > len(headers):
            row.error = f"row has {len(cells)} cells but the header has {len(headers)} (unquoted comma?)"
        elif not row.raw_text:
            row.error = "raw_text is empty"
        elif len(row.raw_text) > MAX_TEXT_CHARS:
            row.error = f"raw_text is {len(row.raw_text)} characters (max {MAX_TEXT_CHARS})"
        rows.append(row)

    if not rows:
        raise CsvError("The file has a header but no data rows.")
    return rows, notes


async def create_batch(filename: str, rows: list[ParsedRow], notes: list[str]) -> tuple[Batch, list[int]]:
    """Persist the batch and all rows. Returns (batch, ids of rows that still need processing)."""
    seen_text: dict[str, int] = {}
    seen_external: dict[str, int] = {}
    batch = Batch(filename=filename, total_rows=len(rows), notes=notes)
    db_rows = []
    for r in rows:
        db_row = BatchRow(row_number=r.row_number, source=r.source, raw_text=r.raw_text,
                          external_id=r.external_id, warnings=r.warnings, status="PENDING", error=r.error)
        if r.error:
            db_row.status = "FAILED"
        else:
            digest = content_hash(r.raw_text)
            first = seen_text.get(digest) or (seen_external.get(r.external_id) if r.external_id else None)
            if first:
                db_row.status, db_row.duplicate_of_row = "DUPLICATE", first
            else:
                seen_text[digest] = r.row_number
                if r.external_id:
                    seen_external[r.external_id] = r.row_number
        db_rows.append(db_row)

    async with SessionLocal() as session:
        session.add(batch)
        await session.flush()  # assigns batch.id
        for db_row in db_rows:
            db_row.batch_id = batch.id
        session.add_all(db_rows)
        await session.commit()
    return batch, [r.id for r in db_rows if r.status == "PENDING"]
