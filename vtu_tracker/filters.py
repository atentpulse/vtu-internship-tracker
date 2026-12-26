"""Internship eligibility filtering using official VTU categories, fee, deadline, and company status."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, time, timezone
from typing import Any, Optional

from vtu_tracker.config import TrackerConfig
from vtu_tracker.models import CompanyRecord, InternshipRecord

logger = logging.getLogger("vtu_tracker.filters")

_FEE_NUMBER_RE = re.compile(r"[-+]?\d[\d,]*(?:\.\d+)?")
_DATE_ONLY_FORMATS = ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d", "%d %b %Y", "%d %B %Y")
_DATETIME_FORMATS = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%d-%m-%Y %H:%M:%S",
    "%d-%m-%Y %H:%M",
    "%d/%m/%Y %H:%M:%S",
)

_CANONICAL_TYPE_LABELS: dict[str, str] = {
    "free": "Free",
    "stipend": "Stipend",
    "paid": "Paid",
    "paid & stipend": "Paid & Stipend",
}


@dataclass(frozen=True)
class FilterResult:
    """Result of evaluating an internship against eligibility rules."""

    should_notify: bool
    normalized_type: Optional[str] = None
    fee_unverified: bool = False
    company_scrutiny_status: Optional[bool] = None
    company_publication_status: Optional[str] = None
    company_application_enabled: Optional[bool] = None
    unknown_eligibility_fields: tuple[str, ...] = ()
    exclusion_reason: Optional[str] = None


def normalize_internship_type(raw_type: Optional[str]) -> Optional[str]:
    """Normalize internship type string (whitespace/case-insensitive)."""
    if raw_type is None:
        return None
    collapsed = re.sub(r"\s+", " ", raw_type.strip()).lower()
    if not collapsed:
        return None
    return _CANONICAL_TYPE_LABELS.get(collapsed, re.sub(r"\s+", " ", raw_type.strip()))


def parse_fee_amount(fee_value: Optional[object]) -> Optional[float]:
    """
    Extract numeric fee value if determinable; returns 0.0 for zero/free markers,
    or None when missing/null/unverified.
    """
    if fee_value is None:
        return None
    if isinstance(fee_value, (int, float)) and not isinstance(fee_value, bool):
        return float(fee_value)

    cleaned = re.sub(r"\s+", " ", str(fee_value).strip())
    if not cleaned:
        return None

    lower = cleaned.lower()
    if lower in {"free", "no fee", "nil", "zero"}:
        return 0.0
    if lower in {"none", "null", "n/a", "na", "-", "--", "unknown", "unverified"}:
        return None

    match = _FEE_NUMBER_RE.search(cleaned)
    if not match:
        return None
    try:
        return float(match.group(0).replace(",", ""))
    except ValueError:
        return None


def parse_deadline(deadline: Optional[str]) -> Optional[tuple[datetime, bool]]:
    """
    Parse deadline string into (timezone-aware UTC datetime, is_date_only).
    Returns None if deadline is absent or cannot be parsed safely.
    """
    if deadline is None:
        return None
    raw = deadline.strip()
    if not raw:
        return None

    try:
        normalized_iso = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        if "T" in normalized_iso:
            dt = datetime.fromisoformat(normalized_iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            else:
                dt = dt.astimezone(timezone.utc)
            return dt, False
    except ValueError:
        pass

    for fmt in _DATETIME_FORMATS:
        try:
            dt = datetime.strptime(raw, fmt).replace(tzinfo=timezone.utc)
            return dt, False
        except ValueError:
            continue

    for fmt in _DATE_ONLY_FORMATS:
        try:
            parsed_date = datetime.strptime(raw, fmt).date()
            end_of_day = datetime.combine(parsed_date, time(23, 59, 59), tzinfo=timezone.utc)
            return end_of_day, True
        except ValueError:
            continue

    return None


def is_internship_expired(
    deadline: Optional[str],
    now: Optional[datetime] = None,
) -> bool:
    """Return True only when deadline is parseable and strictly in the past."""
    parsed = parse_deadline(deadline)
    if parsed is None:
        return False
    deadline_dt, _ = parsed
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    else:
        current = current.astimezone(timezone.utc)
    return current > deadline_dt


def _extract_company_signals(
    record: InternshipRecord,
    company: Optional[CompanyRecord],
) -> tuple[Optional[bool], Optional[str], Optional[bool]]:
    """
    Extract (is_under_scrutiny, publication_status, is_application_enabled)
    combining verified CompanyRecord and embedded internship.raw_data['company'].
    """
    raw_comp: dict[str, Any] = {}
    if record.raw_data and isinstance(record.raw_data.get("company"), dict):
        raw_comp = record.raw_data["company"]

    scrutiny: Optional[bool] = None
    if company is not None and company.is_under_scrutiny is not None:
        scrutiny = company.is_under_scrutiny
    elif isinstance(raw_comp.get("is_under_scrutiny"), bool):
        scrutiny = raw_comp["is_under_scrutiny"]

    pub_status: Optional[str] = None
    if company is not None and company.status is not None:
        pub_status = company.status
    else:
        raw_st = raw_comp.get("status")
        if isinstance(raw_st, dict):
            val = raw_st.get("label") or raw_st.get("name") or raw_st.get("value")
            pub_status = str(val).strip() if val is not None and str(val).strip() else None
        elif raw_st is not None and str(raw_st).strip():
            pub_status = str(raw_st).strip()

    app_enabled: Optional[bool] = None
    if company is not None and company.raw_data and isinstance(
        company.raw_data.get("is_application_enabled"), bool
    ):
        app_enabled = company.raw_data["is_application_enabled"]
    elif isinstance(raw_comp.get("is_application_enabled"), bool):
        app_enabled = raw_comp["is_application_enabled"]

    return scrutiny, pub_status, app_enabled


def evaluate_internship_filter(
    record: InternshipRecord,
    config: TrackerConfig,
    now: Optional[datetime] = None,
    company: Optional[CompanyRecord] = None,
) -> FilterResult:
    """
    Evaluate whether an internship is eligible for application and notification:
    1. Official API `type` field (`ALLOWED_INTERNSHIP_TYPES`, default Free,Stipend)
    2. `internship_applied` exclusion when explicitly True
    3. Expiry exclusion via `deadline`
    4. `fee` validation (exclude positive fee inconsistencies and log warning; mark missing/null as unverified)
    5. Company scrutiny (`is_under_scrutiny` must be False), publication status (`Published` if exposed),
       and `is_application_enabled` (must not be False)
    """
    normalized_type = normalize_internship_type(record.type)
    allowed_lower = {
        re.sub(r"\s+", " ", item.strip()).lower()
        for item in config.allowed_internship_types
        if item.strip()
    }

    if normalized_type not in {"Free", "Stipend"} or normalized_type.lower() not in allowed_lower:
        return FilterResult(
            should_notify=False,
            normalized_type=normalized_type,
            exclusion_reason=f"disallowed_type({normalized_type or 'None'})",
        )

    if config.filter_exclude_applied and record.internship_applied is True:
        return FilterResult(
            should_notify=False,
            normalized_type=normalized_type,
            exclusion_reason="already_applied",
        )

    if config.filter_exclude_expired and is_internship_expired(record.deadline, now=now):
        return FilterResult(
            should_notify=False,
            normalized_type=normalized_type,
            exclusion_reason="expired",
        )

    raw_fee = record.raw_data.get("fee", record.fee) if record.raw_data else record.fee
    parsed_fee = parse_fee_amount(raw_fee)
    if parsed_fee is not None and parsed_fee > 0:
        logger.warning(
            "Fee inconsistency excluded: internship id=%s (%s) is categorized as %s but has positive fee=%r",
            record.id,
            record.title,
            normalized_type,
            raw_fee,
        )
        return FilterResult(
            should_notify=False,
            normalized_type=normalized_type,
            exclusion_reason=f"positive_fee_inconsistency({parsed_fee})",
        )

    fee_unverified = parsed_fee is None

    scrutiny, pub_status, app_enabled = _extract_company_signals(record, company)
    if scrutiny is True:
        return FilterResult(
            should_notify=False,
            normalized_type=normalized_type,
            fee_unverified=fee_unverified,
            company_scrutiny_status=True,
            company_publication_status=pub_status,
            company_application_enabled=app_enabled,
            exclusion_reason="company_under_scrutiny",
        )

    if scrutiny is None:
        return FilterResult(
            should_notify=False,
            normalized_type=normalized_type,
            fee_unverified=fee_unverified,
            company_scrutiny_status=None,
            company_publication_status=pub_status,
            company_application_enabled=app_enabled,
            unknown_eligibility_fields=("company_scrutiny",),
            exclusion_reason="company_scrutiny_unknown",
        )

    if pub_status is not None and pub_status.strip().lower() != "published":
        return FilterResult(
            should_notify=False,
            normalized_type=normalized_type,
            fee_unverified=fee_unverified,
            company_scrutiny_status=scrutiny,
            company_publication_status=pub_status,
            company_application_enabled=app_enabled,
            exclusion_reason=f"company_not_published({pub_status})",
        )

    if app_enabled is False:
        return FilterResult(
            should_notify=False,
            normalized_type=normalized_type,
            fee_unverified=fee_unverified,
            company_scrutiny_status=scrutiny,
            company_publication_status=pub_status,
            company_application_enabled=False,
            exclusion_reason="company_applications_disabled",
        )

    unknown_fields: list[str] = []
    if fee_unverified:
        unknown_fields.append("fee")
    if pub_status is None:
        unknown_fields.append("company_publication_status")
    if app_enabled is None:
        unknown_fields.append("application_enabled")
    if record.internship_applied is None:
        unknown_fields.append("application_history")
    if record.total_positions is None:
        unknown_fields.append("seat_availability")
    else:
        # Even when total_positions is numeric, remaining seat availability is not exposed
        unknown_fields.append("remaining_seats")
    if parse_deadline(record.deadline) is None:
        unknown_fields.append("deadline")

    return FilterResult(
        should_notify=True,
        normalized_type=normalized_type,
        fee_unverified=fee_unverified,
        company_scrutiny_status=False,
        company_publication_status=pub_status,
        company_application_enabled=app_enabled,
        unknown_eligibility_fields=tuple(unknown_fields),
        exclusion_reason=None,
    )
