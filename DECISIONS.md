# Decisions

**Architecture.** One FastAPI service on Render serves both the API and a static dashboard with no build step (one URL, no CORS). The database is Postgres on Neon, because Render's free disk is wiped on each deploy, so SQLite would lose data. All three channels (form, CSV worker, webhook) call the same `process_lead()`:
1. clean and dedupe the text
2. gibberish pre-filter
3. Groq LLM extraction
4. grounding checks
5. live MX lookup and website check
6. routing, in plain Python
7. save
8. webhook, in the background

Every step appends to the lead's trace. No DB connection is held during the slow LLM or HTTP calls.

**1. Batch concurrency and rate limits.** The real limit is Groq's free tier for gpt-oss-120b: 8k tokens/min and 200k tokens/day, not its 30 requests/min. Each CSV row is saved first as `PENDING`, so a restart resumes it. Then 3 worker tasks pull rows from a queue. Every LLM call, from any channel, goes through one shared limiter: 25 requests/min and 7k tokens/min, with each call's cost estimated from prompt length and calibrated against the ~700 tokens per call I measured live. On 429, 5xx or a timeout it retries with backoff and jitter and respects `Retry-After`. If the wait would exceed 20 s (daily quota exhausted), it switches to a fallback model with its own quota. If that fails too, the lead goes to `NEEDS_REVIEW`. DNS and website results are cached per domain for 5 minutes. Failures are per row: an empty, too long or malformed row becomes `FAILED` with a reason, and the UI polls and shows every row. One trade-off: a single form lead can wait behind up to 3 batch calls.

**2. Deduplication.** `sha256` of the text, normalised (NFKC, lowercase, collapsed whitespace), under a unique constraint, checked *before* any LLM spend. A duplicate from any channel returns the original lead (200, `duplicate: true`) and adds a trace event to it. A repeated `external_id` also counts. If two identical requests race, the second insert hits `IntegrityError` and returns the winner, at the cost of one wasted LLM call. In-file CSV duplicates are linked to the first row without processing.

**3. LLM reliability.**
- **Prompt and parsing:** temperature 0, JSON mode, the schema and enums in the prompt, and the lead wrapped in `<lead>` tags marked as untrusted data. Pydantic validates the output.
- **Failure handling:** bad JSON, a missing key or a wrong enum gets one retry with the error fed back. After that, a safe fallback (`UNKNOWN`, confidence 0) sends the lead to `NEEDS_REVIEW`, so it's never dropped.
- **Grounding, in code:** the email must appear verbatim in the text. The domain must appear in the text and not be a free provider. Name words and budget digits must appear. Anything else is set to null with a trace note. `missing_fields` is computed by code.
- **Routing:** the LLM never sets the status. I read "legitimate inquiries from free email domains" as *always* `NEEDS_REVIEW`; otherwise `me@gmail.com, I'm from stripe.com` would auto-qualify.

**4. Security and input hardening.**
- **Secrets:** they live only in Render env vars (`SecretStr`, never logged or returned).
- **Webhook input:** `/api/ingest` parses its own body, so bad input is a 400 rather than FastAPI's 422. Bodies over 128 KB get a 413, `raw_text` is capped at 10k characters, and NUL bytes and lone surrogates are stripped.
- **CSV:** 1 MB and 200 rows, with `Content-Length` checked before parsing. The export is protected against formula injection.
- **SSRF:** website checks and the webhook URL allow only http(s) on ports 80/443. The hostname is resolved, and any private, loopback, link-local or reserved IP is rejected, including decimal/hex forms and IPv4-mapped IPv6. At most 3 redirects are followed, each re-checked.
- **UI:** all content is rendered as text nodes, plus a CSP.
- **No login (required):** so anyone can change the webhook URL. It's masked in responses because Slack and Discord URLs contain tokens.

**A real bug.** Tests began failing about 1 run in 10 with `database is locked` at app startup. Qualified and approved leads send their webhook as a fire-and-forget task, and on shutdown those tasks were killed mid-write. In production the same thing happens on every Render redeploy (SIGTERM): an in-flight delivery was cut off and only re-sent by the resume-on-startup step. The fix (`794d370`): on shutdown, stop the worker, give deliveries up to 5 s to finish, and close the DB pool. Afterwards: 0 failures in 30 runs.

**With two more weeks:**
1. **Auth:** dashboard login, an API key or HMAC signature on `/api/ingest`, signed outbound webhooks, and an audit log for settings.
2. **SSRF:** pin the checked IP into the connection, so a DNS-rebinding host can't resolve differently between my check and the actual connect.
3. **Scaling:** a Postgres-backed queue (`FOR UPDATE SKIP LOCKED`) so the app can run multiple instances, plus Alembic migrations.
4. **Evaluation:** a labelled set of about 100 messy leads to measure extraction accuracy per model and prompt.
5. **Webhook retries:** automatic, with backoff.
