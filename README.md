# VTU Internship Tracker

Lightweight, read-only Python data pipeline and monitoring service for the **VTU Internship Portal** (`https://vtu.internyet.in`). Designed to detect newly published **Free** and **Stipend** internships and company eligibility restorations quickly, persist state in SQLite, and deliver deduplicated, actionable Telegram alerts.

> **Read-Only Safety Notice:** This project performs read-only HTTP `GET` monitoring on publicly accessible portal endpoints. It never automates internship applications, never bypasses CAPTCHAs or access restrictions, never fabricates seat availability, and stops scheduled monitoring automatically after **December 31, 2026**.

---

## Problem Statement

The VTU Internship Portal lists over 2,500 internships across 1,300+ companies, mixing paid training programs (`Paid`, `Paid & Stipend`) with genuine `Free` and `Stipend` internships, while many companies remain temporarily blocked under administrative scrutiny (`is_under_scrutiny = true`). Manually refreshing dozens of pages before the **December 31, 2026** application deadline is error-prone and slow—especially when an existing company clears scrutiny and its previously blocked internships become eligible.

**VTU Internship Tracker** solves this by maintaining a local SQLite snapshot of companies and `Free`/`Stipend` internships, checking newest pages every 5 minutes, sweeping older company and internship pages via proportional rolling reconciliation, and sending Telegram alerts **only** when an internship is verified as eligible for application.

---

## Key Features & Technology Stack

- **Public Unauthenticated API Ingestion:** Uses Python standard library `urllib.request` against verified public `vtuapi.internyet.in/api/v2` endpoints—no VTU account credentials, cookies, or browser automation required.
- **Server-Side + Local Eligibility Validation:** Queries `internship_type=Free` and `internship_type=Stipend` directly, while locally validating fees, deadlines, `is_under_scrutiny`, publication status (`Published`), and `is_application_enabled`.
- **Company-Prioritized Rolling Reconciliation:** Sweeps older company pages (`12` pages/cycle) alongside older `Free` (`2`) and `Stipend` (`1`) pages within a strict `25`-request cycle budget (`24` requests/cycle).
- **Consolidated Company Eligibility Alerts:** Verified scrutiny clearance, publication restoration or application re-enablement re-evaluates linked listings and uses the bounded company-scoped endpoint. Only newly eligible `Free`/`Stipend` periods are alerted.
- **Noise Suppression with Full Audit Trail:** Suppresses noisy Telegram alerts (`Paid`, `Paid & Stipend`, count changes, `Published -> Re-submitted`, companies entering scrutiny, metadata-only updates) while recording every change in SQLite `change_events` and rotating logs.
- **SQLite State & Deduplication:** Persistent WAL-mode SQLite database with numbered eligibility periods, durable pending delivery, shared cross-trigger keys and IST timestamps.

**Technology Stack:** Python 3.12 · SQLite (WAL mode) · `urllib.request` · Telegram Bot API · `python-dotenv` · Python `logging` (with secret redaction) · `pytest`

---

## System Architecture

```mermaid
flowchart TD
    A["Public VTU API v2 (Free, Stipend, Companies)"] --> B["PortalApiClient (Rate-Limited HTTP GET)"]
    B --> C["Normalizer & Diff Engine (InternshipRecord, CompanyRecord)"]
    C --> D["SQLite Store (companies, internships, change_events, portal_state)"]
    C --> E["Eligibility Engine (Type, Fee, Deadline, Company Scrutiny & Status)"]
    E --> F{"Actionable Trigger?"}
    F -- "New Eligible / Became Eligible" --> G["TelegramNotifier (Deduplicated IST Alert)"]
    F -- "Company Cleared Scrutiny" --> H["Fetch Company Internships (?company_id=...)"]
    H --> E
    H --> I["Consolidated Clearance Alert"]
    F -- "Suppressed Noise / Metadata" --> D
    G --> J["SQLite notifications (dedupe_key UNIQUE)"]
    I --> J
```

---

## End-to-End Data Pipeline

1. **Ingestion & Pagination (`client.py`):** Sequentially fetches JSON pages (`meta.pagination.last_page`, `18` records/page) with `1.5s` + jitter delays, tracking `X-RateLimit-Limit` and `X-RateLimit-Remaining`.
2. **Baseline Initialization (`baseline`):** Performs a one-time checkpointed scan across `Free` (43 pages), `Stipend` (16 pages), and `Companies` (74 pages) while suppressing individual Telegram alerts to prevent notification floods.
3. **Incremental Polling (Phase A — every 5 minutes):**
   - **Phase A1 (Companies, pages 1–3):** Checks newest companies first so scrutiny clearances resolve before internship scans run.
   - **Phase A2 (Internships, pages 1–3 each):** Checks newest `Free` and `Stipend` listings.
4. **Rolling Reconciliation (Phase B — every cycle):** Allocates `15` older pages proportionally (`12` Companies, `2` Free, `1` Stipend) via persistent cursors updated after each fetched page.
5. **Diff & Eligibility (`diff.py`, `filters.py`):** Compares incoming records against SQLite snapshots, records all changes in `change_events`, and evaluates strict application eligibility.
6. **Alert Delivery (`telegram_notifier.py`):** Formats HTML messages with IST timestamps and direct portal links (`https://vtu.internyet.in/internships/{slug}`), enforcing cross-trigger deduplication (`internship_eligible:{id}:period:{n}`); confirmed failures retry while eligible, ambiguous sends require review.

---

## Eligibility & Notification Rules

**Telegram alerts are sent ONLY when:**
1. A new `Free` internship is published and its company is confirmed not under scrutiny.
2. A new `Stipend` internship is published and its company is confirmed not under scrutiny.
3. An existing company restores scrutiny, publication or application eligibility and has newly eligible `Free`/`Stipend` internships (consolidated alert).
4. An existing internship transitions from ineligible to eligible based on verified API fields (e.g., fee reduced to `0`, type changes, company restoration or an expired deadline extended). Each legitimate reopening starts a new period.

**Suppressed from Telegram (still saved in SQLite `change_events` and logs):**
- `Paid` and `Paid & Stipend` internships
- Positive-fee inconsistencies on `Free`/`Stipend` listings (logged as warnings)
- Expired deadlines or `company.is_application_enabled = false`
- `Published -> Re-submitted`, companies entering scrutiny, or companies with 0 eligible internships
- Company internship count changes and generic metadata updates (`work_mode`, `duration`, etc.)

---

## Installation & Configuration

### Prerequisites
- Windows PowerShell (or Linux/macOS shell)
- Python **3.12+**

### Setup (Windows PowerShell)

```powershell
cd path\to\vtu-internship-tracker
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
Copy-Item .env.example .env
```

Edit `.env` and add your Telegram credentials:
- `TELEGRAM_BOT_TOKEN` (from `@BotFather`)
- `TELEGRAM_CHAT_ID` (from `https://api.telegram.org/bot<TOKEN>/getUpdates` or `@userinfobot`)

All verified public endpoints, server-side `Free`/`Stipend` filters, 5-minute polling (`POLL_INTERVAL_SECONDS=300`), and December 31, 2026 cutoff (`MONITORING_END_DATE=2026-12-31`) work out of the box from [.env.example](.env.example).

---

## CLI Command Reference

| Command | Description |
| --- | --- |
| `python -m vtu_tracker test-telegram` | Send a test Telegram alert to verify bot credentials. |
| `python -m vtu_tracker baseline` | Build or resume the SQLite baseline sequentially without alert floods (`--reset` to rebuild). |
| `python -m vtu_tracker status` | Display SQLite company/scrutiny counts, `Free`/`Stipend` breakdowns, listing orders, and last run status (no API calls). |
| `python -m vtu_tracker once` | Execute a single monitoring cycle (incremental + reconciliation). |
| `python -m vtu_tracker migrate --confirm-stopped` | Offline additive upgrade and quiet eligibility seeding; stop the previous monitor and back up SQLite first. |
| `python -m vtu_tracker run` | Start continuous 5-minute start-to-start monitoring loop until `Ctrl+C`, access restriction, or past `MONITORING_END_DATE`. |
| `python -m vtu_tracker login` | Optional legacy helper (only when `VTU_AUTH_MODE=playwright`). |

Pass `--env-file <path>` before the subcommand to load a custom `.env` file.

---

## Reliability upgrade (approval required)

The updated code is prepared and verified offline. See [Reliability Deployment & Rollback](docs/RELIABILITY_DEPLOYMENT.md) for audit findings, safe backup, migration and rollback. Never apply the new schema while the old monitor runs. The updated scheduler logs drift and duration; full stable pagination sweeps produce conservative stale-listing diagnostics without deleting records.

## Example Notifications (Fictional Data)

### New Stipend Internship
```text
NEW STIPEND INTERNSHIP
Company: Example Analytics Pvt Ltd
Role: Data Engineering Intern
Type: Stipend
Stipend: 18000
Fee: 0 (No fee)
Location: Bengaluru | Mode: Hybrid
Deadline: 2026-12-31
Listed positions: Unknown (seat availability unknown)
Eligibility: Confirmed (Not under scrutiny, Published, Applications enabled); Unknown (applied history unknown, remaining seats unknown)
Detected: 2026-12-26 15:45:10 IST
Apply link: https://vtu.internyet.in/internships/9999-data-engineering-intern
```

### Consolidated Company Scrutiny Clearance
```text
COMPANY CLEARED SCRUTINY — ELIGIBLE INTERNSHIPS
Company: Sample AI Systems
Status: Published | Scrutiny: Not under scrutiny
Eligible internships found: 2
Detected: 2026-12-26 15:50:00 IST
Note: Remaining seat availability is unknown; verify on portal before applying.

1. Applied Python Intern (Free)
   Fee: 0 (No fee) | Deadline: 2026-12-31
   Location: Mysuru | Mode: Remote
   Link: https://vtu.internyet.in/internships/8888-applied-python-intern

2. LLM Evaluation Intern (Stipend)
   Stipend: 20000
   Fee: Unverified (not specified) | Deadline: 2026-12-31
   Location: Bengaluru | Mode: Onsite
   Link: https://vtu.internyet.in/internships/8888-llm-evaluation-intern
```

---

## Verified Metrics & Performance

### Measured Results (Observed in Production & Tests)
- **Baseline corpus:** `1,048` Free & Stipend internships (`762` Free, `286` Stipend) and `1,332` companies (`939` under scrutiny at baseline) collected across `133` baseline pages (`43` Free + `16` Stipend + `74` Companies).
- **Automated tests:** `76` passing automated tests, including all 42 legacy tests (`pytest -v`); new release not deployed.
- **Normal monitoring cycle:** `24` sequential requests (`9` incremental + `15` reconciliation) executed in `54` seconds in legacy live monitoring. Updated scheduling targets `300` seconds start-to-start (offline verified).
- **API rate limit:** Measured `300` requests per `60`-second window (`X-RateLimit-Limit: 300`, `X-RateLimit-Remaining` resets after `60s`).
- **Telegram delivery:** Live notification delivery verified.

### Estimated Detection Latencies (Derived from API Ordering)
- **New Free/Stipend internships & new companies (pages 1–3):** ~`5–6` minutes (based on verified `newest_first` order and 5-minute polling).
- **Scrutiny clearance on recent companies (pages 1–3):** ~`5–6` minutes.
- **Scrutiny clearance on older companies (pages 4–74):** ~`15–18` minutes average, ~`30–35` minutes worst-case (`71` older pages swept at `12` pages per 5-minute cycle). *Ten-minute detection is not guaranteed for older companies.*

---

## Security Considerations & Responsible API Usage

- **No Secrets in Git:** `.env`, SQLite `.db`/`.wal`/`.shm` files, logs (`logs/`, `*.log*`), virtual environments, and browser session directories are excluded via [.gitignore](.gitignore).
- **Log Redaction:** [logging_setup.py](vtu_tracker/logging_setup.py) masks Bearer tokens, cookies, auth headers, and Telegram bot tokens (`bot[REDACTED]`).
- **Polite Traffic:** Respects `vtuapi.internyet.in/robots.txt` (`User-agent: *`, empty `Disallow:`), sequential `1.5s` + jitter delays, `X-RateLimit-Remaining <= 15` reserve pauses, `HTTP 429` `Retry-After`, and immediate halt on `401`/`403`/`451`.

---

## Known Limitations

- **No `updated_at` or Scrutiny Filter in Portal API:** Because `/companies` orders strictly by `id` DESC (with `id=506` pinned first) and exposes no `updated_at` or `is_under_scrutiny` filter, older-company scrutiny clearance requires rolling reconciliation (~30–35 minutes worst-case) rather than instant single-page lookup.
- **Unknown Application History in Public Mode:** Unauthenticated API responses return `internship_applied: false` regardless of personal application state, so the tracker treats `internship_applied` as `None` (unknown) in `public` mode.
- **Unknown Remaining Seats:** The portal API does not expose remaining seat availability (`total_positions` is often `null` and represents listed capacity, never remaining seats).

---

## Future Improvements

- Windows Task Scheduler / systemd service wrapper templates for unattended startup.
- Optional SQLite summary digest export (CSV/Markdown) of active eligible internships.
- Webhook or Slack notifier adapter alongside Telegram.

---

## Detailed Documentation

- [Architecture Overview](docs/ARCHITECTURE.md)
- [API Reference](docs/API_REFERENCE.md)
- [Database Schema](docs/DATABASE_SCHEMA.md)
- [Monitoring Strategy](docs/MONITORING_STRATEGY.md)
- [Testing Guide](docs/TESTING.md)
- [Troubleshooting](docs/TROUBLESHOOTING.md)
- [Project Handover](PROJECT_HANDOVER.md)
- [Changelog](CHANGELOG.md)
