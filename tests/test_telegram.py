"""Unit tests for Telegram IST formatting, consolidated clearance alerts, and deduplication."""

from vtu_tracker.config import TrackerConfig
from vtu_tracker.db import Database
from vtu_tracker.filters import FilterResult
from vtu_tracker.models import ChangeEvent, CompanyRecord, InternshipRecord
from vtu_tracker.telegram_notifier import (
    TelegramNotifier,
    format_company_clearance_alert,
    format_internship_alert,
    format_ist_timestamp,
)


class _MockResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload or {"ok": True}

    def json(self):
        return self._payload


def test_format_ist_timestamp():
    assert format_ist_timestamp("2026-12-26T10:00:00+00:00") == "2026-12-26 15:30:00 IST"
    assert format_ist_timestamp("2026-12-26T10:00:00Z") == "2026-12-26 15:30:00 IST"


def test_format_free_internship_alert_ist_and_direct_link():
    cfg = TrackerConfig()
    rec = InternshipRecord(
        id=99,
        title="Backend Developer",
        company_name="Neural & Co",
        city="Bengaluru",
        fee=None,
        stipend=None,
        work_mode="Remote",
        deadline="2026-12-31",
        type="Free",
        slug="99-backend-developer",
        total_positions=None,
        raw_data={"id": 99, "type": "Free", "fee": None},
    )
    ev = ChangeEvent(
        entity_type="internship",
        entity_id=99,
        event_type="NEW_INTERNSHIP",
        summary="New internship",
        dedupe_key="internship:99:new",
        detected_at="2026-12-26T10:00:00+00:00",
        internship=rec,
        normalized_type="Free",
        fee_unverified=True,
    )
    f_res = FilterResult(
        should_notify=True,
        normalized_type="Free",
        fee_unverified=True,
        company_scrutiny_status=False,
        company_publication_status="Published",
        company_application_enabled=True,
        unknown_eligibility_fields=("fee", "application_history", "seat_availability"),
    )
    msg = format_internship_alert(ev, cfg, filter_result=f_res)
    assert "NEW FREE INTERNSHIP" in msg
    assert "Neural &amp; Co" in msg
    assert "Backend Developer" in msg
    assert "Unverified (not specified)" in msg
    assert "2026-12-26 15:30:00 IST" in msg
    assert "seat availability unknown" in msg
    assert "https://vtu.internyet.in/internships/99-backend-developer" in msg


def test_format_stipend_internship_alert():
    cfg = TrackerConfig()
    rec = InternshipRecord(
        id=100,
        title="AI Engineer",
        company_name="DataFlow",
        city="Mysuru",
        fee="0",
        stipend="25000",
        work_mode="Hybrid",
        deadline="2026-12-31",
        type="Stipend",
        slug="100-ai-engineer",
        total_positions=4,
        raw_data={"id": 100, "type": "Stipend", "fee": "0"},
    )
    ev = ChangeEvent(
        entity_type="internship",
        entity_id=100,
        event_type="INTERNSHIP_BECAME_ELIGIBLE",
        summary="Became eligible",
        dedupe_key="internship:100:became_eligible",
        detected_at="2026-12-26T10:00:00+00:00",
        internship=rec,
        normalized_type="Stipend",
        fee_unverified=False,
    )
    msg = format_internship_alert(ev, cfg)
    assert "STIPEND INTERNSHIP NOW ELIGIBLE" in msg
    assert "Stipend:</b> 25000" in msg
    assert "0 (No fee)" in msg
    assert "https://vtu.internyet.in/internships/100-ai-engineer" in msg


def test_format_consolidated_company_clearance_alert():
    cfg = TrackerConfig()
    comp = CompanyRecord(
        id=7,
        name="Alpha Corp",
        internships_count=2,
        is_under_scrutiny=False,
        status="Published",
    )
    items = [
        (
            InternshipRecord(
                id=1,
                title="Python Intern",
                company_name="Alpha Corp",
                type="Free",
                fee="0",
                deadline="2026-12-31",
                city="Bengaluru",
                work_mode="Remote",
                slug="7-python-intern",
            ),
            FilterResult(should_notify=True, normalized_type="Free", fee_unverified=False),
        ),
        (
            InternshipRecord(
                id=2,
                title="ML Intern",
                company_name="Alpha Corp",
                type="Stipend",
                stipend="15000",
                fee=None,
                deadline="2026-12-31",
                city="Mysuru",
                work_mode="Hybrid",
                slug="7-ml-intern",
            ),
            FilterResult(should_notify=True, normalized_type="Stipend", fee_unverified=True),
        ),
    ]
    msg = format_company_clearance_alert(comp, items, cfg, "2026-12-26T10:15:00+00:00")
    assert "COMPANY CLEARED SCRUTINY" in msg
    assert "Alpha Corp" in msg
    assert "1. Python Intern" in msg
    assert "2. ML Intern" in msg
    assert "15000" in msg
    assert "Unverified (not specified)" in msg
    assert "2026-12-26 15:45:00 IST" in msg
    assert "https://vtu.internyet.in/internships/7-python-intern" in msg
    assert "https://vtu.internyet.in/internships/7-ml-intern" in msg
    assert "Remaining seat availability is unknown" in msg


def test_telegram_notifier_dedup_across_triggers_and_baseline_suppression(tmp_path):
    cfg = TrackerConfig(
        sqlite_db_path=tmp_path / "t.db",
        telegram_bot_token="123456:TESTTOKEN",
        telegram_chat_id="99999",
        telegram_enabled=True,
    )
    sent_calls = []

    def mock_post(url, json=None, timeout=15):
        sent_calls.append((url, json))
        return _MockResponse(200, {"ok": True})

    rec = InternshipRecord(
        id=2, title="Data Engineer", company_name="DataCo", type="Free", fee="0", slug="1-data-eng"
    )
    comp = CompanyRecord(id=1, name="DataCo", is_under_scrutiny=False, status="Published")

    with Database(cfg.sqlite_db_path) as db:
        notifier = TelegramNotifier(cfg, db, post_fn=mock_post)
        run_id = db.start_run("incremental")

        baseline_ev = ChangeEvent(
            entity_type="internship",
            entity_id=1,
            event_type="NEW_INTERNSHIP",
            summary="Baseline",
            dedupe_key="internship:1:baseline",
            detected_at="2026-12-26T10:00:00+00:00",
            internship=rec,
            normalized_type="Free",
            is_baseline=True,
        )
        ev_id_b = db.record_change_event(run_id, baseline_ev)
        assert notifier.notify_event(ev_id_b, baseline_ev) is False
        assert len(sent_calls) == 0

        # Consolidated clearance alert sends once and marks internship #2 as notified
        comp_ev = ChangeEvent(
            entity_type="company",
            entity_id=1,
            event_type="COMPANY_SCRUTINY_CLEARED",
            summary="Cleared",
            dedupe_key="company:1:scrutiny:True->False",
            detected_at="2026-12-26T10:05:00+00:00",
            company=comp,
        )
        comp_ev_id = db.record_change_event(run_id, comp_ev)
        assert (
            notifier.notify_company_clearance(
                comp_ev_id,
                comp,
                [(rec, FilterResult(should_notify=True, normalized_type="Free"))],
                "2026-12-26T10:05:00+00:00",
            )
            is True
        )
        assert len(sent_calls) == 1

        # Subsequent NEW_INTERNSHIP event for id=2 must be deduplicated cleanly
        live_ev = ChangeEvent(
            entity_type="internship",
            entity_id=2,
            event_type="NEW_INTERNSHIP",
            summary="Live",
            dedupe_key="internship:2:new",
            detected_at="2026-12-26T10:05:00+00:00",
            internship=rec,
            normalized_type="Free",
            is_baseline=False,
        )
        ev_id_l = db.record_change_event(run_id, live_ev)
        assert notifier.notify_event(ev_id_l, live_ev) is False
        assert len(sent_calls) == 1
