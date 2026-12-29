"""V2.1 regression tests. Every API and Telegram operation is mocked."""
from collections import Counter
import json

import pytest

from test_v2 import Harness, company, internship, page
from vtu_tracker.db import Database
from vtu_tracker.models import CompanyRecord
from vtu_tracker.monitor import build_parser
from vtu_tracker.telegram_notifier import TelegramNotifier
from vtu_tracker.v2 import Result
from vtu_tracker.v2_state import Settings
from vtu_tracker.v21 import AdaptiveCoordinator, AdaptiveState, migrate
from scripts.benchmark_v21 import benchmark, verify_snapshot


class AdaptiveHarness(Harness):
    def reopen_coordinator(self):
        migrate(self.db)
        def post(url,json,timeout):
            from test_v2 import Response
            self.sent.append(json["text"])
            return Response()
        self.notifier=TelegramNotifier(self.cfg,self.db,post_fn=post)
        self.co=AdaptiveCoordinator(self.cfg,self.db,self.notifier,self.settings,
            transport=self.transport,mocked=True,wall=self.clock.wall,monotonic=self.clock.mono,
            jitter=lambda *_:0)
        self.co.initialize()
        self.s=self.co.state; self.r=self.co.rate


@pytest.fixture
def a(tmp_path):
    h=AdaptiveHarness(tmp_path)
    try: yield h
    finally: h.close()


def block(a):
    a.db.upsert_company(CompanyRecord.from_api(company(is_under_scrutiny=True)))


def admit(a):
    a.clock.advance(a.r.delay()+.001)
    a.s.promote_intents(a.r.now())
    task=a.s.select(a.r.now())
    assert task
    decision=a.s.last_decision.copy()
    seq,now=a.r.admit(task)
    a.s.finish_attempt(seq,now,"200",0)
    a.s.finish(task,now)
    return task,decision


def test_v21_cli_and_separate_opt_in():
    parser=build_parser()
    assert parser.parse_args(["run"]).command=="run"
    assert parser.parse_args(["run-v2"]).command=="run-v2"
    assert parser.parse_args(["run-v21"]).concurrency==1
    for profile in ("conservative","intermediate","target"):
        with pytest.raises(ValueError,match="mock-only"):
            Settings(profile=profile).validate()


def test_migration_requires_baseline_and_eligibility(tmp_path):
    with Database(tmp_path/"fresh.db") as db:
        with pytest.raises(ValueError,match="baseline"):
            migrate(db)
        db.set_state("baseline_completed",True)
        with pytest.raises(ValueError,match="eligibility"):
            migrate(db)
        assert db.get_state("v21_schema_version") is None


def test_migration_preserves_existing_history_and_does_not_invent_map(a):
    a.observe("internships:filter_0:1",[internship()])
    tables=("companies","internships","monitoring_runs","change_events","notifications","internship_eligibility","v2_attempts","v2_tasks")
    def rows(): return {t:[tuple(r) for r in a.db._conn.execute(f"SELECT * FROM {t} ORDER BY rowid")] for t in tables}
    before=rows(); migrate(a.db); migrate(a.db)
    assert rows()==before
    assert a.db._conn.execute("SELECT COUNT(*) FROM v21_company_page_evidence").fetchone()[0]==0
    assert a.db._conn.execute("PRAGMA integrity_check").fetchone()[0]=="ok"
    assert not a.db._conn.execute("PRAGMA foreign_key_check").fetchall()
    assert len(a.sent)==1


def test_legacy_cursor_is_hint_not_fake_observation(a):
    block(a)
    a.db.set_state("v21_initialized",False)
    a.db.set_state("companies_reconcile_cursor",5)
    a.s.initialize_hints(a.co.feeds,a.r.now())
    assert a.db.get_state("v21_cursor:companies")==5
    assert not a.db._conn.execute("SELECT 1 FROM v2_company_pages").fetchone()
    assert not a.db._conn.execute("SELECT 1 FROM v2_tasks WHERE last_success IS NOT NULL").fetchone()
    # First check page one, then continue from the validated legacy cursor.
    t,_=admit(a); assert t.key=="companies:1"
    t,_=admit(a); assert t.feed!="companies"
    t,_=admit(a); assert t.key=="companies:5"


def test_invalid_legacy_cursor_falls_back(a):
    a.db.set_state("v21_initialized",False)
    a.db.set_state("companies_reconcile_cursor",500)
    a.s.initialize_hints(a.co.feeds,a.r.now())
    assert a.db.get_state("v21_cursor:companies")==1


def test_cold_phase_requires_blocked_company_and_is_bounded(a):
    assert not a.s.cold()
    block(a); assert a.s.cold()
    a.db.set_state("v21_cold_remaining",1)
    _,d=admit(a); assert d["cold"]
    assert not a.s.cold()
    assert a.db.get_state("v21_cold_remaining")==0


def test_cold_reserves_other_feeds_and_scoped_tasks(a):
    block(a)
    a.s.trigger_company(5,a.r.now())
    decisions=[admit(a)[1] for _ in range(12)]
    counts=Counter(d["selected"] for d in decisions)
    assert counts["company"]>=5
    assert counts["recent"]>=1 and counts["background"]>=1 and counts["special"]>=1


def test_warm_coverage_before_repeated_known_pages(a):
    a.db.set_state("v21_cold_remaining",0)
    for _ in range(12): admit(a)
    assert a.db._conn.execute("SELECT COUNT(*) FROM v2_tasks WHERE feed!='companies' AND last_success IS NOT NULL").fetchone()[0]>=5
    assert a.db._conn.execute("SELECT COUNT(*) FROM v2_tasks WHERE feed='companies' AND last_success IS NOT NULL").fetchone()[0]>=3


def test_scoped_and_retry_alternate_when_ready(a):
    a.s.trigger_company(5,a.r.now()); a.s.promote_intents(a.r.now())
    a.db._conn.execute("UPDATE v2_tasks SET retries=1 WHERE task_key='companies:2'")
    a.db._commit()
    a.db.set_state("v21_slot",5)
    assert a.s.select(a.r.now()).key=="companies:2"
    a.db.set_state("v21_special_turn",1)
    assert a.s.select(a.r.now()).key=="company:5"


def test_company_map_only_observed_and_absence_does_not_delete(a):
    a.observe("companies:2",[company(is_under_scrutiny=True)],2)
    assert a.db._conn.execute("SELECT page FROM v2_company_pages WHERE company_id=5").fetchone()[0]==2
    assert a.db._conn.execute("SELECT COUNT(*) FROM v21_company_page_evidence").fetchone()[0]==1
    a.observe("companies:2",[company(6)],2)
    assert not a.db._conn.execute("SELECT 1 FROM v2_company_pages WHERE company_id=5").fetchone()
    assert a.db.get_company(5) is not None


def test_company_map_backoff_on_stable_page(a):
    for _ in range(4): a.observe("companies:2",[company(is_under_scrutiny=True)],2)
    assert a.db._conn.execute("SELECT stable_checks FROM v21_company_page_evidence WHERE page=2").fetchone()[0]==2
    a.observe("companies:2",[company(is_under_scrutiny=False)],2)
    assert a.db._conn.execute("SELECT stable_checks FROM v21_company_page_evidence WHERE page=2").fetchone()[0]==0


def test_topology_expansion_invalidates_hints_and_registers_page(a):
    a.observe("companies:2",[company(is_under_scrutiny=True)],2)
    a.observe("companies:1",[company(10)],1,8)
    assert a.task("companies:8").page==8
    assert not a.db._conn.execute("SELECT 1 FROM v21_company_page_evidence WHERE page=2").fetchone()
    assert a.db.get_company(5) is not None


def test_late_old_topology_response_not_observed_hint(a):
    old=a.claim("companies:2")
    a.observe("companies:1",[company(10)],1,8)
    a.co.complete(*old,Result(200,{},page([company()],2,7),0.1))
    assert not a.db._conn.execute("SELECT 1 FROM v21_company_page_evidence WHERE page=2").fetchone()


def test_unspecified_page_does_not_create_hint(a):
    t,q,started=a.claim("companies:2")
    raw={"data":[company()],"meta":{"pagination":{"total_pages":7}}}
    a.co.complete(t,q,started,Result(200,{},raw,.1))
    assert not a.db._conn.execute("SELECT 1 FROM v21_company_page_evidence WHERE page=2").fetchone()


def test_cross_path_reopen_and_paid_filter(a):
    blocked=company(is_under_scrutiny=True)
    a.observe("companies:1",[blocked])
    a.observe("internships:filter_0:1",[internship(company=blocked),internship(2,type="Paid",company=blocked)])
    a.observe("companies:1",[company()])
    a.s.promote_intents(a.r.now())
    a.observe("company:5",[internship(),internship(2,type="Paid")],1,1)
    assert len(a.sent)==1
    a.observe("companies:1",[blocked])
    a.observe("companies:1",[company()])
    assert len(a.sent)==2 and a.db.eligibility_state(1)["period"]==2
    assert a.db.count_notifications("sent")==2


def test_recovery_persists_rotation_unfinished_and_cooldown(a):
    block(a)
    task=a.s.select(a.r.now()); seq,_=a.r.admit(task)
    slot=a.db.get_state("v21_slot"); remaining=a.db.get_state("v21_cold_remaining")
    a.r.pause(90); a.clock.advance(10)
    a.db.close(); a.db=Database(a.path); a.reopen_coordinator()
    assert a.db.get_state("v21_slot")==slot and a.db.get_state("v21_cold_remaining")==remaining
    assert a.r.delay()==pytest.approx(80)
    assert a.db._conn.execute("SELECT status FROM v2_attempts WHERE sequence=?",(seq,)).fetchone()[0]=="interrupted"
    assert a.db._conn.execute("SELECT status FROM v2_tasks WHERE task_key=?",(task.key,)).fetchone()[0]=="ready"


def test_original_regression_and_budget():
    r=benchmark("v21")
    assert r["approval_by_company"]["60"]<=633.65
    assert r["unique_pages"]==132 and r["detected"]==9 and r["missed"]==0
    assert r["requests"]==288 and r["max_rolling_300s"]<=24
    assert r["duplicate_notifications"]==r["premature_notifications"]==0
    assert r["median_detection_to_mock_receipt"]==.05


def test_legacy_partial_coverage_is_validated_and_never_claimed_observed(a):
    feed=a.co.feeds["internships:filter_0"]
    a.db._conn.execute("INSERT INTO feed_coverage VALUES(?,?,?,?,?,?)",
        (feed.key,json.dumps([feed.params,7,70,10]),"[4, 6, 99]","[]","2026-12-28T00:00:00Z",0))
    a.db._commit()
    a.db.set_state("v21_initialized",False)
    a.s.initialize_hints(a.co.feeds,a.r.now())
    assert a.db.get_state("v21_initial_covered:"+feed.key)==[4,6]
    assert not a.db._conn.execute("SELECT 1 FROM v2_tasks WHERE last_success IS NOT NULL").fetchone()
    a.db._conn.execute("UPDATE feed_coverage SET fingerprint='{}'"); a.db._commit()
    a.db.set_state("v21_initialized",False); a.s.initialize_hints(a.co.feeds,a.r.now())
    assert a.db.get_state("v21_initial_covered:"+feed.key)==[]


def test_stable_blocked_page_does_not_jump_ahead_before_interval(a):
    for _ in range(3): a.observe("companies:2",[company(is_under_scrutiny=True)],2)
    a.db.set_state("v21_cold_remaining",0)
    a.db.set_state("v21_company_turn",1)
    a.db.set_state("v21_slot",0)
    a.observe("companies:1",[company(6)],1)
    a.clock.advance(301)
    t=a.s.select(a.r.now()); assert t.key=="companies:1"
    # The topology check is due; after that, oldest unseen pages win.
    a.observe("companies:1",[company(6)],1)
    a.db.set_state("v21_slot",0)
    a.db.set_state("v21_company_turn",1)
    t=a.s.select(a.r.now()); assert t.key!="companies:2"
    assert a.s.last_decision["reason"]=="company-age"


def test_shrinking_company_topology_preserves_history(a):
    a.observe("companies:7",[company(77)],7)
    a.observe("companies:1",[company(88)],1,3)
    assert a.db._conn.execute("SELECT status FROM v2_tasks WHERE task_key='companies:7'").fetchone()[0]=="inactive"
    assert a.db.get_company(77) is not None
    assert not a.db._conn.execute("SELECT 1 FROM v21_company_page_evidence WHERE page=7").fetchone()


def test_snapshot_dry_initialization_does_not_send_or_modify_original(tmp_path):
    p=tmp_path/"legacy.db"
    with Database(p) as db:
        db.set_state("baseline_completed",True)
        db.set_state("eligibility_periods_initialized",True)
        db.set_state("companies_last_known_total_pages",7)
        db.set_state("companies_reconcile_cursor",5)
        db.upsert_company(CompanyRecord.from_api(company(is_under_scrutiny=True)))
    report=verify_snapshot(p)
    assert report["historical_rows_identical"] and report["no_new_runs_events_attempts_notifications"]
    assert report["initial_cursors"]["companies"]==5 and report["observed_page_hints"]==0
    with Database(p,readonly=True) as db:
        assert db.get_state("v21_schema_version") is None
        assert not db._conn.execute("SELECT 1 FROM sqlite_master WHERE name='v2_tasks'").fetchone()


def test_warm_mixed_regression_and_budget():
    r=benchmark("v21",seed=17,warmup=3600)
    assert r["unique_pages"]==r["pages_at_end"]==134
    assert r["detected"]==13 and r["missed"]==0
    assert r["requests"]==288 and r["max_rolling_300s"]<=24
    assert not r["duplicate_notifications"] and not r["premature_notifications"]


def test_simultaneous_company_publication_and_dedup(a):
    old=company(status={"label":"Re-submitted"})
    other=company(6,status={"label":"Re-submitted"})
    a.observe("companies:1",[old,other])
    a.observe("internships:filter_0:1",[internship(company=old),internship(2,company=other,company_id=6)])
    assert not a.sent
    a.observe("companies:1",[company(),company(6)])
    assert len(a.sent)==2
    a.observe("internships:filter_0:2",[internship(),internship(2,company=company(6),company_id=6)],2)
    assert len(a.sent)==2


def test_repeated_migration_preserves_version_marker_rows(a):
    before=[tuple(r) for r in a.db._conn.execute("SELECT * FROM portal_state ORDER BY key")]
    migrate(a.db)
    assert before==[tuple(r) for r in a.db._conn.execute("SELECT * FROM portal_state ORDER BY key")]
    a.db.set_state("v21_schema_version",99)
    with pytest.raises(ValueError,match="Unsupported V2.1"):
        migrate(a.db)
    assert a.db.get_state("v21_schema_version")==99


def test_legacy_cutover_honors_stricter_window_and_unfinished_run(a):
    from dataclasses import replace
    from datetime import datetime, timezone
    from vtu_tracker.v2_state import RateController
    c=a.db._conn
    now=a.clock.wall()
    stamp=lambda t:datetime.fromtimestamp(t,timezone.utc).isoformat()
    c.execute("INSERT INTO monitoring_runs(run_type,started_at,finished_at,status) VALUES('incremental',?,?, 'completed')",(stamp(now-200),stamp(now-100)))
    a.db._commit()
    cfg=replace(a.cfg,poll_interval_seconds=600)
    rate=RateController(a.s,cfg,wall=a.clock.wall,monotonic=a.clock.mono,jitter=lambda *_:0)
    assert rate.delay()==pytest.approx(500)
    c.execute("INSERT INTO monitoring_runs(run_type,started_at,status) VALUES('incremental',?, 'running')",(stamp(now-900),))
    a.db._commit()
    rate=RateController(a.s,cfg,wall=a.clock.wall,monotonic=a.clock.mono,jitter=lambda *_:0)
    assert rate.delay()==pytest.approx(600)


def test_shutdown_during_pending_delivery_does_not_admit_get(a):
    from vtu_tracker.monitor import GracefulShutdown
    shutdown=GracefulShutdown()
    def pending():
        shutdown.stop_event.set()
        return 0
    a.co.pending_delivery=pending
    a.co.worker_fetch=lambda *_: pytest.fail("GET after shutdown")
    assert a.co.run(shutdown,max_attempts=1)==0
    assert a.db._conn.execute("SELECT COUNT(*) FROM v2_attempts").fetchone()[0]==0


def test_snapshot_verifier_preserves_pending_uncertain_and_inflight(tmp_path):
    from vtu_tracker.models import InternshipRecord
    from scripts.benchmark_v21 import snapshot_passed
    p=tmp_path/"legacy-pending.db"
    with Database(p) as db:
        db.set_state("baseline_completed",True)
        db.set_state("eligibility_periods_initialized",True)
        db.upsert_company(CompanyRecord.from_api(company()))
        for iid,delivery in ((1,"pending"),(2,"uncertain"),(3,"sending"),(4,"sent")):
            db.upsert_internship(InternshipRecord.from_api(internship(iid)))
            db.store_eligibility(iid,period=2,eligible=True,reason=None,delivery=delivery)
        db.record_notification(dedupe_key="internship_eligible:1:period:2",event_id=None,channel="telegram",status="failed",message_text="mock",error_message="mock")
        db.record_notification(dedupe_key="internship_eligible:4:period:2",event_id=None,channel="telegram",status="sent",message_text="mock",error_message=None)
    report=verify_snapshot(p)
    assert snapshot_passed(report)
    assert report["delivery_states_before_initialization"]=={"pending":1,"uncertain":1,"sending":1,"sent":1}
    assert report["delivery_states_after_initialization"]=={"pending":1,"uncertain":2,"sent":1}
    assert report["recovered_sending_as_uncertain"]==1 and report["external_calls"]==0
    with Database(p,readonly=True) as db:
        assert db.eligibility_state(3)["delivery"]=="sending"


def test_online_backup_includes_committed_wal_and_excludes_uncommitted(tmp_path):
    from scripts.v21_snapshot import backup,verify_backup,compare
    p=tmp_path/"active.db"; out=tmp_path/"private-backup"
    with Database(p) as db:
        db._conn.execute("PRAGMA wal_autocheckpoint=0")
        db.set_state("baseline_completed",True)
        db.set_state("eligibility_periods_initialized",True)
        db.set_state("wal_committed",123)
        assert p.with_suffix(".db-wal").stat().st_size>0
        db._conn.execute("BEGIN IMMEDIATE")
        db._conn.execute("UPDATE portal_state SET value_json='999' WHERE key='wal_committed'")
        try:
            assert backup(p,out)["integrity"]=="ok"
            with Database(out/"snapshot.db",readonly=True) as snapshot:
                assert snapshot.get_state("wal_committed")==123
            assert verify_backup(out)["verified"]
        finally:
            db._conn.rollback()
        assert compare(out,p)["original_rows_identical"]
        migrate(db)
        assert compare(out,p,additive=True)["original_rows_identical"]
