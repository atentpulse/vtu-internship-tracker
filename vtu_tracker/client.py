"""Playwright-backed VTU portal client, traffic inspector, and rate-limited fetcher."""

from __future__ import annotations

import json
import logging
import random
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

from vtu_tracker.config import TrackerConfig
from vtu_tracker.models import CompanyRecord, InternshipRecord, PaginationInfo

logger = logging.getLogger("vtu_tracker.client")


class TrackerClientError(Exception):
    """Base error for VTU portal API client."""


class AuthenticationError(TrackerClientError):
    """Raised when access is restricted, session is missing/expired, or portal returns 401/403/CAPTCHA."""


class RateLimitError(TrackerClientError):
    """Raised when HTTP 429 exceeds retry budget or backoff limit."""

    def __init__(self, message: str, retry_after_seconds: Optional[float] = None) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


class RequestBudgetExceeded(TrackerClientError):
    """Raised when per-run request cap is reached."""


@dataclass(frozen=True)
class ApiPageResult:
    """Parsed page response from VTU API."""

    records: list[dict[str, Any]]
    pagination: PaginationInfo
    raw_payload: dict[str, Any]


@dataclass(frozen=True)
class TrafficInspectionResult:
    """Non-secret metadata discovered from normal authenticated browser traffic."""

    internships_endpoint: Optional[str] = None
    companies_endpoint: Optional[str] = None
    uses_bearer_auth: bool = False
    uses_cookie_auth: bool = False
    observed_api_endpoints: tuple[str, ...] = ()
    observed_type_filter_params: tuple[dict[str, Any], ...] = ()


def extract_type_filter_params_from_url(raw_url: str) -> Optional[dict[str, Any]]:
    """
    Extract verified internship type-filter query params from an observed browser API URL.
    Ignores pagination ('page') and returns a param dict only if Free/Stipend filter values
    were actually observed in the query string.
    """
    parsed = urlparse(raw_url)
    qs = parse_qs(parsed.query, keep_blank_values=False)
    qs.pop("page", None)
    if not qs:
        return None

    matched_params: dict[str, Any] = {}
    has_type_value = False
    for key, values in qs.items():
        if not values:
            continue
        tokens: list[str] = []
        for val in values:
            for part in val.split(","):
                norm = " ".join(part.strip().split()).lower()
                if norm:
                    tokens.append(norm)
        if any(tok in {"free", "stipend"} for tok in tokens):
            has_type_value = True
            matched_params[key] = values[0] if len(values) == 1 else values
        elif "type" in key.lower():
            matched_params[key] = values[0] if len(values) == 1 else values

    return matched_params if (has_type_value and matched_params) else None


def normalize_endpoint_url(raw_url: str) -> str:
    """Strip query string and fragment to obtain base endpoint URL."""
    parsed = urlparse(raw_url)
    return urlunparse((parsed.scheme, parsed.netloc, parsed.path.rstrip("/"), "", "", ""))


def parse_retry_after(
    header_value: Optional[str],
    now: Optional[datetime] = None,
) -> Optional[float]:
    """Parse HTTP Retry-After header (seconds or HTTP-date) into delay seconds."""
    if not header_value:
        return None
    text = header_value.strip()
    if not text:
        return None
    try:
        seconds = float(text)
        return max(0.0, seconds)
    except ValueError:
        pass
    try:
        target_dt = parsedate_to_datetime(text)
        if target_dt.tzinfo is None:
            target_dt = target_dt.replace(tzinfo=timezone.utc)
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        delta = (target_dt.astimezone(timezone.utc) - current.astimezone(timezone.utc)).total_seconds()
        return max(0.0, delta)
    except (TypeError, ValueError):
        return None


def _extract_timestamp(record: dict[str, Any]) -> Optional[str]:
    for key in ("created_at", "published_at", "updated_at"):
        val = record.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def detect_listing_order(
    first_page_records: list[dict[str, Any]],
    last_page_records: list[dict[str, Any]],
    total_pages: Optional[int],
) -> str:
    """
    Determine listing order by comparing page 1 vs last page records.
    Returns one of: 'newest_first', 'oldest_first', 'single_page', 'unknown'.
    """
    if total_pages is not None and total_pages <= 1:
        return "single_page"
    if not first_page_records or not last_page_records:
        return "unknown"

    first_ts = _extract_timestamp(first_page_records[0])
    last_ts = _extract_timestamp(last_page_records[-1])
    if first_ts and last_ts and first_ts != last_ts:
        return "newest_first" if first_ts > last_ts else "oldest_first"

    first_ids = [int(r["id"]) for r in first_page_records if "id" in r]
    last_ids = [int(r["id"]) for r in last_page_records if "id" in r]
    if first_ids and last_ids:
        max_first = max(first_ids)
        min_first = min(first_ids)
        max_last = max(last_ids)
        min_last = min(last_ids)
        if min_first > max_last:
            return "newest_first"
        if max_first < min_last:
            return "oldest_first"
        # Fallback for pages with 1-2 pinned/featured records at top of page 1
        median_first = sorted(first_ids)[len(first_ids) // 2]
        median_last = sorted(last_ids)[len(last_ids) // 2]
        if median_first > median_last:
            return "newest_first"
        if median_first < median_last:
            return "oldest_first"

    return "unknown"


def run_manual_login_and_inspect(config: TrackerConfig) -> TrafficInspectionResult:
    """
    Launch headed persistent Playwright browser so the user can manually log in
    to the VTU portal. Passively inspects normal browser traffic to vtuapi.internyet.in
    to verify the exact company endpoint and auth mechanism without logging tokens.
    """
    from playwright.sync_api import sync_playwright

    config.ensure_directories()

    observed_endpoints: set[str] = set()
    observed_type_filters: list[dict[str, Any]] = []
    seen_filter_sigs: set[str] = set()
    discovered_internships: Optional[str] = None
    discovered_companies: Optional[str] = None
    uses_bearer = False
    uses_cookies = False

    api_host = urlparse(config.api_base_url).netloc.lower()

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=str(config.browser_profile_dir),
            headless=False,
        )
        try:
            page = context.pages[0] if context.pages else context.new_page()

            def on_request(request: Any) -> None:
                nonlocal discovered_internships, discovered_companies, uses_bearer, uses_cookies
                url = request.url
                parsed = urlparse(url)
                if api_host and api_host not in parsed.netloc.lower():
                    return

                base_ep = normalize_endpoint_url(url)
                observed_endpoints.add(base_ep)

                headers = {k.lower(): v for k, v in request.headers.items()}
                if "authorization" in headers and headers["authorization"].lower().startswith("bearer "):
                    uses_bearer = True
                if "cookie" in headers:
                    uses_cookies = True

                lower_path = parsed.path.lower()
                if lower_path.endswith("/internships"):
                    discovered_internships = base_ep
                    filter_params = extract_type_filter_params_from_url(url)
                    if filter_params is not None:
                        sig = json.dumps(filter_params, sort_keys=True)
                        if sig not in seen_filter_sigs:
                            seen_filter_sigs.add(sig)
                            observed_type_filters.append(filter_params)
                elif lower_path.endswith("/companies"):
                    discovered_companies = base_ep

            page.on("request", on_request)
            logger.info("Opening %s in persistent browser for manual login...", config.portal_url)
            page.goto(config.portal_url, wait_until="domcontentloaded")

            print("\n=== VTU Portal Manual Login & Traffic Verification ===")
            print(f"1. Complete your login manually in the opened browser window ({config.portal_url}).")
            print("2. Navigate normally to Internships, select Free and Stipend in the official Type filter (if available), and navigate to Companies.")
            print("3. Once logged in and both sections have loaded, press ENTER here to save session & inspect findings.\n")
            input("Press ENTER after completing login and browsing Internships/Companies...")

            cookies = context.cookies()
            if cookies:
                uses_cookies = True

            logger.info(
                "Browser inspection complete. Observed %d API endpoint(s), %d type filter(s); bearer_auth=%s, cookies=%s",
                len(observed_endpoints),
                len(observed_type_filters),
                uses_bearer,
                uses_cookies,
            )
            return TrafficInspectionResult(
                internships_endpoint=discovered_internships,
                companies_endpoint=discovered_companies,
                uses_bearer_auth=uses_bearer,
                uses_cookie_auth=uses_cookies,
                observed_api_endpoints=tuple(sorted(observed_endpoints)),
                observed_type_filter_params=tuple(observed_type_filters),
            )
        finally:
            context.close()


class PortalApiClient:
    """
    Rate-limited read-only API client using the persistent Playwright browser session.

    Captures any SPA Authorization header strictly in memory during session initialization
    (never written to logs, files, or database) and shares persistent browser cookies.
    """

    def __init__(
        self,
        config: TrackerConfig,
        *,
        sleep_fn: Callable[[float], None] = time.sleep,
        transport: Optional[Any] = None,
        monotonic: Callable[[], float] = time.monotonic,
        follow_redirects: bool = True,
    ) -> None:
        self.config = config
        self._sleep = sleep_fn
        self._monotonic = monotonic
        self._external_transport = transport
        self._follow_redirects = follow_redirects
        self._playwright: Any = None
        self._context: Any = None
        self._in_memory_auth_header: Optional[str] = None
        self.requests_made: int = 0
        self.last_rate_limit: Optional[int] = None
        self.last_rate_remaining: Optional[int] = None
        self._rate_observed_at: Optional[float] = None

    def __enter__(self) -> "PortalApiClient":
        self.open()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def open(self) -> None:
        """
        Initialize client transport.
        In default 'public' mode, no browser launch or login is required.
        In 'playwright' mode, opens the persistent Playwright context.
        """
        if self._external_transport is not None or self.config.auth_mode == "public":
            return

        from playwright.sync_api import sync_playwright

        self.config.ensure_directories()
        self._playwright = sync_playwright().start()
        self._context = self._playwright.chromium.launch_persistent_context(
            user_data_dir=str(self.config.browser_profile_dir),
            headless=self.config.playwright_headless,
        )
        self._warm_session_and_capture_auth_in_memory()

    def close(self) -> None:
        """Close Playwright context cleanly."""
        if self._context is not None:
            try:
                self._context.close()
            finally:
                self._context = None
        if self._playwright is not None:
            try:
                self._playwright.stop()
            finally:
                self._playwright = None
        self._in_memory_auth_header = None

    def reset_run_budget(self) -> None:
        self.requests_made = 0

    def _record_rate_limit_headers(self, resp_headers: dict[str, str]) -> None:
        limit_raw = resp_headers.get("x-ratelimit-limit")
        rem_raw = resp_headers.get("x-ratelimit-remaining")
        if limit_raw is not None:
            try:
                self.last_rate_limit = int(limit_raw.strip())
            except ValueError:
                pass
        if rem_raw is not None:
            try:
                self.last_rate_remaining = int(rem_raw.strip())
                self._rate_observed_at = self._monotonic()
                if self.last_rate_remaining <= self.config.rate_limit_reserve_remaining * 2:
                    logger.warning(
                        "Approaching API rate limit: X-RateLimit-Remaining=%d (limit=%s)",
                        self.last_rate_remaining,
                        self.last_rate_limit if self.last_rate_limit is not None else "unknown",
                    )
            except ValueError:
                pass

    def _warm_session_and_capture_auth_in_memory(self) -> None:
        """
        Load portal entry page in the persistent context so if the SPA sends a
        Bearer token via JS/localStorage, it is captured strictly in memory for
        authenticated read-only API requests.
        """
        if self._context is None:
            return

        api_host = urlparse(self.config.api_base_url).netloc.lower()
        page = self._context.pages[0] if self._context.pages else self._context.new_page()

        def on_request(request: Any) -> None:
            if api_host and api_host not in urlparse(request.url).netloc.lower():
                return
            auth_val = request.headers.get("authorization")
            if auth_val and auth_val.lower().startswith("bearer "):
                self._in_memory_auth_header = auth_val

        page.on("request", on_request)
        try:
            page.goto(self.config.portal_url, wait_until="networkidle", timeout=20000)
        except Exception as exc:  # noqa: BLE001 - networkidle can time out on long-polling SPAs
            logger.debug("Portal warm-up completed with non-fatal wait note: %s", type(exc).__name__)
        finally:
            try:
                page.close()
            except Exception:  # noqa: BLE001
                pass

        logger.debug(
            "Session initialized (in-memory bearer header observed: %s)",
            self._in_memory_auth_header is not None,
        )

    def _apply_rate_limit_delay(self) -> None:
        if self.requests_made == 0:
            return
        jitter = random.uniform(0.0, self.config.request_jitter_seconds)
        delay = self.config.request_delay_seconds + jitter
        if delay > 0:
            self._sleep(delay)

    def _build_headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "Origin": self.config.portal_url,
            "Referer": f"{self.config.portal_url}/",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        }
        if self._in_memory_auth_header:
            headers["Authorization"] = self._in_memory_auth_header
        return headers

    def _raw_get(self, url: str) -> tuple[int, dict[str, str], Any]:
        """Execute GET request using injected transport, public HTTP GET, or Playwright context."""
        headers = self._build_headers()
        if self._external_transport is not None:
            return self._external_transport(url, headers, self.config.request_timeout_seconds)

        if self.config.auth_mode == "public":
            req = urllib.request.Request(url, headers=headers, method="GET")
            try:
                if self._follow_redirects:
                    response = urllib.request.urlopen(req, timeout=self.config.request_timeout_seconds)
                else:
                    class NoRedirect(urllib.request.HTTPRedirectHandler):
                        def redirect_request(self, req, fp, code, msg, headers, newurl):
                            return None
                    response = urllib.request.build_opener(NoRedirect()).open(
                        req, timeout=self.config.request_timeout_seconds)
                with response as resp:
                    status = resp.status
                    resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                    raw_text = resp.read().decode("utf-8", errors="replace")
            except urllib.error.HTTPError as err:
                status = err.code
                resp_headers = {k.lower(): v for k, v in err.headers.items()} if err.headers else {}
                raw_text = err.read().decode("utf-8", errors="replace") if err.fp else ""
            try:
                body: Any = json.loads(raw_text)
            except ValueError:
                body = raw_text
            return status, resp_headers, body

        if self._context is None:
            raise TrackerClientError("Client context is not open")

        response = self._context.request.get(
            url,
            headers=headers,
            timeout=self.config.request_timeout_seconds * 1000,
        )
        status = response.status
        resp_headers = {k.lower(): v for k, v in response.headers.items()}
        try:
            body = response.json()
        except Exception:  # noqa: BLE001
            body = response.text()
        return status, resp_headers, body

    def get_json(self, url: str) -> dict[str, Any]:
        """
        Perform a rate-limited, budget-enforced GET expecting a JSON object.
        Handles 401/403 immediately, respects 429 Retry-After, and backs off on 5xx/network errors.
        """
        attempt = 0
        while True:
            # Retries count as real requests, not merely successful pages.
            if self.requests_made >= self.config.max_requests_per_run:
                raise RequestBudgetExceeded(f"Per-run request budget reached ({self.config.max_requests_per_run})")
            if self.last_rate_remaining is not None and self.last_rate_remaining <= self.config.rate_limit_reserve_remaining:
                elapsed = self._monotonic() - self._rate_observed_at if self._rate_observed_at is not None else 0.0
                # The verified portal window is 60 seconds. Never reuse a stale
                # low remaining count indefinitely; allow one probe after the full window.
                if elapsed < 60.0:
                    raise RateLimitError(
                        f"Stopping proactively to respect X-RateLimit-Remaining={self.last_rate_remaining} "
                        f"(reserve={self.config.rate_limit_reserve_remaining}).", retry_after_seconds=60.0 - elapsed)
                self.last_rate_remaining = None
            self._apply_rate_limit_delay()
            self.requests_made += 1

            try:
                status, resp_headers, body = self._raw_get(url)
                self._record_rate_limit_headers(resp_headers)
            except Exception as exc:  # noqa: BLE001
                if attempt >= self.config.max_retries:
                    raise TrackerClientError(f"Network error fetching {url}: {exc}") from exc
                backoff = min(
                    self.config.backoff_max_seconds,
                    self.config.backoff_base_seconds * (2**attempt),
                )
                logger.warning(
                    "Transient network error (%s). Backing off %.1fs (attempt %d/%d).",
                    type(exc).__name__,
                    backoff,
                    attempt + 1,
                    self.config.max_retries,
                )
                self._sleep(backoff)
                attempt += 1
                continue

            if status in (401, 403, 451):
                raise AuthenticationError(
                    f"Access restricted or authentication required (HTTP {status} from {normalize_endpoint_url(url)})."
                )

            if status == 429:
                retry_after = parse_retry_after(resp_headers.get("retry-after"))
                backoff = min(
                    self.config.backoff_max_seconds,
                    self.config.backoff_base_seconds * (2**attempt),
                )
                wait_seconds = retry_after if retry_after is not None else backoff
                if wait_seconds > self.config.backoff_max_seconds or attempt >= self.config.max_retries:
                    raise RateLimitError(
                        f"Rate limited (HTTP 429); wait={wait_seconds:.1f}s exceeds retry policy.",
                        retry_after_seconds=wait_seconds,
                    )
                logger.warning(
                    "HTTP 429 received. Respecting Retry-After / backoff of %.1fs (attempt %d/%d).",
                    wait_seconds,
                    attempt + 1,
                    self.config.max_retries,
                )
                self._sleep(wait_seconds)
                attempt += 1
                continue

            if 500 <= status < 600:
                if attempt >= self.config.max_retries:
                    raise TrackerClientError(f"Server error HTTP {status} from {url}")
                backoff = min(
                    self.config.backoff_max_seconds,
                    self.config.backoff_base_seconds * (2**attempt),
                )
                logger.warning(
                    "Server error HTTP %d. Backing off %.1fs (attempt %d/%d).",
                    status,
                    backoff,
                    attempt + 1,
                    self.config.max_retries,
                )
                self._sleep(backoff)
                attempt += 1
                continue

            if status < 200 or status >= 300:
                raise TrackerClientError(f"Unexpected HTTP {status} from {url}")

            if not isinstance(body, dict):
                raise AuthenticationError(
                    "Expected JSON object from API but received non-JSON response (possible session redirect)."
                )

            return body

    def fetch_page(
        self,
        endpoint_url: str,
        page: int = 1,
        extra_params: Optional[dict[str, Any]] = None,
    ) -> ApiPageResult:
        """Fetch a single paginated endpoint page and parse records + pagination metadata."""
        params: dict[str, Any] = {"page": page}
        if extra_params:
            for key, val in extra_params.items():
                if key != "page":
                    params[key] = val
        separator = "&" if "?" in endpoint_url else "?"
        url = f"{endpoint_url}{separator}{urlencode(params, doseq=True)}"
        payload = self.get_json(url)
        raw_data = payload.get("data")
        if not isinstance(raw_data, list):
            raise TrackerClientError(f"Unexpected API response shape at {url}: missing 'data' list")
        pagination = PaginationInfo.from_payload(payload, requested_page=page)
        return ApiPageResult(records=raw_data, pagination=pagination, raw_payload=payload)

    def fetch_internships_page(
        self,
        page: int = 1,
        extra_params: Optional[dict[str, Any]] = None,
    ) -> ApiPageResult:
        return self.fetch_page(self.config.internships_endpoint, page=page, extra_params=extra_params)

    def fetch_companies_page(self, endpoint_url: str, page: int = 1) -> ApiPageResult:
        return self.fetch_page(endpoint_url, page=page)

    def fetch_company_internships(
        self,
        company_id: int,
        *,
        max_pages: int = 5,
    ) -> list[dict[str, Any]]:
        """
        Fetch internships for a specific company using the verified public query parameter
        (`?page=...&company_id=...`) observed on company detail pages.
        """
        records: list[dict[str, Any]] = []
        page = 1
        while page <= max_pages and self.requests_made < self.config.max_requests_per_run:
            try:
                res = self.fetch_internships_page(page=page, extra_params={"company_id": company_id})
            except RequestBudgetExceeded:
                # Keep previously verified pages rather than losing all results.
                break
            records.extend(res.records)
            total_pages = res.pagination.total_pages
            has_more = (
                (total_pages is not None and page < total_pages)
                or (total_pages is None and res.pagination.next_url is not None)
            )
            if not has_more:
                break
            page += 1
        return records

    def verify_listing_order(
        self,
        endpoint_url: str,
        extra_params: Optional[dict[str, Any]] = None,
    ) -> tuple[str, int]:
        """
        Verify listing order by inspecting page 1 and, if multi-page, the last page.
        Returns (listing_order, total_pages).
        """
        page1 = self.fetch_page(endpoint_url, page=1, extra_params=extra_params)
        total_pages = page1.pagination.total_pages or 1
        if total_pages <= 1:
            return "single_page", total_pages

        last_page = self.fetch_page(endpoint_url, page=total_pages, extra_params=extra_params)
        order = detect_listing_order(page1.records, last_page.records, total_pages)
        logger.info(
            "Verified listing order for %s: %s (total_pages=%d)",
            normalize_endpoint_url(endpoint_url),
            order,
            total_pages,
        )
        return order, total_pages

    @staticmethod
    def parse_internships(records: list[dict[str, Any]]) -> list[InternshipRecord]:
        return [InternshipRecord.from_api(item) for item in records]

    @staticmethod
    def parse_companies(records: list[dict[str, Any]]) -> list[CompanyRecord]:
        return [CompanyRecord.from_api(item) for item in records]
