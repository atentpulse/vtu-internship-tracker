# SQLite Database Schema

The tracker uses a local SQLite database (`SQLITE_DB_PATH=./data/vtu_tracker.db`) configured with `PRAGMA journal_mode = WAL;` and `PRAGMA foreign_keys = ON;`.

---

## Tables

### 1. `companies`
Stores the latest normalized snapshot and full raw JSON for each company.
- **Primary Key:** `id` (`INTEGER`)
- **Columns:** `name`, `slug`, `internships_count`, `is_under_scrutiny` (`0`/`1`/`NULL`), `status` (e.g., `Published`, `Re-submitted`), `domain`, `city`, `state`, `raw_json`, `first_seen_at`, `last_seen_at`, `updated_at`.

### 2. `internships`
Stores the latest snapshot for each internship.
- **Primary Key:** `id` (`INTEGER`)
- **Columns:** `title`, `company_name`, `company_id`, `city`, `deadline`, `description`, `duration`, `fee`, `internship_applied` (`NULL` in public mode), `internship_saved`, `is_job_offer`, `job_offer_package`, `slug`, `stipend`, `total_positions`, `type`, `work_mode`, `raw_json`, `first_seen_at`, `last_seen_at`, `updated_at`.

### 3. `monitoring_runs`
Audit log of every `baseline`, `incremental`, and `reconcile` execution.
- **Primary Key:** `id` (`INTEGER AUTOINCREMENT`)
- **Columns:** `run_type`, `started_at`, `finished_at`, `status` (`running`, `completed`, `partial`, `stopped`, `auth_failed`, `rate_limited`, `error`), `requests_made`, `pages_fetched`, `new_internships`, `updated_internships`, `new_companies`, `updated_companies`, `notifications_sent`, `error_message`.

### 4. `change_events`
Immutable record of every detected change—including changes suppressed from Telegram.
- **Primary Key:** `id` (`INTEGER AUTOINCREMENT`), **Foreign Key:** `run_id -> monitoring_runs(id)`
- **Columns:** `entity_type` (`internship` | `company`), `entity_id`, `event_type`, `summary`, `field_name`, `old_value`, `new_value`, `dedupe_key`, `payload_json`, `detected_at`, `is_baseline` (`0`/`1`).
- **Indexes:** `idx_change_events_dedupe(dedupe_key)`, `idx_change_events_detected(detected_at)`.

### 5. `notifications`
Tracks Telegram alert delivery and enforces cross-trigger deduplication.
- **Primary Key:** `id` (`INTEGER AUTOINCREMENT`), **Unique Key:** `dedupe_key`, **Foreign Key:** `event_id -> change_events(id)`
- **Columns:** `dedupe_key`, `event_id`, `channel`, `status` (`sent` | `failed` | `skipped` | `uncertain`), `message_text`, `error_message`, `sent_at`.
- **Cross-trigger deduplication keys:**
  - `internship_eligible:{internship_id}:period:{n}` identifies exactly one observed continuous eligible period, regardless of trigger. Multiple items in a consolidated message receive individual receipts atomically. The legacy keys remain as immutable historical receipts and are used only during quiet seeding.

### 6. `portal_state`
Key-value JSON store for persistent checkpoints and verified discovery metadata.
- **Primary Key:** `key` (`TEXT`)
- **Stored keys:** `baseline_completed`, `baseline_*_done`, `baseline_*_next_page`, `*_listing_order`, `*_last_known_total_pages`, `*_reconcile_cursor`.

---

## Additive reliability migration

- `internship_eligibility`: primary key `internship_id`; latest `period`, `eligible`, exclusion `reason`, `delivery` (`closed`, `suppressed`, `pending`, `sending`, `sent`, `uncertain`), `event_id`, `company_group_id`, `updated_at`. The `eligibility_periods_initialized` state marker makes baseline-compatible migration idempotent.
- `cycle_timing`: `run_id` references `monitoring_runs`; expected and actual UTC start timestamps, monotonic drift, wall drift, monotonic execution duration.
- `feed_coverage`: per feed pagination fingerprint, pages observed, seen IDs, sweep start and completed sweep count.
- `internship_freshness`: per internship/feed missed complete sweep count and last missing time. Two misses are diagnostic suspicion; actual sightings clear the record. No deletion or unavailable status.
- The original tables/receipts/cursors are retained. SQLite `status` uses a read-only connection and does not migrate the live database. Run `migrate --confirm-stopped` **only after stopping the old tracker and making a verified backup**. See [deployment procedure](RELIABILITY_DEPLOYMENT.md).

## Verified Company-Internship Linking (`get_status_breakdown`, `get_company_for_internship`)

Because `/internships` list payloads may omit `company_id` while embedding `company.slug` and `company.name`, relationships are verified strictly in order:
1. `internships.company_id = companies.id`
2. Unique `json_extract(raw_json, '$.company.slug') = companies.slug`
3. Unique case-insensitive normalized `company_name = companies.name`

Ambiguous or missing matches are marked **unverified** rather than guessed.
