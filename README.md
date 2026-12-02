# Lead Intake & Triage Pipeline

**Live app:** https://lead-triage-p1wy.onrender.com (no login: the URL opens straight on the dashboard)

Messy inbound leads (emails, half-filled forms, DMs, call transcripts) come in through a web form, a CSV upload
or a public webhook. Each one goes through the same pipeline:

```
raw text ─► clean + dedupe ─► gibberish pre-filter ─► LLM extraction ─► grounding checks
        ─► live enrichment (DNS MX + website) ─► deterministic routing ─► Postgres ─► outbound webhook
```

Every step is written to a per-lead execution trace you can open from the dashboard.
The design trade-offs are in [DECISIONS.md](DECISIONS.md).

> The free Render instance sleeps when idle: the first request after a quiet period can take ~30 s.

## Try the webhook

```bash
curl -s -X POST https://lead-triage-p1wy.onrender.com/api/ingest \
  -H "Content-Type: application/json" \
  -d '{"source": "email", "raw_text": "Hi, I am Aarav from Northstar Robotics (northstar.ai). Need a custom workflow integration by next month, budget $12k. Reach me at aarav@northstar.ai"}'
```

Expected: `"status": "AUTO_QUALIFIED"` (northstar.ai has real MX records and a live website), with `201`
the first time this text is seen. Send it again and you get `200` with `"duplicate": true` and the same
`lead_id`, with no new LLM call.

The assignment's own example (`rohan@acmelogistics.io`) returns `NEEDS_REVIEW`. That's correct:
`acmelogistics.io` does not resolve, and the response says so in `enrichment_errors`.

Bad input is a `400` with a JSON error, never a 422 or 500:

```bash
curl -s -X POST https://lead-triage-p1wy.onrender.com/api/ingest -H "Content-Type: application/json" -d '{"raw_text": 123}'
# {"error":"validation_error","message":"raw_text must be a string, got int.","field":"raw_text"}
```

On Windows PowerShell, use `Invoke-RestMethod` (PowerShell's `curl` is a different command):

```powershell
Invoke-RestMethod -Method Post -Uri https://lead-triage-p1wy.onrender.com/api/ingest -ContentType "application/json" -Body '{"source": "dm", "raw_text": "hey do u build ai agents? need one for our clinic, reach me at doc.rahul99@gmail.com"}'
```

Bulk upload (columns `source`, `raw_text`, optional `external_id`; max 200 rows / 1 MB):

```bash
curl -s -F "file=@tests/fixtures/messy_leads.csv" https://lead-triage-p1wy.onrender.com/api/batches
curl -s https://lead-triage-p1wy.onrender.com/api/batches/<batch_id>   # per-row status + counts
```

## Routing rules (plain Python in `app/route.py`; the LLM never sets the status)

| Order | Condition | Status |
|---|---|---|
| 1 | Pre-filter: fewer than 3 letters, or under 15% letters (no LLM call made) | `REJECTED` |
| 2 | LLM call or output validation failed (after retries) | `NEEDS_REVIEW` |
| 3 | Intent `SPAM` | `REJECTED` |
| 4 | Intent `UNKNOWN` and no email, company or domain | `REJECTED` |
| 5 | Intent `SALES`/`PARTNERSHIP`, confidence ≥ 0.75, an email that is **not** a free provider, and (valid DNS for its domain **or** a live website) | `AUTO_QUALIFIED` |
| 6 | Everything else (support, low confidence, gmail/yahoo/..., no email, failed enrichment) | `NEEDS_REVIEW` |

`routing_reason` lists which checks passed and which failed. A reviewer can edit, approve (→ `APPROVED`,
fires the webhook) or reject leads in `NEEDS_REVIEW`.

## API

| Method & path | Purpose |
|---|---|
| `POST /api/ingest` | Ingest one lead `{"source", "raw_text", "external_id"?}` → `201` new / `200` duplicate |
| `POST /api/batches` | Upload a CSV (multipart field `file`) → `202` with `batch_id` |
| `GET /api/batches/{id}` | Batch progress: counts per row status + every row's status, lead and error |
| `GET /api/leads?status=&q=&limit=&offset=` | Dashboard list with per-status counts (`status`: `ALL` or a lead status) |
| `GET /api/leads/export.csv?status=&q=` | CSV of the same filtered view (formula-injection safe) |
| `GET /api/leads/{id}` | Full lead: raw text, extraction, enrichment, routing, **trace**, webhook attempts |
| `PATCH /api/leads/{id}` | Reviewer edits (only in `NEEDS_REVIEW`, else `409`) |
| `POST /api/leads/{id}/approve`, `/reject` | Review decision (only from `NEEDS_REVIEW`, else `409`) |
| `POST /api/leads/{id}/webhook/retry` | Re-send the outbound webhook now |
| `GET/PUT /api/settings` | Outbound webhook URL (returned masked) |
| `POST /api/settings/webhook/test` | Send a test event |
| `GET /healthz` | Liveness (no DB call, for the uptime pinger) |

Outbound webhook body: the ingest response shape plus `event` (`lead.auto_qualified` / `lead.approved`),
`timestamp`, and a one-line `text`/`content` summary for Slack/Discord. Headers: `X-Lead-Id`,
`Idempotency-Key: <lead_id>:<event>`.

## Configuration (environment variables)

| Variable | Default | Notes |
|---|---|---|
| `DATABASE_URL` | `sqlite+aiosqlite:///./local.db` | Production: Neon Postgres URL (`postgresql://...?sslmode=require` is converted for asyncpg) |
| `LLM_BASE_URL` | `https://api.groq.com/openai/v1` | Any OpenAI-compatible endpoint |
| `LLM_API_KEY` | — | Secret, set only in the host's dashboard |
| `LLM_MODEL` | — | Production: `openai/gpt-oss-120b` |
| `LLM_REASONING_EFFORT` | empty | `low` for gpt-oss |
| `LLM_FALLBACK_MODEL` | empty | Second model (own quota) used on rate limits / outages |
| `LLM_RPM`, `LLM_TPM` | `25`, `7000` | Shared limiter, just under Groq's free tier (30 RPM / 8k TPM) |
| `BATCH_CONCURRENCY` | `3` | CSV rows in flight at once |

## Run locally

```bash
python3.12 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
cp .env.example .env              # add LLM_API_KEY and LLM_MODEL; SQLite is used by default
.venv/bin/uvicorn app.main:app --reload
```

```bash
.venv/bin/pytest                                              # 200+ unit/API tests, LLM and network mocked
./scripts/smoke_test.sh https://lead-triage-p1wy.onrender.com  # 31 end-to-end checks against a live deploy
```

The smoke test covers malformed and oversized bodies, duplicates, prompt injection, `localhost` /
`169.254.169.254` / dead domains, Hindi + emoji text, spam, gibberish, a CSV with broken rows,
the review state machine, filters, export and the webhook-URL SSRF guard.

## Layout

```
app/
  main.py      app, error handlers (400 not 422), security headers, startup (tables, worker, resume)
  api.py       HTTP routes and input validation
  pipeline.py  process_lead(): the one code path for form, CSV and webhook
  extract.py   LLM call, retries, fallback model, JSON validation, grounding
  enrich.py    DNS MX lookup, SSRF-safe website fetch, per-domain cache
  route.py     pure routing rules + gibberish pre-filter
  batch.py     CSV parsing, batch rows, bounded background worker
  webhook.py   outbound delivery, attempt log, retry, settings
  review.py    edit / approve / reject
  ratelimit.py shared token-bucket limiter (requests + tokens per minute)
  db.py, models.py, domains.py, config.py
static/        dashboard (plain HTML/CSS/JS, no build step)
tests/         pytest suite + fixtures/messy_leads.csv
scripts/       smoke_test.sh
```
