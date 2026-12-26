"""Configuration management for VTU Internship Tracker."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Optional

from dotenv import load_dotenv

DEFAULT_ALLOWED_INTERNSHIP_TYPES: tuple[str, ...] = ("Free", "Stipend")
DEFAULT_PUBLIC_COMPANIES_ENDPOINT = "https://vtuapi.internyet.in/api/v2/companies"
DEFAULT_VERIFIED_SERVER_FILTER_PARAMS: tuple[dict[str, Any], ...] = (
    {"internship_type": "Free"},
    {"internship_type": "Stipend"},
)
DEFAULT_VERIFIED_INTERNSHIP_URL_TEMPLATE = "https://vtu.internyet.in/internships/{slug}"
DEFAULT_MONITORING_END_DATE = date(2026, 12, 31)


def _parse_end_date(value: Optional[str]) -> Optional[date]:
    if value is None or value.strip() == "":
        return DEFAULT_MONITORING_END_DATE
    lower = value.strip().lower()
    if lower in {"none", "off", "false"}:
        return None
    return date.fromisoformat(value.strip())


def _parse_bool(value: Optional[str], default: bool) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_int(value: Optional[str], default: int, minimum: int = 0) -> int:
    if value is None or value.strip() == "":
        return default
    parsed = int(value.strip())
    if parsed < minimum:
        raise ValueError(f"Expected integer >= {minimum}, got {parsed}")
    return parsed


def _parse_float(value: Optional[str], default: float, minimum: float = 0.0) -> float:
    if value is None or value.strip() == "":
        return default
    parsed = float(value.strip())
    if parsed < minimum:
        raise ValueError(f"Expected float >= {minimum}, got {parsed}")
    return parsed


def _parse_allowed_types(value: Optional[str]) -> tuple[str, ...]:
    if value is None or value.strip() == "":
        return DEFAULT_ALLOWED_INTERNSHIP_TYPES
    items = [item.strip() for item in value.split(",") if item.strip()]
    return tuple(items) if items else DEFAULT_ALLOWED_INTERNSHIP_TYPES


def _parse_server_filter_params(value: Optional[str]) -> tuple[dict[str, Any], ...]:
    if value is None or value.strip() == "":
        return DEFAULT_VERIFIED_SERVER_FILTER_PARAMS
    lower = value.strip().lower()
    if lower in {"none", "off", "false"}:
        return ()
    parsed = json.loads(value.strip())
    if isinstance(parsed, dict):
        return (parsed,)
    if isinstance(parsed, list) and all(isinstance(item, dict) for item in parsed):
        return tuple(parsed)
    raise ValueError(
        "INTERNSHIPS_SERVER_FILTER_PARAMS must be a JSON object, list of objects, or 'none'"
    )


@dataclass(frozen=True)
class TrackerConfig:
    """Application settings loaded from environment variables."""

    auth_mode: str = "public"  # 'public' (default unauthenticated read-only) or 'playwright'
    portal_url: str = "https://vtu.internyet.in"
    api_base_url: str = "https://vtuapi.internyet.in/api/v2"
    internships_endpoint: str = "https://vtuapi.internyet.in/api/v2/internships"
    companies_endpoint: Optional[str] = DEFAULT_PUBLIC_COMPANIES_ENDPOINT
    internships_server_filter_params: tuple[dict[str, Any], ...] = (
        DEFAULT_VERIFIED_SERVER_FILTER_PARAMS
    )
    internship_url_template: Optional[str] = DEFAULT_VERIFIED_INTERNSHIP_URL_TEMPLATE

    browser_profile_dir: Path = Path("./data/browser_profile")
    sqlite_db_path: Path = Path("./data/vtu_tracker.db")
    log_file_path: Path = Path("./logs/vtu_tracker.log")
    log_level: str = "INFO"
    playwright_headless: bool = True

    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    telegram_enabled: bool = True

    poll_interval_seconds: int = 300
    request_delay_seconds: float = 1.5
    request_jitter_seconds: float = 0.5
    request_timeout_seconds: int = 20
    max_requests_per_run: int = 25
    incremental_pages_per_check: int = 3
    reconcile_every_n_runs: int = 1
    reconcile_pages_per_run: int = 15
    prioritize_company_reconciliation: bool = True
    baseline_max_pages_per_session: int = 150
    backoff_base_seconds: float = 5.0
    backoff_max_seconds: float = 300.0
    max_retries: int = 3
    rate_limit_reserve_remaining: int = 15
    monitoring_end_date: Optional[date] = DEFAULT_MONITORING_END_DATE

    allowed_internship_types: tuple[str, ...] = DEFAULT_ALLOWED_INTERNSHIP_TYPES
    filter_exclude_expired: bool = True
    filter_exclude_applied: bool = True
    notify_company_events: bool = True

    @classmethod
    def from_env(cls, env_file: Optional[Path | str] = None) -> "TrackerConfig":
        """Load configuration from optional .env file and OS environment."""
        if env_file is not None:
            load_dotenv(dotenv_path=env_file, override=False)
        else:
            load_dotenv(override=False)

        auth_mode = os.getenv("VTU_AUTH_MODE", "public").strip().lower() or "public"
        if auth_mode not in {"public", "playwright"}:
            raise ValueError(f"Invalid VTU_AUTH_MODE={auth_mode!r}; expected 'public' or 'playwright'")

        companies_raw = os.getenv("VTU_COMPANIES_ENDPOINT", "").strip()
        if companies_raw.lower() in {"none", "off", "disabled"}:
            companies_ep: Optional[str] = None
        elif companies_raw:
            companies_ep = companies_raw.rstrip("/")
        else:
            companies_ep = DEFAULT_PUBLIC_COMPANIES_ENDPOINT

        url_template_raw = os.getenv("VTU_INTERNSHIP_URL_TEMPLATE", "").strip()
        url_template = url_template_raw or DEFAULT_VERIFIED_INTERNSHIP_URL_TEMPLATE

        return cls(
            auth_mode=auth_mode,
            portal_url=os.getenv("VTU_PORTAL_URL", "https://vtu.internyet.in").strip().rstrip("/"),
            api_base_url=os.getenv("VTU_API_BASE_URL", "https://vtuapi.internyet.in/api/v2")
            .strip()
            .rstrip("/"),
            internships_endpoint=os.getenv(
                "VTU_INTERNSHIPS_ENDPOINT", "https://vtuapi.internyet.in/api/v2/internships"
            )
            .strip()
            .rstrip("/"),
            companies_endpoint=companies_ep,
            internships_server_filter_params=_parse_server_filter_params(
                os.getenv("INTERNSHIPS_SERVER_FILTER_PARAMS")
            ),
            internship_url_template=url_template,
            browser_profile_dir=Path(
                os.getenv("BROWSER_PROFILE_DIR", "./data/browser_profile").strip()
            ),
            sqlite_db_path=Path(os.getenv("SQLITE_DB_PATH", "./data/vtu_tracker.db").strip()),
            log_file_path=Path(os.getenv("LOG_FILE_PATH", "./logs/vtu_tracker.log").strip()),
            log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper(),
            playwright_headless=_parse_bool(os.getenv("PLAYWRIGHT_HEADLESS"), True),
            telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
            telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", "").strip(),
            telegram_enabled=_parse_bool(os.getenv("TELEGRAM_ENABLED"), True),
            poll_interval_seconds=_parse_int(os.getenv("POLL_INTERVAL_SECONDS"), 300, minimum=30),
            request_delay_seconds=_parse_float(os.getenv("REQUEST_DELAY_SECONDS"), 1.5, minimum=0.2),
            request_jitter_seconds=_parse_float(os.getenv("REQUEST_JITTER_SECONDS"), 0.5, minimum=0.0),
            request_timeout_seconds=_parse_int(os.getenv("REQUEST_TIMEOUT_SECONDS"), 20, minimum=5),
            max_requests_per_run=_parse_int(os.getenv("MAX_REQUESTS_PER_RUN"), 25, minimum=1),
            incremental_pages_per_check=_parse_int(
                os.getenv("INCREMENTAL_PAGES_PER_CHECK"), 3, minimum=1
            ),
            reconcile_every_n_runs=_parse_int(os.getenv("RECONCILE_EVERY_N_RUNS"), 1, minimum=0),
            reconcile_pages_per_run=_parse_int(os.getenv("RECONCILE_PAGES_PER_RUN"), 15, minimum=1),
            prioritize_company_reconciliation=_parse_bool(
                os.getenv("PRIORITIZE_COMPANY_RECONCILIATION"), True
            ),
            baseline_max_pages_per_session=_parse_int(
                os.getenv("BASELINE_MAX_PAGES_PER_SESSION"), 150, minimum=1
            ),
            backoff_base_seconds=_parse_float(os.getenv("BACKOFF_BASE_SECONDS"), 5.0, minimum=0.5),
            backoff_max_seconds=_parse_float(os.getenv("BACKOFF_MAX_SECONDS"), 300.0, minimum=1.0),
            max_retries=_parse_int(os.getenv("MAX_RETRIES"), 3, minimum=0),
            rate_limit_reserve_remaining=_parse_int(
                os.getenv("RATE_LIMIT_RESERVE_REMAINING"), 15, minimum=0
            ),
            monitoring_end_date=_parse_end_date(os.getenv("MONITORING_END_DATE")),
            allowed_internship_types=_parse_allowed_types(os.getenv("ALLOWED_INTERNSHIP_TYPES")),
            filter_exclude_expired=_parse_bool(os.getenv("FILTER_EXCLUDE_EXPIRED"), True),
            filter_exclude_applied=_parse_bool(os.getenv("FILTER_EXCLUDE_APPLIED"), True),
            notify_company_events=_parse_bool(os.getenv("NOTIFY_COMPANY_EVENTS"), True),
        )

    def ensure_directories(self) -> None:
        """Create required directories for DB, logs, and optional browser profile."""
        if self.auth_mode == "playwright":
            self.browser_profile_dir.mkdir(parents=True, exist_ok=True)
        self.sqlite_db_path.parent.mkdir(parents=True, exist_ok=True)
        self.log_file_path.parent.mkdir(parents=True, exist_ok=True)
