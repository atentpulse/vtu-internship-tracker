# Changelog

All notable milestones implemented for the VTU Internship Tracker MVP are documented below.

## [Unreleased]

### Reliability upgrade — prepared, not deployed (26 December 2026)

- Replaced permanent internship-level deduplication with persisted numbered eligibility periods, transactional event/snapshot state and pending delivery; retry explicit failures, quarantine ambiguous delivery.
- Added effective eligibility restoration for company publication/application/scrutiny and internship deadline/type/fee changes; preserve baseline and suppress generic changes.
- Added monotonic 300-second start-to-start scheduling, drift/duration records, persisted Retry-After, request-attempt cap and singleton CLI lock.
- Added conservative stable full-sweep freshness tracking without deletion or extra polling.
- Added offline `migrate`, read-only `status`, deployment/rollback guide, and 34 regression tests (76 passing total). Production-copy migration verified zero alerts and intact original records.

### Original MVP (historical)

### Added
- Public unauthenticated API client (`urllib.request`) supporting `internship_type=Free`, `internship_type=Stipend`, `companies`, and `?company_id=` scoped queries (`VTU_AUTH_MODE=public`).
- SQLite persistence (`companies`, `internships`, `monitoring_runs`, `change_events`, `notifications`, `portal_state`) in WAL mode with verified company-internship linking (`get_status_breakdown`, `get_company_for_internship`, `get_internships_for_company`).
- Official category (`Free`, `Stipend`) and fee validation engine excluding `Paid`, `Paid & Stipend`, positive-fee inconsistencies, expired listings, under-scrutiny companies, non-published companies, and disabled applications while preserving unknown-eligibility distinctions.
- Actionable-only Telegram HTML notifications with IST timestamps, direct `https://vtu.internyet.in/internships/{slug}` links, consolidated company scrutiny clearance alerts, and cross-trigger `internship_eligible:{id}` deduplication.
- 5-minute (`300s`) incremental polling with company-prioritized rolling reconciliation (`24` requests/cycle), `X-RateLimit-Remaining` reserve guard, `HTTP 429` `Retry-After` handling, and automatic `2026-12-31` cutoff.
- Automated `pytest` suite (`42` offline unit tests with mocked transports and Telegram responses) and full project documentation (`README.md`, `docs/*`, `PROJECT_HANDOVER.md`).
