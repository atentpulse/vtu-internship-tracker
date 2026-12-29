"""Opt-in V2.1 scheduler. Reuses V2's request ledger, processor and delivery.

Page mappings are observations, never inferred from company IDs or cursors.
V1 cursor/sweep state only breaks ties during initialization; it is not a
fabricated per-page timestamp or evidence that a company was on a page.
"""
from __future__ import annotations

import hashlib
import json

from vtu_tracker.client import PortalApiClient
from vtu_tracker.db import Database
from vtu_tracker.v2 import Coordinator
from vtu_tracker.v2_state import State, Task, migrate as migrate_v2, diagnostics


# A finite first pass is company-heavy when cached blocked companies exist.
# Every 12 admissions still reserve internship recent/history and special work.
# The second phase completes unchecked internship coverage; the steady state
# reserves three historical slots rather than letting old listings starve.
COLD = ("company", "recent", "company", "company", "background", "company",
        "company", "recent", "company", "company", "special", "company")
COVERAGE = ("company", "recent", "background", "company", "background", "special",
            "company", "background", "recent", "company", "background", "special")
WARM = ("company", "recent", "background", "company", "special", "background",
        "recent", "company", "background", "company", "recent", "special")


def migrate(db: Database) -> None:
    if not db.get_state("baseline_completed", False) or not db.get_state("eligibility_periods_initialized", False):
        raise ValueError("V2.1 requires completed baseline and eligibility migration")
    # V2 migration is additive/idempotent, and all historical state is kept.
    with db.transaction():
        version=db.get_state("v21_schema_version")
        if version not in (None,1):
            raise ValueError("Unsupported V2.1 schema version; operator review required")
        migrate_v2(db)
        db._conn.execute("""CREATE TABLE IF NOT EXISTS v21_company_page_evidence (
            page INTEGER PRIMARY KEY, sequence INTEGER NOT NULL,
            observed REAL NOT NULL, fingerprint TEXT NOT NULL,
            stable_checks INTEGER NOT NULL, total_pages INTEGER NOT NULL)""")
        if version is None:
            db.set_state("v21_schema_version", 1)


def _task(row) -> Task:
    return Task(row["task_key"],row["feed"],row["page"],row["lane"],row["company_id"],
                row["due"],row["retries"],row["last_success"],row["batch_pages"])


class AdaptiveState(State):
    def __init__(self, db, settings):
        super().__init__(db,settings)
        if db.get_state("v21_schema_version") != 1:
            raise ValueError("Run the explicit offline V2.1 migration first")
        self.last_decision = {}

    def initialize_hints(self, feeds, now):
        if self.db.get_state("v21_initialized", False):
            return
        with self.db.transaction():
            for key,feed in feeds.items():
                total=max(1,int(self.db.get_state(feed.total_key,1) or 1))
                cursor_key=("companies_reconcile_cursor" if key=="companies" else
                            "internships_reconcile_cursor"+key.removeprefix("internships"))
                raw=self.db.get_state(cursor_key,1)
                try: cursor=int(raw)
                except (TypeError,ValueError): cursor=1
                cursor=cursor if 1<=cursor<=total else 1
                self.db.set_state("v21_cursor:"+key,cursor)
                # Coverage is only a partial-sweep set, not page->ID or age.
                row=self.c.execute("SELECT fingerprint,pages_json FROM feed_coverage WHERE feed_key=?",(key,)).fetchone()
                covered=[]
                if row and key!="companies":
                    try:
                        fp=json.loads(row[0])
                        if fp[0]==feed.params and fp[1]==total:
                            covered=[p for p in json.loads(row[1]) if type(p) is int and 1<=p<=total]
                    except (ValueError,TypeError,IndexError,KeyError):
                        pass
                self.db.set_state("v21_initial_covered:"+key,sorted(set(covered)))
            total=max(0,int(self.db.get_state("companies_last_known_total_pages",0) or 0))
            self.db.set_state("v21_cold_remaining",2*total)
            self.db.set_state("v21_slot",0)
            self.db.set_state("v21_company_turn",0)
            self.db.set_state("v21_special_turn",0)
            self.db.set_state("v21_initialized",True)

    def cold(self) -> bool:
        # A missing mapped company is not proof of unavailability. Use a bounded
        # first pass over unchecked pages, and only when there is actual risk.
        return bool(self.db.get_state("v21_cold_remaining",0)>0 and
            self.c.execute("""SELECT 1 FROM v2_tasks WHERE feed='companies'
                AND status!='inactive' AND last_success IS NULL LIMIT 1""").fetchone() and
            self.c.execute("""SELECT 1 FROM companies WHERE is_under_scrutiny=1 OR
                (status IS NOT NULL AND LOWER(TRIM(status))!='published') OR
                CASE WHEN json_valid(raw_json) THEN json_extract(raw_json,'$.is_application_enabled')=0 ELSE 0 END
                LIMIT 1""").fetchone())

    def _coverage(self, rows):
        # Never-checked work first. For old V1 sweep evidence, visit its
        # uncovered pages first if otherwise tied; never skip covered pages.
        hints={}
        def order(r):
            feed=r["feed"]
            if feed not in hints:
                hints[feed]=(int(self.db.get_state("v21_cursor:"+feed,1)),
                    set(self.db.get_state("v21_initial_covered:"+feed,[])))
            cursor,covered=hints[feed]
            last=r["last_success"]
            return (last is not None, last if last is not None else 0,
                    r["page"] in covered if last is None else False,
                    r["page"]<cursor,r["page"],feed,r["due"])
        return min(rows,key=order) if rows else None

    def _company(self, rows, now, cold):
        if not rows: return None,"none"
        turn=int(self.db.get_state("v21_company_turn",0))
        # The topology probe cannot be starved by a cold sweep; during cold
        # start page one may wait up to its 300s target plus admission delay.
        first=next((r for r in rows if r["page"]==1 and
                    (r["last_success"] is None or now-r["last_success"]>=300)),None)
        if first: return first,"topology"
        # At most one of eight cold company slots, or alternating warm slots,
        # can chase known blocked-page hints. All others enforce page aging.
        if turn%(8 if cold else 2)==(7 if cold else 1):
            hints={r["page"]:r for r in self.c.execute("""SELECT e.page,e.stable_checks,
                e.observed,COUNT(*) AS blocked FROM v21_company_page_evidence e
                JOIN v2_company_pages p ON p.page=e.page AND p.sequence=e.sequence
                JOIN companies c ON c.id=p.company_id
                WHERE c.is_under_scrutiny=1 OR (c.status IS NOT NULL AND LOWER(TRIM(c.status))!='published')
                    OR CASE WHEN json_valid(c.raw_json) THEN json_extract(c.raw_json,'$.is_application_enabled')=0 ELSE 0 END
                GROUP BY e.page,e.stable_checks,e.observed""")}
            candidates=[]
            for r in rows:
                h=hints.get(r["page"])
                if h is not None:
                    interval=300+300*min(2,h["stable_checks"])
                    if now-h["observed"]>=interval:
                        candidates.append((-(now-h["observed"])/interval,-h["blocked"],r["page"],r))
            if candidates:
                return min(candidates,key=lambda x:x[:3])[3],"observed-blocked"
        return self._coverage(rows),"cold-coverage" if cold else "company-age"

    def select(self, now):
        # All queues are the original bounded SQLite tasks. Only admission
        # ordering changes; the global rate controller remains authoritative.
        cold=self.cold()
        unchecked=self.c.execute("SELECT 1 FROM v2_tasks WHERE feed!='companies' AND company_id IS NULL AND status!='inactive' AND last_success IS NULL LIMIT 1").fetchone()
        ring=COLD if cold else COVERAGE if unchecked else WARM
        slot=int(self.db.get_state("v21_slot",0))%len(ring)
        rows=self.c.execute("SELECT * FROM v2_tasks WHERE status='ready' AND due<=?",(now,)).fetchall()
        ordinary=[r for r in rows if r["retries"]==0 and r["company_id"] is None]
        companies=[r for r in ordinary if r["feed"]=="companies"]
        recent=[r for r in ordinary if r["feed"]!="companies" and r["lane"]=="recent"]
        background=[r for r in ordinary if r["feed"]!="companies" and r["lane"]!="recent"]
        retry=[r for r in rows if r["retries"]>0]
        scoped=[r for r in rows if r["company_id"] is not None and r["retries"]==0]
        preferred=[ring[(slot+i)%len(ring)] for i in range(len(ring))]
        selected=reason=category=None
        for category in dict.fromkeys(preferred):
            if category=="company":
                selected,reason=self._company(companies,now,cold)
            elif category=="recent":
                # Oldest observed page first; initial recent pages interleave
                # feeds by page rather than an arbitrary company identifier.
                selected=min(recent,key=lambda r:(r["last_success"] is not None,
                    r["last_success"] or 0,r["page"],r["feed"])) if recent else None
                reason="recent-age"
            elif category=="background":
                selected=self._coverage(background)
                reason="internship-age"
            else:
                turn=int(self.db.get_state("v21_special_turn",0))
                choices=(retry or scoped) if turn%2==0 else (scoped or retry)
                selected=min(choices,key=lambda r:(r["due"],r["created"],r["task_key"])) if choices else None
                reason="retry" if selected is not None and selected["retries"] else "scoped"
            if selected is not None: break
        if selected is None: return None
        # Advance just one slot, even if the reserved category was empty.
        # Thus no continuously ready class loses its reserved opportunities.
        self.last_decision={"cold":cold,"slot":slot,"reserved":ring[slot],"selected":category,
                            "reason":reason,"task":selected["task_key"]}
        return _task(selected)

    def claim(self, task, now):
        # Atomically persist admission and rotation. A crash between select
        # and claim cannot consume a reserved scheduling opportunity.
        with self.db.transaction():
            seq=super().claim(task,now)
            d=self.last_decision
            self.last_decision={}
            if d.get("task")==task.key:
                self.db.set_state("v21_slot",(d["slot"]+1)%len(COLD))
                if d["selected"]=="company":
                    self.db.set_state("v21_company_turn",int(self.db.get_state("v21_company_turn",0))+1)
                    if d["cold"]:
                        self.db.set_state("v21_cold_remaining",max(0,int(self.db.get_state("v21_cold_remaining",0))-1))
                if d["selected"]=="special":
                    self.db.set_state("v21_special_turn",int(self.db.get_state("v21_special_turn",0))+1)
                self.db.set_state("v21_last_decision",d)
            return seq


class AdaptiveCoordinator(Coordinator):
    """V2.1 retains V2 processing, network safety and external notification semantics."""
    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        self.state=AdaptiveState(self.db,self.settings)
        self.rate.state=self.state

    def initialize(self):
        super().initialize()
        self.state.initialize_hints(self.feeds,self.rate.now())

    def _priority_company_pages(self):
        # V2 priority lane is replaced by evidence-aware company reserved slots.
        # The parent may have inserted initial hints, but never promote blindly.
        pass

    def _process(self,task,seq,page,summary,now):
        if task.feed!="companies":
            feed=self.feeds.get(task.feed) if task.company_id is None else None
            old_total=self.db.get_state(feed.total_key) if feed else None
            super()._process(task,seq,page,summary,now)
            if feed and task.page==1 and self.db.get_state(feed.total_key)!=old_total:
                self.db.set_state("v21_initial_covered:"+feed.key,[])
                if int(self.db.get_state("v21_cursor:"+feed.key,1))>int(self.db.get_state(feed.total_key,1)):
                    self.db.set_state("v21_cursor:"+feed.key,1)
            return
        previous_total=int(self.db.get_state("companies_last_known_total_pages",1) or 1)
        rawmeta=page.raw_payload.get("meta",{})
        pagination=rawmeta.get("pagination",{}) if isinstance(rawmeta,dict) else {}
        explicit=pagination.get("current_page") if isinstance(pagination,dict) else None
        if explicit is None: explicit=page.raw_payload.get("current_page")
        try: explicit=int(explicit)
        except (ValueError,TypeError): explicit=None
        recs=PortalApiClient.parse_companies(page.records)
        ids={r.id for r in recs}
        meta=page.pagination
        verified=(explicit==task.page and meta.total_pages is not None and
                  1<=task.page<=meta.total_pages and len(ids)==len(recs) and
                  (meta.count is None or meta.count==len(recs)))
        if meta.per_page and meta.total is not None:
            verified=verified and len(recs)==min(meta.per_page,max(0,meta.total-(task.page-1)*meta.per_page))
        topology_seq=int(self.db.get_state("v21_topology_sequence",0))
        # V2 always processes legitimate observations. Hints are a separate,
        # conservative layer and are not used to infer listing availability.
        super()._process(task,seq,page,summary,now)
        current_total=int(self.db.get_state("companies_last_known_total_pages",1) or 1)
        if task.page==1 and current_total!=previous_total:
            self.db.set_state("v21_topology_sequence",seq)
            self.db._conn.execute("DELETE FROM v21_company_page_evidence")
            if int(self.db.get_state("v21_cursor:companies",1))>current_total:
                self.db.set_state("v21_cursor:companies",1)
            topology_seq=seq
        if not verified or seq<topology_seq or meta.total_pages!=current_total:
            # A contradictory or old topology cannot establish a current hint.
            self.db._conn.execute("DELETE FROM v2_company_pages WHERE page=? AND sequence=?",(task.page,seq))
            self.db._conn.execute("DELETE FROM v21_company_page_evidence WHERE page=? AND sequence<=?",(task.page,seq))
            # Out-of-range responses are not absence evidence; page 1 will
            # register current topology on its next scheduled check.
            return
        # Any previous map on this page absent from a verified page is stale.
        # Remove only the hint, never the company or internship records.
        self.db._conn.execute("DELETE FROM v2_company_pages WHERE page=? AND sequence<?",(task.page,seq))
        from vtu_tracker.monitor import _company_signals
        signals=sorted((r.id,_company_signals(r),r.internships_count) for r in recs)
        fingerprint=hashlib.sha256(json.dumps(signals,sort_keys=True,default=str).encode()).hexdigest()
        old=self.db._conn.execute("SELECT fingerprint,stable_checks FROM v21_company_page_evidence WHERE page=?",(task.page,)).fetchone()
        stable=min(2,old[1]+1) if old and old[0]==fingerprint else 0
        self.db._conn.execute("""INSERT INTO v21_company_page_evidence VALUES(?,?,?,?,?,?)
            ON CONFLICT(page) DO UPDATE SET sequence=excluded.sequence,observed=excluded.observed,
            fingerprint=excluded.fingerprint,stable_checks=excluded.stable_checks,total_pages=excluded.total_pages
            WHERE excluded.sequence>v21_company_page_evidence.sequence""",
            (task.page,seq,now,fingerprint,stable,current_total))


def status(db,now=None):
    result=diagnostics(db,now)
    result["v21_initialized"]=db.get_state("v21_schema_version")==1
    if result["v21_initialized"]:
        result["scheduler_initialized"]=db.get_state("v21_initialized",False)
        result["cold_remaining"]=db.get_state("v21_cold_remaining",0)
        result["verified_company_pages"]=db._conn.execute("SELECT COUNT(*) FROM v21_company_page_evidence").fetchone()[0]
        result["last_decision"]=db.get_state("v21_last_decision",{})
    return result
