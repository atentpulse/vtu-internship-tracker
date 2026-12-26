"""Diagnostic absent-from-complete-sweep evidence; never tombstone listings."""

import json
import logging
from typing import Any, Optional

from vtu_tracker.client import ApiPageResult
from vtu_tracker.db import Database
from vtu_tracker.models import utc_now_iso

logger = logging.getLogger("vtu_tracker.freshness")


def record_feed_page(db: Database, feed_key: str, params: Optional[dict[str, Any]],
                     requested_page: int, result: ApiPageResult) -> None:
    """Count coverage only when pagination metadata is explicit and consistent.

    Changing page counts/totals invalidate the incomplete sweep. Records seen on
    any feed/scoped lookup during a sweep are protected from absence evidence.
    Two complete stable-metadata sweeps without a sighting are suspect, not proof
    of removal. No API requests are made here.
    """
    kind = (params or {}).get("internship_type")
    if params and (set(params) != {"internship_type"} or kind not in {"Free", "Stipend"}):
        return
    meta = result.pagination
    raw_meta = result.raw_payload.get("meta", {})
    raw_pagination = raw_meta.get("pagination", {}) if isinstance(raw_meta, dict) else {}
    if not isinstance(raw_pagination, dict):
        raw_pagination = {}
    reported_page = raw_pagination.get("current_page", result.raw_payload.get("current_page"))
    try:
        page_verified = int(reported_page) == requested_page
    except (TypeError, ValueError):
        page_verified = False
    if (meta.total_pages is None or meta.total_pages < 1 or meta.current_page != requested_page
            or not page_verified or not 1 <= requested_page <= meta.total_pages):
        return
    if meta.count is not None and meta.count != len(result.records):
        return
    if meta.per_page is not None and meta.per_page > 0 and meta.total is not None:
        expected_count = min(meta.per_page, max(0, meta.total - (requested_page - 1) * meta.per_page))
        if len(result.records) != expected_count:
            # A short/truncated or internally inconsistent page cannot prove coverage.
            return
    fingerprint = json.dumps([params, meta.total_pages, meta.total, meta.per_page], sort_keys=True)
    stamp = utc_now_iso()
    with db.transaction():
        old = db._conn.execute("SELECT * FROM feed_coverage WHERE feed_key=?", (feed_key,)).fetchone()
        complete = int(old["completed_sweeps"]) if old else 0
        if old and old["fingerprint"] == fingerprint:
            pages = set(json.loads(old["pages_json"]))
            ids = set(json.loads(old["seen_ids_json"]))
            started = old["started_at"]
        else:
            pages, ids, started = set(), set(), stamp
            # Two absences across different pagination layouts are not equivalent evidence.
            if old:
                db._conn.execute("DELETE FROM internship_freshness WHERE feed_key=?", (feed_key,))
        pages.add(requested_page)
        ids.update(int(r["id"]) for r in result.records if "id" in r)
        if len(pages) == meta.total_pages:
            missing = 0
            query = "SELECT id,last_seen_at FROM internships"
            args = ()
            if kind is not None:
                query += " WHERE lower(trim(type))=?"
                args = (kind.lower(),)
            for row in db._conn.execute(query, args).fetchall():
                iid = row["id"]
                if iid in ids or row["last_seen_at"] >= started:
                    db._conn.execute("DELETE FROM internship_freshness WHERE internship_id=? AND feed_key=?", (iid, feed_key))
                    continue
                db._conn.execute("""
                    INSERT INTO internship_freshness VALUES (?, ?, 1, ?)
                    ON CONFLICT(internship_id,feed_key) DO UPDATE SET
                        missed_sweeps=missed_sweeps+1,last_missing_at=excluded.last_missing_at
                """, (iid, feed_key, stamp))
                missing += 1
            complete += 1
            logger.info("Feed %s completed sweep #%d; %d cached listings not observed (not confirmed removed).",
                        feed_key, complete, missing)
            pages, ids, started = set(), set(), stamp
        db._conn.execute("""
            INSERT INTO feed_coverage(feed_key,fingerprint,pages_json,seen_ids_json,started_at,completed_sweeps)
            VALUES (?,?,?,?,?,?) ON CONFLICT(feed_key) DO UPDATE SET fingerprint=excluded.fingerprint,
              pages_json=excluded.pages_json,seen_ids_json=excluded.seen_ids_json,
              started_at=excluded.started_at,completed_sweeps=excluded.completed_sweeps
        """, (feed_key, fingerprint, json.dumps(sorted(pages)), json.dumps(sorted(ids)), started, complete))
