# VTU Internship Tracker

![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB)
![Last verified tests](https://img.shields.io/badge/tests-138%20passed-brightgreen)

**A read-only, stateful internship monitoring pipeline built with Python, paginated REST APIs, SQLite and Telegram.**

The project helps students discover new Free and Stipend internship listings and existing opportunities that become eligible when companies clear scrutiny or restore application eligibility on the [VTU internship portal](https://vtu.internyet.in).

> **Release status:** V1 is deployed on AWS. V2.1 is an opt-in release candidate verified through automated tests and simulated workloads; production database migration verification and explicit deployment approval are still required.

## Project overview

Students looking for internships near an application deadline often have to repeatedly check multiple listing pages, distinguish paid listings from relevant opportunities, and discover when previously blocked companies become eligible again. Newest-page polling alone can miss changes on older pages.

This tracker maintains a local company and internship snapshot, incrementally ingests publicly accessible listings, samples older pages through reconciliation, detects relevant changes, and prepares actionable Telegram notifications. Its goal is to improve discovery and reduce repeated manual checks without increasing the configured request budget or automating applications.

## Key features

- **Incremental REST ingestion:** paginated company, Free and Stipend feeds, checkpointed initialization and record normalization.
- **Adaptive scheduling:** persistent page tasks, company-first cold-start coverage and balanced recent, historical and follow-up work.
- **Company-specific reconciliation:** bounded listing refreshes when relevant company or internship changes are observed.
- **Stateful change detection:** transactional SQLite snapshots, change events, eligibility periods and delivery history.
- **Actionable alerts:** newly eligible Free and Stipend opportunities, including verified reopenings, rather than generic company or metadata changes.
- **Reliability controls:** shared rolling request budget, rate-limit responses, persistent cooldown, restart recovery and graceful shutdown.
- **Operational diagnostics:** read-only status commands, reproducible mock benchmarks, isolated migration verification and rollback utilities.

## Technology stack

| Technology | Role |
| --- | --- |
| Python 3.12+ | Ingestion, scheduling, normalization, filtering and CLI |
| REST APIs / `urllib.request` | Public, read-only HTTP GET requests and pagination |
| `concurrent.futures` | Bounded HTTP worker pool, with a single coordinator for processing |
| SQLite (WAL mode) | Durable snapshots, event history, scheduling and notification state |
| Telegram Bot API | Actionable internship notifications |
| `python-dotenv` / Python logging | Local configuration and redacted operational logs |
| Pytest | Offline regression, migration, recovery and scheduling tests |
| AWS | Hosting of the existing V1 production service |

## System architecture

V2.1 uses the V2 processing and delivery pipeline with a more adaptive scheduler. It supports one or two bounded HTTP workers; the coordinator is the single SQLite writer and controls notification delivery.

```mermaid
flowchart TD
    S["V2.1 adaptive scheduler"] --> R["Shared request admission and pacing"]
    R --> W["Bounded HTTP workers"]
    W --> A["Public company / internship REST APIs"]
    A --> W
    W --> P["Coordinator: normalize, diff and evaluate eligibility"]
    P --> D[("SQLite: snapshots, events, tasks, attempts and delivery")]
    D --> S
    P --> C["Company-scoped reconciliation intent"]
    C --> S
    D --> N["Pending notifications and deduplication"]
    N --> T["Telegram Bot API"]
    N --> D
```

Only public GET requests are sent to the internship portal. The Telegram connector is a separate outbound notification channel; it does not submit applications or modify portal records.

## End-to-end workflow

1. **Baseline:** initialize or resume a checkpointed scan of company and internship feeds. Existing eligible listings are quietly seeded rather than replayed as new alerts.
2. **Schedule:** maintain durable tasks for recent pages, older pages, retries and company-scoped follow-ups.
3. **Admit requests:** enforce one shared rolling request budget, pacing and cooldown before dispatch.
4. **Fetch and normalize:** validate JSON and pagination, normalize company and internship records, and reject mismatched scoped results.
5. **Detect changes:** compare observed records with the local snapshot; persist changes and task continuation transactionally, protecting newer observations from out-of-order results.
6. **Evaluate eligibility:** apply type, fee, deadline, company scrutiny, publication and application rules. Missing or unverifiable information remains unknown rather than being inferred.
7. **Deliver:** queue eligible openings in persistent delivery state, process pending notifications and record their outcomes. Relevant company changes can also schedule further listing reconciliation.

### Eligibility and alerting

The monitor is designed for the portal's **Free** and **Stipend** categories. Paid categories, known positive-fee inconsistencies, expired listings (when configured), known disabled applications, companies under scrutiny or confirmed non-published companies are excluded. Unknown company scrutiny blocks notification; other missing fields may be reported as unverified when policy permits.

New eligible listings and verified transitions from ineligible to eligible can produce alerts. A company approval or count change may trigger a scoped refresh, but a company approval alone is not evidence that an internship is currently open.

## Adaptive scheduling and company-specific reconciliation

| Version | Scheduling approach |
| --- | --- |
| **V1** | Fixed-interval incremental polling and rolling reconciliation with persistent page cursors |
| **V2** | Durable priority/recent/background/retry tasks with global admission, bounded concurrency and event-driven processing |
| **V2.1** | Evidence-aware company coverage, bounded cold-start prioritization, adaptive revisit ordering and balanced background/scoped work |

V2.1 prioritizes company pages during initialization where blocked companies and unchecked pages present a discovery risk. It preserves reserved scheduling opportunities for internship feeds, retries and company-specific work. After initial coverage, scheduling favors observed page age and bounded revisits to pages with known blocked companies.

Legacy pagination cursors and partial sweep records are initialization hints only. Company-page mappings are based on actual observations, not inferred from IDs or cursors. Changes in pagination topology invalidate stale hints where appropriate.

Company restoration, relevant status changes, increased internship counts or newly discovered listings can produce coalesced company reconciliation intents. The scheduler refreshes listings through the company-scoped internship endpoint, with bounded task capacity, pagination batches and cooldown. The same global request controller applies to normal, scoped and retry work.

Implementation: [adaptive scheduler](vtu_tracker/v21.py), [coordinator](vtu_tracker/v2.py) and [persistent state](vtu_tracker/v2_state.py).

## SQLite persistence and change detection

SQLite runs in write-ahead logging (WAL) mode. Transactions group record updates, change events, eligibility observations and page-task continuation to help preserve consistency across failures.

| State | Purpose |
| --- | --- |
| Company and internship records | Latest normalized observations and record details |
| Monitoring runs and change events | Audit trail of ingestion and observed changes |
| Eligibility periods and notifications | Durable opening state, pending delivery and deduplication |
| Portal, coverage and freshness state | Pagination metadata, reconciliation hints and conservative freshness tracking |
| V2 tasks, attempts and company-page evidence | Scheduling, rate admission, retries, observed associations and recovery |

A missing record on one page or partial sweep does not prove that the internship has been removed. The monitor retains historical records and distinguishes incomplete observations from verified changes.

## Reliability, rate limiting and deduplication

- **Global admission:** the live V2/V2.1 compatibility profile allows at most 25 attempts per rolling 300-second window, or a stricter configured limit/window. In-flight requests remain charged through completion plus the rolling window. Every GET, including retries and company-scoped requests, uses this controller.
- **Pacing and access safeguards:** minimum wire spacing, jitter, request timeouts, remaining-quota reserve, HTTP `429` / `Retry-After` handling and exponential backoff. HTTP access restrictions, redirects or unexpected non-JSON success responses halt V2 monitoring rather than attempting bypasses.
- **Durable recovery:** interrupted tasks return to the ready queue; persisted request attempts, scheduling state and cooldown survive restart. A process lock protects the database from competing monitor processes.
- **Eligibility-based deduplication:** each verified eligible opening gets a numbered period. The same internship and period share a dedupe key regardless of which ingestion path observed it. A legitimate reopening may create another period.
- **Delivery safety:** confirmed delivery failures can be retried while eligible. Ambiguous or interrupted sends are retained as uncertain and are not automatically replayed. External exactly-once delivery is not guaranteed.
- **Offline upgrades:** additive migration commands, a SQLite snapshot utility and isolated migration/rollback verification tools support guarded upgrades. Migration must never run alongside an active monitor.

## Benchmark results

### One-hour simulated compatibility workload

The following results use identical deterministic mocked API workloads with the same **288 requests** per simulated hour. They compare scheduling and notification-processing behavior, not live portal or Telegram performance.

| Metric | V1 | V2 | V2.1 |
| --- | ---: | ---: | ---: |
| Requests per simulated hour | 288 | 288 | 288 |
| Unique pages covered | 115/132 | 132/132 | 132/132 |
| Opportunities detected | 5/9 | 9/9 | 9/9 |
| Company approval discovery (scenario latency) | 633.65 s | 1,990.66 s | 451.40 s |
| Median mock notification processing | 31.50 s | 0.05 s | 0.05 s |
| Automated tests at each development checkpoint | 76 | 110 | 138 |

In the original simulated company-approval scenario, V2.1 reduced discovery latency relative to both earlier versions while preserving request count and full page coverage. Individual opportunity latencies vary; the result does not imply that every event will be discovered faster.

### Six-hour simulated sustained workloads

Two V2.1 simulations used one worker, mocked API/Telegram responses, injected network/rate-limit failures and interrupted-task recovery.

| Metric | 24 requests/5 min cap | 25 requests/5 min cap |
| --- | ---: | ---: |
| Unique pages covered | 134/134 | 134/134 |
| Simulated opportunities detected | 33/33 | 33/33 |
| Total requests | 1,693 | 1,763 |
| Maximum rolling five-minute attempts | 24 | 25 |
| Duplicate mock notifications | 0 | 0 |
| Injected failures recovered | 3/3 | 3/3 |

These are simulated results, not six hours of production uptime. The 0.05-second notification metric measures mocked detection-to-receipt processing, **not actual Telegram delivery time**. There is no guaranteed detection latency, page coverage or notification rate for the live portal.

The benchmark harness is included in [scripts/benchmark_v21.py](scripts/benchmark_v21.py). Results can be reproduced locally without sending live API or Telegram requests:

```powershell
python -B -m scripts.benchmark_v21 --suite original
python -B -m scripts.benchmark_v21 --suite sustained
```

## Installation and configuration

### Quick start — offline development

Use Python 3.12+ in a fresh development directory. The following example checks out the V2.1 review branch, not the existing production version.

```powershell
git clone --branch release/v2.1 https://github.com/atentpulse/vtu-internship-tracker.git
cd vtu-internship-tracker
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
if (!(Test-Path .env)) { Copy-Item .env.example .env }
```

Edit the local `.env` before any live operation. Recommended example settings start with notifications disabled and no bot credentials:

```dotenv
VTU_AUTH_MODE=public
SQLITE_DB_PATH=./data/vtu_tracker.db
LOG_FILE_PATH=./logs/vtu_tracker.log
TELEGRAM_ENABLED=false
TELEGRAM_BOT_TOKEN=
TELEGRAM_CHAT_ID=
POLL_INTERVAL_SECONDS=300
MAX_REQUESTS_PER_RUN=25
REQUEST_DELAY_SECONDS=1.5
REQUEST_JITTER_SECONDS=0.5
RATE_LIMIT_RESERVE_REMAINING=15
ALLOWED_INTERNSHIP_TYPES=Free,Stipend
FILTER_EXCLUDE_EXPIRED=true
FILTER_EXCLUDE_APPLIED=true
MONITORING_END_DATE=2026-12-31
```

See the tracked [configuration example](.env.example) for supported variables. Keep `.env`, database files, logs, browser sessions and credentials out of Git. To enable alerts, configure your own bot token and destination locally and explicitly enable Telegram.

Run the offline tests and benchmarks before considering live monitoring.

### Optional local monitoring

The following CLI commands are for an authorized, separate local development database, **not instructions to upgrade the AWS service**. Follow the portal's access policies, do not increase the request budget, and never run multiple trackers against the same database.

| Command | Purpose |
| --- | --- |
| `python -m vtu_tracker baseline` | Initialize/resume a new local baseline; may require multiple sessions |
| `python -m vtu_tracker status` | Read local baseline/database status without API calls |
| `python -m vtu_tracker migrate --confirm-stopped` | With the monitor stopped and backup verified, initialize legacy eligibility state if required |
| `python -m vtu_tracker migrate-v21 --confirm-stopped` | Explicit offline additive V2.1 migration; requires completed baseline and initialized eligibility state |
| `python -m vtu_tracker status-v21` | Inspect local scheduler, request, coverage, cooldown and delivery diagnostics without API calls |
| `python -m vtu_tracker run-v21 --concurrency 1` | Opt into V2.1 compatibility-mode monitoring after appropriate validation |
| `python -m vtu_tracker run` | Legacy V1 monitoring command |

V2 and V2.1 do not automatically repeat the baseline or migrate an existing database on startup. Verify a consistent SQLite backup before any migration. The configured monitoring end date is enforced by scheduled monitoring; the current example stops after December 31, 2026.

## Automated testing

The latest verified full release run passed **138 tests**, preserving the earlier 110-test V2 checkpoint, including all 76 V1 reliability tests.

```powershell
python -B -m pytest -q -p no:cacheprovider
```

The tests use isolated SQLite fixtures and mocked external interfaces. Coverage includes:

- API parsing, filters, company linkage and eligibility transitions.
- Request pacing, rolling budgets, task fairness, page topology and out-of-order responses.
- Company-scoped reconciliation, duplicate suppression and uncertain delivery handling.
- Restart/cooldown recovery, graceful shutdown, additive migration and WAL-consistent backup verification.

See [V2 tests](tests/test_v2.py) and [V2.1 tests](tests/test_v21.py). The test count is the verified development checkpoint, not a claim of live production monitoring.

## Current deployment status

| Version | Status |
| --- | --- |
| V1 | Deployed on AWS; existing production monitoring path |
| V2 | Intermediate implementation, verified in isolation |
| V2.1 | Release candidate; isolated validation complete, production cutover pending |

No V2.1 production performance or delivery figures are claimed. Production cutover requires the latest authorized production snapshot, migration compatibility verification, confirmation of effective configuration, and explicit deployment approval. The existing V1 service should remain in use until those gates pass.

## Known limitations

- Discovery is bounded by the shared request budget, page count, network conditions and upstream rate limits. Older-page changes may be detected much later than recent listings, and no detection deadline is guaranteed.
- Accessible feeds do not provide a guaranteed complete stream of every listing update. Pagination can move records between pages; partial-page absence is not proof of deletion.
- Remaining seat capacity is not exposed as a reliable field. Listed positions, where available, are not remaining seats.
- Public access does not reliably indicate an individual student's application history. Missing fee, deadline or company fields may remain unverified; users must check the portal themselves.
- Telegram, network or portal failures can delay or prevent alerts. Uncertain delivery outcomes are not automatically resent to avoid potential duplicates.
- V2.1 production behavior, resource usage and migration compatibility remain unverified against the current AWS state.

## Independent project disclaimer

This is an independent educational and engineering project. It is not affiliated with, endorsed by or maintained by Visvesvaraya Technological University (VTU) or the internship portal operator.

The tracker monitors publicly accessible information through read-only requests. It does not submit applications, bypass authentication or access restrictions, guarantee eligibility, or determine seat availability. Always verify the listing and application requirements directly on the official portal.
