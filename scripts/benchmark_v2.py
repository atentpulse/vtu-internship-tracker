"""Controlled offline benchmarks. Never opens a portal or Telegram connection.

Run: python -B -m scripts.benchmark_v2 [--snapshot PATH] [--horizon 3600]
Optionally inspect an existing LOCAL snapshot via SQLite read-only backup API.
All mutations, fixtures and migrated copies live in TemporaryDirectory.
"""
from __future__ import annotations

import argparse
from collections import defaultdict, deque
from contextlib import closing
from datetime import datetime, timezone
import heapq
import json
from pathlib import Path
import re
import sqlite3
import statistics
import tempfile
import time
import tracemalloc
from urllib.parse import urlparse, parse_qs

from vtu_tracker.client import PortalApiClient
from vtu_tracker.config import TrackerConfig
from vtu_tracker.db import Database
from vtu_tracker.eligibility import seed_existing_eligibility
from vtu_tracker.models import CompanyRecord, InternshipRecord
from vtu_tracker.monitor import run_monitoring_cycle
from vtu_tracker.scheduling import CycleScheduler
from vtu_tracker.telegram_notifier import TelegramNotifier
from vtu_tracker.v2 import Coordinator, Result
from vtu_tracker.v2_state import Settings, migrate


class Clock:
    epoch=datetime(2026,12,29,tzinfo=timezone.utc).timestamp()
    def __init__(self): self.t=0.
    def mono(self): return self.t
    def wall(self): return self.epoch+self.t
    def sleep(self, seconds): self.t+=seconds


TOTALS={"companies":74,"Free":42,"Stipend":16}
# (ID, feed, page, company, mock availability time)
EVENTS=[
    (9001,"Free",1,1,60),(9002,"Free",40,1,70),
    (9003,"Stipend",15,15,120),(9004,"Free",29,29,430),
    (9005,"Stipend",1,1,600),(9006,"Free",42,42,800),
    (9007,"Free",2,2,840),(9008,"Stipend",12,12,900),
]
VISIBLE={i:t for i,_,_,_,t in EVENTS}|{3040:600}


def company(cid,t=0):
    return {"id":cid,"name":f"Mock Co {cid}","slug":f"mock-co-{cid}",
            "status":{"label":"Published"},"is_under_scrutiny":cid==60 and t<600,
            "internships_count":1,"is_application_enabled":True}


def internship(iid,typ,cid,t=0):
    return {"id":iid,"title":f"Bench Opportunity {iid}","company_id":cid,
            "company":company(cid,t),"type":typ,"fee":"0","deadline":"2099-12-31"}


def listings(typ,page,t):
    result=[internship((1000 if typ=="Free" else 2000)+page,typ,page,t)]
    if typ=="Free" and page==40:
        result.append(internship(3040,typ,60,t))
    for iid,feed,p,cid,when in EVENTS:
        if feed==typ and p==page and t>=when:
            result.append(internship(iid,typ,cid,t))
    return result


def page_payload(records,page,total):
    return {"data":records,"meta":{"pagination":{"current_page":page,"total_pages":total}}}


class Workload:
    def __init__(self,clock,latency,faults=False):
        self.clock,self.latency,self.faults=clock,latency,faults
        self.requests=[]
        self.pages=defaultdict(list)
        self.detected={}
        self.notified={}
        self.faulted={}
        self.recovered={}
        self.duplicate_notifications=0

    def fetch(self,url,started):
        query=parse_qs(urlparse(url).query)
        page=int(query["page"][0])
        if "company_id" in query:
            cid=int(query["company_id"][0])
            key=("scoped",cid,page)
            items=[r for typ in ("Free","Stipend") for p in range(1,TOTALS[typ]+1)
                   for r in listings(typ,p,started) if r["company_id"]==cid]
            total=max(1,(len(items)+1)//2)
            payload=page_payload(items[(page-1)*2:page*2],page,total)
        elif "companies" in urlparse(url).path:
            key=("companies",page)
            payload=page_payload([company(page,started)],page,TOTALS["companies"])
        else:
            typ=query["internship_type"][0]
            key=(typ,page)
            payload=page_payload(listings(typ,page,started),page,TOTALS[typ])
        self.requests.append((started,key))
        fault={("Free",5):503,("companies",12):429}.get(key) if self.faults else None
        if fault and key not in self.faulted:
            self.faulted[key]=started
            return Result(fault,{"retry-after":"30"} if fault==429 else {},{},self.latency),key
        return Result(200,{},payload,self.latency),key

    def finish(self,key,result,when):
        if result.status==200:
            if key[0]!="scoped": self.pages[key].append(when)
            if key in self.faulted: self.recovered.setdefault(key,when-self.faulted[key])

    def transport(self,url,headers,timeout):
        result,key=self.fetch(url,self.clock.t)
        self.clock.sleep(result.latency)
        self.finish(key,result,self.clock.t)
        return result.status,result.headers,result.body

    def post(self,url,json,timeout):
        # Simulated 50ms Telegram response; no network.
        self.clock.sleep(.05)
        for iid in re.findall(r"Bench Opportunity (\d+)",json["text"]):
            iid=int(iid)
            if iid in VISIBLE:
                if iid in self.notified: self.duplicate_notifications+=1
                self.notified.setdefault(iid,self.clock.t)
        class Response:
            status_code=200
            def json(self): return {"ok":True}
        return Response()

    def instrumentation(self,db):
        original=db.record_change_event
        def record(run,event):
            result=original(run,event)
            if event.entity_type=="internship" and event.entity_id in VISIBLE and event.event_type in (
                    "NEW_INTERNSHIP","INTERNSHIP_BECAME_ELIGIBLE"):
                self.detected.setdefault(event.entity_id,self.clock.t)
            return result
        db.record_change_event=record

    def report(self,horizon):
        latest={k:v[-1] for k,v in self.pages.items()}
        ages=[horizon-t for t in latest.values()]
        revisits=[b-a for v in self.pages.values() for a,b in zip(v,v[1:])]
        metrics={str(i):round(self.detected[i]-t,2) if i in self.detected else None for i,t in VISIBLE.items()}
        notify={str(i):round(self.notified[i]-t,2) if i in self.notified else None for i,t in VISIBLE.items()}
        send=[self.notified[i]-self.detected[i] for i in self.notified if i in self.detected]
        starts=[t for t,_ in self.requests]
        def max_window(window):
            q=deque()
            peak=0
            for t in starts:
                while q and q[0]<=t-window: q.popleft()
                q.append(t)
                peak=max(peak,len(q))
            return peak
        return {"requests":len(starts),"max_rolling_60s":max_window(60),"max_rolling_300s":max_window(300),
                "unique_feed_pages":len(latest),"all_feed_pages":sum(TOTALS.values()),
                "oldest_known_page_age_s":round(max(ages),2) if ages else None,
                "max_observed_revisit_s":round(max(revisits),2) if revisits else None,
                "detected":len(self.detected),"notified":len(self.notified),
                "discovery_s_by_id":metrics,"notification_s_by_id":notify,
                "median_detection_s_detected_only":round(statistics.median(v for v in metrics.values() if v is not None),2) if self.detected else None,
                "median_detection_to_notification_s":round(statistics.median(send),2) if send else None,
                "duplicate_notifications":self.duplicate_notifications,
                "failed_targets":len(self.faulted),"recovered_targets":len(self.recovered),
                "recovery_seconds":{str(k):round(v,2) for k,v in self.recovered.items()}}


def seed(db,cfg):
    with db.transaction():
        for p in range(1,TOTALS["companies"]+1):
            db.upsert_company(CompanyRecord.from_api(company(p)))
        for typ in ("Free","Stipend"):
            for p in range(1,TOTALS[typ]+1):
                for rec in listings(typ,p,0):
                    db.upsert_internship(InternshipRecord.from_api(rec))
        for key,total in (("companies",74),("internships:filter_0",42),("internships:filter_1",16)):
            suffix=key.removeprefix("internships")
            if key=="companies":
                db.set_state("companies_last_known_total_pages",total)
                db.set_state("companies_listing_order","newest_first")
                db.set_state("companies_reconcile_cursor",4)
            else:
                db.set_state("internships_last_known_total_pages"+suffix,total)
                db.set_state("internships_listing_order"+suffix,"newest_first")
                db.set_state("internships_reconcile_cursor"+suffix,4)
        db.set_state("baseline_completed",True)
        seed_existing_eligibility(db,cfg)


def v1(cfg,db,notifier,work,horizon):
    clock=work.clock
    client=PortalApiClient(cfg,transport=work.transport,sleep_fn=clock.sleep,monotonic=clock.mono)
    scheduler=CycleScheduler(300,monotonic=clock.mono,
                             wall=lambda:datetime.fromtimestamp(clock.wall(),timezone.utc))
    # Complete only cycles whose normal 24 requests fit before the horizon.
    for start in range(0,horizon,300):
        clock.t=max(clock.t,start)
        if clock.t>=horizon: break
        cycle=scheduler.start()
        result=run_monitoring_cycle(cfg,db,client,notifier,cycle_start=cycle,monotonic=clock.mono)
        scheduler.schedule_next(cycle,result.retry_after_seconds)
        clock.t=max(clock.t,scheduler.target)


def v2(cfg,db,notifier,work,horizon,profile,concurrency):
    clock=work.clock
    migrate(db)
    co=Coordinator(cfg,db,notifier,Settings(profile=profile,concurrency=concurrency),
        transport=work.transport,mocked=True,wall=clock.wall,monotonic=clock.mono,jitter=lambda *_:0)
    co.initialize()
    pending=[]
    peak=0
    delays=[]
    while clock.t<horizon or pending:
        while pending and pending[0][0]<=clock.t+1e-7:
            arrival,seq,task,started,result,key=heapq.heappop(pending)
            work.finish(key,result,arrival)
            co.complete(task,seq,started,result)
        if clock.t>=horizon:
            if pending: clock.t=max(clock.t,pending[0][0])
            else: break
            continue
        admitted=False
        if len(pending)<concurrency and co.rate.delay()<=1e-6 and clock.t+work.latency<=horizon:
            co.state.promote_intents(co.rate.now())
            task=co.state.select(co.rate.now())
            if task:
                seq,started=co.rate.admit(task)
                result,key=work.fetch(co.url(task),clock.t)
                heapq.heappush(pending,(clock.t+result.latency,seq,task,started,result,key))
                delays.append(max(0,started-task.due))
                peak=max(peak,len(pending))
                admitted=True
        if not admitted:
            next_event=pending[0][0] if pending else horizon
            rate_wait=co.rate.delay()
            if len(pending)<concurrency and rate_wait>1e-6:
                next_event=min(next_event,clock.t+rate_wait)
            if not pending and rate_wait<=1e-6:
                due=db._conn.execute("SELECT MIN(due) FROM v2_tasks WHERE status='ready'").fetchone()[0]
                next_event=min(horizon,clock.t+max(.25,(due or co.rate.now())-co.rate.now()))
            clock.t=min(horizon,max(clock.t+.0001,next_event))
    return {"peak_simulated_inflight":peak,"median_scheduling_delay_s":round(statistics.median(delays),2) if delays else None}


def benchmark(horizon,profile,concurrency=1,latency=.35,faults=False):
    with tempfile.TemporaryDirectory(prefix="vtu-v2-bench-") as directory:
        cfg=TrackerConfig(sqlite_db_path=Path(directory)/"bench.db",monitoring_end_date=None,
            max_requests_per_run=24,request_jitter_seconds=0,telegram_bot_token="mock",telegram_chat_id="mock")
        with Database(cfg.sqlite_db_path) as db:
            seed(db,cfg)
            work=Workload(Clock(),latency,faults)
            work.instrumentation(db)
            notifier=TelegramNotifier(cfg,db,post_fn=work.post)
            tracemalloc.start()
            start,cpu=time.perf_counter(),time.process_time()
            extra={}
            if profile=="v1": v1(cfg,db,notifier,work,horizon)
            else: extra=v2(cfg,db,notifier,work,horizon,profile,concurrency)
            elapsed,cpu=time.perf_counter()-start,time.process_time()-cpu
            _,memory=tracemalloc.get_traced_memory()
            tracemalloc.stop()
            return {"mode":profile,"concurrency":concurrency,"mock_http_latency_s":latency,
                    "simulated_horizon_s":horizon,"faults":faults,"actual_wall_s":round(elapsed,3),
                    "actual_cpu_s":round(cpu,3),"peak_python_allocations_mib":round(memory/1024**2,3),
                    "integrity":db._conn.execute("PRAGMA quick_check").fetchone()[0],
                    **work.report(horizon),**extra}


def inspect_snapshot(path):
    """Compare row-level preservation and query plans on an isolated copy."""
    with tempfile.TemporaryDirectory(prefix="vtu-v2-migration-") as directory:
        target=Path(directory)/"copy.db"
        with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)) as src:
            src.execute("PRAGMA query_only=ON")
            with closing(sqlite3.connect(target)) as dst: src.backup(dst)
        with Database(target) as db:
            tables=["companies","internships","monitoring_runs","change_events","notifications",
                    "portal_state","internship_eligibility","cycle_timing","feed_coverage","internship_freshness"]
            def snapshot():
                return {t:[tuple(r) for r in db._conn.execute(f"SELECT * FROM {t} ORDER BY rowid")] for t in tables}
            queries={"company_name":("SELECT * FROM companies WHERE LOWER(TRIM(name))=?",),
                     "company_slug":("SELECT * FROM companies WHERE LOWER(TRIM(slug))=?",),
                     "internship_company":("SELECT * FROM internships WHERE company_id=?",)}
            params={"company_name":db._conn.execute("SELECT LOWER(TRIM(name)) FROM companies LIMIT 1").fetchone()[0],
                    "company_slug":db._conn.execute("SELECT LOWER(TRIM(slug)) FROM companies LIMIT 1").fetchone()[0],
                    "internship_company":db._conn.execute("SELECT company_id FROM internships WHERE company_id IS NOT NULL LIMIT 1").fetchone()[0]}
            def measurements():
                result={}
                for label,(sql,) in queries.items():
                    p=(params[label],)
                    plan=[r[3] for r in db._conn.execute("EXPLAIN QUERY PLAN "+sql,p)]
                    begin=time.perf_counter()
                    for _ in range(500): db._conn.execute(sql,p).fetchall()
                    result[label]={"plan":plan,"mean_query_ms":round((time.perf_counter()-begin)*2,4)}
                return result
            old=snapshot()
            before=measurements()
            migrate(db)
            after=measurements()
            new=snapshot()
            # Only the explicit migration marker is added to legacy portal state.
            new["portal_state"]=[r for r in new["portal_state"] if r[0]!="v2_schema_version"]
            return {"before_counts":{k:len(v) for k,v in old.items()},
                    "all_historical_rows_identical":old==new,
                    "integrity":db._conn.execute("PRAGMA integrity_check").fetchone()[0],
                    "foreign_key_errors":len(db._conn.execute("PRAGMA foreign_key_check").fetchall()),
                    "query_before":before,"query_after":after}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--horizon",type=int,default=3600)
    parser.add_argument("--snapshot",type=Path)
    parser.add_argument("--quick",action="store_true",help="Only compatibility comparisons")
    args=parser.parse_args()
    if args.snapshot:
        print("MIGRATION "+json.dumps(inspect_snapshot(args.snapshot)),flush=True)
    for mode,workers in [("v1",1),("compatibility",1),("compatibility",2)]+(
            [] if args.quick else [("conservative",1),("intermediate",1),("target",1),("target",2)]):
        print("BENCHMARK "+json.dumps(benchmark(args.horizon,mode,workers)),flush=True)
    if not args.quick:
        for mode,workers in [("v1",1),("compatibility",1),("target",1),("target",2)]:
            print("SLOW_FAULT "+json.dumps(benchmark(args.horizon,mode,workers,latency=6,faults=True)),flush=True)


if __name__=="__main__":
    main()
