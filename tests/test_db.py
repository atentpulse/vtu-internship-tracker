"""Unit tests for SQLite persistence layer."""

from vtu_tracker.db import Database
from vtu_tracker.models import ChangeEvent, CompanyRecord, InternshipRecord


def test_db_roundtrip_and_dedupe(tmp_path):
    db_path = tmp_path / "tracker.db"
    with Database(db_path) as db:
        comp = CompanyRecord(
            id=1,
            name="AI Co",
            slug="ai-co",
            internships_count=3,
            is_under_scrutiny=True,
            status="under_review",
            domain="aico.example",
            city="Bengaluru",
            state="KA",
            raw_data={"id": 1, "name": "AI Co"},
        )
        db.upsert_company(comp)
        loaded_comp = db.get_company(1)
        assert loaded_comp is not None
        assert loaded_comp.name == "AI Co"
        assert loaded_comp.is_under_scrutiny is True

        rec = InternshipRecord(
            id=10,
            title="Python Developer",
            company_name="AI Co",
            company_id=1,
            total_positions=None,
            raw_data={"id": 10},
        )
        db.upsert_internship(rec)
        loaded_rec = db.get_internship(10)
        assert loaded_rec is not None
        assert loaded_rec.title == "Python Developer"
        assert loaded_rec.total_positions is None

        run_id = db.start_run("incremental")
        ev = ChangeEvent(
            entity_type="internship",
            entity_id=10,
            event_type="NEW_INTERNSHIP",
            summary="New internship",
            dedupe_key="internship:10:new",
            detected_at="2026-12-26T10:00:00+00:00",
            internship=rec,
        )
        ev_id = db.record_change_event(run_id, ev)
        assert db.has_notification_been_sent("internship:10:new") is False
        db.record_notification(
            dedupe_key="internship:10:new",
            event_id=ev_id,
            channel="telegram",
            status="sent",
            message_text="hello",
        )
        assert db.has_notification_been_sent("internship:10:new") is True

        db.finish_run(run_id, status="completed", pages_fetched=2, notifications_sent=1)
        assert db.count_completed_runs() == 1
        db.set_state("verified_companies_endpoint", "https://vtuapi.internyet.in/api/v2/companies")
        assert db.get_state("verified_companies_endpoint") == "https://vtuapi.internyet.in/api/v2/companies"


def test_db_status_breakdown_and_verified_company_relationships(tmp_path):
    db_path = tmp_path / "status.db"
    with Database(db_path) as db:
        # 1. Under scrutiny, dict status 'Under Review'
        db.upsert_company(
            CompanyRecord.from_api(
                {
                    "id": 1,
                    "name": "Scrutiny Co",
                    "slug": "scrutiny-co",
                    "is_under_scrutiny": True,
                    "status": {"value": 1, "label": "Under Review"},
                }
            )
        )
        # 2. Not under scrutiny, dict status 'Published'
        db.upsert_company(
            CompanyRecord.from_api(
                {
                    "id": 2,
                    "name": "Published Co",
                    "slug": "published-co",
                    "is_under_scrutiny": False,
                    "status": {"value": 2, "label": "Published"},
                }
            )
        )
        # 3. Unknown scrutiny, null status
        db.upsert_company(
            CompanyRecord.from_api(
                {
                    "id": 3,
                    "name": "Unknown Co",
                    "slug": "unknown-co",
                    "is_under_scrutiny": None,
                    "status": None,
                }
            )
        )
        # 4 & 5. Ambiguous company names with different slugs
        db.upsert_company(
            CompanyRecord(id=4, name="Twin Co", slug="twin-a", is_under_scrutiny=True, status="Published", raw_data={"id": 4})
        )
        db.upsert_company(
            CompanyRecord(id=5, name="Twin Co", slug="twin-b", is_under_scrutiny=False, status="Published", raw_data={"id": 5})
        )

        # Internships:
        # - Linked by company.slug in raw_json to company #1 (under scrutiny) -> Free
        db.upsert_internship(
            InternshipRecord.from_api(
                {
                    "id": 101,
                    "title": "Free A",
                    "type": "Free",
                    "company": {"name": "Scrutiny Co", "slug": "scrutiny-co"},
                }
            )
        )
        # - Linked by company_id=2 (not under scrutiny) -> Stipend
        db.upsert_internship(
            InternshipRecord.from_api(
                {
                    "id": 102,
                    "title": "Stipend B",
                    "type": "Stipend",
                    "company_id": 2,
                    "company": "Published Co",
                }
            )
        )
        # - Linked by unique company_name 'Unknown Co' -> Free
        db.upsert_internship(
            InternshipRecord.from_api(
                {
                    "id": 103,
                    "title": "Free C",
                    "type": "Free",
                    "company": "Unknown Co",
                }
            )
        )
        # - Ambiguous name 'Twin Co' without company_id or slug -> unverified company relationship
        db.upsert_internship(
            InternshipRecord.from_api(
                {
                    "id": 104,
                    "title": "Stipend Ambiguous",
                    "type": "Stipend",
                    "company": "Twin Co",
                }
            )
        )
        # - Paid internship (should not be counted in Free or Stipend totals)
        db.upsert_internship(
            InternshipRecord.from_api(
                {
                    "id": 105,
                    "title": "Paid D",
                    "type": "Paid",
                    "company_id": 2,
                    "company": "Published Co",
                }
            )
        )

        stats = db.get_status_breakdown()
        assert stats["total_companies"] == 5
        assert stats["companies_under_scrutiny"] == 2
        assert stats["companies_not_under_scrutiny"] == 2
        assert stats["companies_unknown_scrutiny"] == 1
        assert stats["company_status_breakdown"] == {
            "Published": 3,
            "Under Review": 1,
            "Unknown": 1,
        }
        assert stats["total_free_internships"] == 2
        assert stats["total_stipend_internships"] == 2
        by_s = stats["internships_by_company_scrutiny"]
        assert by_s["under_scrutiny"] == {"free": 1, "stipend": 0}
        assert by_s["not_under_scrutiny"] == {"free": 0, "stipend": 1}
        assert by_s["unknown_scrutiny"] == {"free": 1, "stipend": 0}
        assert by_s["unverified_company"] == {"free": 0, "stipend": 1}
