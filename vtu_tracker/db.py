"""SQLite persistence layer for VTU Internship Tracker."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Optional

from vtu_tracker.models import ChangeEvent, CompanyRecord, InternshipRecord, utc_now_iso


SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS companies (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    slug TEXT,
    internships_count INTEGER,
    is_under_scrutiny INTEGER,
    status TEXT,
    domain TEXT,
    city TEXT,
    state TEXT,
    raw_json TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS internships (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    company_name TEXT NOT NULL,
    company_id INTEGER,
    city TEXT,
    deadline TEXT,
    description TEXT,
    duration TEXT,
    fee TEXT,
    internship_applied INTEGER,
    internship_saved INTEGER,
    is_job_offer INTEGER,
    job_offer_package TEXT,
    slug TEXT,
    stipend TEXT,
    total_positions INTEGER,
    type TEXT,
    work_mode TEXT,
    raw_json TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS monitoring_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_type TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,
    requests_made INTEGER NOT NULL DEFAULT 0,
    pages_fetched INTEGER NOT NULL DEFAULT 0,
    new_internships INTEGER NOT NULL DEFAULT 0,
    updated_internships INTEGER NOT NULL DEFAULT 0,
    new_companies INTEGER NOT NULL DEFAULT 0,
    updated_companies INTEGER NOT NULL DEFAULT 0,
    notifications_sent INTEGER NOT NULL DEFAULT 0,
    error_message TEXT
);

CREATE TABLE IF NOT EXISTS change_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER,
    entity_type TEXT NOT NULL,
    entity_id INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    summary TEXT NOT NULL,
    field_name TEXT,
    old_value TEXT,
    new_value TEXT,
    dedupe_key TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    detected_at TEXT NOT NULL,
    is_baseline INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (run_id) REFERENCES monitoring_runs(id)
);

CREATE INDEX IF NOT EXISTS idx_change_events_dedupe ON change_events(dedupe_key);
CREATE INDEX IF NOT EXISTS idx_change_events_detected ON change_events(detected_at);

CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedupe_key TEXT NOT NULL UNIQUE,
    event_id INTEGER,
    channel TEXT NOT NULL,
    status TEXT NOT NULL,
    message_text TEXT NOT NULL,
    error_message TEXT,
    sent_at TEXT NOT NULL,
    FOREIGN KEY (event_id) REFERENCES change_events(id)
);

CREATE TABLE IF NOT EXISTS portal_state (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS internship_eligibility (
    internship_id INTEGER PRIMARY KEY,
    period INTEGER NOT NULL,
    eligible INTEGER NOT NULL,
    reason TEXT,
    delivery TEXT NOT NULL,
    event_id INTEGER REFERENCES change_events(id),
    company_group_id INTEGER,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_eligibility_delivery ON internship_eligibility(delivery);

CREATE TABLE IF NOT EXISTS cycle_timing (
    run_id INTEGER PRIMARY KEY REFERENCES monitoring_runs(id),
    expected_start_at TEXT NOT NULL,
    actual_start_at TEXT NOT NULL,
    drift_seconds REAL NOT NULL,
    wall_clock_drift_seconds REAL NOT NULL,
    execution_seconds REAL
);

CREATE TABLE IF NOT EXISTS feed_coverage (
    feed_key TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL,
    pages_json TEXT NOT NULL,
    seen_ids_json TEXT NOT NULL,
    started_at TEXT NOT NULL,
    completed_sweeps INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS internship_freshness (
    internship_id INTEGER NOT NULL,
    feed_key TEXT NOT NULL,
    missed_sweeps INTEGER NOT NULL DEFAULT 0,
    last_missing_at TEXT,
    PRIMARY KEY(internship_id, feed_key)
);
"""


def _bool_to_int(value: Optional[bool]) -> Optional[int]:
    if value is None:
        return None
    return 1 if value else 0


def _int_to_bool(value: Optional[int]) -> Optional[bool]:
    if value is None:
        return None
    return bool(value)


class Database:
    """Thread-safe / single-process SQLite store for VTU monitoring state."""

    def __init__(self, db_path: Path | str, *, readonly: bool = False) -> None:
        self.db_path = Path(db_path)
        if readonly:
            self._conn = sqlite3.connect(self.db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=30.0)
            self._conn.execute("PRAGMA query_only=ON")
        else:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        self._transaction_depth = 0
        if not readonly:
            self.init_schema()

    def init_schema(self) -> None:
        self._conn.executescript(SCHEMA_SQL)
        self._conn.commit()

    @contextmanager
    def transaction(self):
        """Group snapshot, event and eligibility changes; never hold across HTTP."""
        outer = self._transaction_depth == 0
        if outer:
            self._conn.execute("BEGIN IMMEDIATE")
        self._transaction_depth += 1
        try:
            yield
            if outer:
                self._conn.commit()
        except BaseException:
            if outer:
                self._conn.rollback()
            raise
        finally:
            self._transaction_depth -= 1

    def _commit(self) -> None:
        if self._transaction_depth == 0:
            self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "Database":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    # --- Portal State ---

    def get_state(self, key: str, default: Any = None) -> Any:
        row = self._conn.execute(
            "SELECT value_json FROM portal_state WHERE key = ?",
            (key,),
        ).fetchone()
        if row is None:
            return default
        return json.loads(row["value_json"])

    def set_state(self, key: str, value: Any) -> None:
        now = utc_now_iso()
        self._conn.execute(
            """
            INSERT INTO portal_state (key, value_json, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value_json = excluded.value_json,
                updated_at = excluded.updated_at
            """,
            (key, json.dumps(value), now),
        )
        self._commit()

    # --- Monitoring Runs ---

    def start_run(self, run_type: str) -> int:
        now = utc_now_iso()
        cursor = self._conn.execute(
            """
            INSERT INTO monitoring_runs (run_type, started_at, status)
            VALUES (?, ?, 'running')
            """,
            (run_type, now),
        )
        self._commit()
        return int(cursor.lastrowid)

    def finish_run(
        self,
        run_id: int,
        *,
        status: str,
        requests_made: int = 0,
        pages_fetched: int = 0,
        new_internships: int = 0,
        updated_internships: int = 0,
        new_companies: int = 0,
        updated_companies: int = 0,
        notifications_sent: int = 0,
        error_message: Optional[str] = None,
    ) -> None:
        now = utc_now_iso()
        self._conn.execute(
            """
            UPDATE monitoring_runs
            SET finished_at = ?,
                status = ?,
                requests_made = ?,
                pages_fetched = ?,
                new_internships = ?,
                updated_internships = ?,
                new_companies = ?,
                updated_companies = ?,
                notifications_sent = ?,
                error_message = ?
            WHERE id = ?
            """,
            (
                now,
                status,
                requests_made,
                pages_fetched,
                new_internships,
                updated_internships,
                new_companies,
                updated_companies,
                notifications_sent,
                error_message,
                run_id,
            ),
        )
        self._commit()

    def get_last_run(self) -> Optional[dict[str, Any]]:
        row = self._conn.execute(
            "SELECT * FROM monitoring_runs ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return dict(row) if row else None

    def count_completed_runs(self, run_types: tuple[str, ...] = ("incremental", "reconcile")) -> int:
        placeholders = ",".join("?" for _ in run_types)
        row = self._conn.execute(
            f"""
            SELECT COUNT(*) AS cnt
            FROM monitoring_runs
            WHERE status = 'completed' AND run_type IN ({placeholders})
            """,
            run_types,
        ).fetchone()
        return int(row["cnt"]) if row else 0

    # --- Internships ---

    def get_internship(self, internship_id: int) -> Optional[InternshipRecord]:
        row = self._conn.execute(
            "SELECT * FROM internships WHERE id = ?",
            (internship_id,),
        ).fetchone()
        return self._row_to_internship(row) if row else None

    def upsert_internship(self, record: InternshipRecord, seen_at: Optional[str] = None) -> None:
        now = seen_at or utc_now_iso()
        raw_json = json.dumps(record.raw_data, sort_keys=True, ensure_ascii=False)
        self._conn.execute(
            """
            INSERT INTO internships (
                id, title, company_name, company_id, city, deadline, description,
                duration, fee, internship_applied, internship_saved, is_job_offer,
                job_offer_package, slug, stipend, total_positions, type, work_mode,
                raw_json, first_seen_at, last_seen_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                title = excluded.title,
                company_name = excluded.company_name,
                company_id = excluded.company_id,
                city = excluded.city,
                deadline = excluded.deadline,
                description = excluded.description,
                duration = excluded.duration,
                fee = excluded.fee,
                internship_applied = excluded.internship_applied,
                internship_saved = excluded.internship_saved,
                is_job_offer = excluded.is_job_offer,
                job_offer_package = excluded.job_offer_package,
                slug = excluded.slug,
                stipend = excluded.stipend,
                total_positions = excluded.total_positions,
                type = excluded.type,
                work_mode = excluded.work_mode,
                raw_json = excluded.raw_json,
                last_seen_at = excluded.last_seen_at,
                updated_at = excluded.updated_at
            """,
            (
                record.id,
                record.title,
                record.company_name,
                record.company_id,
                record.city,
                record.deadline,
                record.description,
                record.duration,
                record.fee,
                _bool_to_int(record.internship_applied),
                _bool_to_int(record.internship_saved),
                _bool_to_int(record.is_job_offer),
                record.job_offer_package,
                record.slug,
                record.stipend,
                record.total_positions,
                record.type,
                record.work_mode,
                raw_json,
                now,
                now,
                now,
            ),
        )
        self._commit()

    def count_internships(self) -> int:
        row = self._conn.execute("SELECT COUNT(*) AS cnt FROM internships").fetchone()
        return int(row["cnt"]) if row else 0

    def list_internships(self) -> list[InternshipRecord]:
        return [self._row_to_internship(row) for row in self._conn.execute("SELECT * FROM internships")]

    def clear_freshness(self, internship_id: int) -> None:
        self._conn.execute("DELETE FROM internship_freshness WHERE internship_id=?", (internship_id,))
        self._commit()

    def is_suspect_stale(self, internship_id: int) -> bool:
        return self._conn.execute("SELECT 1 FROM internship_freshness WHERE internship_id=? AND missed_sweeps>=2",
                                  (internship_id,)).fetchone() is not None

    def eligibility_state(self, internship_id: int) -> Optional[dict[str, Any]]:
        row = self._conn.execute(
            "SELECT * FROM internship_eligibility WHERE internship_id=?", (internship_id,)
        ).fetchone()
        return dict(row) if row else None

    def store_eligibility(self, internship_id: int, *, period: int, eligible: bool,
                          reason: Optional[str], delivery: str, event_id: Optional[int] = None,
                          company_group_id: Optional[int] = None) -> None:
        self._conn.execute("""
            INSERT INTO internship_eligibility
                (internship_id, period, eligible, reason, delivery, event_id, company_group_id, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(internship_id) DO UPDATE SET period=excluded.period, eligible=excluded.eligible,
                reason=excluded.reason, delivery=excluded.delivery, event_id=excluded.event_id,
                company_group_id=excluded.company_group_id, updated_at=excluded.updated_at
        """, (internship_id, period, int(eligible), reason, delivery, event_id, company_group_id, utc_now_iso()))
        self._commit()

    def pending_eligibilities(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self._conn.execute("""
            SELECT * FROM internship_eligibility WHERE eligible=1 AND delivery='pending'
            ORDER BY internship_id
        """)]

    def set_delivery(self, internship_id: int, period: int, delivery: str, *, expected: str) -> bool:
        cursor = self._conn.execute("""
            UPDATE internship_eligibility SET delivery=?, updated_at=?
            WHERE internship_id=? AND period=? AND eligible=1 AND delivery=?
        """, (delivery, utc_now_iso(), internship_id, period, expected))
        self._commit()
        return cursor.rowcount == 1

    def recover_interrupted_deliveries(self) -> int:
        # A crash during HTTP can leave an acknowledged message without a stored receipt.
        # Do not automatically resend an ambiguous transmission.
        cursor = self._conn.execute("""
            UPDATE internship_eligibility SET delivery='uncertain', updated_at=? WHERE delivery='sending'
        """, (utc_now_iso(),))
        self._commit()
        return cursor.rowcount

    def get_change_event(self, event_id: int) -> Optional[dict[str, Any]]:
        row = self._conn.execute("SELECT * FROM change_events WHERE id=?", (event_id,)).fetchone()
        return dict(row) if row else None

    def record_cycle_timing(self, run_id: int, expected: str, actual: str, drift: float, wall_drift: float) -> None:
        self._conn.execute("INSERT INTO cycle_timing VALUES (?, ?, ?, ?, ?, NULL)",
                           (run_id, expected, actual, drift, wall_drift))
        self._commit()

    def finish_cycle_timing(self, run_id: int, duration: float) -> None:
        self._conn.execute("UPDATE cycle_timing SET execution_seconds=? WHERE run_id=?", (duration, run_id))
        self._commit()

    def _row_to_internship(self, row: sqlite3.Row) -> InternshipRecord:
        return InternshipRecord(
            id=int(row["id"]),
            title=row["title"],
            company_name=row["company_name"],
            company_id=row["company_id"],
            city=row["city"],
            deadline=row["deadline"],
            description=row["description"],
            duration=row["duration"],
            fee=row["fee"],
            internship_applied=_int_to_bool(row["internship_applied"]),
            internship_saved=_int_to_bool(row["internship_saved"]),
            is_job_offer=_int_to_bool(row["is_job_offer"]),
            job_offer_package=row["job_offer_package"],
            slug=row["slug"],
            stipend=row["stipend"],
            total_positions=row["total_positions"],
            type=row["type"],
            work_mode=row["work_mode"],
            raw_data=json.loads(row["raw_json"]),
        )

    # --- Companies ---

    def get_company(self, company_id: int) -> Optional[CompanyRecord]:
        row = self._conn.execute(
            "SELECT * FROM companies WHERE id = ?",
            (company_id,),
        ).fetchone()
        return self._row_to_company(row) if row else None

    def get_company_for_internship(self, record: InternshipRecord) -> Optional[CompanyRecord]:
        """Resolve verified CompanyRecord for an internship via company_id, unique slug, or unique name."""
        if record.company_id is not None:
            found = self.get_company(record.company_id)
            if found is not None:
                return found

        comp_slug: Optional[str] = None
        if record.raw_data and isinstance(record.raw_data.get("company"), dict):
            raw_slug = record.raw_data["company"].get("slug")
            if isinstance(raw_slug, str) and raw_slug.strip():
                comp_slug = raw_slug.strip().lower()

        if comp_slug:
            rows = self._conn.execute(
                "SELECT * FROM companies WHERE LOWER(TRIM(slug)) = ?",
                (comp_slug,),
            ).fetchall()
            if len(rows) == 1:
                return self._row_to_company(rows[0])

        if record.company_name and record.company_name != "Unknown Company":
            norm_name = " ".join(record.company_name.strip().lower().split())
            rows = self._conn.execute(
                "SELECT * FROM companies WHERE LOWER(TRIM(name)) = ?",
                (norm_name,),
            ).fetchall()
            if len(rows) == 1:
                return self._row_to_company(rows[0])

        return None

    def get_internships_for_company(self, company: CompanyRecord) -> list[InternshipRecord]:
        """Return all stored internships whose relationship to `company` can be verified."""
        # Only deserialize potentially linked rows. Explicit links to a different
        # verified company cannot match (same precedence as the original loop).
        rows = self._conn.execute("""
            SELECT * FROM internships WHERE company_id=?
            UNION ALL
            SELECT i.* FROM internships i WHERE i.company_id IS NULL OR
                (i.company_id!=? AND NOT EXISTS
                    (SELECT 1 FROM companies c WHERE c.id=i.company_id))
        """, (company.id, company.id)).fetchall()
        matched: list[InternshipRecord] = []
        target_slug = company.slug.strip().lower() if company.slug and company.slug.strip() else None
        target_name = " ".join(company.name.strip().lower().split()) if company.name else None

        # Only allow name fallback when unique in companies table
        allow_name_match = False
        if target_name:
            name_cnt_row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM companies WHERE LOWER(TRIM(name)) = ?",
                (target_name,),
            ).fetchone()
            allow_name_match = bool(name_cnt_row and int(name_cnt_row["cnt"]) == 1)

        allow_slug_match = False
        if target_slug:
            slug_cnt_row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM companies WHERE LOWER(TRIM(slug)) = ?",
                (target_slug,),
            ).fetchone()
            allow_slug_match = bool(slug_cnt_row and int(slug_cnt_row["cnt"]) == 1)

        for row in rows:
            rec = self._row_to_internship(row)
            if rec.company_id is not None and rec.company_id == company.id:
                matched.append(rec)
                continue
            if rec.company_id is not None and self.get_company(rec.company_id) is not None:
                # A verified explicit link to a different company wins over a
                # potentially stale embedded slug or name.
                continue
            if allow_slug_match and rec.raw_data and isinstance(rec.raw_data.get("company"), dict):
                raw_slug = rec.raw_data["company"].get("slug")
                if isinstance(raw_slug, str) and raw_slug.strip().lower() == target_slug:
                    matched.append(rec)
                    continue
            if allow_name_match and rec.company_name:
                if " ".join(rec.company_name.strip().lower().split()) == target_name:
                    matched.append(rec)

        return matched

    def upsert_company(self, record: CompanyRecord, seen_at: Optional[str] = None) -> None:
        now = seen_at or utc_now_iso()
        raw_json = json.dumps(record.raw_data, sort_keys=True, ensure_ascii=False)
        self._conn.execute(
            """
            INSERT INTO companies (
                id, name, slug, internships_count, is_under_scrutiny,
                status, domain, city, state, raw_json,
                first_seen_at, last_seen_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                name = excluded.name,
                slug = excluded.slug,
                internships_count = excluded.internships_count,
                is_under_scrutiny = excluded.is_under_scrutiny,
                status = excluded.status,
                domain = excluded.domain,
                city = excluded.city,
                state = excluded.state,
                raw_json = excluded.raw_json,
                last_seen_at = excluded.last_seen_at,
                updated_at = excluded.updated_at
            """,
            (
                record.id,
                record.name,
                record.slug,
                record.internships_count,
                _bool_to_int(record.is_under_scrutiny),
                record.status,
                record.domain,
                record.city,
                record.state,
                raw_json,
                now,
                now,
                now,
            ),
        )
        self._commit()

    def count_companies(self) -> int:
        row = self._conn.execute("SELECT COUNT(*) AS cnt FROM companies").fetchone()
        return int(row["cnt"]) if row else 0

    def _row_to_company(self, row: sqlite3.Row) -> CompanyRecord:
        return CompanyRecord(
            id=int(row["id"]),
            name=row["name"],
            slug=row["slug"],
            internships_count=row["internships_count"],
            is_under_scrutiny=_int_to_bool(row["is_under_scrutiny"]),
            status=row["status"],
            domain=row["domain"],
            city=row["city"],
            state=row["state"],
            raw_data=json.loads(row["raw_json"]),
        )

    # --- Change Events & Notifications ---

    def record_change_event(self, run_id: int, event: ChangeEvent) -> int:
        payload = {
            "summary": event.summary,
            "normalized_type": event.normalized_type,
            "fee_unverified": event.fee_unverified,
            "entity_type": event.entity_type,
            "entity_id": event.entity_id,
        }
        cursor = self._conn.execute(
            """
            INSERT INTO change_events (
                run_id, entity_type, entity_id, event_type, summary,
                field_name, old_value, new_value, dedupe_key, payload_json,
                detected_at, is_baseline
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                event.entity_type,
                event.entity_id,
                event.event_type,
                event.summary,
                event.field_name,
                event.old_value,
                event.new_value,
                event.dedupe_key,
                json.dumps(payload, ensure_ascii=False),
                event.detected_at,
                1 if event.is_baseline else 0,
            ),
        )
        self._commit()
        return int(cursor.lastrowid)

    def has_notification_been_sent(self, dedupe_key: str) -> bool:
        row = self._conn.execute(
            """
            SELECT 1 FROM notifications
            WHERE dedupe_key = ? AND status = 'sent'
            LIMIT 1
            """,
            (dedupe_key,),
        ).fetchone()
        return row is not None

    def record_notification(
        self,
        *,
        dedupe_key: str,
        event_id: Optional[int],
        channel: str,
        status: str,
        message_text: str,
        error_message: Optional[str] = None,
    ) -> None:
        now = utc_now_iso()
        self._conn.execute(
            """
            INSERT INTO notifications (
                dedupe_key, event_id, channel, status, message_text, error_message, sent_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(dedupe_key) DO UPDATE SET
                event_id = excluded.event_id,
                status = excluded.status,
                message_text = excluded.message_text,
                error_message = excluded.error_message,
                sent_at = excluded.sent_at
            """,
            (dedupe_key, event_id, channel, status, message_text, error_message, now),
        )
        self._commit()

    def count_notifications(self, status: Optional[str] = None) -> int:
        if status is None:
            row = self._conn.execute("SELECT COUNT(*) AS cnt FROM notifications").fetchone()
        else:
            row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM notifications WHERE status = ?",
                (status,),
            ).fetchone()
        return int(row["cnt"]) if row else 0

    def get_status_breakdown(self) -> dict[str, Any]:
        """
        Compute company scrutiny, publication status, and Free/Stipend internship counts
        purely from local SQLite tables without making API requests.
        """
        company_rows = self._conn.execute(
            "SELECT id, name, slug, is_under_scrutiny, status, raw_json FROM companies"
        ).fetchall()

        companies_under_scrutiny = 0
        companies_not_under_scrutiny = 0
        companies_unknown_scrutiny = 0
        status_counts: dict[str, int] = {}

        by_id: dict[int, Optional[bool]] = {}
        slug_matches: dict[str, list[Optional[bool]]] = {}
        name_matches: dict[str, list[Optional[bool]]] = {}

        for row in company_rows:
            cid = int(row["id"])
            scrutiny = _int_to_bool(row["is_under_scrutiny"])
            by_id[cid] = scrutiny

            if scrutiny is True:
                companies_under_scrutiny += 1
            elif scrutiny is False:
                companies_not_under_scrutiny += 1
            else:
                companies_unknown_scrutiny += 1

            status_label = row["status"]
            try:
                raw_comp = json.loads(row["raw_json"]) if row["raw_json"] else {}
                raw_status = raw_comp.get("status") if isinstance(raw_comp, dict) else None
                if isinstance(raw_status, dict):
                    extracted = raw_status.get("label") or raw_status.get("name") or raw_status.get("value")
                    if extracted is not None and str(extracted).strip():
                        status_label = str(extracted).strip()
            except (ValueError, TypeError):
                pass
            norm_status = str(status_label).strip() if status_label and str(status_label).strip() else "Unknown"
            status_counts[norm_status] = status_counts.get(norm_status, 0) + 1

            slug = row["slug"]
            if isinstance(slug, str) and slug.strip():
                slug_matches.setdefault(slug.strip().lower(), []).append(scrutiny)

            name = row["name"]
            if isinstance(name, str) and name.strip():
                name_matches.setdefault(" ".join(name.strip().lower().split()), []).append(scrutiny)

        unique_by_slug = {
            k: vals[0] for k, vals in slug_matches.items() if len(vals) == 1
        }
        unique_by_name = {
            k: vals[0] for k, vals in name_matches.items() if len(vals) == 1
        }

        sorted_status_counts = dict(
            sorted(status_counts.items(), key=lambda kv: (-kv[1], kv[0].lower()))
        )

        internship_rows = self._conn.execute(
            "SELECT company_id, company_name, type, raw_json FROM internships"
        ).fetchall()

        total_free = 0
        total_stipend = 0
        by_scrutiny: dict[str, dict[str, int]] = {
            "under_scrutiny": {"free": 0, "stipend": 0},
            "not_under_scrutiny": {"free": 0, "stipend": 0},
            "unknown_scrutiny": {"free": 0, "stipend": 0},
            "unverified_company": {"free": 0, "stipend": 0},
        }

        for row in internship_rows:
            raw_type = row["type"]
            norm_type = " ".join(str(raw_type).strip().lower().split()) if raw_type else ""
            if norm_type == "free":
                type_key = "free"
                total_free += 1
            elif norm_type == "stipend":
                type_key = "stipend"
                total_stipend += 1
            else:
                continue

            verified = False
            matched_scrutiny: Optional[bool] = None

            cid = row["company_id"]
            if cid is not None and int(cid) in by_id:
                verified = True
                matched_scrutiny = by_id[int(cid)]
            else:
                comp_slug: Optional[str] = None
                try:
                    raw_int = json.loads(row["raw_json"]) if row["raw_json"] else {}
                    raw_comp_obj = raw_int.get("company") if isinstance(raw_int, dict) else None
                    if isinstance(raw_comp_obj, dict) and isinstance(raw_comp_obj.get("slug"), str):
                        comp_slug = raw_comp_obj["slug"].strip().lower() or None
                except (ValueError, TypeError):
                    pass

                if comp_slug and comp_slug in unique_by_slug:
                    verified = True
                    matched_scrutiny = unique_by_slug[comp_slug]
                elif isinstance(row["company_name"], str) and row["company_name"].strip():
                    cname = " ".join(row["company_name"].strip().lower().split())
                    if cname in unique_by_name:
                        verified = True
                        matched_scrutiny = unique_by_name[cname]

            if not verified:
                bucket = "unverified_company"
            elif matched_scrutiny is True:
                bucket = "under_scrutiny"
            elif matched_scrutiny is False:
                bucket = "not_under_scrutiny"
            else:
                bucket = "unknown_scrutiny"

            by_scrutiny[bucket][type_key] += 1

        return {
            "total_companies": len(company_rows),
            "companies_under_scrutiny": companies_under_scrutiny,
            "companies_not_under_scrutiny": companies_not_under_scrutiny,
            "companies_unknown_scrutiny": companies_unknown_scrutiny,
            "company_status_breakdown": sorted_status_counts,
            "total_free_internships": total_free,
            "total_stipend_internships": total_stipend,
            "internships_by_company_scrutiny": by_scrutiny,
        }
