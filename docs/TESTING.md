# Testing Guide

All automated tests run offline with mocked HTTP transports, temporary SQLite databases (`tmp_path`), and mocked Telegram endpoints so they never touch your live database, `.env`, or external APIs.

---

## Running the Test Suite

```powershell
.\.venv\Scripts\python.exe -m pytest -v
```

Latest verified result: **42 passed in 2.34s**.

---

## Test Coverage by Module

| Test File | Tests | Scope Covered |
| --- | --- | --- |
| [test_client.py](../tests/test_client.py) | 12 | Secret log redaction, `newest_first`/`oldest_first` + pinned-ID median listing order detection, `meta.pagination.last_page` parsing, `Retry-After` seconds & HTTP-date parsing, `401` immediate stop, `X-RateLimit-Remaining` reserve pause, `429` recovery & limit exceeded, per-run budget enforcement, type filter URL extraction, public mode without Playwright, HTML restriction detection. |
| [test_db.py](../tests/test_db.py) | 2 | SQLite schema roundtrip, notification deduplication, and `get_status_breakdown()` with verified vs ambiguous company-internship links. |
| [test_diff.py](../tests/test_diff.py) | 4 | New internship & `null` `total_positions`, internship field diffs, company scrutiny/status/count diffs, dict-shaped company `status` normalization. |
| [test_filters.py](../tests/test_filters.py) | 9 | Type normalization, numeric/string fee parsing, deadline expiry, Free/Stipend role-agnostic matching, Paid/Paid & Stipend exclusion, positive-fee inconsistency warning & exclusion, null fee unverified flag, expired & applied exclusion (`None` allowed), company `is_under_scrutiny` / `Published` / `is_application_enabled` validation. |
| [test_monitor.py](../tests/test_monitor.py) | 10 | Zero-flood baseline, pre-baseline refusal, all 4 actionable triggers + suppression rules (still recording suppressed events in SQLite), server-side filter queries, `401` daemon stop, `.env` credential preservation, public `internship_applied=None` + end-date cutoff, `status` output & per-filter listing orders, 25-request budget-safe reconciliation. |
| [test_telegram.py](../tests/test_telegram.py) | 5 | UTC-to-IST timestamp conversion, `NEW FREE INTERNSHIP`, `STIPEND INTERNSHIP NOW ELIGIBLE`, consolidated `COMPANY CLEARED SCRUTINY`, and cross-trigger `internship_eligible:{id}` deduplication. |
