"""Durable, single-writer state and request admission for the opt-in V2 monitor."""

from __future__ import annotations

import math
import random
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable

from vtu_tracker.config import TrackerConfig
from vtu_tracker.db import Database


PROFILES = {"compatibility": (25, 300), "conservative": (8, 60),
            "intermediate": (12, 60), "target": (24, 60)}
# Reserve regular opportunities for background and priority work, while giving
# the first page of each feed a shorter revisit target under the SAME global cap.
LANES = ("recent", "background", "recent", "background", "priority", "retry",
         "recent", "background", "recent", "background", "recent", "background")

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS v2_tasks (
        task_key TEXT PRIMARY KEY, feed TEXT NOT NULL, page INTEGER NOT NULL,
        lane TEXT NOT NULL, company_id INTEGER, status TEXT NOT NULL,
        due REAL NOT NULL, created REAL NOT NULL, last_success REAL,
        max_revisit REAL,
        retries INTEGER NOT NULL DEFAULT 0, sequence INTEGER,
        claimed REAL, batch_pages INTEGER NOT NULL DEFAULT 0,
        CHECK(page>=1), CHECK(status IN ('ready','running','inactive')),
        CHECK(lane IN ('recent','background','priority')))""",
    "CREATE INDEX IF NOT EXISTS v2_task_due ON v2_tasks(status,lane,due)",
    """CREATE TABLE IF NOT EXISTS v2_attempts (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT, task_key TEXT NOT NULL,
        started REAL NOT NULL, finished REAL, status TEXT, latency REAL,
        scheduling_delay REAL, processing_seconds REAL, delivery_seconds REAL)""",
    "CREATE INDEX IF NOT EXISTS v2_attempt_started ON v2_attempts(started)",
    "CREATE INDEX IF NOT EXISTS v2_attempt_finished ON v2_attempts(finished)",
    """CREATE TABLE IF NOT EXISTS v2_observations (
        entity TEXT NOT NULL, entity_id INTEGER NOT NULL, sequence INTEGER NOT NULL,
        PRIMARY KEY(entity,entity_id))""",
    """CREATE TABLE IF NOT EXISTS v2_company_intents (
        company_id INTEGER PRIMARY KEY, triggered REAL NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS v2_company_pages (
        company_id INTEGER PRIMARY KEY, page INTEGER NOT NULL, sequence INTEGER NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS v2_company_page ON v2_company_pages(page)",
    "CREATE INDEX IF NOT EXISTS v2_company_norm_name ON companies(LOWER(TRIM(name)))",
    "CREATE INDEX IF NOT EXISTS v2_company_norm_slug ON companies(LOWER(TRIM(slug)))",
    "CREATE INDEX IF NOT EXISTS v2_internship_company_id ON internships(company_id)",
    "CREATE INDEX IF NOT EXISTS v2_event_run ON change_events(run_id)",
)


@dataclass(frozen=True)
class Settings:
    profile: str = "compatibility"
    concurrency: int = 1
    capacity: int = 1024
    company_reserve: int = 64
    recent_interval: float = 300
    first_page_interval: float = 180
    company_cooldown: float = 300
    company_batch: int = 5

    def validate(self, *, mocked: bool = False) -> None:
        if self.profile not in PROFILES:
            raise ValueError("Unknown V2 request profile")
        if self.profile != "compatibility" and not mocked:
            raise ValueError("Experimental request profiles are mock-only")
        if self.concurrency not in (1, 2):
            raise ValueError("V2 concurrency must be 1 or 2")
        if not 1 <= self.company_reserve < self.capacity <= 10000:
            raise ValueError("Invalid V2 capacity or company reserve")
        if (min(self.recent_interval, self.company_cooldown) < 300
                or self.first_page_interval < 180 or not 1 <= self.company_batch <= 5):
            raise ValueError("Unsafe revisit interval or company pagination batch")


@dataclass(frozen=True)
class Task:
    key: str
    feed: str
    page: int
    lane: str
    company_id: int | None
    due: float
    retries: int
    last_success: float | None
    batch_pages: int


def migrate(db: Database) -> None:
    """Explicit additive migration; callers must hold the existing process lock."""
    if not db.get_state("baseline_completed", False):
        raise ValueError("V2 requires a completed baseline")
    with db.transaction():
        version = db.get_state("v2_schema_version")
        if version not in (None, 1):
            raise ValueError("Unsupported V2 schema version; operator review required")
        for sql in SCHEMA:
            db._conn.execute(sql)
        if version is None:
            db.set_state("v2_schema_version", 1)


class State:
    def __init__(self, db: Database, settings: Settings):
        self.db, self.settings = db, settings
        self.c = db._conn
        if db.get_state("v2_schema_version") != 1:
            raise ValueError("Run the explicit offline V2 migration first")

    def recover(self, now: float) -> None:
        with self.db.transaction():
            self.c.execute("UPDATE v2_tasks SET status='ready',due=MIN(due,?),claimed=NULL WHERE status='running'", (now,))
            self.c.execute("UPDATE v2_attempts SET status='interrupted',finished=? WHERE status IS NULL", (now,))
            self.c.execute("""UPDATE monitoring_runs SET status='interrupted',finished_at=?
                WHERE run_type='v2' AND status='running'""",
                (datetime.fromtimestamp(now,timezone.utc).isoformat(),))
            self.db.set_state("v2_active_workers", 0)

    def sync_feed(self, feed: str, total: int, recent: set[int], now: float) -> None:
        if total < 1 or total > self.settings.capacity - self.settings.company_reserve:
            raise ValueError("Feed exceeds bounded V2 task capacity; refusing partial registration")
        others = self.c.execute("SELECT COUNT(*) FROM v2_tasks WHERE company_id IS NULL AND feed!=? AND status!='inactive'", (feed,)).fetchone()[0]
        if total + others > self.settings.capacity - self.settings.company_reserve:
            raise ValueError("Feed tasks exceed V2 capacity; increase capacity offline if justified")
        with self.db.transaction():
            self.c.execute("UPDATE v2_tasks SET status='inactive' WHERE feed=? AND company_id IS NULL AND page>? AND status!='running'", (feed,total))
            for page in range(1, total + 1):
                lane = "recent" if page in recent else "background"
                self.c.execute("""INSERT INTO v2_tasks(task_key,feed,page,lane,status,due,created)
                    VALUES(?,?,?,?,'ready',?,?) ON CONFLICT(task_key) DO UPDATE SET
                    lane=excluded.lane,status=CASE WHEN v2_tasks.status='inactive' THEN 'ready' ELSE v2_tasks.status END,
                    due=CASE WHEN v2_tasks.status='inactive' THEN excluded.due ELSE v2_tasks.due END""",
                    (f"{feed}:{page}",feed,page,lane,now,now))

    def trigger_company(self, company_id: int, now: float) -> None:
        # Keep one coalesced follow-up intent if a genuine new event occurs
        # during a crawl (an already scanned page may have changed).
        self.c.execute("""INSERT INTO v2_company_intents VALUES (?,?)
            ON CONFLICT(company_id) DO NOTHING""", (company_id,now))
        self.db._commit()

    def promote_intents(self, now: float) -> None:
        with self.db.transaction():
            active = self.c.execute("SELECT COUNT(*) FROM v2_tasks WHERE company_id IS NOT NULL AND status!='inactive'").fetchone()[0]
            room = self.settings.company_reserve - active
            if room <= 0:
                return
            intents = self.c.execute("""SELECT i.company_id,i.triggered FROM v2_company_intents i
                LEFT JOIN v2_tasks t ON t.task_key='company:'||i.company_id
                WHERE t.task_key IS NULL OR (t.status='inactive' AND
                    COALESCE(t.last_success,t.created)+?<=?)
                ORDER BY i.triggered,i.company_id LIMIT ?""",
                (self.settings.company_cooldown,now,room)).fetchall()
            for cid, triggered in intents:
                self.c.execute("""INSERT INTO v2_tasks(task_key,feed,page,lane,company_id,status,due,created)
                    VALUES(?,'company',1,'priority',?,'ready',?,?) ON CONFLICT(task_key)
                    DO UPDATE SET page=1,status='ready',due=excluded.due,created=excluded.created,
                    retries=0,batch_pages=0,sequence=NULL""", (f"company:{cid}",cid,now,triggered))
                self.c.execute("DELETE FROM v2_company_intents WHERE company_id=?", (cid,))

    def select(self, now: float) -> Task | None:
        # Persist the lane cursor; all three lanes get opportunities even under
        # continuous priority demand. Within each lane oldest due wins.
        slot = int(self.db.get_state("v2_lane_slot", 0))
        lanes = [LANES[(slot+i)%len(LANES)] for i in range(len(LANES))]
        for lane in dict.fromkeys(lanes):
            if lane=="retry":
                row=self.c.execute("""SELECT * FROM v2_tasks WHERE status='ready' AND due<=? AND retries>0
                    ORDER BY due,created,task_key LIMIT 1""",(now,)).fetchone()
            else:
                row = self.c.execute("""SELECT * FROM v2_tasks WHERE status='ready' AND due<=? AND lane=?
                    ORDER BY due, COALESCE(last_success,0), page, task_key LIMIT 1""", (now,lane)).fetchone()
            if row:
                self.db.set_state("v2_lane_slot", (slot+lanes.index(lane)+1)%len(LANES))
                return Task(row["task_key"],row["feed"],row["page"],row["lane"],row["company_id"],
                            row["due"],row["retries"],row["last_success"],row["batch_pages"])
        return None

    def claim(self, task: Task, now: float) -> int:
        # Count attempts before issuing GET, including crashes and all retries.
        with self.db.transaction():
            seq = self.c.execute("INSERT INTO v2_attempts(task_key,started) VALUES(?,?)", (task.key,now)).lastrowid
            cur = self.c.execute("UPDATE v2_tasks SET status='running',sequence=?,claimed=? WHERE task_key=? AND status='ready'",
                                 (seq,now,task.key))
            if cur.rowcount != 1:
                raise RuntimeError("Invalid duplicate task claim")
            return int(seq)

    def newer(self, entity: str, entity_id: int, sequence: int) -> bool:
        result = self.c.execute("""INSERT INTO v2_observations VALUES(?,?,?)
            ON CONFLICT(entity,entity_id) DO UPDATE SET sequence=excluded.sequence
            WHERE excluded.sequence>v2_observations.sequence""", (entity,entity_id,sequence))
        return result.rowcount == 1

    def finish_attempt(self, seq: int, now: float, status: str, latency: float) -> None:
        self.c.execute("UPDATE v2_attempts SET finished=?,status=?,latency=? WHERE sequence=?", (now,status,latency,seq))
        self.db._commit()

    def finish(self, task: Task, now: float, *, next_page: int | None = None, inactive: bool = False) -> None:
        # Company pages retain a continuation; every five pages yield for a cooldown.
        batch = task.batch_pages + 1 if next_page else 0
        pause = self.settings.company_cooldown if batch >= self.settings.company_batch else 0
        interval = self.settings.first_page_interval if task.company_id is None and task.page==1 else self.settings.recent_interval
        due = now + (pause if next_page else interval)
        self.c.execute("""UPDATE v2_tasks SET status=?,due=?,
            max_revisit=CASE WHEN last_success IS NULL THEN max_revisit
                ELSE MAX(COALESCE(max_revisit,0),?-last_success) END,
            last_success=?,retries=0,
            page=?,claimed=NULL,batch_pages=? WHERE task_key=?""",
            ("inactive" if inactive else "ready",due,now,now,next_page or task.page,0 if pause else batch,task.key))
        self.db._commit()

    def retry(self, task: Task, now: float, delay: float, max_retries: int) -> None:
        count = task.retries + 1
        if count > max_retries:
            # Keep recurring tasks and unfinished company pages, but cool down
            # and reset the immediate retry counter rather than spin forever.
            count, delay = 0, max(delay, self.settings.recent_interval)
        self.c.execute("UPDATE v2_tasks SET status='ready',due=?,retries=?,claimed=NULL WHERE task_key=?",
                       (now+max(1,delay),count,task.key))
        self.db._commit()


class RateController:
    """One coordinator owns admission; workers cannot start an uncounted retry."""

    def __init__(self, state: State, config: TrackerConfig, *, wall: Callable[[],float]=time.time,
                 monotonic: Callable[[],float]=time.monotonic, jitter: Callable[[float,float],float]=random.uniform):
        self.state, self.config = state, config
        self.wall, self.monotonic, self.jitter = wall, monotonic, jitter
        self.origin_wall, self.origin_mono = wall(), monotonic()
        limit, self.window = PROFILES[state.settings.profile]
        if state.settings.profile=="compatibility":
            self.window=max(self.window,config.poll_interval_seconds)
        self.limit = min(limit, config.max_requests_per_run) if state.settings.profile == "compatibility" else limit
        if self.limit < 1:
            raise ValueError("V2 request limit must be positive")
        self.next_start = self.now()
        self.cooldown = float(state.db.get_state("v2_cooldown_until",0))
        self.failures = int(state.db.get_state("v2_consecutive_failures",0))
        legacy = state.db.get_state("portal_retry_not_before")
        if legacy:
            self.cooldown = max(self.cooldown,datetime.fromisoformat(legacy).timestamp())
        # Switching from V1: the exact request timestamps are not recorded.
        # Wait a whole window from its last finish, if recent.
        last = state.c.execute("SELECT finished_at,started_at FROM monitoring_runs WHERE run_type!='v2' ORDER BY id DESC LIMIT 1").fetchone()
        previous = state.c.execute("SELECT MAX(started) FROM v2_attempts").fetchone()[0]
        if last:
            if last[0] is None and previous is None:
                # An interrupted legacy run has no last-request timestamp. On
                # first V2 startup allow a whole window from now, not its start.
                legacy_ready = self.now() + max(300, self.window)
            else:
                legacy_ready = datetime.fromisoformat(last[0] or last[1]).timestamp() + max(300, self.window)
            self.cooldown = max(self.cooldown, legacy_ready)
        if previous is not None:
            self.next_start = max(self.next_start, previous + self.spacing())

    def now(self) -> float:
        # Wall time for persistence, monotonic elapsed within the process.
        return self.origin_wall + max(0,self.monotonic()-self.origin_mono)

    def spacing(self) -> float:
        return (max(self.window/self.limit, self.config.request_delay_seconds) +
                self.jitter(0,self.config.request_jitter_seconds)) * (2 if self.failures >= 2 else 1)

    def delay(self) -> float:
        now = self.now()
        # A reservation may precede the actual wire start if Windows or the
        # worker is descheduled. Charge it through completion + full window
        # (or indefinitely until recovery), so delayed actual starts cannot
        # slide outside the ledger and create an extra request.
        recent = self.state.c.execute("""SELECT COALESCE(finished,?) AS charged_until
            FROM v2_attempts WHERE finished IS NULL OR finished>?
            ORDER BY charged_until""",(now,now-self.window-.001)).fetchall()
        window_ready = (recent[len(recent)-self.limit][0]+self.window+.001
                        if len(recent)>=self.limit else now)
        return max(0,self.next_start-now,self.cooldown-now,window_ready-now)

    def admit(self, task: Task) -> tuple[int,float]:
        if self.delay() > 1e-6:
            raise RuntimeError("Request admission attempted before global limit permits")
        now = self.now()
        seq = self.state.claim(task,now)
        self.next_start = now+self.spacing()
        return seq,now

    def pause(self, seconds: float) -> None:
        if not math.isfinite(seconds):
            seconds = self.config.backoff_max_seconds
        self.cooldown = max(self.cooldown,min(253402300798.0,self.now()+max(0,seconds)))
        with self.state.db.transaction():
            self.state.db.set_state("v2_cooldown_until",self.cooldown)
            # Share with legacy for a safe deliberate rollback to V1.
            self.state.db.set_state("portal_retry_not_before",datetime.fromtimestamp(self.cooldown,timezone.utc).isoformat())

    def failure(self, retries: int) -> float:
        self.failures += 1
        self.state.db.set_state("v2_consecutive_failures",self.failures)
        backoff = min(self.config.backoff_max_seconds,self.config.backoff_base_seconds * 2**min(retries,16))
        delay = backoff + self.jitter(0,self.config.request_jitter_seconds)
        if self.failures >= 3:
            self.pause(max(60,delay))
        return delay

    def success(self) -> None:
        self.failures = 0
        self.state.db.set_state("v2_consecutive_failures",0)

    def remaining_header(self, headers: dict[str,str]) -> None:
        try:
            remaining = int(headers.get("x-ratelimit-remaining",""))
        except (ValueError,TypeError):
            return
        if remaining <= self.config.rate_limit_reserve_remaining + self.state.settings.concurrency - 1:
            self.pause(60)


def diagnostics(db: Database, now: float | None = None) -> dict:
    """Read-only summary; safe for a separate status invocation."""
    now = time.time() if now is None else now
    if db.get_state("v2_schema_version") != 1:
        return {"initialized": False}
    c = db._conn
    attempts = c.execute("SELECT status, COUNT(*), AVG(latency) FROM v2_attempts WHERE started>? GROUP BY status",
                         (now-300,)).fetchall()
    ages = c.execute("""SELECT feed,COUNT(*),SUM(last_success IS NULL),
        MAX(?-last_success),MAX(max_revisit) FROM v2_tasks
        WHERE status!='inactive' AND company_id IS NULL GROUP BY feed""",(now,)).fetchall()
    return {"initialized": True,
            "requests_last_minute": c.execute("SELECT COUNT(*) FROM v2_attempts WHERE started>?",(now-60,)).fetchone()[0],
            "requests_last_five_minutes": sum(r[1] for r in attempts),
            "api_outcomes_last_five_minutes": {str(r[0]):{"count":r[1],"mean_latency":r[2]} for r in attempts},
            "tasks": {f"{r[0]}:{r[1]}":r[2] for r in c.execute("SELECT lane,status,COUNT(*) FROM v2_tasks GROUP BY lane,status")},
            "company_intents": c.execute("SELECT COUNT(*) FROM v2_company_intents").fetchone()[0],
            "active_workers": db.get_state("v2_active_workers",0),
            "ready_tasks": c.execute("SELECT COUNT(*) FROM v2_tasks WHERE status='ready' AND due<=?",(now,)).fetchone()[0],
            "retrying_tasks": c.execute("SELECT COUNT(*) FROM v2_tasks WHERE status='ready' AND retries>0").fetchone()[0],
            "rate_limited_attempts": c.execute("SELECT COUNT(*) FROM v2_attempts WHERE status='429'").fetchone()[0],
            "access_halted": db.get_state("v2_access_halted",False),
            "delivery_states": {r[0]:r[1] for r in c.execute("SELECT delivery,COUNT(*) FROM internship_eligibility GROUP BY delivery")},
            "cooldown_seconds":max(0,float(db.get_state("v2_cooldown_until",0))-now),
            "coverage": {r[0]:{"pages":r[1],"never_checked":r[2],"max_known_age_seconds":r[3],
                             "max_observed_revisit_seconds":r[4]} for r in ages},
            "last_metrics":db.get_state("v2_last_metrics",{})}
