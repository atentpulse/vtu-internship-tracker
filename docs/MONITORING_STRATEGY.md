# Monitoring Strategy & Detection Latency Analysis

## Design Overview

To stay well below the portal's verified **`300` requests / `60`-second** rate limit without repeatedly scanning all `133` pages every cycle, the tracker splits each 5-minute (`300s`) cycle into **Incremental Monitoring (Phase A)** and **Company-Prioritized Rolling Reconciliation (Phase B)**.

---

## Cycle Anatomy (24 Requests / 5 Minutes)

With `POLL_INTERVAL_SECONDS=300`, `MAX_REQUESTS_PER_RUN=25`, `INCREMENTAL_PAGES_PER_CHECK=3`, `RECONCILE_EVERY_N_RUNS=1`, `RECONCILE_PAGES_PER_RUN=15`, and `PRIORITIZE_COMPANY_RECONCILIATION=true`:

1. **Phase A1 — Companies Incremental (`3` requests):** Fetches pages `1–3` of `companies`. If an existing company restores eligibility (scrutiny clears, status becomes Published, applications re-enable), the tracker inspects SQLite and fetches bounded `GET .../internships?company_id={id}` within the request cap. Pending eligible periods are shared across paths and delivered after scanning.
2. **Phase A2 — Internships Incremental (`6` requests):** Fetches pages `1–3` of `internship_type=Free` and pages `1–3` of `internship_type=Stipend`.
3. **Phase B — Weighted Rolling Reconciliation (`15` requests):** Allocates remaining budget proportionally with a `3x` weight on `companies`:
   - `Companies`: **`12` older pages** per cycle (`pages 4..74`)
   - `Free internships`: **`2` older pages** per cycle (`pages 4..43`)
   - `Stipend internships`: **`1` older page** per cycle (`pages 4..16`)
4. **Cursor Safety:** Each feed's `reconcile_cursor` is advanced in SQLite **after each page completes**, so a cycle interrupted by `Ctrl+C`, `RateLimitError`, or `RequestBudgetExceeded` resumes on the exact next page with zero skipped pages.

**Legacy observed normal cycle performance:** `24` requests executed sequentially in **`54` seconds**. The updated scheduler targets **300 seconds start-to-start** (about 246 seconds idle after a 54-second cycle), rather than a 300-second post-completion sleep. This is tested offline, not yet deployed. Retries count toward the request cap; longer Retry-After extends the wait.

Late wakes and execution overruns never cause catch-up bursts. Expected/actual start, monotonic execution duration and scheduling drift are persisted in `cycle_timing`. Wall/monotonic divergence and >10-second delays are logged as possible interruption or clock adjustments, not a definitive sleep diagnosis.

The normal page schedule also accumulates conservative full-sweep freshness evidence. Pagination changes reset incomplete coverage; two stable complete sweeps without a sighting flag a suspect cached listing, never unavailable. Actual observations clear suspicion without additional requests.

---

## Detection Latency: Measured vs Estimated

| Event Type | Expected Latency | Basis & Caveats |
| --- | --- | --- |
| **Newly published company** (pages 1–3) | ~5–6 minutes (estimated) | Verified `newest_first` order (`id` DESC); polled every `300s`. |
| **Newly published Free / Stipend internship** (pages 1–3) | ~5–6 minutes (estimated) | Verified `newest_first` order; applies even if an older company posts a new listing after clearing scrutiny. |
| **Recent company clearing scrutiny** (pages 1–3) | ~5–6 minutes (estimated) | Checked in Phase A1 every `300s`. |
| **Older company clearing scrutiny** (pages 4–74) | ~15–18 min avg, ~30–35 min worst-case (estimated) | `71` older pages swept at `12` pages/cycle (`ceil(71/12) = 6` cycles × `5 min`). |
| **Older internship becoming eligible** (e.g., fee reduced to `0`) | ~65–100 min worst-case (estimated) | Swept continuously at `2` Free / `1` Stipend pages per 5-minute cycle. |

### Why Older-Company Scrutiny Clearance Cannot Be Guaranteed Within 10 Minutes
- Live API inspection confirmed neither `/companies` nor `/internships` exposes `updated_at` filters, `updated_at` sorting, `is_under_scrutiny` filters, or a delta endpoint.
- Companies are ordered strictly by `id` DESC (with `id=506` pinned first), and `937` of `939` under-scrutiny companies sit on older pages `4–74` (`id < 12000`).
- Therefore, guaranteeing `< 10` minute detection on older companies would require scanning all `74` company pages every `< 10` minutes, trading away incremental efficiency.

---

## Scheduled Cutoff

- `MONITORING_END_DATE=2026-12-31` stops `once` and `run` automatically starting `2027-01-01`, logging completion and sending a single deduplicated Telegram notice.
