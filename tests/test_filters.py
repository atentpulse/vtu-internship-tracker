"""Unit tests for official VTU eligibility filtering, fee validation, company scrutiny, expiry, and applied exclusion."""

import logging
from datetime import datetime, timezone

from vtu_tracker.config import TrackerConfig
from vtu_tracker.filters import (
    evaluate_internship_filter,
    is_internship_expired,
    normalize_internship_type,
    parse_fee_amount,
)
from vtu_tracker.models import CompanyRecord, InternshipRecord


def _make_internship(**overrides) -> InternshipRecord:
    raw_company = overrides.pop(
        "raw_company",
        {
            "name": "Acme Labs",
            "slug": "acme-labs",
            "is_under_scrutiny": False,
            "is_application_enabled": True,
            "status": {"value": 2, "label": "Published"},
        },
    )
    base = dict(
        id=101,
        title="Software Engineering Intern",
        company_name="Acme Labs",
        city="Bengaluru",
        deadline="2026-12-31",
        description="General engineering internship across any domain.",
        fee="0",
        stipend=None,
        work_mode="Remote",
        type="Free",
        internship_applied=False,
        slug="swe-intern-101",
        total_positions=None,
        raw_data={"id": 101, "fee": "0", "type": "Free", "company": raw_company},
    )
    base.update(overrides)
    if "company" not in base["raw_data"]:
        base["raw_data"]["company"] = raw_company
    return InternshipRecord(**base)


def test_normalize_internship_type():
    assert normalize_internship_type(" free ") == "Free"
    assert normalize_internship_type("STIPEND") == "Stipend"
    assert normalize_internship_type("paid   &   stipend") == "Paid & Stipend"
    assert normalize_internship_type("PAID") == "Paid"
    assert normalize_internship_type("  ") is None
    assert normalize_internship_type(None) is None


def test_parse_fee_variants():
    assert parse_fee_amount(0) == 0.0
    assert parse_fee_amount(0.0) == 0.0
    assert parse_fee_amount(" 0.00 ") == 0.0
    assert parse_fee_amount("FREE") == 0.0
    assert parse_fee_amount("No Fee") == 0.0
    assert parse_fee_amount("₹1,500.50") == 1500.50
    assert parse_fee_amount("Rs. 500") == 500.0
    assert parse_fee_amount(None) is None
    assert parse_fee_amount("") is None
    assert parse_fee_amount("N/A") is None
    assert parse_fee_amount("null") is None


def test_expiry_check_date_and_datetime():
    now = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)
    assert is_internship_expired("2026-12-25", now=now) is True
    assert is_internship_expired("2026-12-26", now=now) is False
    assert is_internship_expired("2026-12-31", now=now) is False
    assert is_internship_expired("2026-12-26T10:00:00Z", now=now) is True
    assert is_internship_expired("2026-12-26T14:00:00Z", now=now) is False
    assert is_internship_expired(None, now=now) is False


def test_allows_free_and_stipend_across_any_role_and_domain():
    now = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)
    cfg = TrackerConfig()

    free_rec = _make_internship(title="Mechanical Design Intern", type="  free ", fee="0")
    res_free = evaluate_internship_filter(free_rec, cfg, now=now)
    assert res_free.should_notify is True
    assert res_free.normalized_type == "Free"
    assert res_free.fee_unverified is False
    assert res_free.company_scrutiny_status is False

    stipend_rec = _make_internship(
        title="Civil CAD Intern",
        type="STIPEND",
        fee=0,
        stipend="12000",
        raw_data={
            "id": 102,
            "fee": 0,
            "type": "STIPEND",
            "company": {
                "is_under_scrutiny": False,
                "is_application_enabled": True,
                "status": {"label": "Published"},
            },
        },
    )
    res_stipend = evaluate_internship_filter(stipend_rec, cfg, now=now)
    assert res_stipend.should_notify is True
    assert res_stipend.normalized_type == "Stipend"
    assert res_stipend.fee_unverified is False


def test_excludes_paid_and_paid_and_stipend():
    now = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)
    cfg = TrackerConfig()

    for bad_type in ("Paid", "Paid & Stipend", "paid & stipend", None, ""):
        rec = _make_internship(type=bad_type, raw_data={"id": 103, "type": bad_type, "fee": "0"})
        res = evaluate_internship_filter(rec, cfg, now=now)
        assert res.should_notify is False
        assert "disallowed_type" in (res.exclusion_reason or "")


def test_positive_fee_inconsistency_excluded_and_logged(caplog):
    now = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)
    cfg = TrackerConfig()

    inconsistent = _make_internship(
        id=404,
        title="Cloud Intern",
        type="Free",
        fee="Rs. 1,500",
        raw_data={"id": 404, "type": "Free", "fee": "Rs. 1,500"},
    )
    with caplog.at_level(logging.WARNING, logger="vtu_tracker.filters"):
        res = evaluate_internship_filter(inconsistent, cfg, now=now)

    assert res.should_notify is False
    assert "positive_fee_inconsistency" in (res.exclusion_reason or "")
    assert "Fee inconsistency excluded" in caplog.text


def test_missing_or_null_fee_preserved_and_marked_unverified():
    now = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)
    cfg = TrackerConfig()

    missing_fee = _make_internship(
        type="Stipend",
        fee=None,
        stipend="10000",
        raw_data={"id": 105, "type": "Stipend", "fee": None},
    )
    res = evaluate_internship_filter(missing_fee, cfg, now=now)
    assert res.should_notify is True
    assert res.normalized_type == "Stipend"
    assert res.fee_unverified is True
    assert "fee" in res.unknown_eligibility_fields


def test_excludes_expired_and_already_applied_but_allows_unknown_applied():
    now = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)
    cfg = TrackerConfig(filter_exclude_expired=True, filter_exclude_applied=True)

    expired = _make_internship(deadline="2026-12-01")
    res_exp = evaluate_internship_filter(expired, cfg, now=now)
    assert res_exp.should_notify is False
    assert res_exp.exclusion_reason == "expired"

    applied = _make_internship(internship_applied=True)
    res_app = evaluate_internship_filter(applied, cfg, now=now)
    assert res_app.should_notify is False
    assert res_app.exclusion_reason == "already_applied"

    unknown_applied = _make_internship(internship_applied=None)
    res_unk = evaluate_internship_filter(unknown_applied, cfg, now=now)
    assert res_unk.should_notify is True
    assert "application_history" in res_unk.unknown_eligibility_fields


def test_company_scrutiny_publication_and_application_enabled_checks():
    now = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)
    cfg = TrackerConfig()

    under_scrutiny = _make_internship(
        raw_company={"is_under_scrutiny": True, "is_application_enabled": True, "status": {"label": "Published"}}
    )
    assert evaluate_internship_filter(under_scrutiny, cfg, now=now).exclusion_reason == "company_under_scrutiny"

    unknown_scrutiny = _make_internship(raw_company={})
    assert evaluate_internship_filter(unknown_scrutiny, cfg, now=now).exclusion_reason == "company_scrutiny_unknown"

    resubmitted = _make_internship(
        raw_company={"is_under_scrutiny": False, "is_application_enabled": True, "status": {"label": "Re-submitted"}}
    )
    assert evaluate_internship_filter(resubmitted, cfg, now=now).exclusion_reason == "company_not_published(Re-submitted)"

    apps_disabled = _make_internship(
        raw_company={"is_under_scrutiny": False, "is_application_enabled": False, "status": {"label": "Published"}}
    )
    assert evaluate_internship_filter(apps_disabled, cfg, now=now).exclusion_reason == "company_applications_disabled"

    # Verified CompanyRecord overrides stale embedded scrutiny=True when company clears scrutiny
    cleared_company = CompanyRecord(id=1, name="Acme Labs", is_under_scrutiny=False, status="Published")
    res_cleared = evaluate_internship_filter(under_scrutiny, cfg, now=now, company=cleared_company)
    assert res_cleared.should_notify is True
