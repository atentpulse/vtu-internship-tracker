# Reliability upgrade — audit, deployment and rollback

**26 December 2026 — staged for approval, not deployed.** The currently running legacy tracker, production database and `.env` must not be changed until Ashik approves deployment. Do not run `baseline`, `once`, `test-telegram`, or a second monitor during the upgrade.

## Findings and scope

- Cycle #19 recorded company count decreases (`16 -> 15`, `9 -> 8`); #21 recorded `Published -> Re-submitted` and a shortened deadline (`31 -> 27 December`). These are properly suppressed by the actionable-only policy; no deadline-shortening alert was added.
- The legacy permanent `internship_eligible:{id}` receipt and constant `became_eligible` event key could suppress a legitimate second reopening. The old previous-state evaluation ignored verified company records, and company alerts only handled scrutiny clearance.
- Legacy scheduling waited 300 seconds **after completion**, rather than targeting start-to-start cadence. The abnormal gaps of 730 and 557 seconds occurred between cycles, not in their 51/47-second API executions. Both cycles had 24 requests for 24 pages with no recorded error. No actual network retry or rate-limit evidence was found. Windows System Event Log access was denied, so the cause of excess delay (sleep, suspension, starvation, clock change) remains unconfirmed.
- A later read-only snapshot at cycle #25 (17:30:27 IST) proved **90 of the earlier 97** baseline-only listings were subsequently observed by ordinary reconciliation. Six Free and one Stipend remained unrefreshed. The Free cursor had wrapped to page 5 and the Free feed had decreased from 43 to 42 pages. Three unrefreshed Free listings still passed the local filter:
  - `2308`, Web Development Intern, EtherX Innovations Pvt Ltd (count `5 -> 0`).
  - `5975`, Embedded Systems, Internsloom Private Limited (count `7 -> 5`).
  - `17245`, Digital Marketing, Internsloom Private Limited (same count change).
  All three have cached deadline 31 December. Count reductions strongly suggest withdrawal, but aggregate counts and mutable pagination do not prove the specific listings were removed. The other four are `2307`, `2309`, `10464` (expired) and `4808` (under scrutiny). No extra portal requests were made to investigate them.

## Upgrade behavior

1. `internship_eligibility` holds the latest numbered eligibility period, effective eligibility, exclusion reason, durable delivery state and actionable event reference. A verified opening increments the period; same-period observations and company/feed detections share `internship_eligible:{id}:period:{n}`. Snapshot, events, and pending period are written in one SQLite transaction. Existing eligible snapshots are seeded quietly (legacy sent receipts retained); past ineligible snapshots may alert on a subsequent verified opening. Historical failed receipts are retained but not blindly replayed because their eligibility episodes are unknown.
2. Company scrutiny, publication and explicit application-enabled changes re-evaluate affected listings using previous and current effective company state. Verified company signals take precedence over stale embedded signals; if a verified company field is absent, the embedded field is used. New eligible internships, deadline extensions, fee/category changes and other verified reopenings enqueue the same period. Missing signals alone do not establish a previously explicit closure has been reversed. No generic company/metadata notifications. Company lookup remains bounded, uses the verified scoped endpoint and consumes the existing per-cycle cap. Local fallback is last-known information, not live seat availability.
3. Pending alerts are re-evaluated and delivered after page processing. A confirmed rejection/connection-not-established failure remains pending for a later cycle; Telegram 429 cooldown is persisted. A timeout, malformed acknowledgement or interruption in flight may have reached Telegram: mark it `uncertain`, log and do not automatically resend. Telegram does not provide a caller idempotency key, so exactly-once delivery across such an ambiguous crash is impossible; review the chat and receipt evidence before any manual intervention. Successful grouped deliveries commit all included period receipts together; oversized groups are split rather than silently marking omitted listings sent.
4. The scheduler uses monotonic time and a five-minute start-to-start target. A 50-second cycle normally waits approximately 250 seconds. A late wake anchors the next cycle to the actual start; an overrun waits a fresh interval; no catch-up burst. `cycle_timing` records expected/actual UTC starts, monotonic drift and execution duration, and wall-clock drift. Logs flag >10-second start drift or wall/monotonic disagreement. Software cannot prevent Windows sleep. Retry-After is respected from completion and persisted across restarts; per-attempt request caps and reserve guard remain active. Updated CLI writers share an OS-held singleton lock (the old version does not participate). An existing completed legacy database refuses normal writer commands until explicit, confirmed offline migration.
5. `feed_coverage` records explicit page coverage and seen IDs over a stable pagination layout. Changing totals/page size reset evidence; wrong/short/missing-metadata pages don't count. One completed sweep without a sighting records absence; two consecutive full stable-metadata sweeps are **suspect**, not unavailable. Actual observation through any path clears suspicion. A suspect cached-only pending alert waits for a new observation. No listings are deleted or marked unavailable; offset pagination can move between requests even with stable totals.

## Approval-only deployment (Windows PowerShell)

Do not execute these steps while the old monitor is running. In the active terminal, press **Ctrl+C once** and wait for `Monitoring loop stopped cleanly.` Verify the process list; if process inspection is unavailable, manually confirm the old terminal has exited. Do not forcibly terminate another process.

```powershell
Set-Location 'C:\Users\ashik\OneDrive\Desktop\vtu'
Get-CimInstance Win32_Process |
  Where-Object { $_.CommandLine -match '-m\s+vtu_tracker\s+(run|once|baseline|migrate)\b' } |
  Select-Object ProcessId, Name
# Continue only when the output is empty and the previous monitor is stopped.

$EnvHash = (Get-FileHash -LiteralPath '.env' -Algorithm SHA256).Hash
$BackupDir = Join-Path (Get-Location).Path ('data\backup-' + (Get-Date -Format 'yyyyMMdd-HHmmss'))
New-Item -ItemType Directory -Path $BackupDir -ErrorAction Stop | Out-Null
$env:VTU_BACKUP_DIR = $BackupDir
@'
from contextlib import closing
from pathlib import Path
import os, sqlite3
source = Path('data/vtu_tracker.db').resolve()
target = Path(os.environ['VTU_BACKUP_DIR']) / 'pre-upgrade.db'
with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as src:
    src.execute('PRAGMA query_only=ON')
    with closing(sqlite3.connect(target)) as dest:
        src.backup(dest)
        assert dest.execute('PRAGMA quick_check').fetchone()[0] == 'ok'
        assert dest.execute("SELECT value_json FROM portal_state WHERE key='baseline_completed'").fetchone()[0] == 'true'
print('Verified SQLite backup:', target)
'@ | .\.venv\Scripts\python.exe -B -
if ($LASTEXITCODE -ne 0) { throw 'Backup failed; do not migrate.' }
```

Keep the printed backup path safe. SQLite backup captures a consistent snapshot including committed WAL contents; do not copy only the raw `.db` file while SQLite is active.

```powershell
.\.venv\Scripts\python.exe -B -m vtu_tracker migrate --confirm-stopped
if ($LASTEXITCODE -ne 0) { throw 'Migration failed; do not start monitor.' }
if ((Get-FileHash -LiteralPath '.env' -Algorithm SHA256).Hash -ne $EnvHash) { throw '.env changed; stop.' }
.\.venv\Scripts\python.exe -B -m vtu_tracker status
# Check baseline completed, existing counts, pending=0 on first migration,
# and the migration log quick_check=ok. No baseline or test alert is needed.
.\.venv\Scripts\python.exe -B -m vtu_tracker run
```

Observe the existing log and read-only `status` from a separate terminal. Normal starts should be roughly 300 seconds apart; the usual 24 requests still fit within the 25-request cap. A normal cycle is about 50–55 seconds based on legacy observations (not a new live benchmark). Look for `Cycle timing`, execution duration, queued/delivery warnings and stable cursors. Do not start another tracker.

## Approval-only rollback

Stop the updated tracker gracefully and verify no monitoring process remains. Preserve the **post-upgrade** database before restoring the known-good backup. Set `$BackupDir` to the exact directory printed during deployment, not a guessed path.

```powershell
Set-Location 'C:\Users\ashik\OneDrive\Desktop\vtu'
# If opening a new terminal, set the exact backup directory from deployment:
# $BackupDir = 'C:\Users\ashik\OneDrive\Desktop\vtu\data\backup-YYYYMMDD-HHMMSS'
if (-not (Test-Path -LiteralPath (Join-Path $BackupDir 'pre-upgrade.db'))) { throw 'Missing pre-upgrade backup' }
$env:VTU_BACKUP_DIR = $BackupDir
@'
from contextlib import closing
from pathlib import Path
from datetime import datetime
import os, sqlite3
folder = Path(os.environ['VTU_BACKUP_DIR']).resolve()
live = Path('data/vtu_tracker.db').resolve()
pre = folder / 'pre-upgrade.db'
archive = folder / ('post-upgrade-' + datetime.now().strftime('%Y%m%d-%H%M%S') + '.db')
with closing(sqlite3.connect(pre.as_uri() + '?mode=ro', uri=True)) as check:
    assert check.execute('PRAGMA quick_check').fetchone()[0] == 'ok'
with closing(sqlite3.connect(live.as_uri() + '?mode=ro', uri=True)) as upgraded:
    with closing(sqlite3.connect(archive)) as saved:
        upgraded.backup(saved)
        assert saved.execute('PRAGMA quick_check').fetchone()[0] == 'ok'
with closing(sqlite3.connect(pre.as_uri() + '?mode=ro', uri=True)) as src:
    with closing(sqlite3.connect(live)) as dst:
        src.backup(dst)
        assert dst.execute('PRAGMA quick_check').fetchone()[0] == 'ok'
        assert dst.execute("SELECT value_json FROM portal_state WHERE key='baseline_completed'").fetchone()[0] == 'true'
print('Restored pre-upgrade DB; retained post-upgrade archive:', archive)
'@ | .\.venv\Scripts\python.exe -B -
if ($LASTEXITCODE -ne 0) { throw 'Rollback restore failed; do not restart.' }

# Commit the verified upgrade before deployment; then select the known legacy revision.
git status --short
git switch --detach 51c09be
if ($LASTEXITCODE -ne 0) { throw 'Source rollback failed; do not restart.' }
.\.venv\Scripts\python.exe -B -m vtu_tracker status
.\.venv\Scripts\python.exe -B -m vtu_tracker run
```

Restoring the pre-upgrade snapshot rolls back monitoring records, notifications and cursors acquired after backup. The separate post-upgrade archive preserves this history for diagnosis; the legacy tracker may rediscover opportunities or send duplicate alerts from the intervening window. Do not merge databases or manually alter notification keys. To return to the committed upgrade later, stop the tracker, `git switch main`, repeat the backup/migration procedure, and obtain approval again.
