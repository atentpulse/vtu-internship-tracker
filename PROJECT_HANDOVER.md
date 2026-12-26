# Project Handover — VTU Internship Tracker

## Current Operational State

- **Mode:** Unauthenticated read-only public API monitoring (`VTU_AUTH_MODE=public`)
- **Database:** `data/vtu_tracker.db` (SQLite WAL mode)
- **Baseline:** Completed (`133` pages processed: `1,048` internships [`762` Free, `286` Stipend], `1,332` companies [`939` under scrutiny at baseline])
- **Latest Observed Normal Cycle:** `24` requests (`9` incremental + `15` rolling reconciliation) completed in `54` seconds on a `300`-second (`5`-minute) interval
- **Scheduled End Date:** `2026-12-31` (`MONITORING_END_DATE=2026-12-31`)
- **Telegram Delivery:** Verified live; configured via `.env` (kept untracked)

---

## Day-to-Day Operations (Windows PowerShell)

```powershell
cd path\to\vtu-internship-tracker
.\.venv\Scripts\Activate.ps1
```

- **Check database & breakdown without making API requests:**
  ```powershell
  .\.venv\Scripts\python.exe -m vtu_tracker status
  ```
- **Start continuous 5-minute monitoring (only run one instance):**
  ```powershell
  .\.venv\Scripts\python.exe -m vtu_tracker run
  ```
- **Stop monitoring gracefully:**
  Press `Ctrl+C` once in the active terminal and wait for `Monitoring loop stopped cleanly.`
- **Verify Telegram bot connectivity:**
  ```powershell
  .\.venv\Scripts\python.exe -m vtu_tracker test-telegram
  ```
- **Run offline automated tests:**
  ```powershell
  .\.venv\Scripts\python.exe -m pytest -v
  ```

---

## Configuration Keys (`.env`)

All credentials live strictly in `.env` (excluded by `.gitignore`). Safe template values are documented in [.env.example](.env.example):

- `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `TELEGRAM_ENABLED`
- `VTU_AUTH_MODE=public`
- `ALLOWED_INTERNSHIP_TYPES=Free,Stipend`
- `POLL_INTERVAL_SECONDS=300`
- `MAX_REQUESTS_PER_RUN=25`, `INCREMENTAL_PAGES_PER_CHECK=3`, `RECONCILE_EVERY_N_RUNS=1`, `RECONCILE_PAGES_PER_RUN=15`, `PRIORITIZE_COMPANY_RECONCILIATION=true`
- `RATE_LIMIT_RESERVE_REMAINING=15`
- `MONITORING_END_DATE=2026-12-31`

---

## License Recommendation

No `LICENSE` file has been added yet pending your approval. For a public GitHub portfolio repository, the **MIT License** is recommended because it is concise, widely recognized, and permits reuse with attribution while disclaiming warranty.
