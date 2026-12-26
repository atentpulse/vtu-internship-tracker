"""Persistent eligibility periods and conservative upgrade initialization."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from vtu_tracker.config import TrackerConfig
from vtu_tracker.db import Database
from vtu_tracker.filters import FilterResult, evaluate_internship_filter, is_internship_expired, parse_deadline
from vtu_tracker.models import ChangeEvent, CompanyRecord, InternshipRecord, utc_now_iso


def period_key(internship_id: int, period: int) -> str:
    return f"internship_eligible:{internship_id}:period:{period}"


def seed_existing_eligibility(db: Database, config: TrackerConfig) -> int:
    """Seed existing snapshots quietly, including legacy sent notification history.

    Historical eligible rows are not new opportunities. Historical failed notifications
    are not blindly replayed, since their original eligibility episode is unknown.
    """
    if db.get_state("eligibility_periods_initialized", False):
        return 0
    count = 0
    now = datetime.now(timezone.utc)
    with db.transaction():
        for rec in db.list_internships():
            if db.eligibility_state(rec.id) is not None:
                continue
            result = evaluate_internship_filter(rec, config, now=now, company=db.get_company_for_internship(rec))
            # Legacy receipts stay in notifications; only the current episode is seeded.
            legacy_sent = any(db.has_notification_been_sent(key) for key in (
                f"internship_eligible:{rec.id}", f"internship:{rec.id}:new", f"internship:{rec.id}:became_eligible",
            ))
            db.store_eligibility(rec.id, period=1 if result.should_notify or legacy_sent else 0,
                                 eligible=result.should_notify, reason=result.exclusion_reason,
                                 delivery=("sent" if legacy_sent else "suppressed") if result.should_notify else "closed")
            count += 1
        db.set_state("eligibility_periods_initialized", True)
    return count


def observe_eligibility(
    db: Database, config: TrackerConfig, run_id: int, record: InternshipRecord,
    result: FilterResult, *, previous: Optional[InternshipRecord],
    previous_result: Optional[FilterResult], company: Optional[CompanyRecord],
    detected_at: Optional[str] = None, group_id: Optional[int] = None,
    new_event_id: Optional[int] = None,
) -> None:
    """Persist eligibility and a pending alert atomically with the caller's snapshot.

    Callers use a transaction spanning this function, metadata events, and the upsert.
    The period advances only on a verified opening, never on a polling timestamp.
    """
    ts = detected_at or utc_now_iso()
    state = db.eligibility_state(record.id)
    if state is None and previous is not None and previous_result is not None:
        db.store_eligibility(record.id, period=int(previous_result.should_notify),
                             eligible=previous_result.should_notify, reason=previous_result.exclusion_reason,
                             delivery="suppressed" if previous_result.should_notify else "closed")
        state = db.eligibility_state(record.id)

    period = int(state["period"]) if state else 0
    was_eligible = bool(state and state["eligible"])
    previous_reason = state["reason"] if state else None
    # Even when no poll occurred at expiry, a verified previous deadline in the
    # past proves the old eligibility period ended before this extension.
    if (was_eligible and previous is not None and config.filter_exclude_expired
            and is_internship_expired(previous.deadline, datetime.fromisoformat(ts))):
        was_eligible = False
        previous_reason = "expired"

    if not result.should_notify:
        # Missing scrutiny data is not proof that an already-open opportunity closed.
        # Delivery is still blocked by the filter until eligibility is verified again.
        if was_eligible and result.exclusion_reason == "company_scrutiny_unknown":
            return
        db.store_eligibility(record.id, period=period, eligible=False,
                             reason=result.exclusion_reason, delivery="closed")
        return
    if was_eligible:
        return

    # A missing field is not evidence that an explicitly closed opportunity
    # reopened. The general filter still allows unknown fee/deadline/status on
    # new listings exactly as before; verified previous exclusions are stricter.
    if previous_reason:
        if previous_reason == "expired" and parse_deadline(record.deadline) is None:
            return
        if previous_reason.startswith("company_not_published(") and (
                result.company_publication_status or "").strip().lower() != "published":
            return
        if previous_reason == "company_applications_disabled" and result.company_application_enabled is not True:
            return
        if previous_reason == "already_applied" and record.internship_applied is not False:
            return
        if previous_reason.startswith("positive_fee_inconsistency(") and result.fee_unverified:
            return

    period += 1
    event_type = "NEW_INTERNSHIP" if previous is None and state is None else "INTERNSHIP_BECAME_ELIGIBLE"
    event = ChangeEvent(
        entity_type="internship", entity_id=record.id, event_type=event_type,
        summary=(f"New eligible internship: {record.title}" if event_type == "NEW_INTERNSHIP"
                 else f"Internship became eligible (previously: {previous_reason or 'ineligible'})"),
        dedupe_key=period_key(record.id, period), detected_at=ts, internship=record,
        company=company, normalized_type=result.normalized_type, fee_unverified=result.fee_unverified,
    )
    event_id = new_event_id if event_type == "NEW_INTERNSHIP" and new_event_id is not None else db.record_change_event(run_id, event)
    db.store_eligibility(record.id, period=period, eligible=True, reason=None,
                         delivery="pending", event_id=event_id, company_group_id=group_id)
