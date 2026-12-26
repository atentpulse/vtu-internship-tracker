# Troubleshooting Guide

## 1. Avoiding Duplicate Monitoring Processes
- **Symptom:** Two processes write to `data/vtu_tracker.db` or send duplicate HTTP requests.
- **Check:** Only run one `python -m vtu_tracker run` process at a time. Check status safely without starting another loop:
  ```powershell
  .\.venv\Scripts\python.exe -m vtu_tracker status
  ```
- **Clean restart:** Press `Ctrl+C` once in the active terminal, wait for `Monitoring loop stopped cleanly.`, then start `.\.venv\Scripts\python.exe -m vtu_tracker run`.

## 2. Telegram Alerts Not Arriving
- Verify `.env` has non-empty `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, and `TELEGRAM_ENABLED=true`.
- Confirm you sent `/start` to your bot in Telegram, then run:
  ```powershell
  .\.venv\Scripts\python.exe -m vtu_tracker test-telegram
  ```
- Remember that **suppressed events** (count updates, `Published -> Re-submitted`, `Paid` listings, under-scrutiny companies, metadata updates) are intentionally logged in `logs/vtu_tracker.log` and SQLite `change_events` without sending Telegram messages.

## 3. Rate Limit Pauses (`HTTP 429` or `X-RateLimit-Remaining`)
- **Symptom:** Logs show `Rate limited (HTTP 429)` or `Stopping proactively to respect X-RateLimit-Remaining`.
- **Behaviour:** The tracker pauses cleanly for the current cycle and waits until the later of the next normal monotonic start target and cycle completion + `Retry-After`. A persisted cooldown protects restart and the reserve guard allows a new probe only after the verified 60-second window. If this happens frequently, increase `REQUEST_DELAY_SECONDS` (e.g., `2.0`) or lower `RECONCILE_PAGES_PER_RUN` in `.env`.

## 4. Access Restricted (`HTTP 401`, `403`, `451`, or HTML Challenge)
- **Symptom:** Monitoring stops immediately with exit code `2` and sends a Telegram alert (`Access Restricted / Session Expired`).
- **Resolution:** Check whether `https://vtu.internyet.in/internships` is reachable in a normal browser. Never attempt to bypass CAPTCHAs or portal restrictions.

## 5. `Baseline is not completed yet` Error
- **Symptom:** `once` or `run` refuses to start on a fresh database.
- **Resolution:** Run `.\.venv\Scripts\python.exe -m vtu_tracker baseline` once first so initial records populate SQLite without sending alert floods.

## 6. Monitoring Stopped After December 31, 2026
- **Symptom:** Logs report `Monitoring end date (2026-12-31) has passed.`
- **Resolution:** This is intentional cutoff behaviour (`MONITORING_END_DATE=2026-12-31` in `.env`).

## Abnormal cycle timing or pending notifications

- `status` is read-only and reports the latest measured timing, pending/uncertain period state and suspect stale count after migration. Check expected vs actual start and wall/monotonic drift in `cycle_timing`. A late cycle may indicate system sleep, scheduler starvation or clock adjustment; software cannot prevent sleep.
- An explicit failed Telegram delivery remains pending; a timed-out or interrupted send may already have reached Telegram and is marked uncertain rather than automatically duplicated. Verify receipts/chat history before deciding how to handle uncertainty.
- Avoid manually deleting cached listings or eligibility keys. Two missing stable-layout sweeps only indicate suspicion, and fresh sightings clear the flag. Follow [deployment and rollback](RELIABILITY_DEPLOYMENT.md) for the offline upgrade.
