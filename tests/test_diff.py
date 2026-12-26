"""Unit tests for internship and company diff detection."""

from vtu_tracker.diff import diff_company, diff_internship
from vtu_tracker.models import CompanyRecord, InternshipRecord


def test_diff_new_internship_and_unknown_total_positions():
    rec = InternshipRecord.from_api(
        {
            "id": 5001,
            "title": "Backend Developer",
            "company": {"id": 10, "name": "TechCorp"},
            "city": "Bengaluru",
            "deadline": "2026-12-31",
            "duration": "6 months",
            "fee": "0",
            "stipend": "20000",
            "total_positions": None,
            "work_mode": "Hybrid",
        }
    )
    assert rec.total_positions is None
    assert rec.format_total_positions() == "Unknown"

    events = diff_internship(None, rec, is_baseline=False, detected_at="2026-12-26T08:00:00+00:00")
    assert len(events) == 1
    assert events[0].event_type == "NEW_INTERNSHIP"
    assert events[0].dedupe_key == "internship:5001:new"


def test_diff_internship_field_changes():
    old = InternshipRecord(
        id=5001,
        title="ML Intern",
        company_name="TechCorp",
        fee="500",
        deadline="2026-12-28",
        work_mode="Onsite",
        stipend="10000",
        total_positions=None,
    )
    new = InternshipRecord(
        id=5001,
        title="ML Intern",
        company_name="TechCorp",
        fee="0",
        deadline="2026-12-31",
        work_mode="Remote",
        stipend="15000",
        total_positions=3,
    )
    events = diff_internship(old, new, detected_at="2026-12-26T09:00:00+00:00")
    event_types = {e.event_type for e in events}
    assert "INTERNSHIP_FEE_CHANGED" in event_types
    assert "INTERNSHIP_DEADLINE_CHANGED" in event_types
    assert "INTERNSHIP_WORK_MODE_CHANGED" in event_types
    assert "INTERNSHIP_UPDATED" in event_types


def test_diff_company_scrutiny_status_and_count():
    old = CompanyRecord(
        id=77,
        name="DataWorks",
        internships_count=2,
        is_under_scrutiny=True,
        status="pending",
    )
    new = CompanyRecord(
        id=77,
        name="DataWorks",
        internships_count=4,
        is_under_scrutiny=False,
        status="published",
    )
    events = diff_company(old, new, detected_at="2026-12-26T09:00:00+00:00")
    by_type = {e.event_type: e for e in events}
    assert "COMPANY_SCRUTINY_CLEARED" in by_type
    assert "COMPANY_STATUS_CHANGED" in by_type
    assert "COMPANY_INTERNSHIPS_COUNT_CHANGED" in by_type
    assert by_type["COMPANY_SCRUTINY_CLEARED"].old_value == "True"
    assert by_type["COMPANY_SCRUTINY_CLEARED"].new_value == "False"


def test_diff_new_company():
    comp = CompanyRecord.from_api(
        {
            "id": 88,
            "name": "Agentic Labs",
            "slug": "agentic-labs",
            "internships_count": 1,
            "is_under_scrutiny": False,
            "status": {"value": 2, "label": "Published", "color": "#27AE60"},
            "domain": "agenticlabs.example",
            "city": "Bengaluru",
            "state": "Karnataka",
        }
    )
    assert comp.status == "Published"
    events = diff_company(None, comp)
    assert len(events) == 1
    assert events[0].event_type == "NEW_COMPANY"
