"""Opt-in concurrent monitoring. Only the coordinator touches SQLite or Telegram.

Workers perform exactly one bounded, read-only GET; the coordinator owns
admission, retry policy and processing. No additional runtime dependency.
"""
from __future__ import annotations

import json
import hashlib
import logging
import math
import threading
import random
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Callable, Any
from urllib.parse import urlencode

from vtu_tracker.client import ApiPageResult, PortalApiClient, parse_retry_after
from vtu_tracker.config import TrackerConfig
from vtu_tracker.db import Database
from vtu_tracker.eligibility import seed_existing_eligibility
from vtu_tracker.freshness import record_feed_page
from vtu_tracker.models import PaginationInfo, utc_now_iso
from vtu_tracker.monitor import (
    GracefulShutdown, RunSummary, _company_restored, _company_signals,
    _process_companies_page, _process_internship_record, is_monitoring_past_end_date,
    resolve_companies_endpoint, resolve_internship_filter_queries,
)
from vtu_tracker.telegram_notifier import TelegramNotifier
from vtu_tracker.v2_state import Settings, State, Task, RateController, diagnostics

logger = logging.getLogger("vtu_tracker.v2")


@dataclass(frozen=True)
class Feed:
    key: str
    endpoint: str
    params: dict | None
    total_key: str
    order_key: str


@dataclass(frozen=True)
class Result:
    status: int | None
    headers: dict
    body: Any
    latency: float
    error: str | None = None


def fetch_one(client: PortalApiClient, url: str) -> Result:
    started = time.monotonic()
    try:
        status, headers, body = client._raw_get(url)
        return Result(status, {str(k).lower():v for k,v in headers.items()}, body, time.monotonic()-started)
    except Exception as exc:
        return Result(None,{},None,time.monotonic()-started,type(exc).__name__)


class Coordinator:
    def __init__(self, config: TrackerConfig, db: Database, notifier: TelegramNotifier,
                 settings: Settings = Settings(), *, transport=None, mocked: bool=False,
                 wall: Callable[[],float]=time.time, monotonic: Callable[[],float]=time.monotonic,
                 jitter=None):
        settings.validate(mocked=mocked and transport is not None)
        if config.auth_mode != "public":
            raise ValueError("V2 supports verified public API access only; V1 remains available")
        if not db.get_state("baseline_completed",False):
            raise ValueError("V2 requires completed baseline; no automatic ingestion")
        self.config,self.db,self.notifier,self.settings = config,db,notifier,settings
        self.state = State(db,settings)
        self.rate = RateController(self.state,config,wall=wall,monotonic=monotonic,
                                   **({"jitter":jitter} if jitter else {}))
        self.client = PortalApiClient(config,transport=transport,follow_redirects=False)
        self.wire_lock=threading.Lock()
        self.last_wire_start: float | None=None
        self.last_send_latencies: list[float] = []
        self._original_post=notifier._post
        def timed_post(*args,**kwargs):
            begin=time.monotonic()
            try:
                return self._original_post(*args,**kwargs)
            finally:
                self.last_send_latencies.append(time.monotonic()-begin)
        notifier._post=timed_post
        self.feeds: dict[str,Feed] = {}
        self.halted = bool(db.get_state("v2_access_halted",False))
        self._add_feeds()

    def _add_feeds(self) -> None:
        ep = resolve_companies_endpoint(self.config,self.db)
        if ep:
            self.feeds["companies"] = Feed("companies",ep,None,"companies_last_known_total_pages","companies_listing_order")
        for i,params in enumerate(resolve_internship_filter_queries(self.config,self.db)):
            suffix = "" if params is None else f":filter_{i}"
            key = "internships"+suffix
            self.feeds[key] = Feed(key,self.config.internships_endpoint,params,
                                  "internships_last_known_total_pages"+suffix,"internships_listing_order"+suffix)

    def recent(self, feed: Feed, total: int) -> set[int]:
        order = self.db.get_state(feed.order_key,"unknown")
        count = min(total,self.config.incremental_pages_per_check)
        if order == "newest_first":
            return set(range(1,count+1))
        if order == "oldest_first":
            return {1,*range(total-count+1,total+1)}
        # Unknown ordering must not assume that page one is newest.
        return {1,total}

    def initialize(self) -> None:
        now = self.rate.now()
        self.state.recover(now)
        seed_existing_eligibility(self.db,self.config)
        recovered = self.db.recover_interrupted_deliveries()
        if recovered:
            logger.warning("V2 recovered %d uncertain Telegram deliveries; no automatic resend",recovered)
        with self.db.transaction():
            # A changed feed configuration cannot reuse obsolete scheduled tasks.
            signatures = {key:hashlib.sha256(json.dumps([feed.endpoint,feed.params],
                sort_keys=True).encode()).hexdigest() for key,feed in self.feeds.items()}
            old = self.db.get_state("v2_feed_signatures",{})
            if old and old != signatures:
                raise ValueError("V2 feed configuration changed; review scheduler state offline before running")
            self.db.set_state("v2_feed_signatures",signatures)
            for feed in self.feeds.values():
                total = max(1,int(self.db.get_state(feed.total_key,1) or 1))
                self.state.sync_feed(feed.key,total,self.recent(feed,total),now)
        self._priority_company_pages()

    def _priority_company_pages(self) -> None:
        # Promote a bounded number of pages with observed scrutiny; no guessed
        # company-specific status endpoint. Normal background retains its slots.
        with self.db.transaction():
            self.db._conn.execute("UPDATE v2_tasks SET lane='background' WHERE feed='companies' AND lane='priority'")
            pages = self.db._conn.execute("""SELECT p.page,COUNT(*) n FROM v2_company_pages p
                JOIN companies c ON c.id=p.company_id WHERE c.is_under_scrutiny=1
                    OR (c.status IS NOT NULL AND LOWER(TRIM(c.status))!='published')
                GROUP BY p.page ORDER BY n DESC,p.page LIMIT 8""").fetchall()
            for page,_ in pages:
                self.db._conn.execute("UPDATE v2_tasks SET lane='priority' WHERE feed='companies' AND page=? AND lane='background'",(page,))

    def url(self, task: Task) -> str:
        if task.company_id is not None:
            endpoint,params = self.config.internships_endpoint,{"company_id":task.company_id}
        else:
            feed = self.feeds[task.feed]
            endpoint,params = feed.endpoint,feed.params or {}
        query = {"page":task.page,**{k:v for k,v in params.items() if k!="page"}}
        return endpoint+("&" if "?" in endpoint else "?")+urlencode(query,doseq=True)

    def worker_fetch(self,url: str) -> Result:
        # Reservation happens on the main thread first. This second, local
        # pacing gate protects the minimum original wire spacing even if two
        # admitted worker threads happened to be descheduled together.
        with self.wire_lock:
            if self.last_wire_start is not None:
                gap=self.config.request_delay_seconds+random.uniform(0,self.config.request_jitter_seconds)
                time.sleep(max(0,self.last_wire_start+gap-time.monotonic()))
            self.last_wire_start=time.monotonic()
        return fetch_one(self.client,url)

    def pending_delivery(self) -> int:
        self.last_send_latencies.clear()
        if not self.notifier.is_configured():
            return 0
        # Keep the original notifier's safety semantics; a confirmed failure
        # gets another attempt no sooner than five minutes, even after restart.
        now = datetime.now(timezone.utc)
        only = set()
        for row in self.db._conn.execute("""SELECT e.internship_id,e.period,n.status,n.sent_at
            FROM internship_eligibility e LEFT JOIN notifications n ON
              n.dedupe_key='internship_eligible:'||e.internship_id||':period:'||e.period
            WHERE e.delivery='pending'"""):
            if row["status"] == "failed" and row["sent_at"]:
                if (now-datetime.fromisoformat(row["sent_at"])).total_seconds() < 300:
                    continue
            only.add((row["internship_id"],row["period"]))
        return self.notifier.deliver_pending(only=only) if only else 0

    def _halt(self, reason: str) -> None:
        self.halted = True
        self.db.set_state("v2_access_halted",True)
        logger.error("V2 access restricted (%s); stopping without retry or bypass",reason)

    def _process(self, task: Task, seq: int, page: ApiPageResult, summary: RunSummary, now: float) -> None:
        raw = page.records
        if task.feed == "companies":
            for rec in PortalApiClient.parse_companies(raw):
                if not self.state.newer("company",rec.id,seq):
                    continue
                previous = self.db.get_company(rec.id)
                restored = _company_restored(previous,rec)
                increased = previous is not None and rec.internships_count is not None and (
                    previous.internships_count is not None and rec.internships_count > previous.internships_count)
                signals_changed = previous is not None and _company_signals(previous)!=_company_signals(rec)
                # Reuse legacy transactional processing, but never block the
                # company page on a synchronous company-scoped lookup.
                _process_companies_page(db=self.db,config=self.config,notifier=self.notifier,
                    run_id=summary.run_id,raw_records=[rec.raw_data],is_baseline=False,summary=summary,client=None)
                self.db._conn.execute("""INSERT INTO v2_company_pages VALUES(?,?,?)
                    ON CONFLICT(company_id) DO UPDATE SET page=excluded.page,sequence=excluded.sequence
                    WHERE excluded.sequence>v2_company_pages.sequence""",(rec.id,task.page,seq))
                if (restored or increased or signals_changed) and self.config.notify_company_events:
                    self.state.trigger_company(rec.id,now)
            self._priority_company_pages()
        else:
            for rec in PortalApiClient.parse_internships(raw):
                if task.company_id is not None and rec.company_id not in (None,task.company_id):
                    logger.warning("V2 ignored mismatched company-scoped listing id=%s",rec.id)
                    continue
                if not self.state.newer("internship",rec.id,seq):
                    continue
                if task.company_id is not None:
                    rec=replace(rec,company_id=task.company_id)
                previous = self.db.get_internship(rec.id)
                _process_internship_record(self.db,self.config,summary.run_id,rec,summary,
                    is_baseline=False,now=utc_now_iso())
                if task.company_id is None and previous is None:
                    company=self.db.get_company_for_internship(rec)
                    if company:
                        self.state.trigger_company(company.id,now)
                    elif rec.company_id is not None:
                        self.state.trigger_company(rec.company_id,now)
            if task.company_id is None:
                feed=self.feeds[task.feed]
                known=int(self.db.get_state(feed.total_key,1) or 1)
                if task.page==1 or page.pagination.total_pages==known:
                    record_feed_page(self.db,feed.key,feed.params,task.page,page)
        total=page.pagination.total_pages
        if task.company_id is not None:
            has_more=(total is not None and task.page<total) or (total is None and page.pagination.next_url is not None)
            self.state.finish(task,now,next_page=task.page+1 if has_more else None,inactive=not has_more)
        else:
            feed=self.feeds[task.feed]
            # Only the dedicated page-one check changes the page topology.
            if task.page==1 and total is not None and total>=1:
                self.db.set_state(feed.total_key,total)
                self.state.sync_feed(feed.key,total,self.recent(feed,total),now)
                if feed.key=="companies":
                    self._priority_company_pages()
            known=int(self.db.get_state(feed.total_key,1) or 1)
            self.state.finish(task,now,inactive=task.page>known)

    def complete(self, task: Task, seq: int, started: float, result: Result, *, deliver: bool=True) -> RunSummary:
        now=self.rate.now()
        status=result.status
        label=str(status) if status is not None else "network_error"
        self.rate.remaining_header(result.headers)
        if status in (401,403,451) or (status is not None and 300<=status<400) or (
                status is not None and 200<=status<300 and not isinstance(result.body,dict)):
            self._halt("HTTP restriction, redirect or non-JSON response")
        if status==429:
            retry=parse_retry_after(result.headers.get("retry-after"),datetime.fromtimestamp(now,timezone.utc))
            delay=self.rate.failure(task.retries)
            self.rate.pause(max(delay,retry if retry is not None and math.isfinite(retry) else 60))
        elif status is None or (status is not None and status>=500):
            delay=self.rate.failure(task.retries)
            retry=parse_retry_after(result.headers.get("retry-after"),datetime.fromtimestamp(now,timezone.utc))
            if retry is not None and math.isfinite(retry):
                self.rate.pause(max(delay,retry))
        else:
            delay=self.config.backoff_base_seconds
        run_id=self.db.start_run("v2")
        summary=RunSummary(run_id,"error",requests_made=1)
        processed_start=time.monotonic()
        try:
            if self.halted:
                summary.status="auth_failed"
                summary.should_stop_daemon=True
            elif status is not None and 200<=status<300:
                body=result.body
                if not isinstance(body.get("data"),list):
                    raise ValueError("API response lacks data list")
                pagination=PaginationInfo.from_payload(body,requested_page=task.page)
                if pagination.current_page!=task.page:
                    raise ValueError("Response page mismatch")
                page=ApiPageResult(body["data"],pagination,body)
                with self.db.transaction():
                    self._process(task,seq,page,summary,now)
                    self.state.finish_attempt(seq,now,label,result.latency)
                self.rate.success()
                summary.pages_fetched=1
                summary.status="completed"
            elif status==429:
                summary.status="rate_limited"
            else:
                summary.error_message=result.error or "HTTP request failed"
        except Exception as exc:
            # A malformed result or processor exception rolls back page, events,
            # observation sequence and task continuation together.
            summary=RunSummary(run_id,"error",requests_made=1,error_message=type(exc).__name__)
            label="processing_error"
            delay=self.rate.failure(task.retries)
            logger.warning("V2 page processing failed for %s (%s)",task.key,type(exc).__name__)
        finally:
            if summary.status!="completed":
                with self.db.transaction():
                    self.state.finish_attempt(seq,now,label,result.latency)
                    self.state.retry(task,now,max(delay,self.rate.cooldown-now),self.config.max_retries)
            self.db.finish_run(run_id,status=summary.status,requests_made=1,pages_fetched=summary.pages_fetched,
                new_internships=summary.new_internships,updated_internships=summary.updated_internships,
                new_companies=summary.new_companies,updated_companies=summary.updated_companies,
                error_message=summary.error_message)
        processing=time.monotonic()-processed_start
        delivery_start=time.monotonic()
        self.last_send_latencies.clear()
        if not self.halted and deliver:
            try:
                summary.notifications_sent=self.pending_delivery()
            except Exception as exc:
                logger.error("V2 Telegram bookkeeping failure (%s)",type(exc).__name__)
        elif self.halted:
            summary.should_stop_daemon=True
        delivery=time.monotonic()-delivery_start
        self.db.finish_run(run_id,status=summary.status,requests_made=1,pages_fetched=summary.pages_fetched,
            new_internships=summary.new_internships,updated_internships=summary.updated_internships,
            new_companies=summary.new_companies,updated_companies=summary.updated_companies,
            notifications_sent=summary.notifications_sent,error_message=summary.error_message)
        self.db.set_state("v2_last_metrics",{"task":task.key,"request_latency":result.latency,
            "scheduling_delay":max(0,started-task.due),"processing_seconds":processing,
            "notification_processing_seconds":delivery,"notifications_sent":summary.notifications_sent,
            "telegram_http_attempts":len(self.last_send_latencies),
            "telegram_http_mean_seconds":sum(self.last_send_latencies)/len(self.last_send_latencies) if self.last_send_latencies else None,
            "eligibility_transitions":self.db._conn.execute("""SELECT COUNT(*) FROM change_events c
                JOIN internship_eligibility e ON e.event_id=c.id
                WHERE c.run_id=? AND c.event_type IN ('NEW_INTERNSHIP','INTERNSHIP_BECAME_ELIGIBLE')""",(run_id,)).fetchone()[0],
            "task_retries":task.retries,"status":summary.status,
            "company_reconciliation_age":max(0,started-task.due) if task.company_id is not None else None})
        self.db._conn.execute("""UPDATE v2_attempts SET scheduling_delay=?,processing_seconds=?,delivery_seconds=?
            WHERE sequence=?""",(max(0,started-task.due),processing,delivery,seq))
        self.db._commit()
        logger.info("V2 task=%s status=%s http=%s latency=%.3fs process=%.3fs delivery=%.3fs sent=%s",
                    task.key,summary.status,label,result.latency,processing,delivery,summary.notifications_sent)
        return summary

    def run(self, shutdown: GracefulShutdown, *, max_attempts: int | None=None) -> int:
        if self.halted:
            logger.error("Persisted V2 access restriction; operator review required")
            return 2
        self.initialize()
        futures: dict[Future,tuple[Task,int,float]]={}
        dispatched=0
        last_delivery_poll=self.rate.now()-300
        last_metrics=self.rate.now()
        cpu_started=time.process_time()
        active_workers=0
        with ThreadPoolExecutor(max_workers=self.settings.concurrency,thread_name_prefix="vtu-http") as pool:
            try:
                while True:
                    # Bounded result queue: no more than concurrency outstanding
                    # Futures, completed or active. Drain before admitting more.
                    for future in tuple(futures):
                        if future.done():
                            task,seq,started=futures.pop(future)
                            try:
                                result=future.result()
                            except Exception as exc:
                                result=Result(None,{},None,0,type(exc).__name__)
                            self.complete(task,seq,started,result,deliver=(not shutdown.should_stop()
                                and not is_monitoring_past_end_date(self.config)))
                    stopping=(shutdown.should_stop() or self.halted or is_monitoring_past_end_date(self.config)
                              or (max_attempts is not None and dispatched>=max_attempts))
                    if stopping and not futures:
                        break
                    now=self.rate.now()
                    if not stopping:
                        if now-last_delivery_poll>=300:
                            self.pending_delivery()
                            last_delivery_poll=now
                        # A slow Telegram send can span SIGTERM or the deadline.
                        # Recheck before admitting another portal request.
                        if (not shutdown.should_stop() and not is_monitoring_past_end_date(self.config)
                                and len(futures)<self.settings.concurrency and self.rate.delay()<=1e-6):
                            self.state.promote_intents(now)
                            task=self.state.select(now)
                            if task:
                                seq,started=self.rate.admit(task)
                                futures[pool.submit(self.worker_fetch,self.url(task))]=(task,seq,started)
                                dispatched+=1
                    if active_workers!=len(futures):
                        active_workers=len(futures)
                        self.db.set_state("v2_active_workers",active_workers)
                    if now-last_metrics>=60:
                        metrics=diagnostics(self.db,now)
                        metrics["cpu_seconds_since_start"]=time.process_time()-cpu_started
                        metrics["active_workers"]=len(futures)
                        logger.info("V2 metrics %s",json.dumps(metrics,sort_keys=True))
                        last_metrics=now
                    pause=0.25 if futures else min(5,max(1,self.rate.delay()))
                    if futures:
                        wait(tuple(futures),timeout=pause,return_when=FIRST_COMPLETED)
                    else:
                        shutdown.wait(pause)
            finally:
                # No new work after a stop. Threadpool context waits for already
                # issued HTTP calls; unfinished reservations recover on restart.
                self.db.set_state("v2_active_workers",0)
        if self.halted:
            self.notifier.send_system_alert(
                "VTU Tracker: Access Restricted - Monitoring Stopped",
                "V2 received an access restriction or non-JSON response and stopped without bypassing restrictions.",
                dedupe_key="v2_access_halted")
            return 2
        if is_monitoring_past_end_date(self.config) and not shutdown.should_stop():
            self.notifier.send_system_alert("VTU Tracker: Monitoring Window Ended",
                f"Scheduled monitoring stopped after end date {self.config.monitoring_end_date}.",
                dedupe_key=f"monitoring_ended:{self.config.monitoring_end_date}")
        return 0
