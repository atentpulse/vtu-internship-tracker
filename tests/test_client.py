"""Unit tests for mocked API client, rate limits, listing order, and log redaction."""

from datetime import datetime, timezone

import pytest

from vtu_tracker.client import (
    AuthenticationError,
    PortalApiClient,
    RateLimitError,
    RequestBudgetExceeded,
    detect_listing_order,
    extract_type_filter_params_from_url,
    parse_retry_after,
)
from vtu_tracker.config import TrackerConfig
from vtu_tracker.logging_setup import redact_sensitive
from vtu_tracker.models import PaginationInfo


def test_redact_sensitive_masks_tokens_and_cookies():
    raw = "Authorization: Bearer abc123.xyz.456 Cookie: session=secretval bot1234567:AAABBBCCCDDD_eeeFFFgggHHH"
    masked = redact_sensitive(raw)
    assert "abc123.xyz.456" not in masked
    assert "secretval" not in masked
    assert "AAABBBCCCDDD" not in masked
    assert "[REDACTED]" in masked


def test_detect_listing_order():
    newest_p1 = [{"id": 2551}, {"id": 2550}]
    newest_plast = [{"id": 2}, {"id": 1}]
    assert detect_listing_order(newest_p1, newest_plast, 142) == "newest_first"

    oldest_p1 = [{"id": 1}, {"id": 2}]
    oldest_plast = [{"id": 2550}, {"id": 2551}]
    assert detect_listing_order(oldest_p1, oldest_plast, 142) == "oldest_first"

    # Pinned older ID on page 1 should still resolve newest_first via median comparison
    pinned_p1 = [{"id": 506}, {"id": 23319}, {"id": 23318}]
    pinned_plast = [{"id": 213}, {"id": 197}, {"id": 2}]
    assert detect_listing_order(pinned_p1, pinned_plast, 142) == "newest_first"

    assert detect_listing_order(newest_p1, newest_p1, 1) == "single_page"


def test_pagination_parses_meta_pagination_last_page():
    payload = {
        "data": [],
        "meta": {
            "pagination": {
                "current_page": 1,
                "last_page": 142,
                "per_page": 18,
                "total": 2545,
                "has_more": True,
            },
            "links": {
                "next": "https://vtuapi.internyet.in/api/v2/internships?page=2",
                "prev": None,
            },
        },
    }
    info = PaginationInfo.from_payload(payload, requested_page=1)
    assert info.current_page == 1
    assert info.total_pages == 142
    assert info.total == 2545
    assert info.per_page == 18
    assert info.next_url == "https://vtuapi.internyet.in/api/v2/internships?page=2"


def test_parse_retry_after_seconds_and_http_date():
    assert parse_retry_after("45") == 45.0
    now = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)
    assert parse_retry_after("Sat, 26 Dec 2026 12:01:00 GMT", now=now) == 60.0


def test_client_handles_401_immediately():
    cfg = TrackerConfig(request_delay_seconds=0.2, request_jitter_seconds=0.0, max_retries=2)
    calls = []

    def mock_transport(url, _headers, _timeout):
        calls.append(url)
        return 401, {}, {"message": "Unauthenticated"}

    client = PortalApiClient(cfg, sleep_fn=lambda _s: None, transport=mock_transport)
    with pytest.raises(AuthenticationError):
        client.fetch_internships_page(1)


def test_rate_limit_reserve_header_stops_next_request():
    cfg = TrackerConfig(
        auth_mode="public",
        request_delay_seconds=0.2,
        request_jitter_seconds=0.0,
        rate_limit_reserve_remaining=10,
    )

    def mock_transport(_url, _headers, _timeout):
        return (
            200,
            {"x-ratelimit-limit": "300", "x-ratelimit-remaining": "10"},
            {"data": [], "meta": {"pagination": {"current_page": 1, "last_page": 2}, "links": {}}},
        )

    client = PortalApiClient(cfg, sleep_fn=lambda _s: None, transport=mock_transport)
    client.fetch_internships_page(1)
    assert client.last_rate_limit == 300
    assert client.last_rate_remaining == 10
    with pytest.raises(RateLimitError, match="X-RateLimit-Remaining"):
        client.fetch_internships_page(2)
    assert len(calls) == 1


def test_client_respects_429_retry_after_and_recovers():
    cfg = TrackerConfig(
        request_delay_seconds=0.2,
        request_jitter_seconds=0.0,
        backoff_base_seconds=1.0,
        backoff_max_seconds=30.0,
        max_retries=2,
    )
    sleeps = []
    attempt = {"n": 0}

    def mock_transport(_url, _headers, _timeout):
        attempt["n"] += 1
        if attempt["n"] == 1:
            return 429, {"retry-after": "7"}, {"message": "Too Many Requests"}
        return 200, {}, {
            "data": [{"id": 1, "title": "AI Engineer", "company": "Acme"}],
            "meta": {"pagination": {"total": 1, "current_page": 1, "total_pages": 1}, "links": {}},
        }

    client = PortalApiClient(cfg, sleep_fn=sleeps.append, transport=mock_transport)
    page = client.fetch_internships_page(1)
    assert len(page.records) == 1
    assert 7.0 in sleeps


def test_client_raises_rate_limit_error_when_retry_after_exceeds_max_backoff():
    cfg = TrackerConfig(backoff_max_seconds=10.0, max_retries=2)

    def mock_transport(_url, _headers, _timeout):
        return 429, {"retry-after": "120"}, {}

    client = PortalApiClient(cfg, sleep_fn=lambda _s: None, transport=mock_transport)
    with pytest.raises(RateLimitError):
        client.fetch_internships_page(1)


def test_client_enforces_request_budget():
    cfg = TrackerConfig(max_requests_per_run=1, request_delay_seconds=0.2, request_jitter_seconds=0.0)

    def mock_transport(_url, _headers, _timeout):
        return 200, {}, {"data": [], "meta": {"pagination": {"current_page": 1, "total_pages": 5}, "links": {}}}

    client = PortalApiClient(cfg, sleep_fn=lambda _s: None, transport=mock_transport)
    client.fetch_internships_page(1)
    with pytest.raises(RequestBudgetExceeded):
        client.fetch_internships_page(2)


def test_extract_type_filter_params_from_url():
    assert (
        extract_type_filter_params_from_url("https://vtuapi.internyet.in/api/v2/internships?page=1")
        is None
    )
    assert extract_type_filter_params_from_url(
        "https://vtuapi.internyet.in/api/v2/internships?page=1&internship_type=Free"
    ) == {"internship_type": "Free"}
    assert extract_type_filter_params_from_url(
        "https://vtuapi.internyet.in/api/v2/internships?page=1&type[]=Free&type[]=Stipend"
    ) == {"type[]": ["Free", "Stipend"]}


def test_public_mode_open_does_not_require_playwright():
    cfg = TrackerConfig(auth_mode="public")
    client = PortalApiClient(cfg)
    client.open()
    client.close()


def test_non_json_access_restriction_raises_auth_error():
    cfg = TrackerConfig(auth_mode="public", request_delay_seconds=0.2, request_jitter_seconds=0.0)

    def mock_transport(_url, _headers, _timeout):
        return 200, {"content-type": "text/html"}, "<html>Security Verification</html>"

    client = PortalApiClient(cfg, sleep_fn=lambda _s: None, transport=mock_transport)
    with pytest.raises(AuthenticationError):
        client.fetch_internships_page(1)


def test_rate_limit_reserve_header_stops_next_request():
    cfg = TrackerConfig(
        auth_mode="public",
        request_delay_seconds=0.2,
        request_jitter_seconds=0.0,
        rate_limit_reserve_remaining=10,
    )

    def mock_transport(_url, _headers, _timeout):
        return (
            200,
            {"x-ratelimit-limit": "300", "x-ratelimit-remaining": "10"},
            {"data": [], "meta": {"pagination": {"current_page": 1, "last_page": 2}, "links": {}}},
        )

    client = PortalApiClient(cfg, sleep_fn=lambda _s: None, transport=mock_transport)
    client.fetch_internships_page(1)
    assert client.last_rate_limit == 300
    assert client.last_rate_remaining == 10
    with pytest.raises(RateLimitError, match="X-RateLimit-Remaining"):
        client.fetch_internships_page(2)
