# System Architecture

## Design Goals

1. **Zero Credential Exposure:** Operates in unauthenticated `public` mode by default using Python's standard library HTTP client (`urllib.request`).
2. **Bounded, Polite Traffic:** Enforces sequential rate-limited requests, per-run request budgets, and proactive `X-RateLimit-Remaining` reserve protection.
3. **Resumable Local State:** Stores companies, internships, diff history, notification deduplication keys, and pagination cursors in SQLite (WAL mode).
4. **Actionable Signal-to-Noise:** Separates full change auditing (`change_events` table + logs) from Telegram alerting (eligible `Free` / `Stipend` opportunities only).

---

## Module Breakdown

```mermaid
flowchart LR
    CLI["monitor.py (CLI & Loop)"] --> CFG["config.py (TrackerConfig)"]
    CLI --> LOG["logging_setup.py (RedactingFilter)"]
    CLI --> API["client.py (PortalApiClient)"]
    CLI --> DB["db.py (Database)"]
    CLI --> DIFF["diff.py (diff_internship, diff_company)"]
    CLI --> FLT["filters.py (evaluate_internship_filter)"]
    CLI --> TG["telegram_notifier.py (TelegramNotifier)"]
    API --> MOD["models.py (InternshipRecord, CompanyRecord, PaginationInfo)"]
    DB --> MOD
    DIFF --> MOD
    FLT --> MOD
    TG --> DB
```

| Module | Responsibility |
| --- | --- |
| [config.py](../vtu_tracker/config.py) | Loads `.env` and environment variables into immutable `TrackerConfig` with verified public defaults and cutoff date (`2026-12-31`). |
| [logging_setup.py](../vtu_tracker/logging_setup.py) | Configures console + rotating file logs (`2 MB × 5` backups) with `RedactingFilter` masking tokens/cookies/headers. |
| [models.py](../vtu_tracker/models.py) | Normalizes raw API payloads (`PaginationInfo`, `InternshipRecord`, `CompanyRecord`, `ChangeEvent`), extracting dict-shaped company statuses (`status.label`) and safely preserving `null` `total_positions`. |
| [db.py](../vtu_tracker/db.py) | Manages SQLite schema, upserts, verified company-internship relationships, `get_status_breakdown()`, and deduplicated notification tracking. |
| [client.py](../vtu_tracker/client.py) | Executes sequential GET requests, parses `Retry-After` / `X-RateLimit-*` headers, detects listing order (`newest_first`), and halts immediately on `401`/`403`/`451` or HTML challenges. |
| [diff.py](../vtu_tracker/diff.py) | Compares previous SQLite snapshots against incoming records to emit deterministic `ChangeEvent` objects with stable `dedupe_key` hashes. |
| [filters.py](../vtu_tracker/filters.py) | Validates `type`, numeric/string `fee`, `deadline`, `internship_applied`, company `is_under_scrutiny`, publication `status`, and `is_application_enabled`. |
| [eligibility.py](../vtu_tracker/eligibility.py) | Quiet migration seeding and durable per-internship eligibility episodes; shared transition logic. |
| [freshness.py](../vtu_tracker/freshness.py) | Collects stable-pagination sweep evidence; repeated absence is suspect, never a deletion. |
| [scheduling.py](../vtu_tracker/scheduling.py) | Monotonic start-to-start scheduler with timing/drift telemetry and no catch-up bursts. |
| [process_lock.py](../vtu_tracker/process_lock.py) | OS-held exclusive lock for updated CLI database writers. |
| [telegram_notifier.py](../vtu_tracker/telegram_notifier.py) | Formats HTML alerts with IST timestamps and direct links; delivers pending eligibility episodes, groups company restorations and shares `internship_eligible:{id}:period:{n}` receipts across paths. |
| [monitor.py](../vtu_tracker/monitor.py) | Orchestrates `baseline`, `once`, `run`, `status`, `test-telegram`, and optional `login`, with `SIGINT`/`SIGTERM` `GracefulShutdown` and `MONITORING_END_DATE` enforcement. |

---

## Execution & Failure Handling

- **Graceful Shutdown:** `GracefulShutdown` traps `SIGINT` / `SIGTERM` via `threading.Event`, waking from the 300-second sleep immediately and closing SQLite cleanly.
- **Rate Limits:** Pauses if `X-RateLimit-Remaining <= 15`, honours `HTTP 429` `Retry-After` (seconds or HTTP-date), and backs off exponentially on `5xx` or transient socket errors.
- **Access Restrictions:** Immediately stops daemon execution and dispatches a deduplicated Telegram system alert on `HTTP 401`, `403`, `451`, or non-JSON HTML challenge pages—never attempting CAPTCHA or auth bypass.

## Reliability upgrade

Snapshots and eligibility events are transactional; pending delivery is claimed before HTTP and receipts are committed together afterward. Explicit failures retry in later cycles; ambiguous delivery is marked uncertain. Startup migration seeds known snapshots without sending alerts. See [deployment and rollback](RELIABILITY_DEPLOYMENT.md).
