"""Read-only audit, SQLite online backup and offline row comparison.

Standalone stdlib script. Copy to an operator-owned private location, not the
running application checkout. The only writes are a new backup directory,
snapshot and manifest. Never supplies DB credentials or sends network traffic.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time


def open_ro(path):
    c=sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=15)
    c.execute("PRAGMA query_only=ON")
    return c


def table_names(c):
    return [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]


def quoted(name): return '"'+name.replace('"','""')+'"'


def fingerprint(c,table,keys=None):
    h=hashlib.sha256(); n=0
    for row in c.execute(f"SELECT * FROM {quoted(table)} ORDER BY rowid"):
        if keys is not None and row[0] not in keys: continue
        h.update(json.dumps(row,ensure_ascii=True,separators=(",",":")).encode()+b"\n"); n+=1
    return {"rows":n,"sha256":h.hexdigest()}


def integrity(c,full=True):
    result=c.execute("PRAGMA integrity_check" if full else "PRAGMA quick_check").fetchall()
    fk=len(c.execute("PRAGMA foreign_key_check").fetchall())
    if result!=[("ok",)] or fk: raise RuntimeError("SQLite integrity or foreign-key verification failed")
    return {"integrity":"ok","foreign_key_violations":fk}


def latest(c):
    return {name:c.execute(f"SELECT {cols} FROM {table} ORDER BY id DESC LIMIT 1").fetchone()
            for name,cols,table in (("run","id,started_at,finished_at,status,requests_made","monitoring_runs"),
              ("event","id,detected_at","change_events"),("notification","id,sent_at,status","notifications"))}


def audit(path):
    with closing(open_ro(path)) as c:
        c.execute("BEGIN")
        report=integrity(c,full=False)
        report.update({"audit_utc":datetime.now(timezone.utc).isoformat(),"latest":latest(c),
            "counts":{t:c.execute(f"SELECT COUNT(*) FROM {quoted(t)}").fetchone()[0] for t in table_names(c)},
            "recent_runs":c.execute("SELECT id,run_type,status,started_at,finished_at,requests_made FROM monitoring_runs ORDER BY id DESC LIMIT 12").fetchall(),
            "delivery_states":dict(c.execute("SELECT delivery,COUNT(*) FROM internship_eligibility GROUP BY delivery")),
            "notification_states":dict(c.execute("SELECT status,COUNT(*) FROM notifications GROUP BY status")),
            "eligibility_states":c.execute("SELECT eligible,COUNT(*) FROM internship_eligibility GROUP BY eligible").fetchall(),
            "recent_run_statuses":dict(c.execute("SELECT status,COUNT(*) FROM (SELECT status FROM monitoring_runs ORDER BY id DESC LIMIT 100) GROUP BY status")),
            "recent_error_counts":c.execute("""SELECT SUM(CASE WHEN status='rate_limited' OR lower(coalesce(error_message,'')) LIKE '%429%' THEN 1 ELSE 0 END),
                SUM(CASE WHEN status='error' THEN 1 ELSE 0 END),SUM(CASE WHEN lower(coalesce(error_message,'')) LIKE '%network%' OR lower(coalesce(error_message,'')) LIKE '%timeout%' THEN 1 ELSE 0 END)
                FROM (SELECT status,error_message FROM monitoring_runs ORDER BY id DESC LIMIT 100)""").fetchone(),
            "state":{k:json.loads(v) for k,v in c.execute("SELECT key,value_json FROM portal_state")
                      if k in {'baseline_completed','eligibility_periods_initialized','portal_retry_not_before','telegram_retry_not_before','v2_access_halted'}
                      or 'reconcile_cursor' in k or 'last_known_total_pages' in k},
            "sqlite_json_available":bool(c.execute("SELECT json_valid('{}')").fetchone()[0])})
        starts=[datetime.fromisoformat(r[0]) for r in c.execute("SELECT started_at FROM monitoring_runs WHERE run_type IN ('incremental','reconcile') ORDER BY id DESC LIMIT 12")]
        report["recent_start_intervals_seconds"]=[round((a-b).total_seconds(),3) for a,b in zip(starts,starts[1:])]
        c.rollback(); return report


def file_hash(path):
    h=hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda:f.read(1024*1024),b""):h.update(chunk)
    return h.hexdigest()


def backup(source,out):
    source=Path(source).resolve(); out=Path(out).resolve()
    if not source.is_file(): raise FileNotFoundError("Source database missing")
    out.mkdir(mode=0o700,parents=False,exist_ok=False)
    dest=out/"snapshot.db"
    started=datetime.now(timezone.utc).isoformat(); expires=time.monotonic()+120
    def progress(status,remaining,total):
        if time.monotonic()>expires: raise TimeoutError("Online backup exceeded 120 seconds; keep the incomplete copy for diagnosis")
    with closing(open_ro(source)) as s, closing(sqlite3.connect(dest)) as d:
        s.backup(d,pages=128,progress=progress,sleep=.1)
        # Only the private destination changes journal mode, not the source.
        assert d.execute("PRAGMA journal_mode=DELETE").fetchone()[0].lower()=="delete"
        d.commit()
    with closing(open_ro(dest)) as d:
        manifest={"backup_started_utc":started,"backup_verified_utc":datetime.now(timezone.utc).isoformat(),
                  **integrity(d),"latest":latest(d),"tables":{t:fingerprint(d,t) for t in table_names(d)}}
    manifest["snapshot_sha256"]=file_hash(dest)
    (out/"manifest.json").write_text(json.dumps(manifest,indent=2),encoding="utf-8")
    return {k:v for k,v in manifest.items() if k!="tables"}|{"counts":{t:v["rows"] for t,v in manifest["tables"].items()},"snapshot_path":str(dest)}


def verify_backup(out):
    out=Path(out).resolve(); manifest=json.loads((out/"manifest.json").read_text(encoding="utf-8"))
    dest=out/"snapshot.db"
    if file_hash(dest)!=manifest["snapshot_sha256"]: raise RuntimeError("Snapshot checksum mismatch")
    with closing(open_ro(dest)) as d:
        integrity(d)
        if {t:fingerprint(d,t) for t in table_names(d)}!=manifest["tables"] or latest(d)!= {k:tuple(v) if v is not None else None for k,v in manifest["latest"].items()}:
            raise RuntimeError("Snapshot manifest mismatch")
    return {"verified":True,"backup_verified_utc":manifest["backup_verified_utc"],"latest":manifest["latest"],"counts":{t:v["rows"] for t,v in manifest["tables"].items()}}


def compare(out,live,additive=False):
    """Use only after service stopped. Require every legacy row to match."""
    verify_backup(out); out=Path(out).resolve()
    m=json.loads((out/"manifest.json").read_text(encoding="utf-8"))
    with closing(open_ro(out/"snapshot.db")) as s,closing(open_ro(live)) as d:
        integrity(d)
        if not additive and table_names(s)!=table_names(d): raise RuntimeError("Table set changed")
        for t,v in m["tables"].items():
            keys={r[0] for r in s.execute("SELECT key FROM portal_state")} if additive and t=="portal_state" else None
            if fingerprint(d,t,keys)!=v: raise RuntimeError(f"Original rows changed: {t}")
        if additive:
            introduced={r[0] for r in d.execute("SELECT key FROM portal_state")}-{r[0] for r in s.execute("SELECT key FROM portal_state")}
            if introduced!={"v2_schema_version","v21_schema_version"}: raise RuntimeError("Unexpected migration state changes; first V1 cutover only")
            for key in introduced:
                if json.loads(d.execute("SELECT value_json FROM portal_state WHERE key=?",(key,)).fetchone()[0])!=1: raise RuntimeError("Unexpected schema marker")
            if d.execute("SELECT COUNT(*) FROM v2_attempts").fetchone()[0]:raise RuntimeError("Unexpected API attempt ledger")
    return {"original_rows_identical":True,"integrity":"ok","foreign_key_violations":0,"additive":additive}


def main():
    if os.name!="nt":os.umask(0o077)
    p=argparse.ArgumentParser(description=__doc__); sub=p.add_subparsers(dest="command",required=True)
    a=sub.add_parser("audit");a.add_argument("source",type=Path)
    b=sub.add_parser("backup");b.add_argument("source",type=Path);b.add_argument("output",type=Path)
    v=sub.add_parser("verify");v.add_argument("output",type=Path)
    c=sub.add_parser("compare");c.add_argument("output",type=Path);c.add_argument("stopped_db",type=Path);c.add_argument("--additive",action="store_true")
    a=p.parse_args()
    result={"audit":lambda:audit(a.source),"backup":lambda:backup(a.source,a.output),"verify":lambda:verify_backup(a.output),
            "compare":lambda:compare(a.output,a.stopped_db,a.additive)}[a.command]()
    print(json.dumps(result,indent=2))


if __name__=="__main__":main()
