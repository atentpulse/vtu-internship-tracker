# Testing Guide

All automated tests run offline with mocked HTTP transports, temporary SQLite databases (`tmp_path`), and mocked Telegram endpoints so they never touch your live database, `.env`, or external APIs.

---

## Running the Test Suite

```powershell
.\.venv\Scripts\python.exe -m pytest -v
```

Latest verified result: **76 passed in 4.32s** (42 existing tests plus 34 reliability regressions, all offline).

---

## Test Coverage by Module

| Test File | Tests | Scope Covered |
| --- | --- | --- |
| [test_client.py](../tests/test_client.py) | 12 | Secret log redaction, `newest_first`/`oldest_first` + pinned-ID median listing order detection, `meta.pagination.last_page` parsing, `Retry-After` seconds & HTTP-date parsing, `401` immediate stop, `X-RateLimit-Remaining` reserve pause, `429` recovery & limit exceeded, per-run budget enforcement, type filter URL extraction, public mode without Playwright, HTML restriction detection. |
| [test_db.py](../tests/test_db.py) | 2 | SQLite schema roundtrip, notification deduplication, and `get_status_breakdown()` with verified vs ambiguous company-internship links. |
| [test_diff.py](../tests/test_diff.py) | 4 | New internship & `null` `total_positions`, internship field diffs, company scrutiny/status/count diffs, dict-shaped company `status` normalization. |
| [test_filters.py](../tests/test_filters.py) | 9 | Type normalization, numeric/string fee parsing, deadline expiry, Free/Stipend role-agnostic matching, Paid/Paid & Stipend exclusion, positive-fee inconsistency warning & exclusion, null fee unverified flag, expired & applied exclusion (`None` allowed), company `is_under_scrutiny` / `Published` / `is_application_enabled` validation. |
| [test_monitor.py](../tests/test_monitor.py) | 10 | Zero-flood baseline, pre-baseline refusal, all 4 actionable triggers + suppression rules (still recording suppressed events in SQLite), server-side filter queries, `401` daemon stop, `.env` credential preservation, public `internship_applied=None` + end-date cutoff, `status` output & per-filter listing orders, 25-request budget-safe reconciliation. |
| [test_telegram.py](../tests/test_telegram.py) | 5 | UTC-to-IST timestamp conversion, `NEW FREE INTERNSHIP`, `STIPEND INTERNSHIP NOW ELIGIBLE`, consolidated `COMPANY CLEARED SCRUTINY`, and cross-trigger eligibility-period deduplication. |
| [test_reliability.py](../tests/test_reliability.py) | 34 | Multiple eligibility episodes, durable retries/uncertain sends, restart, company publication/app/scrutiny restoration, deadline/type changes, transactional rollback, legacy migration and read-only status, scheduling drift/overrun/suspension, request budget/reserve/Retry-After, pagination coverage, singleton lock and isolated backup/restore. |

A separate disposable SQLite backup of the live database was created through a `mode=ro` connection and migrated offline. It retained 1,048 internships, 1,332 companies, 26 runs, 2,389 events and 3 historical notifications. The migration quietly seeded 440 eligible and 608 ineligible records; a second migration seeded zero. Zero pending alerts or mock HTTP calls; `quick_check=ok`, no foreign key violations. The disposable copy was cleaned up; the live schema remained unchanged.
