# Lead Intake & Triage Pipeline

Live app: https://lead-triage-p1wy.onrender.com (no login)

Messy inbound leads (free text from email, forms, DMs, call transcripts) go through one pipeline:
LLM extraction (validated with Pydantic) → live DNS/MX + website enrichment → deterministic routing
(`AUTO_QUALIFIED`, `NEEDS_REVIEW`, `REJECTED`) → Postgres, with a full audit trace per lead.

## Try the webhook

```bash
curl -s -X POST https://lead-triage-p1wy.onrender.com/api/ingest \
  -H "Content-Type: application/json" \
  -d '{"source": "email", "raw_text": "Hey team, I am Rohan from Acme Logistics (rohan@acmelogistics.io). Looking to automate our invoice processing ASAP. Budget around $8k, need something live next month."}'
```

Returns `201` with the structured lead, or `200` with `"duplicate": true` if the same text was already
ingested. Missing, empty or non-string `raw_text`, or malformed JSON, returns `400` with a JSON error.

The free Render instance sleeps when idle, so the first request after a quiet period can take ~30 s.

## Run locally

```bash
python3.12 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
cp .env.example .env   # fill in LLM_API_KEY / LLM_MODEL; SQLite is used by default
.venv/bin/uvicorn app.main:app --reload
.venv/bin/pytest
```
