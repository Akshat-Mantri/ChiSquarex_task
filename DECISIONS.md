# Decisions

**Architecture.** One FastAPI service on Render (API plus a no-build dashboard). The database is Postgres on Neon, because Render's free disk is wiped on deploy. The form, the CSV worker and the webhook share one `process_lead()`: dedupe → gibberish filter → Groq extraction → grounding → live MX/website check → routing in plain Python → save → background webhook. Each step is written to the lead's trace. No DB connection is held during slow LLM or HTTP calls.

**1. Batch concurrency and rate limits.** The binding limit is Groq's *token* quota (8k/min, 200k/day for gpt-oss-120b), not requests. Rows are saved as `PENDING` first, so a restart resumes them, and 3 workers pull them from a queue. Every LLM call shares one limiter (25 requests/min, 7k tokens/min), calibrated to the ~700 tokens per call I measured. A 429, 5xx or timeout is retried with backoff and jitter, honouring `Retry-After`. A wait over 20 s switches to a fallback model with its own quota, and otherwise the lead goes to `NEEDS_REVIEW`. Domains are cached for 5 minutes. A bad row is `FAILED` with its reason while the rest continue, and the UI polls per-row status. Trade-off: a form lead may queue behind 3 batch calls.

**2. Deduplication.** `sha256` of the normalised text (case, whitespace, NFKC) under a unique constraint, checked before any LLM spend. A repeat from any channel returns the original lead (`200`, `duplicate: true`) and logs it in that lead's trace; a repeated `external_id` counts too. If two requests race, the loser's insert hits `IntegrityError` and returns the winner (one wasted LLM call). In-file CSV duplicates link to the first row.

**3. LLM reliability.** Temperature 0, JSON mode, schema and enums in the prompt, and the lead wrapped in `<lead>` tags as untrusted data. Invalid output gets one retry with the Pydantic error fed back, then a safe fallback (`UNKNOWN`, confidence 0) that goes to `NEEDS_REVIEW`. Grounding in code nulls any email, domain, name or budget not present in the text, plus free-provider "company domains". The LLM never sets the status. I read "legitimate inquiries from free email domains" as always `NEEDS_REVIEW`; otherwise `me@gmail.com, I'm from stripe.com` would auto-qualify.

**4. Security and input hardening.**
- Keys live only in env vars and are never logged or returned.
- `/api/ingest` parses its own body: 400 (not 422) for bad JSON or `raw_text`, 413 over 128 KB, a 10k-character cap, and NUL bytes stripped.
- CSVs: 1 MB and 200 rows, checked before parsing; the export is formula-safe.
- SSRF guard on website checks and the webhook URL: http(s) on ports 80/443 only, every resolved IP must be public (decimal/hex and IPv6-mapped tricks included), and at most 3 redirects, each re-checked.
- The UI renders text nodes only, under a CSP.
- Without login, anyone can change the webhook URL, so it's masked in responses.

**A real bug.** About 1 test run in 10 failed with `database is locked` at startup. Webhooks were fire-and-forget tasks that shutdown killed mid-write. In production that meant every Render redeploy cut off in-flight deliveries; they were only re-sent at the next startup. The fix (`794d370`): on shutdown, stop the worker, give deliveries 5 s, and close the DB pool. Afterwards: 0 failures in 30 runs.

**With two more weeks:**
1. Auth: dashboard login, HMAC-signed `/api/ingest`, signed outbound webhooks.
2. Pin the IP the SSRF guard checked into the actual connection (DNS rebinding).
3. A Postgres-backed queue (`SKIP LOCKED`) for multiple instances, plus Alembic.
4. A labelled set of ~100 messy leads to compare models and prompts.
5. Automatic webhook retries.
