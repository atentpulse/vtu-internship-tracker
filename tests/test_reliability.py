"""Reliability regressions; all state is isolated, all HTTP is mocked."""

from datetime import datetime, timedelta, timezone
from dataclasses import replace
from contextlib import closing
import sqlite3

import pytest

from vtu_tracker.client import ApiPageResult, PortalApiClient, RateLimitError, RequestBudgetExceeded
from vtu_tracker.config import TrackerConfig
from vtu_tracker.db import Database, SCHEMA_SQL
from vtu_tracker.eligibility import seed_existing_eligibility, period_key
from vtu_tracker.freshness import record_feed_page
from vtu_tracker.models import CompanyRecord, InternshipRecord, PaginationInfo
from vtu_tracker.monitor import RunSummary, _process_companies_page, _process_internships_page, run_monitoring_cycle
from vtu_tracker.process_lock import tracker_lock
from vtu_tracker.scheduling import CycleScheduler
from vtu_tracker.telegram_notifier import TelegramNotifier


def company(**changes):
    return {"id": 5, "name": "Test Co", "slug": "test-co", "status": {"label": "Published"},
            "is_under_scrutiny": False, **changes}


def internship(iid=1, **changes):
    return {"id": iid, "title": f"Test internship {iid}", "company_id": 5, "company": company(),
            "type": "Free", "fee": "0", "deadline": "2099-12-31", **changes}


class Response:
    def __init__(self, status=200, payload=None):
        self.status_code = status
        self.payload = payload or {"ok": status == 200}

    def json(self):
        return self.payload


class Harness:
    def __init__(self, path):
        self.config = TrackerConfig(sqlite_db_path=path, telegram_bot_token="TEST", telegram_chat_id="TEST")
        self.db = Database(path)
        self.calls = []
        self.responses = []
        self.reconnect()

    def reconnect(self):
        def post(_url, json, timeout):
            self.calls.append(json["text"])
            result = self.responses.pop(0) if self.responses else Response()
            if isinstance(result, Exception):
                raise result
            return result
        self.notifier = TelegramNotifier(self.config, self.db, post_fn=post)

    def reopen(self):
        self.db.close()
        self.db = Database(self.config.sqlite_db_path)
        self.reconnect()

    def observe(self, *records):
        run = self.db.start_run("incremental")
        _process_internships_page(db=self.db, config=self.config, notifier=self.notifier, run_id=run,
                                  raw_records=list(records), is_baseline=False, summary=RunSummary(run, "running"))

    def observe_company(self, raw, client=None):
        run = self.db.start_run("incremental")
        _process_companies_page(db=self.db, config=self.config, notifier=self.notifier, run_id=run,
                                raw_records=[raw], is_baseline=False, summary=RunSummary(run, "running"), client=client)

    def deliver(self):
        return self.notifier.deliver_pending()


@pytest.fixture
def h(tmp_path):
    result = Harness(tmp_path / "isolated.db")
    try:
        yield result
    finally:
        result.db.close()


def test_first_eligibility_and_repeat_suppression(h):
    h.observe(internship())
    assert h.db.eligibility_state(1)["delivery"] == "pending"
    assert h.deliver() == 1
    h.observe(internship(), internship())
    assert h.deliver() == 0
    assert h.db.has_notification_been_sent(period_key(1, 1))
    assert len(h.calls) == 1


def test_multiple_reopening_periods_persist_across_restart(h):
    h.observe(internship())
    assert h.deliver() == 1
    for period in (2, 3):
        h.observe(internship(type="Paid"))
        assert h.db.eligibility_state(1)["eligible"] == 0
        h.reopen()
        h.observe(internship())
        assert h.deliver() == 1
        assert h.db.eligibility_state(1)["period"] == period
        h.reopen()
        h.observe(internship())
        assert h.deliver() == 0
    assert all(h.db.has_notification_been_sent(period_key(1, n)) for n in (1, 2, 3))


@pytest.mark.parametrize("bad", ["Paid", "Paid & Stipend"])
def test_paid_type_restoration_only_when_allowed(h, bad):
    h.observe(internship(type=bad))
    assert h.deliver() == 0
    h.observe(internship(type="Stipend"))
    assert h.deliver() == 1


@pytest.mark.parametrize("old,new", [
    ({"is_under_scrutiny": True}, {"is_under_scrutiny": False}),
    ({"status": {"label": "Re-submitted"}}, {"status": {"label": "Published"}}),
    ({"is_application_enabled": False}, {"is_application_enabled": True}),
])
def test_company_dependency_restoration_without_internship_metadata_change(h, old, new):
    h.observe_company(company(**old))
    raw = internship(company=company(**old))
    h.observe(raw)
    assert h.deliver() == 0
    h.observe_company(company(**new))
    assert h.deliver() == 1
    assert h.db.eligibility_state(1)["period"] == 1
    h.observe_company(company(**new))
    assert h.deliver() == 0


def test_embedded_application_enabled_restoration(h):
    h.observe(internship(company=company(is_application_enabled=False)))
    assert h.deliver() == 0
    h.observe(internship(company=company(is_application_enabled=True)))
    assert h.deliver() == 1


def test_missing_signal_does_not_reopen_explicitly_closed_company(h):
    h.observe_company(company(status={"label": "Re-submitted"}))
    h.observe(internship(company=company(status={"label": "Re-submitted"})))
    h.observe_company(company(status=None))
    h.observe(internship(company=company(status=None)))
    assert h.deliver() == 0
    h.observe_company(company())
    assert h.deliver() == 1


def test_deadline_extension_and_shortening(h):
    h.observe(internship(deadline="2000-01-01"))
    assert h.deliver() == 0
    h.observe(internship(deadline="2099-12-31"))
    assert h.deliver() == 1
    h.observe(internship(deadline="2099-12-27"))
    assert h.deliver() == 0
    h.observe(internship(deadline="2000-01-01"))
    h.observe(internship(deadline=None))
    assert h.deliver() == 0
    h.observe(internship(deadline="2099-12-31"))
    assert h.deliver() == 1


def test_expired_between_poll_observations_reopens(h):
    h.observe(internship())
    assert h.deliver() == 1
    # Simulate time passing beyond the stored deadline without a poll.
    h.db.upsert_internship(InternshipRecord.from_api(internship(deadline="2000-01-01")))
    h.observe(internship(deadline="2099-12-31"))
    assert h.deliver() == 1
    assert h.db.eligibility_state(1)["period"] == 2


def test_company_scope_and_feed_share_period_and_consolidated_delivery(h):
    h.observe_company(company(is_under_scrutiny=True))
    h.observe(internship(company=company(is_under_scrutiny=True)))
    class Scope:
        def fetch_company_internships(self, cid, max_pages):
            assert cid == 5 and max_pages >= 1
            return [internship(1), internship(2)]
    h.observe_company(company(), Scope())
    h.observe(internship(1), internship(2))
    assert h.deliver() == 1
    assert "COMPANY CLEARED SCRUTINY" in h.calls[0]
    assert "Test internship 1" in h.calls[0] and "Test internship 2" in h.calls[0]
    assert all(h.db.has_notification_been_sent(period_key(i, 1)) for i in (1, 2))
    h.observe(internship(1), internship(2))
    assert h.deliver() == 0


def test_confirmed_telegram_failure_is_retried_on_later_cycle_after_restart(h):
    h.responses.extend([Response(500), Response()])
    h.observe(internship())
    assert h.deliver() == 0
    assert h.db.eligibility_state(1)["delivery"] == "pending"
    h.reopen()
    assert h.deliver() == 1
    assert h.deliver() == 0
    assert len(h.calls) == 2


def test_failed_delivery_is_cancelled_if_ineligible_before_retry(h):
    h.responses.append(Response(400))
    h.observe(internship())
    assert h.deliver() == 0
    h.observe(internship(type="Paid"))
    assert h.deliver() == 0
    h.observe(internship())
    assert h.deliver() == 1
    assert h.db.has_notification_been_sent(period_key(1, 2))


def test_ambiguous_delivery_not_automatically_duplicated(h):
    h.responses.append(TimeoutError())
    h.observe(internship())
    assert h.deliver() == 0
    h.reopen()
    assert h.db.eligibility_state(1)["delivery"] == "uncertain"
    assert h.deliver() == 0
    assert len(h.calls) == 1


def test_known_connection_refusal_retries(h):
    h.responses.extend([ConnectionRefusedError(), Response()])
    h.observe(internship())
    assert h.deliver() == 0
    assert h.db.eligibility_state(1)["delivery"] == "pending"
    assert h.deliver() == 1


def test_interrupted_send_claim_survives_restart(h):
    h.observe(internship())
    assert h.db.set_delivery(1, 1, "sending", expected="pending")
    h.reopen()
    assert h.db.recover_interrupted_deliveries() == 1
    assert h.db.eligibility_state(1)["delivery"] == "uncertain"
    assert h.deliver() == 0


def test_telegram_retry_after_blocks_next_pending_delivery(h):
    h.responses.append(Response(429, {"ok": False, "parameters": {"retry_after": 600}}))
    h.observe(internship(1), internship(2))
    assert h.deliver() == 0
    assert len(h.calls) == 1
    h.reopen()
    assert h.deliver() == 0
    assert len(h.calls) == 1


def test_legacy_schema_migration_no_flood_and_idempotent(tmp_path):
    path = tmp_path / "legacy.db"
    # Use precisely the unchanged pre-upgrade schema, not a fresh migrated DB.
    c = sqlite3.connect(path)
    c.executescript(SCHEMA_SQL.split("CREATE TABLE IF NOT EXISTS internship_eligibility")[0])
    import json
    for iid, raw in [(1, internship(1)), (2, internship(2)), (3, internship(3, type="Paid"))]:
        c.execute("""INSERT INTO internships(id,title,company_name,company_id,type,fee,deadline,raw_json,
                   first_seen_at,last_seen_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                  (iid, raw["title"], "Test Co", 5, raw["type"], "0", raw["deadline"], json.dumps(raw),
                   "2000-01-01", "2000-01-01", "2000-01-01"))
    c.execute("INSERT INTO portal_state VALUES('baseline_completed','true','2000-01-01')")
    c.execute("INSERT INTO notifications(dedupe_key,channel,status,message_text,sent_at) VALUES(?,?,?,?,?)",
              ("internship_eligible:1", "telegram", "sent", "historical", "2000-01-01"))
    c.commit(); c.close()
    h = Harness(path)
    try:
        assert seed_existing_eligibility(h.db, h.config) == 3
        assert h.db.eligibility_state(1)["delivery"] == "sent"
        assert h.db.eligibility_state(2)["delivery"] == "suppressed"
        assert seed_existing_eligibility(h.db, h.config) == 0
        h.reopen()
        h.observe(internship(1), internship(2), internship(3, type="Paid"))
        assert h.deliver() == 0
        h.observe(internship(1, type="Paid"), internship(3))
        h.observe(internship(1))
        assert h.deliver() == 2
        assert h.db.has_notification_been_sent("internship_eligible:1")
        assert h.db.has_notification_been_sent(period_key(1, 2))
        assert h.db._conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    finally:
        h.db.close()


def test_transaction_rolls_back_snapshot_and_period(h):
    with pytest.raises(RuntimeError):
        with h.db.transaction():
            h.db.upsert_internship(InternshipRecord.from_api(internship()))
            h.db.store_eligibility(1, period=1, eligible=True, reason=None, delivery="pending")
            raise RuntimeError("simulated interruption")
    assert h.db.get_internship(1) is None and h.db.eligibility_state(1) is None


class Clock:
    def __init__(self):
        self.mono = 0.0
        self.wall = datetime(2026, 12, 26, tzinfo=timezone.utc)

    def advance(self, seconds, wall_seconds=None):
        self.mono += seconds
        self.wall += timedelta(seconds=seconds if wall_seconds is None else wall_seconds)

    def scheduler(self):
        return CycleScheduler(300, monotonic=lambda: self.mono, wall=lambda: self.wall)


def test_schedule_start_to_start_and_rate_limit():
    clock = Clock(); scheduler = clock.scheduler(); first = scheduler.start()
    clock.advance(50)
    assert scheduler.duration(first) == 50
    scheduler.schedule_next(first)
    assert scheduler.target == 300
    assert scheduler.wait(lambda delay: (clock.advance(delay), False)[1]) is False
    second = scheduler.start(); assert second.monotonic == 300 and second.drift == 0
    clock.advance(15)
    scheduler.schedule_next(second, retry_after=600)
    assert scheduler.target == 915


def test_suspend_and_recovery_no_catchup(caplog):
    clock = Clock(); scheduler = clock.scheduler(); first = scheduler.start()
    clock.advance(50); scheduler.schedule_next(first)
    clock.advance(730)
    with caplog.at_level("WARNING"):
        second = scheduler.start()
    assert second.drift == 480
    assert "Abnormal scheduling delay" in caplog.text
    clock.advance(51); scheduler.schedule_next(second)
    assert scheduler.target == second.monotonic + 300


def test_wall_only_suspend_or_clock_change_and_overrun(caplog):
    clock = Clock(); scheduler = clock.scheduler(); first = scheduler.start()
    clock.advance(50); scheduler.schedule_next(first)
    clock.advance(250, wall_seconds=700)
    with caplog.at_level("WARNING"):
        second = scheduler.start()
    assert second.drift == 0 and second.wall_drift == 450
    assert "clock adjustment" in caplog.text
    clock.advance(350); scheduler.schedule_next(second)
    assert scheduler.target == clock.mono + 300


def test_request_budget_counts_retries():
    def transport(*args):
        return 503, {}, {}
    client = PortalApiClient(TrackerConfig(max_requests_per_run=1), transport=transport, sleep_fn=lambda _: None)
    with pytest.raises(RequestBudgetExceeded):
        client.fetch_internships_page(1)
    assert client.requests_made == 1


def test_reserve_recovers_only_after_full_window():
    clock = Clock()
    def transport(*args):
        return 200, {"x-ratelimit-remaining": "10"}, {"data": []}
    client = PortalApiClient(TrackerConfig(), transport=transport, sleep_fn=lambda _: None, monotonic=lambda: clock.mono)
    client.fetch_internships_page(1)
    client.reset_run_budget(); clock.advance(59)
    with pytest.raises(RateLimitError):
        client.fetch_internships_page(1)
    clock.advance(1)
    client.fetch_internships_page(1)
    assert client.requests_made == 1


def test_cycle_timing_and_rate_limit_persisted(h):
    h.db.set_state("baseline_completed", True)
    cfg = replace(h.config, backoff_max_seconds=5)
    client = PortalApiClient(cfg, transport=lambda *args: (429, {"retry-after": "600"}, {}), sleep_fn=lambda _: None)
    # Seed order so the first real API call is deterministic.
    h.db.set_state("companies_listing_order", "newest_first")
    res = run_monitoring_cycle(cfg, h.db, client, h.notifier)
    assert res.status == "rate_limited" and res.retry_after_seconds == 600 and res.requests_made == 1
    assert h.db.get_state("portal_retry_not_before")
    timing = h.db._conn.execute("SELECT * FROM cycle_timing WHERE run_id=?", (res.run_id,)).fetchone()
    assert timing["expected_start_at"] and timing["actual_start_at"] and timing["execution_seconds"] >= 0


def page(n, total, ids=(), count=2):
    return ApiPageResult([internship(i) for i in ids], PaginationInfo(current_page=n, total_pages=total, total=count, per_page=1),
                         {"meta": {"pagination": {"current_page": n, "total_pages": total, "total": count, "per_page": 1}}})


def test_stale_tracking_requires_complete_stable_sweeps_and_clears_on_sighting(h):
    h.db.upsert_internship(InternshipRecord.from_api(internship()), seen_at="2000-01-01")
    params = {"internship_type": "Free"}
    record_feed_page(h.db, "free", params, 1, page(1, 2, ids=[101]))
    assert not h.db.is_suspect_stale(1)
    record_feed_page(h.db, "free", params, 2, page(2, 2, ids=[102]))
    assert not h.db.is_suspect_stale(1)
    record_feed_page(h.db, "free", params, 2, page(2, 2, ids=[102]))
    assert not h.db.is_suspect_stale(1)
    record_feed_page(h.db, "free", params, 1, page(1, 2, ids=[101]))
    assert h.db.is_suspect_stale(1)
    assert h.db.get_internship(1) is not None
    h.observe(internship())
    assert not h.db.is_suspect_stale(1)


def test_pagination_change_resets_incomplete_sweep(h):
    h.db.upsert_internship(InternshipRecord.from_api(internship()), seen_at="2000-01-01")
    params = {"internship_type": "Free"}
    record_feed_page(h.db, "free", params, 1, page(1, 2, ids=[101]))
    record_feed_page(h.db, "free", params, 2, page(2, 3, ids=[102], count=3))
    record_feed_page(h.db, "free", params, 3, page(3, 3, ids=[103], count=3))
    row = h.db._conn.execute("SELECT completed_sweeps FROM feed_coverage").fetchone()
    assert row[0] == 0 and not h.db.is_suspect_stale(1)
    record_feed_page(h.db, "free", params, 1, page(1, 3, ids=[1], count=3))
    assert not h.db.is_suspect_stale(1)


def test_truncated_page_is_not_counted_as_coverage(h):
    record_feed_page(h.db, "free", {"internship_type": "Free"}, 1, page(1, 2))
    assert h.db._conn.execute("SELECT COUNT(*) FROM feed_coverage").fetchone()[0] == 0


def test_offline_migrate_command_and_readonly_legacy_status(tmp_path, monkeypatch):
    from vtu_tracker import monitor
    path = tmp_path / "legacy.db"
    c = sqlite3.connect(path)
    c.executescript(SCHEMA_SQL.split("CREATE TABLE IF NOT EXISTS internship_eligibility")[0])
    c.execute("INSERT INTO portal_state VALUES('baseline_completed','true','2000-01-01')")
    c.commit(); c.close()
    cfg = TrackerConfig(sqlite_db_path=path, log_file_path=tmp_path / "test.log")
    monkeypatch.setattr(TrackerConfig, "from_env", classmethod(lambda cls, *_: cfg))
    monkeypatch.setattr(monitor, "setup_logging", lambda *args: None)
    assert monitor.main(["status"]) == 0
    assert monitor.main(["run"]) == 1
    assert monitor.main(["migrate"]) == 1
    with sqlite3.connect(path) as c:
        assert c.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='internship_eligibility'").fetchone()[0] == 0
    assert monitor.main(["migrate", "--confirm-stopped"]) == 0
    assert monitor.main(["migrate", "--confirm-stopped"]) == 0
    with Database(path, readonly=True) as db:
        assert db.get_state("eligibility_periods_initialized") is True


def test_sqlite_backup_and_restore_preserves_preupgrade_schema(tmp_path):
    live = tmp_path / "isolated.db"
    pre = tmp_path / "pre-upgrade.db"
    archive = tmp_path / "post-upgrade.db"
    with closing(sqlite3.connect(live)) as original:
        original.executescript(SCHEMA_SQL.split("CREATE TABLE IF NOT EXISTS internship_eligibility")[0])
        original.execute("INSERT INTO portal_state VALUES('baseline_completed','true','2000-01-01')")
        original.commit()
        with closing(sqlite3.connect(pre)) as backup:
            original.backup(backup)
    with Database(live) as upgraded:
        seed_existing_eligibility(upgraded, TrackerConfig(sqlite_db_path=live))
        assert upgraded.get_state("eligibility_periods_initialized")
        with closing(sqlite3.connect(archive)) as saved:
            upgraded._conn.backup(saved)
    with closing(sqlite3.connect(pre.as_uri() + "?mode=ro", uri=True)) as source:
        with closing(sqlite3.connect(live)) as restored:
            source.backup(restored)
            assert restored.execute("PRAGMA quick_check").fetchone()[0] == "ok"
            assert restored.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='internship_eligibility'").fetchone()[0] == 0
    with Database(archive, readonly=True) as archived:
        assert archived.get_state("eligibility_periods_initialized")


def test_company_count_change_does_not_create_generic_alert(h):
    h.observe_company(company(internships_count=5))
    h.observe(internship())
    assert h.deliver() == 1
    h.observe_company(company(internships_count=2))
    assert h.deliver() == 0


def test_paid_types_never_alert_even_if_misconfigured(h):
    h.config = replace(h.config, allowed_internship_types=("Free", "Stipend", "Paid", "Paid & Stipend"))
    h.reconnect()
    h.observe(internship(1, type="Paid"), internship(2, type="Paid & Stipend"))
    assert h.deliver() == 0


def test_cli_process_lock_prevents_second_owner(tmp_path):
    path = tmp_path / "lock-test.db"
    with tracker_lock(path):
        with pytest.raises(RuntimeError, match="Another updated tracker"):
            with tracker_lock(path):
                pytest.fail("overlapping owner")
    with tracker_lock(path):
        pass
