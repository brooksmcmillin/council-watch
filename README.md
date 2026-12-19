# council-watch

Monitors Campbell's [eSCRIBE portal](https://pub-campbell.escribemeetings.com/)
and its legacy [CivicPlus](https://www.civicplus.com/) Agenda Center for new
city-council agendas and minutes, summarizes documents with Claude, and publishes
the results to a small public website plus email and Bluesky notifications.

The deployed instance tracks the City of Campbell, CA at
**[council.brooksmcmillin.com](https://council.brooksmcmillin.com)**.

> Summaries are AI-generated and may contain errors or omissions — the original
> documents remain the authoritative source. This project is not affiliated with any
> city.

## What it does

A single FastAPI process serves the site and runs an in-process
[APScheduler](https://apscheduler.readthedocs.io/) pipeline
(`src/council_meetings/scheduler.py`) every `SCRAPE_INTERVAL_MINUTES`:

1. **Scrape** (`scraper.py`, `escribe.py`) — reads all Council meeting types from
   eSCRIBE's public calendar for the current year (past and upcoming), alongside
   the legacy `AgendaCenter` archive. Full agenda-package PDFs are preferred over
   cover sheets. When PDF retrieval fails, accessible agenda/minutes HTML is
   extracted into plain text; challenge pages are not treated as documents.
   A saved PDF from the same source is retained on a transient refresh failure;
   its summary is not replaced just because HTML is available. At source cutover,
   HTML may replace the active document, while old PDF bytes remain on disk.
   PDF hashes and HTML text changes invalidate old summaries and notification
   flags. A `HEAD` size pre-check avoids unchanged PDF downloads.
2. **Summarize** (`summarizer.py`) — sends each un-summarized PDF or extracted
   HTML text to the Anthropic API (`SUMMARIZATION_MODEL`, default `claude-sonnet-5`)
   and stores a plain-language summary. HTML-based summaries explicitly exclude
   linked attachments/staff reports; they are not full-package PDF summaries.
   PDFs are uploaded from open files. Oversized PDFs are split into consecutive
   page ranges on the PDF storage volume (without dropping pages), releasing the
   parent parser before processing each child; text inputs are split when the
   provider rejects their size. Partial summaries
   are combined into one final summary, requiring additional API calls. A single
   PDF page that still exceeds the input limit remains a visible failure.
3. **Notify** (`notifier.py`) — emails confirmed subscribers over SMTP and posts
   to Bluesky. Each channel is skipped unless it's configured.

A second, slower job re-scrapes the previous `BACKFILL_YEARS` years through
both eSCRIBE calendar-year ranges and CivicPlus's `UpdateCategoryList` endpoint,
so minutes posted long after a meeting are still picked up. Calendar-year results
are not limited to the paginated, per-type PastMeetings listing. Failed years,
malformed records and unreadable documents are recorded in `scrape_log.errors`.

The verified overlapping October 7, 2025 regular meeting keeps CivicPlus id 3159
and its existing public row; new portal meetings use `escribe-<UUID>` in the
existing `civicplus_id` column. Legacy records and public meeting IDs are retained.

### Data model

SQLite (`data/council.db`, schema managed by Alembic) with PDFs on disk under
`data/pdfs/`:

| Table | Purpose |
| --- | --- |
| `meetings` | One row per meeting, with legacy numeric or namespaced eSCRIBE source id |
| `documents` | PDF paths/hashes or extracted HTML text, summaries, and notify flags |
| `subscribers` | Email subscribers with confirmation/unsubscribe tokens |
| `scrape_log` | Per-run counts and errors |

### Routes

`/` (recent meetings), `/meeting/{id}`, `/about`, `/health`, `/health/pipeline`, and the subscription
flow: `/subscribe`, `/confirm/{token}`, `/unsubscribe/{token}`. Email signup is
**confirmed opt-in** — opening the email link displays a form; the address receives
summaries only after submitting its confirmation button. GET and POST confirmation
requests share the existing per-client-IP rate limit.

## Local development

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
uv sync                      # install deps (--all-groups also gets the dev tools)
cp .env.example .env         # then configure the summarization mode below
uv run alembic upgrade head  # create data/council.db
uv run uvicorn council_meetings.main:app --reload --no-proxy-headers
```

Startup checks existing tables for missing ORM columns before starting the scheduler.
If it reports an out-of-date schema, stop the app, make a consistent SQLite backup
(for example, `sqlite3 data/council.db ".backup 'data/council-before-upgrade.db'"`),
then run `uv run alembic upgrade head` and restart. Alembic uses `sqlalchemy.url`
in `alembic.ini`; if you override `DATABASE_URL`, make sure both target the same
database. Startup does not migrate existing tables automatically. Docker already
runs migrations before starting the app.

The site is then at <http://localhost:8000>. Starting the app also starts the
scheduler, so the first pipeline run happens one interval later. To run the
scraper on its own without waiting:

```bash
uv run python -m council_meetings.scraper
```

Or with Docker — reads `.env`, mounts `./data`, serves on `:8000`:

```bash
docker compose up --build
```

### Subscription proxy trust

Direct/local Docker access needs no proxy configuration: by default rate limits
use the socket peer and ignore visitor headers. For Cloudflare → Traefik → app
(or another trusted forwarding chain), set `TRUSTED_PROXY_NETWORKS` to a JSON
array of the **app-visible proxy peer** IPs/CIDRs, for example
`["192.0.2.10/32", "2001:db8:1::10/128"]` (documentation addresses, not deployment
values). Restart the app after changing it. Invalid networks fail startup.

Only allow peers you control, with ingress restricted to the trusted edge and
`CF-Connecting-IP` overwritten there; a trusted peer must never relay a
client-chosen value from a bypass path. Do not trust all private/pod networks or
`0.0.0.0/0`. Observe the actual peer addresses in your deployment before setting
the list. The production ingress's Cloudflare-only middleware is an upstream
prerequisite, not an application peer allowlist. Until configured, proxied
visitors share the proxy's bucket; configure trust before rolling out behind a
proxy to retain separate normalized visitor buckets.

Keep Uvicorn's `--no-proxy-headers` in custom launch commands, as in the image:
the application must see the real socket peer, not a value rewritten from
`X-Forwarded-For` (including via `FORWARDED_ALLOW_IPS`). Only `CF-Connecting-IP`
from configured peers is used; missing/malformed values fall back to the peer.
These are deployment prerequisites, not a claim of live deployment verification.

### Checks

These mirror CI (`.github/workflows/ci.yml`); `pre-commit install` wires the
first three up as commit hooks.

```bash
uv run ruff check src/ && uv run ruff format --check src/
uv run pyright src/
uv run pytest -q
```

### Provider-refused summaries

An explicit provider refusal leaves the summary unset and persists a fingerprint
of the selected PDF bytes or HTML text. Scheduled runs skip that unchanged source,
including after restart or model-setting changes; changed source content is
eligible again. Transient errors and empty non-refusal responses remain retryable.
Refused documents stay linked on their meeting page with an omission notice and
never become notification candidates merely because they were quarantined.

For an existing, operator-confirmed refusal, seed the marker **without model calls**
after applying migrations and before the next scheduled pipeline:

```bash
uv run python -m council_meetings.summarizer --quarantine-refusal DOCUMENT_ID
```

This command requires database write authority. It rejects already summarized
or source-less documents and changes no summary, meeting ID or delivery flag.
Do not use the bare module command for this operation: without the flag it runs
paid summarization. Deployment does not seed historical refusals automatically.
Keep any recovery/replay audience and spending authorization separate; do not
reset historical notification flags. Quarantine is a recorded provider refusal,
not a claim that the source is irretrievable or successfully summarized.

## Configuration

Configuration is entirely environment variables, read via pydantic-settings from
`.env` — see `.env.example` for the full annotated list. Notification channels
are optional and are skipped when left blank.

| Variable | Default | Notes |
| --- | --- | --- |
| `LLM_MODE` | `direct` | Select `direct` or `gateway` |
| `ANTHROPIC_API_KEY` | — | Provider key for direct mode only; if unset, direct summarization is skipped |
| `LLM_GATEWAY_URL` | — | Gateway mode only: native Anthropic HTTPS base URL, e.g. `https://llm.brooksmcmillin.com/anthropic` |
| `LLM_GATEWAY_API_KEY` | — | Gateway mode only: council-watch project key from the secret store |
| `SUMMARIZATION_MODEL` | `claude-sonnet-5` | A model ID allowed by the selected provider or gateway |
| `DATABASE_URL` | `sqlite:///data/council.db` | |
| `PDF_STORAGE_DIR` | `data/pdfs` | |
| `APP_BASE_URL` | `http://localhost:8000` | Used to build links in emails |
| `TRUSTED_PROXY_NETWORKS` | `[]` | JSON array of trusted app-visible proxy CIDRs; see proxy trust above |
| `SCRAPE_INTERVAL_MINUTES` | `60` | Pipeline cadence |
| `BACKFILL_YEARS` / `BACKFILL_INTERVAL_HOURS` | `2` / `168` | `0` years disables the backfill job |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `EMAIL_FROM` | blank | Email turns on once `SMTP_HOST` and `EMAIL_FROM` are both set |
| `EMAIL_TO` | blank | Optional comma-separated static/admin recipients (always notified, no unsubscribe link) |
| `BLUESKY_HANDLE`, `BLUESKY_APP_PASSWORD` | blank | Both required to enable Bluesky posts |

### Choosing the summarization route

For gateway mode, set `LLM_MODE=gateway` and both `LLM_GATEWAY_*` variables.
Use the native Anthropic base URL (including `/anthropic`), not an OpenAI
endpoint or a URL ending in `/v1`. The application sends both the PDF Files and
Messages requests through this route; missing or invalid settings fail the
summarization run without falling back to the provider. Leave
`ANTHROPIC_API_KEY` unset in gateway mode. Inject the project key at runtime;
never commit it or supply a gateway master key. Use the trusted gateway host
and port supplied by the operator. Gateway mode ignores environment proxies and
CA overrides, and does not follow redirects. Gateway operators own centralized
usage attribution and Langfuse telemetry; the application needs no Langfuse keys.

For direct mode, set `LLM_MODE=direct` with `ANTHROPIC_API_KEY` to use Anthropic
without the gateway. This is also the default for unchanged deployments and
retains the SDK's `ANTHROPIC_BASE_URL` behavior. For a local process, export
that SDK override in the process environment; putting it only in `.env` is
not enough unless your launcher (such as Compose) exports the file.

Restart the local process or recreate the Compose container after changing mode
or credentials. For a managed workload, have its deployment owner replace the
workload. An HTTP health check alone does not verify the summarization route.

### Turning historical backfill on or off

Set `BACKFILL_YEARS=0` in the app's environment and restart the app to disable
historical backfill. Set it back to `2` (or another positive number of prior
years) and restart to re-enable it. The regular current-year scan continues
in either case. Re-enabling backfill can send notifications for newly discovered
or revised historical documents.

### Pointing it at a different city

City display values and CivicPlus archive settings live in `CityConfig`
(`config.py`) and use `CITY_`-prefixed environment variables. Campbell's current
portal is enabled automatically only for its default legacy base/category.
`CITY_ESCRIBE_BASE_URL=""` explicitly disables it; another portal URL can be set
explicitly, but only Campbell's published format/overlap has been verified.

```bash
CITY_NAME=Riverton                              # short name (email subjects, User-Agent)
CITY_LOCATION=Riverton, Utah                    # how the city reads in summarizer prompts
CITY_DISPLAY_NAME=Riverton City Council         # display name in notifications
CITY_BASE_URL=https://www.example.gov           # CivicPlus site root, no trailing slash
CITY_AGENDA_PATH=City-Council-7                 # AgendaCenter category path segment
CITY_CATEGORY_ID=7                              # CivicPlus catID for the backfill endpoint
CITY_ESCRIBE_BASE_URL=                          # disable Campbell eSCRIBE for this city
CITY_USER_AGENT=RivertonCouncilMonitor/1.0 (+https://example.com)
```

To find `CITY_AGENDA_PATH` and `CITY_CATEGORY_ID`, open the city's
`/AgendaCenter` page and read the council category's link: it has the form
`/AgendaCenter/<AGENDA_PATH>`, and the trailing number in that segment is the
`catID`. Use a fresh database when switching cities — meeting ids are only unique
within a single CivicPlus site.

## Deployment

`.github/workflows/docker-publish.yml` publishes
`ghcr.io/brooksmcmillin/council-watch:latest` (plus a `:${sha}` tag) on every
push to `main`. The image runs as uid 1000 against a read-only root filesystem
and applies `alembic upgrade head` before starting uvicorn.

It is deployed to k3s from a private infra repo
(`terraform/workloads/council-watch.tf`): a dedicated `council-watch` namespace,
a PVC mounted at `/app/data` for the SQLite file and PDFs, and configuration
synced from Bitwarden Secrets Manager via external-secrets into a
`council-watch-env` Secret.

Design notes and background live on the internal wiki page
[Campbell Council Meeting Monitor — Design](https://nexus.brooksmcmillin.com/wiki/council-meeting-monitor-design)
(not publicly accessible).

### Pipeline status

`GET /health` is an HTTP liveness check only. `GET /health/pipeline` returns the
last recorded `scrape` and `summary` stage results from SQLite without contacting
upstream services. It returns HTTP 200 for a readable snapshot, even when a
stage is degraded. Use the stage fields, not the HTTP response code, to monitor
pipeline freshness. The endpoint exposes only statuses, UTC timestamps, a count,
and fixed error classes—not logs, exception messages, configuration values,
subscriber information, or document bodies.

- `status` is `never_run`, `running`, `succeeded`, `failed`, or `unconfigured`.
  `running` means an attempt started but has not recorded an outcome; after an
  interruption it can remain until the next attempt. `last_attempt_at` and
  `last_success_at` are separate. Compare their age with the configured scrape
  cadence and allow for startup or a long-running batch. The endpoint does not
  impose a staleness threshold or pronounce a deployment healthy.
- A scrape with source or ingestion errors is `failed` even if it saved some
  meetings. Likewise, a summary batch with failures is `failed` even if it
  saved some summaries. An error-free scrape with nothing new or a configured
  summary scan with no work counts as `succeeded`.
- `summary.eligible_pending` is the remaining source-backed, unsummarized
  count from the latest completed scan. It includes retryable failures but
  excludes unchanged provider refusals; absent/empty saved sources are not
  candidates. An unreadable expected input remains pending for repair. The
  count is `null` before the first scan; it is not a live count during an attempt.
  `scrape.eligible_pending` is always `null`.
- `last_error_class` and `last_error_at` retain the most recent recorded error
  even after recovery. `source_fetch` points to the source listing or parser;
  `document_ingest` to reading or saving a meeting document; `scrape_internal`
  to an unexpected scrape failure. `summary_configuration` indicates missing
  direct credentials or invalid gateway configuration. `summary_source` points
  to unreadable input; `provider_error` to a failed model request or unusable
  response; `provider_refusal` to newly quarantined content; `summary_internal`
  to a batch-level failure. When a summary batch has several errors, it reports
  one representative class, preferring retryable failures over refusals.

For an existing database, stop scheduling on the old app, prevent new old-version
standalone invocations, and wait for in-flight writers to exit. Back up SQLite,
apply `uv run alembic upgrade head` against that database, and verify the schema
revision before starting the updated app and re-enabling standalone writers on the
new version. Older writers do not take the new lock. The migration preserves
existing meetings, summaries, and refusals; no historical success is inferred
from legacy scrape logs. Browsing and links to the original documents do not
depend on pipeline success. Scheduled
and standalone scrape/summary writers sharing a file-backed database wait on a
lock file beside it; do not remove that file while any writer is running.

To roll back, stop the app and all standalone writers, wait for in-flight work
to exit, and back up SQLite. Use the **newer** migration-capable image or checkout
against the same database to run `uv run alembic downgrade b7c8d9e0f1a2` before
starting the old image. The old migration graph cannot recognize the new schema
revision on its own. Downgrading removes pipeline history and retryable failure
markers but keeps meetings, summaries, existing refusals, and delivery state.

### Memory diagnostics

Application INFO logs include pipeline stages, document IDs, current RSS and
process-lifetime peak RSS (`rss_kib` / `peak_rss_kib`, Linux procfs). Memory records
contain no document text, credentials or subscriber data. A final `.start` without
its matching `.complete` helps locate an interrupted stage; `/health` alone does
not prove pipeline progress. These boundary samples can miss transient peaks.

PDF splitting needs writable disk space beside the source PDF; temporary parts
are removed on normal success or exception. An uncatchable process kill may leave
`summary-*` directories behind. Parser memory is not hard-capped by file-backed
I/O. See [the offline profile and production limits](docs/pdf-memory.md) before
changing resource limits or claiming production recovery.

### Empty summary diagnostics

If a provider response has no usable text, the summarizer logs a WARNING with
`stop_reason`, up to ten SDK content-block class names (plus an omitted count),
and input/output token counts before
raising the existing error. Unknown stop reasons become `unknown`; absent or
non-integer token counts become `None`. Refusals also report an allowlisted
`refusal_category` from the provider's `stop_details`: `cyber`, `bio`,
`frontier_llm`, `reasoning_extraction`, or `general_harms`. Missing categories
become `unavailable`, explicit null becomes `unspecified`, and unrecognized
values become `unknown`; other stop reasons use `not_applicable`. In direct
mode, `request_id` can be supplied to provider support if it matches `req_`
plus ASCII letters, digits, underscores or hyphens (at most 128 characters).
Gateway mode and non-matching IDs always report `unavailable`.

Each document-start log includes its public `/meeting/<id>` path and selected
`pdf` or `html` source kind. Document IDs and meeting IDs are different: use that
mapping to find the original agenda/minutes link on the public meeting page.
Source URLs, local filenames, response bodies, refusal explanations, thinking,
tool inputs, stop sequences and arbitrary extra fields are not logged.
Successful responses do not emit the empty-response diagnostic. These fields
add no requests or retries and do not change summary eligibility or persistence.

Inspect the warning alongside the following document failure in an already
scheduled run. HTTP 200 and scheduler success do not prove a summary was saved.
For example, `max_tokens` with only thinking blocks suggests output exhaustion;
it does not by itself prove that increasing the limit will fix the document.
Do not trigger the paid summarize/notify pipeline just to obtain diagnostics.

### Repair rollout notes

Apply the additive `text_content` migration (`uv run alembic upgrade head`) before
running the updated app. No existing archive rows are deleted. PDF access from
the diagnostic client returned HTTP 403; HTML agendas/minutes were accessible.
Production access and actual model credentials still require separate verification.
A first scrape/backfill can discover many new documents and the normal pipeline
will summarize and notify them if configured. Deployment, paid model execution,
and notification delivery need separate authorization; do not use a pipeline run
as a harmless verification command.
