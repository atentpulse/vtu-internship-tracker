"""Deterministic V1/V2/V2.1 simulations, never live traffic.

python -B -m scripts.benchmark_v21 --suite original
python -B -m scripts.benchmark_v21 --suite mixed --seeds 17 83
python -B -m scripts.benchmark_v21 --suite profiles
All writes are to temporary SQLite fixtures and optional stdout redirection.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict, deque
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
import heapq
import json
import math
from pathlib import Path
import random
import re
import sqlite3
import statistics
import tempfile
import time
import tracemalloc
from urllib.parse import parse_qs, urlparse

from scripts import benchmark_v2 as original
from vtu_tracker.client import PortalApiClient
from vtu_tracker.config import TrackerConfig
from vtu_tracker.db import Database
from vtu_tracker.eligibility import seed_existing_eligibility
from vtu_tracker.models import CompanyRecord, InternshipRecord
from vtu_tracker.monitor import run_monitoring_cycle
from vtu_tracker.scheduling import CycleScheduler
from vtu_tracker.telegram_notifier import TelegramNotifier
from vtu_tracker.v2 import Coordinator, Result
from vtu_tracker.v2_state import Settings, migrate as migrate_v2
from vtu_tracker.v21 import AdaptiveCoordinator, migrate as migrate_v21


class Fixture:
    """One layout and event schedule shared by every mode within a seed."""
    def __init__(self, seed=None, warmup=0, publication=False):
        self.seed,self.warmup=seed,warmup
        self.original=seed is None
        r=random.Random(seed)
        self.ids=list(range(1,75))
        if not self.original: r.shuffle(self.ids)
        self.approvals={60:600+warmup} if self.original else {
            self.ids[27]:warmup+340+r.randrange(120),
            self.ids[57]:warmup+600+r.randrange(140),
            self.ids[70]:warmup+1050+r.randrange(140)}
        self.publication_ids=set()
        if publication and not self.original:
            # Two companies change from Re-submitted to Published at the same
            # moment, independently of the other scrutiny-clearance event.
            self.publication_ids={self.ids[27],self.ids[57]}
            for cid in self.publication_ids: self.approvals[cid]=warmup+600
        self.approval_listings={3040:60} if self.original else {
            3040+i:cid for i,cid in enumerate(self.approvals)}
        if self.original:
            self.events=[(i,f,p,c,t+warmup) for i,f,p,c,t in original.EVENTS]
        else:
            safe=[c for c in self.ids if c not in self.approvals]
            self.events=[
                (9001,"Free",1,safe[0],warmup+60+r.randrange(90)),
                (9002,"Free",39,safe[0],warmup+120+r.randrange(120)),
                (9003,"Stipend",15,safe[1],warmup+150+r.randrange(100)),
                (9004,"Free",29,safe[2],warmup+440),
                (9005,"Stipend",1,safe[3],warmup+440),
                (9006,"Free",42,safe[4],warmup+800+r.randrange(180)),
                (9007,"Free",2,safe[2],warmup+840+r.randrange(100)),
                (9008,"Stipend",12,safe[3],warmup+900+r.randrange(180))]
        self.visible={i:t for i,_,_,_,t in self.events}
        self.visible.update({i:self.approvals[c] for i,c in self.approval_listings.items()})
        if not self.original:
            self.visible[1010]=warmup+720+r.randrange(120) # expired -> extended
            self.visible[9010]=warmup+1900 # new first page and changed topology
        self.shift=warmup+1900

    def company(self,cid,t):
        d=original.company(cid,600) # default all published
        d["is_under_scrutiny"]=cid in self.approvals and cid not in self.publication_ids and t<self.approvals[cid]
        if cid in self.publication_ids and t<self.approvals[cid]: d["status"]={"label":"Re-submitted"}
        return d

    def item(self,i,typ,c,t):
        d=original.internship(i,typ,c,600)
        d["company"]=self.company(c,t)
        return d

    def totals(self,t):
        if self.original: return original.TOTALS.copy()
        return {"companies":74+int(t>=self.shift),"Free":42+int(t>=self.shift),
                "Stipend":16+int(self.shift<=t<self.shift+800)}

    def listings(self,typ,page,t):
        if not self.original and typ=="Free" and t>=self.shift:
            if page==1: return [self.item(9010,"Free",10001,t)]
            page-=1
        if page>original.TOTALS[typ]: return []
        cid=page if self.original else self.ids[page-1]
        # Keep baseline ordinary listings eligible so company restoration
        # fixture measures the explicitly tracked linked opportunities.
        if not self.original and cid in self.approvals:
            cid=next(c for c in self.ids if c not in self.approvals)
        out=[self.item((1000 if typ=="Free" else 2000)+page,typ,cid,t)]
        if typ=="Free" and not self.original and page==10:
            out[0]["deadline"]="2000-01-01" if t<self.visible[1010] else "2099-12-31"
        for offset,(iid,company_id) in enumerate(self.approval_listings.items()):
            if typ=="Free" and page==40-offset:
                out.append(self.item(iid,typ,company_id,t))
        out.extend(self.item(i,typ,c,t) for i,f,p,c,when in self.events if f==typ and p==page and t>=when)
        return out

    def seed_db(self,db,cfg):
        if self.original and self.warmup==0:
            return original.seed(db,cfg)
        with db.transaction():
            for cid in self.ids: db.upsert_company(CompanyRecord.from_api(self.company(cid,0)))
            for typ in ("Free","Stipend"):
                for p in range(1,original.TOTALS[typ]+1):
                    for record in self.listings(typ,p,0):
                        db.upsert_internship(InternshipRecord.from_api(record))
            for name,total in (("companies",74),("internships:filter_0",42),("internships:filter_1",16)):
                suf=name.removeprefix("internships")
                key="companies" if name=="companies" else "internships"
                suf="" if key=="companies" else suf
                db.set_state(key+"_last_known_total_pages"+suf,total)
                db.set_state(key+"_listing_order"+suf,"newest_first")
                db.set_state(key+"_reconcile_cursor"+suf,4)
            db.set_state("baseline_completed",True)
            seed_existing_eligibility(db,cfg)


class Work:
    def __init__(self,fixture,latency,faults,restart):
        self.f,self.latency,self.faults,self.restart=fixture,latency,faults,restart
        self.clock=original.Clock()
        self.requests=[]; self.pages=defaultdict(list)
        self.detected={}; self.notified={}; self.approval_detected={}
        self.faulted={}; self.recovered={}
        self.duplicates=0; self.premature=0; self.interrupted=0
        self.restarted=False
        self.trace=[]

    def fetch(self,url,started):
        q=parse_qs(urlparse(url).query)
        p=int(q["page"][0]); total=self.f.totals(started)
        if "company_id" in q:
            cid=int(q["company_id"][0]); key=("scoped",cid,p)
            records=[r for typ in ("Free","Stipend") for i in range(1,total[typ]+1)
                     for r in self.f.listings(typ,i,started) if r["company_id"]==cid]
            body=original.page_payload(records[(p-1)*2:p*2],p,max(1,(len(records)+1)//2))
        elif "companies" in urlparse(url).path:
            key=("companies",p)
            ids=self.f.ids if total["companies"]==74 else [10001,*self.f.ids]
            body=original.page_payload([self.f.company(ids[p-1],started)] if p<=len(ids) else [],p,total["companies"])
        else:
            typ=q["internship_type"][0]; key=(typ,p)
            body=original.page_payload(self.f.listings(typ,p,started),p,total[typ])
        self.requests.append((started,key))
        fault={("Free",5):503,("companies",12):429,("Stipend",7):"network"}.get(key)
        if self.faults and fault and key not in self.faulted and started>=self.f.warmup:
            self.faulted[key]=started
            return Result(None if fault=="network" else fault,{"retry-after":"30"} if fault==429 else {},{},
                          self.latency,"mock network" if fault=="network" else None),key
        return Result(200,{},body,self.latency),key

    def finish(self,key,result,when):
        if result.status==200:
            if key[0]!="scoped": self.pages[key].append(when)
            if key in self.faulted: self.recovered.setdefault(key,when-self.faulted[key])

    def transport(self,url,headers,timeout):
        result,key=self.fetch(url,self.clock.t)
        if self.restart and not self.restarted and self.clock.t>=self.f.warmup+1450:
            self.restarted=True; self.interrupted+=1
            raise KeyboardInterrupt("simulated V1 interruption during GET")
        self.clock.sleep(result.latency)
        self.finish(key,result,self.clock.t)
        if result.status is None: raise OSError("mock temporary connection failure")
        return result.status,result.headers,result.body

    def post(self,url,json,timeout):
        self.clock.sleep(.05)
        for iid in re.findall(r"Bench Opportunity (\d+)",json["text"]):
            iid=int(iid)
            if iid in self.f.visible:
                if self.clock.t<self.f.visible[iid]: self.premature+=1
                if iid in self.notified: self.duplicates+=1
                self.notified.setdefault(iid,self.clock.t)
        class Response:
            status_code=200
            def json(self): return {"ok":True}
        return Response()

    def instrument(self,db):
        orig=db.record_change_event
        def record(run,event):
            result=orig(run,event)
            if event.entity_type=="internship" and event.entity_id in self.f.visible and event.event_type in (
                    "NEW_INTERNSHIP","INTERNSHIP_BECAME_ELIGIBLE"):
                if self.clock.t>=self.f.visible[event.entity_id]:
                    self.detected.setdefault(event.entity_id,self.clock.t)
            if event.entity_type=="company" and event.entity_id in self.f.approvals and (
                    event.event_type=="COMPANY_SCRUTINY_CLEARED" or
                    (event.event_type=="COMPANY_STATUS_CHANGED" and str(event.new_value).lower()=="published")):
                if self.clock.t<self.f.approvals[event.entity_id]: return result
                self.approval_detected.setdefault(event.entity_id,self.clock.t)
            return result
        db.record_change_event=record

    def report(self,horizon):
        start=self.f.warmup
        starts=[t for t,k in self.requests if start<=t<horizon]
        def peak(window):
            q=deque(); result=0
            for t,_ in self.requests:
                if t>=horizon: break
                while q and q[0]<=t-window: q.popleft()
                q.append(t)
                if t>=start: result=max(result,len(q))
            return result
        metrics={str(i):round(self.detected[i]-t,2) if i in self.detected and self.detected[i]<=horizon else None
                 for i,t in self.f.visible.items()}
        detected=[v for v in metrics.values() if v is not None]
        lower=[v if v is not None else max(0,horizon-self.f.visible[int(i)]) for i,v in metrics.items()]
        def percentile(values,p):
            return round(sorted(values)[max(0,math.ceil(len(values)*p)-1)],2) if values else None
        totals=self.f.totals(horizon)
        keys={(k,p) for k,total in totals.items() for p in range(1,total+1)}
        measured={k:[t for t in v if start<=t<=horizon] for k,v in self.pages.items()}
        ages=[]; peak_ages=[]
        initial_totals=self.f.totals(start)
        for k in keys:
            born=start if k[1]<=initial_totals.get(k[0],0) else self.f.shift
            observations=sorted(t for t in self.pages.get(k,[]) if t<=horizon)
            previous=max((t for t in observations if t<=born),default=born)
            for t in observations:
                if t>born:
                    peak_ages.append(t-previous); previous=t
            ages.append(horizon-previous); peak_ages.append(horizon-previous)
        coverage=sum(bool(measured.get(k)) for k in keys)
        sends=[self.notified[i]-self.detected[i] for i in self.notified if i in self.detected and self.notified[i]<=horizon]
        return {"requests":len(starts),"max_rolling_60s":peak(60),"max_rolling_300s":peak(300),
                "requests_by_feed":dict(Counter(k[0] for t,k in self.requests if start<=t<horizon)),
                "unique_pages":coverage,"pages_at_end":len(keys),"unvisited_pages":len(keys)-coverage,
                "max_page_age_lower_bound":round(max(peak_ages),2),
                "max_end_page_age_lower_bound":round(max(ages),2),
                "detected":len(detected),"missed":len(metrics)-len(detected),
                "notified":sum(t<=horizon for t in self.notified.values()),
                "discovery_by_id":metrics,"median_detected_only":round(statistics.median(detected),2) if detected else None,
                "p95_detected_only":percentile(detected,.95),"max_detected_only":max(detected,default=None),
                "median_all_lower_bound":round(statistics.median(lower),2),
                "p95_all_lower_bound":percentile(lower,.95),"max_all_lower_bound":max(lower),
                "approval_by_company":{str(c):round(self.approval_detected[c]-t,2) if c in self.approval_detected and self.approval_detected[c]<=horizon else None
                                       for c,t in self.f.approvals.items()},
                "median_detection_to_mock_receipt":round(statistics.median(sends),2) if sends else None,
                "duplicate_notifications":self.duplicates,"premature_notifications":self.premature,
                "faulted":len(self.faulted),"recovered":len(self.recovered),
                "recovery_seconds":{str(k):round(v,2) for k,v in self.recovered.items()},
                "interrupted":self.interrupted}


def run_v1(cfg,db,work,horizon):
    clock=work.clock
    def client(): return PortalApiClient(cfg,transport=work.transport,sleep_fn=clock.sleep,monotonic=clock.mono)
    api=client()
    notifier=TelegramNotifier(cfg,db,post_fn=work.post)
    def scheduler(): return CycleScheduler(300,monotonic=clock.mono,wall=lambda:datetime.fromtimestamp(clock.wall(),timezone.utc))
    schedule=scheduler()
    while clock.t<horizon:
        try:
            cycle=schedule.start()
            result=run_monitoring_cycle(cfg,db,api,notifier,cycle_start=cycle,monotonic=clock.mono)
            schedule.schedule_next(cycle,result.retry_after_seconds)
            clock.t=max(clock.t,schedule.target)
        except KeyboardInterrupt:
            # V1 does not persist individual unfinished tasks; simulate a
            # safe restart after a full legacy window (no catch-up burst).
            clock.sleep(300)
            api=client(); schedule=scheduler()


def run_concurrent(cfg,db,work,horizon,mode,profile,concurrency):
    clock=work.clock
    (migrate_v21 if mode=="v21" else migrate_v2)(db)
    cls=AdaptiveCoordinator if mode=="v21" else Coordinator
    def init():
        notifier=TelegramNotifier(cfg,db,post_fn=work.post)
        co=cls(cfg,db,notifier,Settings(profile=profile,concurrency=concurrency),
               transport=work.transport,mocked=True,wall=clock.wall,monotonic=clock.mono,jitter=lambda *_:0)
        co.initialize()
        return co
    co=init()
    pending=[]; peak=0; waits=[]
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
            slot_before=co.db.get_state("v21_slot" if mode=="v21" else "v2_lane_slot",0)
            task=co.state.select(co.rate.now())
            if task:
                decision=getattr(co.state,"last_decision",{}).copy()
                seq,started=co.rate.admit(task)
                result,key=work.fetch(co.url(task),clock.t)
                heapq.heappush(pending,(clock.t+result.latency,seq,task,started,result,key))
                waits.append(max(0,started-task.due))
                peak=max(peak,len(pending)); admitted=True
                work.trace.append({"admitted_s":round(clock.t,3),"slot_before":slot_before,"task":task.key,
                    "lane":task.lane,"previously_unchecked":task.last_success is None,
                    "queue_age_s":round(max(0,started-task.due),3),"decision":decision})
                if work.restart and not work.restarted and clock.t>=work.f.warmup+1450:
                    work.restarted=True; work.interrupted+=len(pending)
                    pending.clear()
                    # Same durable DB; the original recovery marks unfinished
                    # reservations interrupted and requeues unfinished tasks.
                    co=init()
        if not admitted:
            next_event=pending[0][0] if pending else horizon
            delay=co.rate.delay()
            if len(pending)<concurrency and delay>1e-6:
                next_event=min(next_event,clock.t+delay)
            if not pending and delay<=1e-6:
                due=db._conn.execute("SELECT MIN(due) FROM v2_tasks WHERE status='ready'").fetchone()[0]
                next_event=min(horizon,clock.t+max(.25,(due or co.rate.now())-co.rate.now()))
            clock.t=min(horizon,max(clock.t+.0001,next_event))
    return {"peak_inflight":peak,"median_queue_wait":round(statistics.median(waits),2) if waits else None}


def benchmark(mode,profile="compatibility",seed=None,warmup=0,latency=.35,faults=False,restart=False,concurrency=1,horizon=3600,publication=False,trace=False,request_limit=24,sustained=False):
    f=Fixture(seed,warmup,publication)
    if sustained:
        if seed is None or horizon < 7200:
            raise ValueError("Sustained workload requires a mixed seed and at least two hours")
        # Continue publishing across the observation period; include recent and
        # deep historical pages on both feeds, and company-scoped follow-up.
        rng=random.Random(seed+2026)
        safe=[cid for cid in f.ids if cid not in f.approvals]
        for hour in range(1,horizon//3600):
            for offset,(typ,p) in enumerate((("Free",1),("Free",39),("Stipend",15),("Stipend",2))):
                iid=100_000+hour*10+offset
                t=warmup+hour*3600+60+rng.randrange(900)
                f.events.append((iid,typ,p,safe[(hour+offset)%len(safe)],t))
                f.visible[iid]=t
    horizon+=warmup
    with tempfile.TemporaryDirectory(prefix="vtu-v21-bench-") as folder:
        cfg=TrackerConfig(sqlite_db_path=Path(folder)/"bench.db",monitoring_end_date=None,
                         max_requests_per_run=request_limit,request_jitter_seconds=0,telegram_bot_token="mock",telegram_chat_id="mock")
        with Database(cfg.sqlite_db_path) as db:
            # Same ephemeral SQLite setting for all modes; not a test of
            # power-loss durability. Real migration tests use defaults.
            db._conn.execute("PRAGMA synchronous=NORMAL")
            f.seed_db(db,cfg)
            work=Work(f,latency,faults,restart)
            work.instrument(db)
            tracemalloc.start()
            start,cpu=time.perf_counter(),time.process_time()
            extra={}
            if mode=="v1": run_v1(cfg,db,work,horizon)
            else: extra=run_concurrent(cfg,db,work,horizon,mode,profile,concurrency)
            elapsed,cpu=time.perf_counter()-start,time.process_time()-cpu
            _,memory=tracemalloc.get_traced_memory(); tracemalloc.stop()
            return {"mode":mode,"profile":profile,"seed":seed,"warmup_s":warmup,"latency":latency,
                    "faults":faults,"restart":restart,"concurrency":concurrency,"simultaneous_publication":publication,
                    "request_limit":request_limit,"sustained":sustained,"horizon_s":horizon-warmup,
                    "wall_s":round(elapsed,3),"cpu_s":round(cpu,3),"peak_python_mib":round(memory/1024**2,3),
                    "integrity":db._conn.execute("PRAGMA integrity_check").fetchone()[0],
                    **work.report(horizon),**extra,
                    **({"schedule_trace":work.trace,"request_trace":work.requests} if trace else {})}


def verify_snapshot(path, config=None):
    """Clone a snapshot, compare every original row and dry-initialize without I/O."""
    with tempfile.TemporaryDirectory(prefix="vtu-v21-migration-") as folder:
        dest=Path(folder)/"copy.db"
        with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)) as src:
            src.execute("PRAGMA query_only=ON")
            with closing(sqlite3.connect(dest)) as dst: src.backup(dst)
        def tables(c):
            return [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        def take(c, names):
            return {t:[tuple(r) for r in c.execute('SELECT * FROM "'+t.replace('"','""')+'" ORDER BY rowid')] for t in names}
        with closing(sqlite3.connect(dest)) as raw:
            original_tables=tables(raw)
            before=take(raw,original_tables)
            latest={name:raw.execute(f"SELECT MAX(id) FROM {table}").fetchone()[0]
                    for name,table in (("run","monitoring_runs"),("event","change_events"),("notification","notifications"))}
            before_integrity=raw.execute("PRAGMA integrity_check").fetchone()[0]
            before_fk=len(raw.execute("PRAGMA foreign_key_check").fetchall())
        with Database(dest) as db:
            c=db._conn
            migrate_v21(db)
            after=take(c,original_tables)
            old_keys={r[0] for r in before["portal_state"]}
            after["portal_state"]=[r for r in after["portal_state"] if r[0] in old_keys]
            all_after=take(c,tables(c)); migrate_v21(db)
            idempotent=all_after==take(c,tables(c))
            integrity=c.execute("PRAGMA integrity_check").fetchone()[0]
            fk=len(c.execute("PRAGMA foreign_key_check").fetchall())
            def count(table): return c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            pre={t:count(t) for t in ("notifications","change_events","v2_attempts","monitoring_runs")}
            def deliveries():
                return dict(c.execute("SELECT delivery,COUNT(*) FROM internship_eligibility GROUP BY delivery"))
            pre_delivery=deliveries()
            cfg=replace(config or TrackerConfig(),sqlite_db_path=dest,telegram_enabled=False,
                        telegram_bot_token="",telegram_chat_id="")
            forbidden_calls=[]
            def forbidden(*args,**kwargs):
                forbidden_calls.append(1)
                raise AssertionError("Dry initialization must not issue external requests")
            co=AdaptiveCoordinator(cfg,db,TelegramNotifier(cfg,db,post_fn=forbidden),Settings(),
                transport=forbidden,mocked=True)
            try: co.initialize()
            finally: co.client.close()
            post={t:count(t) for t in pre}
            # For V1 migrations, every original row must survive initialization,
            # except a sending delivery may become uncertain with a new timestamp.
            # Existing V2 recovery can also update unfinished V2-only rows; a
            # previously upgraded source requires separate operator review.
            initialized=take(c,original_tables)
            initialized["portal_state"]=[r for r in initialized["portal_state"] if r[0] in old_keys]
            eligible_before={r[0]:r for r in before["internship_eligibility"]}
            eligible_after={r[0]:r for r in initialized["internship_eligibility"]}
            normalized=[]; recovered_sending=0
            for iid,old in eligible_before.items():
                new=eligible_after.get(iid)
                if new and old[4]=="sending" and new[4]=="uncertain" and old[:4]==new[:4] and old[5:7]==new[5:7]:
                    normalized.append(old); recovered_sending+=1
                elif new: normalized.append(new)
            normalized.extend(r for iid,r in eligible_after.items() if iid not in eligible_before)
            initialized["internship_eligibility"]=sorted(normalized,key=lambda r:r[0])
            duplicate_keys=c.execute("SELECT COUNT(*) FROM (SELECT dedupe_key FROM notifications GROUP BY dedupe_key HAVING COUNT(*)>1)").fetchone()[0]
            return {"snapshot_last_run":latest["run"],"snapshot_last_event":latest["event"],"snapshot_last_notification":latest["notification"],
                    "counts":{k:len(v) for k,v in before.items()},"source_integrity":before_integrity,"source_foreign_key_violations":before_fk,
                    "historical_rows_identical":before==after,"idempotent_migration":idempotent,
                    "legacy_rows_preserved_after_initialization":before==initialized,
                    "recovered_sending_as_uncertain":recovered_sending,"external_calls":len(forbidden_calls),
                    "duplicate_notification_keys":duplicate_keys,
                    "integrity":integrity,"foreign_key_violations":fk,
                    "initialization_integrity":c.execute("PRAGMA integrity_check").fetchone()[0],
                    "initialization_foreign_key_violations":len(c.execute("PRAGMA foreign_key_check").fetchall()),
                    "no_new_runs_events_attempts_notifications":pre==post,
                    "initialized_tasks":count("v2_tasks"),"observed_page_hints":count("v21_company_page_evidence"),
                    "mapped_companies":count("v2_company_pages"),
                    "delivery_states_before_initialization":pre_delivery,"delivery_states_after_initialization":deliveries(),
                    "initial_cursors":{f:db.get_state("v21_cursor:"+f) for f in co.feeds},
                    "eligibility_count":count("internship_eligibility"),
                    "internship_count":count("internships"),
                    "compatibility_limit":co.rate.limit,"compatibility_window_seconds":co.rate.window,
                    "source_already_v2": "v2_tasks" in original_tables}


def snapshot_passed(v):
    """Strict first-cutover gate; an already-upgraded source requires review."""
    return (v["source_integrity"]=="ok" and not v["source_foreign_key_violations"]
            and v["historical_rows_identical"] and v["idempotent_migration"]
            and v["legacy_rows_preserved_after_initialization"] and v["integrity"]=="ok"
            and v["initialization_integrity"]=="ok" and not v["foreign_key_violations"]
            and not v["initialization_foreign_key_violations"]
            and v["no_new_runs_events_attempts_notifications"] and not v["external_calls"]
            and not v["duplicate_notification_keys"] and not v["observed_page_hints"]
            and not v["mapped_companies"] and not v["source_already_v2"]
            and v["eligibility_count"]==v["internship_count"])


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite",choices=("original","mixed","profiles","publishing","all","sustained","snapshot-only"),default="original")
    parser.add_argument("--seeds",type=int,nargs="+",default=[17,83])
    parser.add_argument("--trace",action="store_true",help="Include synthetic request/admission and scheduling decisions in stdout JSON")
    parser.add_argument("--snapshot",type=Path)
    parser.add_argument("--snapshot-config",type=Path,help="Optional operator-verified local config; never used for network or delivery")
    args=parser.parse_args()
    if args.snapshot:
        cfg=TrackerConfig.from_env(args.snapshot_config) if args.snapshot_config else None
        verification=verify_snapshot(args.snapshot,cfg)
        print("MIGRATION "+json.dumps(verification),flush=True)
        if not snapshot_passed(verification):
            raise SystemExit("Snapshot verification failed; operator review required")
    if args.suite=="snapshot-only" and not args.snapshot:
        parser.error("snapshot-only requires --snapshot")
    def emit(**kw): print("BENCHMARK "+json.dumps(benchmark(trace=args.trace,**kw)),flush=True)
    if args.suite in ("original","all"):
        for mode in ("v1","v2","v21"): emit(mode=mode)
    if args.suite in ("mixed","all"):
        for seed in args.seeds:
            for mode in ("v1","v2","v21"): emit(mode=mode,seed=seed)
        # Identical event set shifted after a normal warm-up, plus slow/fault/
        # restart workload on another seed. Censored observations stay visible.
        for seed in args.seeds:
            for mode in ("v1","v2","v21"): emit(mode=mode,seed=seed,warmup=3600)
        for mode in ("v1","v2","v21"): emit(mode=mode,seed=args.seeds[-1],latency=6,faults=True,restart=True,concurrency=1 if mode=="v1" else 2)
    if args.suite in ("publishing","all"):
        for mode in ("v1","v2","v21"): emit(mode=mode,seed=args.seeds[0],publication=True)
    if args.suite=="sustained":
        for limit in (24,25):
            emit(mode="v21",seed=args.seeds[-1],latency=6,faults=True,restart=True,concurrency=1,
                 horizon=21600,request_limit=limit,sustained=True)
    if args.suite in ("profiles","all"):
        for mode in ("v2","v21"):
            for profile in ("conservative","intermediate","target"):
                emit(mode=mode,profile=profile)
        for mode in ("v2","v21"):
            for profile in ("intermediate","target"):
                emit(mode=mode,profile=profile,seed=args.seeds[0])


if __name__=="__main__":
    main()
