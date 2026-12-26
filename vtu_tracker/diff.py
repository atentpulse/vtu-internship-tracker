"""Diff engine for detecting internship and company state changes."""

from __future__ import annotations

import hashlib
from typing import Optional

from vtu_tracker.models import ChangeEvent, CompanyRecord, InternshipRecord, utc_now_iso

CRITICAL_INTERNSHIP_FIELDS: tuple[tuple[str, str], ...] = (
    ("fee", "INTERNSHIP_FEE_CHANGED"),
    ("deadline", "INTERNSHIP_DEADLINE_CHANGED"),
    ("work_mode", "INTERNSHIP_WORK_MODE_CHANGED"),
)

SECONDARY_INTERNSHIP_FIELDS: tuple[str, ...] = (
    "title",
    "company_name",
    "city",
    "duration",
    "stipend",
    "total_positions",
    "type",
    "is_job_offer",
    "job_offer_package",
)


def _norm_val(value: object) -> str:
    if value is None:
        return "null"
    return str(value).strip()


def _short_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def diff_internship(
    previous: Optional[InternshipRecord],
    current: InternshipRecord,
    *,
    is_baseline: bool = False,
    detected_at: Optional[str] = None,
) -> list[ChangeEvent]:
    """Compare previous and current internship records and emit change events."""
    ts = detected_at or utc_now_iso()

    if previous is None:
        return [
            ChangeEvent(
                entity_type="internship",
                entity_id=current.id,
                event_type="NEW_INTERNSHIP",
                summary=f"New internship: {current.title} at {current.company_name}",
                dedupe_key=f"internship:{current.id}:new",
                detected_at=ts,
                internship=current,
                is_baseline=is_baseline,
            )
        ]

    events: list[ChangeEvent] = []

    for field_name, event_type in CRITICAL_INTERNSHIP_FIELDS:
        old_val = getattr(previous, field_name)
        new_val = getattr(current, field_name)
        if _norm_val(old_val) != _norm_val(new_val):
            old_str = "None" if old_val is None else str(old_val)
            new_str = "None" if new_val is None else str(new_val)
            dedupe_sig = _short_hash(f"{old_str}->{new_str}")
            events.append(
                ChangeEvent(
                    entity_type="internship",
                    entity_id=current.id,
                    event_type=event_type,
                    summary=f"{field_name} changed from {old_str} to {new_str}",
                    field_name=field_name,
                    old_value=old_str,
                    new_value=new_str,
                    dedupe_key=f"internship:{current.id}:{field_name}:{dedupe_sig}",
                    detected_at=ts,
                    internship=current,
                    is_baseline=is_baseline,
                )
            )

    secondary_changes: list[str] = []
    for field_name in SECONDARY_INTERNSHIP_FIELDS:
        old_val = getattr(previous, field_name)
        new_val = getattr(current, field_name)
        if _norm_val(old_val) != _norm_val(new_val):
            old_str = "Unknown" if (field_name == "total_positions" and old_val is None) else str(old_val)
            new_str = "Unknown" if (field_name == "total_positions" and new_val is None) else str(new_val)
            secondary_changes.append(f"{field_name}: {old_str} -> {new_str}")

    if secondary_changes:
        joined = "; ".join(secondary_changes)
        events.append(
            ChangeEvent(
                entity_type="internship",
                entity_id=current.id,
                event_type="INTERNSHIP_UPDATED",
                summary=f"Updated fields: {joined}",
                field_name="multiple",
                old_value=None,
                new_value=joined,
                dedupe_key=f"internship:{current.id}:updated:{_short_hash(joined)}",
                detected_at=ts,
                internship=current,
                is_baseline=is_baseline,
            )
        )

    return events


def diff_company(
    previous: Optional[CompanyRecord],
    current: CompanyRecord,
    *,
    is_baseline: bool = False,
    detected_at: Optional[str] = None,
) -> list[ChangeEvent]:
    """Compare previous and current company records and emit change events."""
    ts = detected_at or utc_now_iso()

    if previous is None:
        return [
            ChangeEvent(
                entity_type="company",
                entity_id=current.id,
                event_type="NEW_COMPANY",
                summary=f"New company listed: {current.name}",
                dedupe_key=f"company:{current.id}:new",
                detected_at=ts,
                company=current,
                is_baseline=is_baseline,
            )
        ]

    events: list[ChangeEvent] = []

    if previous.is_under_scrutiny != current.is_under_scrutiny:
        old_scrutiny = previous.is_under_scrutiny
        new_scrutiny = current.is_under_scrutiny
        if old_scrutiny is True and new_scrutiny is False:
            event_type = "COMPANY_SCRUTINY_CLEARED"
            summary = f"{current.name}: is_under_scrutiny changed from true to false"
        else:
            event_type = "COMPANY_SCRUTINY_CHANGED"
            summary = f"{current.name}: is_under_scrutiny changed from {old_scrutiny} to {new_scrutiny}"
        events.append(
            ChangeEvent(
                entity_type="company",
                entity_id=current.id,
                event_type=event_type,
                summary=summary,
                field_name="is_under_scrutiny",
                old_value=str(old_scrutiny),
                new_value=str(new_scrutiny),
                dedupe_key=f"company:{current.id}:scrutiny:{old_scrutiny}->{new_scrutiny}",
                detected_at=ts,
                company=current,
                is_baseline=is_baseline,
            )
        )

    if _norm_val(previous.status) != _norm_val(current.status):
        old_status = "None" if previous.status is None else previous.status
        new_status = "None" if current.status is None else current.status
        events.append(
            ChangeEvent(
                entity_type="company",
                entity_id=current.id,
                event_type="COMPANY_STATUS_CHANGED",
                summary=f"{current.name}: status changed from {old_status} to {new_status}",
                field_name="status",
                old_value=old_status,
                new_value=new_status,
                dedupe_key=f"company:{current.id}:status:{_short_hash(old_status + '->' + new_status)}",
                detected_at=ts,
                company=current,
                is_baseline=is_baseline,
            )
        )

    if previous.internships_count != current.internships_count:
        old_cnt = "None" if previous.internships_count is None else str(previous.internships_count)
        new_cnt = "None" if current.internships_count is None else str(current.internships_count)
        events.append(
            ChangeEvent(
                entity_type="company",
                entity_id=current.id,
                event_type="COMPANY_INTERNSHIPS_COUNT_CHANGED",
                summary=f"{current.name}: internships_count changed from {old_cnt} to {new_cnt}",
                field_name="internships_count",
                old_value=old_cnt,
                new_value=new_cnt,
                dedupe_key=f"company:{current.id}:internships_count:{old_cnt}->{new_cnt}",
                detected_at=ts,
                company=current,
                is_baseline=is_baseline,
            )
        )

    return events
