"""Bulk CSV intake: parsing/validation and batch creation."""

import asyncio
import codecs
import csv
import io
import logging
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select, update

from app.db import Batch, BatchRow, Lead, SessionLocal
from app.models import MAX_TEXT_CHARS, SOURCES, source_warning
from app.pipeline import clean_text, content_hash, process_lead

log = logging.getLogger(__name__)

MAX_FILE_BYTES = 1_000_000
MAX_ROWS = 200
ROW_TIMEOUT_S = 180  # safety net; LLM + enrichment have their own, shorter timeouts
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
            row.warnings.append(source_warning(source or None))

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


async def process_row(row_id: int) -> None:
    """Run one CSV row through the shared pipeline. A failure only affects this row."""
    async with SessionLocal() as session:
        row = await session.get(BatchRow, row_id)
        if row is None or row.status != "PENDING":
            return
        row.status = "PROCESSING"
        await session.commit()

    lead_id, error = None, None
    try:
        async with asyncio.timeout(ROW_TIMEOUT_S):
            lead, duplicate = await process_lead(
                raw_text=row.raw_text, source=row.source, channel="csv", external_id=row.external_id,
                warnings=tuple(row.warnings), origin=f"batch {row.batch_id} row {row.row_number}",
            )
        status, lead_id = ("DUPLICATE" if duplicate else "DONE"), lead.id
    except TimeoutError:
        status, error = "FAILED", f"processing timed out after {ROW_TIMEOUT_S}s"
    except Exception as e:
        log.exception("batch row %s failed", row_id)
        status, error = "FAILED", f"processing error ({type(e).__name__})"

    async with SessionLocal() as session:
        await session.execute(update(BatchRow).where(BatchRow.id == row_id)
                              .values(status=status, lead_id=lead_id, error=error))
        if lead_id:  # rows marked as in-file duplicates of this one point at the same lead
            await session.execute(update(BatchRow).where(
                BatchRow.batch_id == row.batch_id, BatchRow.duplicate_of_row == row.row_number,
            ).values(lead_id=lead_id))
        await session.commit()


class BatchWorker:
    """A fixed pool of N tasks consuming row ids from a queue: at most N rows in flight, ever."""

    def __init__(self) -> None:
        self.queue: asyncio.Queue[int] = asyncio.Queue()
        self._tasks: list[asyncio.Task[None]] = []

    def start(self, concurrency: int) -> None:
        # A fresh queue per start: a Queue is bound to the event loop that first uses it.
        # Nothing is lost: rows still PENDING in the DB are re-queued by requeue_unfinished().
        self.queue = asyncio.Queue()
        self._tasks = [asyncio.create_task(self._run()) for _ in range(max(concurrency, 1))]

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []

    def enqueue(self, row_ids: Iterable[int]) -> None:
        for row_id in row_ids:
            self.queue.put_nowait(row_id)

    async def _run(self) -> None:
        while True:
            row_id = await self.queue.get()
            try:
                await process_row(row_id)
            except Exception:  # e.g. DB briefly unreachable; never let the worker die
                log.exception("worker failed on batch row %s", row_id)
            finally:
                self.queue.task_done()


worker = BatchWorker()


async def requeue_unfinished() -> int:
    """After a restart, pick up rows that were queued or mid-flight when the process died."""
    async with SessionLocal() as session:
        await session.execute(update(BatchRow).where(BatchRow.status == "PROCESSING").values(status="PENDING"))
        ids = (await session.execute(
            select(BatchRow.id).where(BatchRow.status == "PENDING").order_by(BatchRow.id)
        )).scalars().all()
        await session.commit()
    worker.enqueue(ids)
    return len(ids)


ROW_STATUSES = ("PENDING", "PROCESSING", "DONE", "DUPLICATE", "FAILED")


async def batch_status(batch_id: str) -> dict[str, Any] | None:
    async with SessionLocal() as session:
        batch = await session.get(Batch, batch_id)
        if batch is None:
            return None
        rows = (await session.execute(
            select(BatchRow, Lead.status).outerjoin(Lead, Lead.id == BatchRow.lead_id)
            .where(BatchRow.batch_id == batch_id).order_by(BatchRow.row_number)
        )).all()

    counts = {s: 0 for s in ROW_STATUSES}
    for row, _ in rows:
        counts[row.status] += 1
    return {
        "batch_id": batch.id,
        "filename": batch.filename,
        "created_at": batch.created_at.isoformat(),
        "total_rows": batch.total_rows,
        "notes": batch.notes,
        "counts": counts,
        "finished": counts["PENDING"] + counts["PROCESSING"] == 0,
        "rows": [
            {
                "row_number": row.row_number,
                "status": row.status,
                "lead_id": row.lead_id,
                "lead_status": lead_status,
                "source": row.source,
                "external_id": row.external_id,
                "error": row.error,
                "warnings": row.warnings,
                "duplicate_of_row": row.duplicate_of_row,
                "preview": row.raw_text[:100],
            }
            for row, lead_status in rows
        ],
    }
