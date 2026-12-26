"""Data models and payload normalization for VTU Internship Tracker."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _to_optional_str(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text if text != "" else None


def _to_optional_int(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _to_optional_bool(value: Any) -> Optional[bool]:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes"}:
        return True
    if text in {"0", "false", "no"}:
        return False
    return None


@dataclass(frozen=True)
class PaginationInfo:
    """Normalized pagination metadata from VTU API responses."""

    total: Optional[int] = None
    count: Optional[int] = None
    per_page: Optional[int] = None
    current_page: int = 1
    total_pages: Optional[int] = None
    next_url: Optional[str] = None

    @classmethod
    def from_payload(cls, payload: dict[str, Any], requested_page: int = 1) -> "PaginationInfo":
        meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
        pagination = meta.get("pagination") if isinstance(meta.get("pagination"), dict) else {}
        links = meta.get("links") if isinstance(meta.get("links"), dict) else {}

        next_url = _to_optional_str(links.get("next"))
        if next_url is None and isinstance(payload.get("links"), dict):
            next_url = _to_optional_str(payload["links"].get("next"))

        return cls(
            total=_to_optional_int(pagination.get("total") or payload.get("total")),
            count=_to_optional_int(pagination.get("count")),
            per_page=_to_optional_int(pagination.get("per_page") or payload.get("per_page")),
            current_page=_to_optional_int(
                pagination.get("current_page") or payload.get("current_page")
            )
            or requested_page,
            total_pages=_to_optional_int(
                pagination.get("total_pages")
                or pagination.get("last_page")
                or payload.get("last_page")
            ),
            next_url=next_url,
        )


@dataclass(frozen=True)
class InternshipRecord:
    """Normalized internship record based on confirmed VTU API fields."""

    id: int
    title: str
    company_name: str
    company_id: Optional[int] = None
    city: Optional[str] = None
    deadline: Optional[str] = None
    description: Optional[str] = None
    duration: Optional[str] = None
    fee: Optional[str] = None
    internship_applied: Optional[bool] = None
    internship_saved: Optional[bool] = None
    is_job_offer: Optional[bool] = None
    job_offer_package: Optional[str] = None
    slug: Optional[str] = None
    stipend: Optional[str] = None
    total_positions: Optional[int] = None
    type: Optional[str] = None
    work_mode: Optional[str] = None
    raw_data: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> "InternshipRecord":
        if "id" not in data:
            raise ValueError("Internship payload missing required 'id' field")

        raw_company = data.get("company")
        company_name = "Unknown Company"
        company_id = _to_optional_int(data.get("company_id"))

        if isinstance(raw_company, dict):
            company_name = _to_optional_str(raw_company.get("name")) or company_name
            if company_id is None:
                company_id = _to_optional_int(raw_company.get("id"))
        elif raw_company is not None:
            company_name = _to_optional_str(raw_company) or company_name

        fee_val = data.get("fee")
        fee_str = None if fee_val is None else str(fee_val).strip()

        stipend_val = data.get("stipend")
        stipend_str = None if stipend_val is None else str(stipend_val).strip()

        pkg_val = data.get("job_offer_package")
        pkg_str = None if pkg_val is None else str(pkg_val).strip()

        return cls(
            id=int(data["id"]),
            title=_to_optional_str(data.get("title")) or f"Internship #{data['id']}",
            company_name=company_name,
            company_id=company_id,
            city=_to_optional_str(data.get("city")),
            deadline=_to_optional_str(data.get("deadline")),
            description=_to_optional_str(data.get("description")),
            duration=_to_optional_str(data.get("duration")),
            fee=fee_str if fee_str != "" else None,
            internship_applied=_to_optional_bool(data.get("internship_applied")),
            internship_saved=_to_optional_bool(data.get("internship_saved")),
            is_job_offer=_to_optional_bool(data.get("is_job_offer")),
            job_offer_package=pkg_str if pkg_str != "" else None,
            slug=_to_optional_str(data.get("slug")),
            stipend=stipend_str if stipend_str != "" else None,
            total_positions=_to_optional_int(data.get("total_positions")),
            type=_to_optional_str(data.get("type")),
            work_mode=_to_optional_str(data.get("work_mode")),
            raw_data=dict(data),
        )

    def format_total_positions(self) -> str:
        """Return total_positions safely; null means unknown, never remaining seats."""
        if self.total_positions is None:
            return "Unknown"
        return str(self.total_positions)


@dataclass(frozen=True)
class CompanyRecord:
    """Normalized company record based on confirmed VTU API fields."""

    id: int
    name: str
    slug: Optional[str] = None
    internships_count: Optional[int] = None
    is_under_scrutiny: Optional[bool] = None
    status: Optional[str] = None
    domain: Optional[str] = None
    city: Optional[str] = None
    state: Optional[str] = None
    raw_data: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> "CompanyRecord":
        if "id" not in data:
            raise ValueError("Company payload missing required 'id' field")

        raw_status = data.get("status")
        if isinstance(raw_status, dict):
            status_str = _to_optional_str(
                raw_status.get("label") or raw_status.get("name") or raw_status.get("value")
            )
        elif raw_status is None:
            status_str = None
        else:
            status_str = str(raw_status).strip() or None

        return cls(
            id=int(data["id"]),
            name=_to_optional_str(data.get("name")) or f"Company #{data['id']}",
            slug=_to_optional_str(data.get("slug")),
            internships_count=_to_optional_int(data.get("internships_count")),
            is_under_scrutiny=_to_optional_bool(data.get("is_under_scrutiny")),
            status=status_str if status_str != "" else None,
            domain=_to_optional_str(data.get("domain")),
            city=_to_optional_str(data.get("city")),
            state=_to_optional_str(data.get("state")),
            raw_data=dict(data),
        )


@dataclass(frozen=True)
class ChangeEvent:
    """Detected change event for an internship or company."""

    entity_type: str  # "internship" or "company"
    entity_id: int
    event_type: str
    summary: str
    dedupe_key: str
    detected_at: str
    field_name: Optional[str] = None
    old_value: Optional[str] = None
    new_value: Optional[str] = None
    internship: Optional[InternshipRecord] = None
    company: Optional[CompanyRecord] = None
    normalized_type: Optional[str] = None
    fee_unverified: bool = False
    is_baseline: bool = False
