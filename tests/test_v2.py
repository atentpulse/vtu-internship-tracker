"""Isolated regression tests for V2; no real API or Telegram traffic."""
from dataclasses import replace
from datetime import datetime, timezone
from threading import Barrier, Lock
import sqlite3
import time

import pytest

from vtu_tracker.config import TrackerConfig
from vtu_tracker.db import Database
from vtu_tracker.models import CompanyRecord
from vtu_tracker.monitor import GracefulShutdown, build_parser
from vtu_tracker.telegram_notifier import TelegramNotifier
from vtu_tracker.v2 import Coordinator, Result
from vtu_tracker.v2_state import Settings, State, migrate, diagnostics


class Clock:
    def __init__(self):
        self.t=0.
        self.epoch=datetime(2026,12,29,tzinfo=timezone.utc).timestamp()
    def wall(self): return self.epoch+self.t
    def mono(self): return self.t
    def advance(self,seconds): self.t+=seconds


def company(cid=5,**kw):
    return {"id":cid,"name":f"Company {cid}","slug":f"company-{cid}",
            "status":{"label":"Published"},"is_under_scrutiny":False,
            "internships_count":1,"is_application_enabled":True,**kw}


def internship(iid=1,**kw):
    return {"id":iid,"title":f"Listing {iid}","company_id":5,"company":company(),
            "type":"Free","fee":"0","deadline":"2099-12-31",**kw}


def page(records=(),number=1,total=1):
    return {"data":list(records),"meta":{"pagination":{"current_page":number,
            "total_pages":total}}}


class Response:
    status_code=200
    def json(self): return {"ok":True}


class Harness:
    def __init__(self,tmp_path,settings=Settings(),transport=None):
        self.path=tmp_path/"v2.db"
        self.db=Database(self.path)
        self.db.set_state("baseline_completed",True)
        self.db.set_state("eligibility_periods_initialized",True)
        self.db.set_state("companies_last_known_total_pages",7)
        self.db.set_state("companies_listing_order","newest_first")
        self.db.set_state("internships_last_known_total_pages:filter_0",7)
        self.db.set_state("internships_last_known_total_pages:filter_1",7)
        self.db.set_state("internships_listing_order:filter_0","newest_first")
        self.db.set_state("internships_listing_order:filter_1","newest_first")
        self.cfg=TrackerConfig(sqlite_db_path=self.path,monitoring_end_date=None,
                               telegram_bot_token="fake",telegram_chat_id="fake",request_jitter_seconds=0)
        self.db.upsert_company(CompanyRecord.from_api(company()))
        migrate(self.db)
        self.clock=Clock()
        self.sent=[]
        self.transport=transport or (lambda *a: (200,{},page()))
        self.settings=settings
        self.reopen_coordinator()

    def reopen_coordinator(self):
        def post(url,json,timeout):
            self.sent.append(json["text"])
            return Response()
        self.notifier=TelegramNotifier(self.cfg,self.db,post_fn=post)
        self.co=Coordinator(self.cfg,self.db,self.notifier,self.settings,
            transport=self.transport,mocked=True,wall=self.clock.wall,monotonic=self.clock.mono,
            jitter=lambda a,b:0)
        self.co.initialize()
        self.s=self.co.state
        self.r=self.co.rate

    def task(self,key):
        from vtu_tracker.v2_state import Task
        r=self.db._conn.execute("SELECT * FROM v2_tasks WHERE task_key=?",(key,)).fetchone()
        return Task(r["task_key"],r["feed"],r["page"],r["lane"],r["company_id"],r["due"],
                    r["retries"],r["last_success"],r["batch_pages"])

    def claim(self,key):
        task=self.task(key)
        self.db._conn.execute("UPDATE v2_tasks SET status='ready' WHERE task_key=?",(key,))
        self.db._commit()
        seq=self.s.claim(task,self.r.now())
        return task,seq,self.r.now()

    def observe(self,key,records,number=1,total=7,status=200,headers=None):
        t,q,a=self.claim(key)
        return self.co.complete(t,q,a,Result(status,headers or {},page(records,number,total),0.1))

    def close(self): self.db.close()


@pytest.fixture
def h(tmp_path):
    harness=Harness(tmp_path)
    try: yield harness
    finally: harness.close()


def test_cli_opt_in_and_profile_guard():
    assert build_parser().parse_args(["run"]).command=="run"
    assert build_parser().parse_args(["run-v2"]).concurrency==1
    with pytest.raises(ValueError,match="mock-only"):
        Settings(profile="target").validate()
    with pytest.raises(ValueError):
        Settings(concurrency=3).validate()
    with pytest.raises(ValueError):
        Settings(capacity=10,company_reserve=10).validate()


def test_v2_migration_is_additive_and_idempotent(h):
    before=[tuple(r) for r in h.db._conn.execute("SELECT * FROM companies")]
    migrate(h.db)
    assert [tuple(r) for r in h.db._conn.execute("SELECT * FROM companies")]==before
    assert h.db._conn.execute("PRAGMA integrity_check").fetchone()[0]=="ok"
    assert not h.db._conn.execute("PRAGMA foreign_key_check").fetchall()
    assert h.db.get_state("baseline_completed")
    assert not h.sent


def test_requires_explicit_migration(tmp_path):
    with Database(tmp_path/"fresh.db") as db:
        with pytest.raises(ValueError,match="baseline"):
            migrate(db)
        with pytest.raises(ValueError,match="migration"):
            State(db,Settings())


def test_global_budget_and_pacing(h):
    task=h.task("companies:1")
    for _ in range(25):
        assert h.r.delay()==pytest.approx(0)
        seq,now=h.r.admit(task)
        h.s.finish_attempt(seq,now,"200",0.1)
        h.s.finish(task,now)
        h.clock.advance(12)
    # Even if a scheduler tries to bypass pacing, the rolling ledger is checked.
    h.clock.t=299
    h.r.next_start=h.r.now()
    assert h.r.delay()==pytest.approx(1.001,abs=.00001)
    with pytest.raises(RuntimeError):
        h.r.admit(task)
    h.clock.t=300.002
    assert h.r.delay()==0


@pytest.mark.parametrize("profile,limit,window",[("conservative",8,60),("intermediate",12,60),("target",24,60)])
def test_experimental_budgets_mock_only(tmp_path,profile,limit,window):
    x=Harness(tmp_path,Settings(profile=profile))
    try:
        assert x.r.limit==limit and x.r.window==window
        assert x.r.spacing()>=window/limit
        task=x.task("companies:1")
        for _ in range(limit):
            seq,now=x.r.admit(task)
            x.s.finish_attempt(seq,now,"200",0)
            x.s.finish(task,now)
            x.clock.advance(x.r.spacing())
        x.r.next_start=x.r.now()
        x.clock.t=window-0.01
        assert x.r.delay()>0
    finally: x.close()


def test_resume_cooldown_and_consumed_attempt(h):
    task=h.task("companies:1")
    seq,_=h.r.admit(task)
    h.r.pause(90)
    h.clock.advance(10)
    h.db.close()
    h.db=Database(h.path)
    h.reopen_coordinator()
    assert h.r.delay()==pytest.approx(80)
    assert h.db._conn.execute("SELECT status FROM v2_attempts WHERE sequence=?",(seq,)).fetchone()[0]=="interrupted"
    assert h.db._conn.execute("SELECT status FROM v2_tasks WHERE task_key=?",(task.key,)).fetchone()[0]=="ready"


def test_retry_after_and_global_cooldown(h):
    task,seq,started=h.claim("companies:1")
    result=h.co.complete(task,seq,started,Result(429,{"retry-after":"120"},{},0.1))
    assert result.status=="rate_limited"
    assert h.r.delay()>=120
    assert h.task(task.key).retries==1
    assert h.db._conn.execute("SELECT COUNT(*) FROM v2_attempts").fetchone()[0]==1


def test_low_remaining_and_circuit_breaker(h):
    h.r.remaining_header({"x-ratelimit-remaining":"1"})
    assert h.r.delay()>=60
    for _ in range(3):
        h.r.failure(1)
    assert h.r.failures==3 and h.r.delay()>=60 and h.r.spacing()>=24
    h.r.success()
    assert h.r.failures==0 and h.r.delay()>=60


def test_access_restriction_halts_persistently(h):
    t,q,a=h.claim("companies:1")
    res=h.co.complete(t,q,a,Result(403,{},None,0.1))
    assert res.should_stop_daemon and h.co.halted
    h.reopen_coordinator()
    assert h.co.halted


def test_fairness_and_background_age(h):
    h.s.trigger_company(5,h.r.now())
    h.s.promote_intents(h.r.now())
    lanes=[]
    for _ in range(8):
        t=h.s.select(h.r.now())
        lanes.append(t.lane)
        h.s.claim(t,h.r.now())
        h.s.finish(t,h.r.now(),inactive=t.company_id is not None)
    assert set(lanes)=={"priority","recent","background"}
    assert lanes.count("background")>=3


def test_company_intent_coalesces_and_continues(h):
    for _ in range(10): h.s.trigger_company(5,h.r.now())
    h.s.promote_intents(h.r.now())
    assert h.db._conn.execute("SELECT COUNT(*) FROM v2_tasks WHERE company_id=5").fetchone()[0]==1
    for n in range(1,6):
        h.observe("company:5",[internship(n)],n,9)
    t=h.task("company:5")
    assert t.page==6 and t.due>=h.r.now()+300
    # A real later trigger is retained rather than spawning a duplicate crawl.
    h.s.trigger_company(5,h.r.now())
    assert h.db._conn.execute("SELECT COUNT(*) FROM v2_company_intents").fetchone()[0]==1


def test_news_and_ten_eligible_with_no_duplicates(h):
    records=[internship(i) for i in range(1,11)]
    first=h.observe("internships:filter_0:1",records)
    assert first.notifications_sent==10 and len(h.sent)==10
    second=h.observe("internships:filter_0:2",records,2)
    assert second.notifications_sent==0 and len(h.sent)==10
    assert h.db.count_notifications("sent")==10
    assert h.db._conn.execute("SELECT COUNT(*) FROM v2_company_intents").fetchone()[0]==1


def test_out_of_order_response_does_not_revert_or_duplicate(h):
    old=h.claim("internships:filter_0:1")
    newer=h.claim("internships:filter_0:2")
    h.co.complete(*newer,Result(200,{},page([internship(type="Paid")],2,7),0.1))
    h.co.complete(*old,Result(200,{},page([internship()],1,7),0.1))
    assert h.db.get_internship(1).type=="Paid"
    assert h.db.count_notifications()==0
    h.observe("internships:filter_0:1",[internship()])
    assert len(h.sent)==1
    h.observe("internships:filter_1:1",[internship(type="Paid")])
    h.observe("internships:filter_0:1",[internship()])
    assert h.db.eligibility_state(1)["period"]==2
    assert len(h.sent)==2


def test_company_restore_and_cross_path_dedup(h):
    h.observe("companies:1",[company(is_under_scrutiny=True)])
    h.observe("internships:filter_0:1",[internship()])
    assert not h.sent
    h.observe("companies:1",[company()])
    assert len(h.sent)==1
    h.s.promote_intents(h.r.now())
    h.observe("company:5",[internship()],1,1)
    assert len(h.sent)==1


def test_count_only_triggers_lookup_not_notification(h):
    h.observe("companies:1",[company(internships_count=3)])
    assert not h.sent
    assert h.db._conn.execute("SELECT COUNT(*) FROM v2_company_intents").fetchone()[0]==1


def test_pagination_shrink_grow_and_partial_absence(h):
    h.observe("internships:filter_0:1",[internship()],1,7)
    h.observe("internships:filter_0:1",[],1,2)
    assert h.db.get_internship(1) is not None
    assert h.db._conn.execute("SELECT status FROM v2_tasks WHERE task_key='internships:filter_0:7'").fetchone()[0]=="inactive"
    h.observe("internships:filter_0:1",[],1,8)
    assert h.db._conn.execute("SELECT status FROM v2_tasks WHERE task_key='internships:filter_0:8'").fetchone()[0]=="ready"


def test_processing_failure_rolls_back_and_retries(h):
    t,q,a=h.claim("internships:filter_0:1")
    summary=h.co.complete(t,q,a,Result(200,{},page([internship(),{"title":"missing id"}],1,7),0.1))
    assert summary.status=="error"
    assert h.db.get_internship(1) is None
    assert h.task(t.key).retries==1
    assert h.db._conn.execute("SELECT COUNT(*) FROM v2_observations").fetchone()[0]==0


def test_capacity_refuses_partial_registration(h):
    with pytest.raises(ValueError,match="capacity"):
        h.s.sync_feed("too-large",2000,{1},h.r.now())
    assert not h.db._conn.execute("SELECT 1 FROM v2_tasks WHERE feed='too-large'").fetchone()


def test_backpressure_and_actual_two_workers(tmp_path):
    lock=Lock()
    barrier=Barrier(2,timeout=5)
    active=peak=0
    def transport(*args):
        nonlocal active,peak
        with lock:
            active+=1
            peak=max(peak,active)
        try:
            barrier.wait()
            return 200,{},page([],1,7)
        finally:
            with lock: active-=1
    x=Harness(tmp_path,Settings(concurrency=2),transport)
    try:
        x.co=Coordinator(x.cfg,x.db,x.notifier,x.settings,transport=transport,mocked=True,
            monotonic=lambda:time.monotonic()*1000,jitter=lambda a,b:0)
        assert x.co.run(GracefulShutdown(),max_attempts=2)==0
        assert peak==2
        assert x.db._conn.execute("SELECT COUNT(*) FROM v2_attempts").fetchone()[0]==2
        assert x.db.get_state("v2_active_workers")==0
    finally: x.close()


def test_graceful_stop_without_requests(h):
    shutdown=GracefulShutdown()
    shutdown.stop_event.set()
    assert h.co.run(shutdown)==0
    assert h.db._conn.execute("SELECT COUNT(*) FROM v2_attempts").fetchone()[0]==0
    assert diagnostics(h.db,h.r.now())["initialized"]


def test_confirmed_delivery_failure_is_not_retried_every_page(h):
    class Failed(Response):
        status_code=500
    attempts=[]
    def post(*args,**kwargs):
        attempts.append(1)
        return Failed() if len(attempts)==1 else Response()
    h.co._original_post=post
    h.observe("internships:filter_0:1",[internship()])
    assert h.db.eligibility_state(1)["delivery"]=="pending"
    h.observe("internships:filter_0:2",[internship()],2)
    assert len(attempts)==1
    h.db._conn.execute("UPDATE notifications SET sent_at='2020-01-01T00:00:00+00:00'")
    h.db._commit()
    assert h.co.pending_delivery()==1 and len(attempts)==2
    assert h.db.eligibility_state(1)["delivery"]=="sent"


def test_ambiguous_delivery_not_replayed(h):
    def post(*args,**kwargs):
        raise TimeoutError()
    h.co._original_post=post
    h.observe("internships:filter_0:1",[internship()])
    assert h.db.eligibility_state(1)["delivery"]=="uncertain"
    h.reopen_coordinator()
    assert h.co.pending_delivery()==0 and not h.sent


@pytest.mark.parametrize("blocked",[
    {"status":{"label":"Re-submitted"}},{"is_application_enabled":False},
])
def test_company_other_approval_transitions(h,blocked):
    h.observe("companies:1",[company(**blocked)])
    h.observe("internships:filter_0:1",[internship()])
    assert not h.sent
    h.observe("companies:1",[company()])
    assert len(h.sent)==1


def test_out_of_order_company_restoration(h):
    older=h.claim("companies:1")
    newer=h.claim("companies:2")
    h.co.complete(*newer,Result(200,{},page([company(is_under_scrutiny=True)],2,7),0.1))
    h.co.complete(*older,Result(200,{},page([company()],1,7),0.1))
    assert h.db.get_company(5).is_under_scrutiny is True
    h.observe("internships:filter_0:1",[internship()])
    assert not h.sent


def test_503_retry_after_and_window_across_restart(h):
    t,q,a=h.claim("companies:1")
    h.co.complete(t,q,a,Result(503,{"retry-after":"75"},{},0.1))
    assert h.r.delay()>=75
    h.clock.advance(15)
    h.reopen_coordinator()
    assert h.r.delay()>=60


def test_queue_reserve_keeps_unpromoted_intents(h):
    # Deliberately use a tiny reserve without dropping excess durable intent.
    state=State(h.db,Settings(capacity=100,company_reserve=1))
    state.trigger_company(8,h.r.now())
    state.trigger_company(9,h.r.now())
    state.promote_intents(h.r.now())
    assert h.db._conn.execute("SELECT COUNT(*) FROM v2_tasks WHERE company_id IS NOT NULL").fetchone()[0]==1
    assert h.db._conn.execute("SELECT COUNT(*) FROM v2_company_intents").fetchone()[0]==1


def test_admission_charged_until_completion_plus_window(h):
    # Delayed worker admission cannot expire from ledger by reservation alone.
    h.r.limit=1
    task=h.task("companies:1")
    seq,started=h.r.admit(task)
    h.clock.advance(200)
    h.s.finish_attempt(seq,h.r.now(),"200",200)
    h.s.finish(task,h.r.now())
    h.clock.advance(100)
    assert h.r.delay()>=200
    h.clock.advance(200.01)
    assert h.r.delay()==0


def test_first_page_and_retry_have_independent_revisit_targets(h):
    first=h.task("companies:1")
    second=h.task("companies:2")
    h.s.finish(first,h.r.now())
    h.s.finish(second,h.r.now())
    assert h.task(first.key).due-h.r.now()==180
    assert h.task(second.key).due-h.r.now()==300
    h.s.retry(second,h.r.now(),5,h.cfg.max_retries)
    h.clock.advance(5)
    h.db.set_state("v2_lane_slot",5)
    assert h.s.select(h.r.now()).key==second.key


def test_stricter_legacy_interval_is_preserved(h):
    from vtu_tracker.v2_state import RateController
    cfg=replace(h.cfg,poll_interval_seconds=600,max_requests_per_run=10)
    controller=RateController(h.s,cfg,wall=h.clock.wall,monotonic=h.clock.mono,jitter=lambda *_:0)
    assert controller.window==600 and controller.limit==10
    assert controller.spacing()==60


def test_graceful_drain_persists_pending_without_new_send(h):
    claim=h.claim("internships:filter_0:1")
    h.co.complete(*claim,Result(200,{},page([internship()],1,7),0.1),deliver=False)
    assert h.db.eligibility_state(1)["delivery"]=="pending" and not h.sent
    assert h.co.pending_delivery()==1


def test_interrupted_v2_run_recovery_preserves_legacy_history(h):
    old=h.db.start_run("incremental")
    original=tuple(h.db._conn.execute("SELECT * FROM monitoring_runs WHERE id=?",(old,)).fetchone())
    v2=h.db.start_run("v2")
    h.s.recover(h.r.now())
    assert tuple(h.db._conn.execute("SELECT * FROM monitoring_runs WHERE id=?",(old,)).fetchone())==original
    assert h.db._conn.execute("SELECT status FROM monitoring_runs WHERE id=?",(v2,)).fetchone()[0]=="interrupted"
