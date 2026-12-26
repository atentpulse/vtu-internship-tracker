# VTU Public API Reference (Observed Behaviour)

All endpoints below were verified through normal unauthenticated browser traffic and read-only HTTP `GET` requests against `https://vtuapi.internyet.in/api/v2`.

---

## Robots & Access Rules

- **`https://vtuapi.internyet.in/robots.txt`:** `HTTP 200`
  ```text
  User-agent: *
  Disallow:
  ```
- **`https://vtu.internyet.in/robots.txt`:** `HTTP 404`
- **Public Access:** `internships`, `companies`, and company-scoped `internships?company_id=...` return `HTTP 200` JSON without cookies or bearer tokens. Endpoints tied to personal sessions (`/api/v2/user`, `/api/v2/auth/refresh`) return `HTTP 401` and are never called by the tracker.

---

## Rate-Limit Headers (Measured)

- `X-RateLimit-Limit: 300`
- `X-RateLimit-Remaining: <int>`
- **Verified Window:** `60` seconds (`300` requests/minute), verified by waiting `62s` and observing `X-RateLimit-Remaining` reset from `298` back to `299`.

---

## Endpoints

### 1. Internships List
- **URL:** `GET https://vtuapi.internyet.in/api/v2/internships`
- **Verified Query Parameters:**
  - `page=<int>` (1-indexed, `18` records/page)
  - `internship_type=Free` (observed `43` pages, `764` records at verification)
  - `internship_type=Stipend` (observed `16` pages, `286` records at verification)
  - `company_id=<int>` (observed on `/companies/{slug}` detail pages; returns internships scoped to that company)
  - `sort_by=latest|oldest` (default matches `latest` / `newest_first`)
- **Pagination Metadata (`meta`):**
  ```json
  {
    "version": "v2",
    "server_time": "2026-12-26T09:06:10+00:00",
    "pagination": {
      "current_page": 1,
      "last_page": 43,
      "per_page": 18,
      "total": 764,
      "has_more": true
    },
    "links": {
      "next": "https://vtuapi.internyet.in/api/v2/internships?page=2",
      "prev": null
    }
  }
  ```
- **Observed Internship Fields:**
  `id`, `title`, `slug`, `type`, `fee`, `stipend`, `deadline`, `duration`, `work_mode`, `city`, `description`, `total_positions`, `is_job_offer`, `job_offer_package`, `internship_applied`, `internship_saved`, `image`, `company`.
- **Embedded `company` Object:**
  `name`, `slug`, `logo`, `is_application_enabled`, `is_under_scrutiny`, `status` (`{"value": int, "label": str, "color": str}`).

### 2. Companies List
- **URL:** `GET https://vtuapi.internyet.in/api/v2/companies`
- **Verified Query Parameters:** `page=<int>`, `sort_by=latest|oldest` (`74` pages, `1,332` records at verification)
- **Observed Company Fields:**
  `id`, `name`, `slug`, `domain`, `city`, `state`, `country`, `company_size`, `logo`, `internships_count`, `is_under_scrutiny`, `status` (`{"value": int, "label": "Published" | "Re-submitted", "color": str}`).

---

## Important Data Caveats

1. **No `updated_at` or Scrutiny Filter:** Neither endpoint exposes `updated_at` filtering/sorting or `is_under_scrutiny` filtering. Listing order is strictly `id` DESC (with `id=506` pinned first on page 1).
2. **`total_positions`:** Often `null`; represents listed capacity, **never** remaining seats.
3. **`internship_applied`:** Unauthenticated requests return `false` regardless of the user's actual portal applications; the tracker overrides this to `None` (unknown) in `public` mode.
4. **Application Links:** Public portal card URLs use `https://vtu.internyet.in/internships/{slug}`.
