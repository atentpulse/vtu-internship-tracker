"""Monitoring orchestrator, scheduling loop, and CLI for VTU Internship Tracker."""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
from dataclasses import dataclass, replace
from datetime import date, datetime
from pathlib import Path
from typing import Any, Optional

from vtu_tracker.client import (
    AuthenticationError,
    PortalApiClient,
    RateLimitError,
    RequestBudgetExceeded,
    TrackerClientError,
    run_manual_login_and_inspect,
)
from vtu_tracker.config import TrackerConfig
from vtu_tracker.db import Database
from vtu_tracker.diff import diff_company, diff_internship
from vtu_tracker.filters import evaluate_internship_filter
from vtu_tracker.logging_setup import setup_logging
from vtu_tracker.models import ChangeEvent, CompanyRecord, InternshipRecord, utc_now_iso
from vtu_tracker.telegram_notifier import TelegramNotifier

logger = logging.getLogger("vtu_tracker.monitor")


@dataclass
class RunSummary:
    """Summary of a single baseline or monitoring cycle."""

    run_id: int
    status: str
    requests_made: int = 0
    pages_fetched: int = 0
    new_internships: int = 0
    updated_internships: int = 0
    new_companies: int = 0
    updated_companies: int = 0
    notifications_sent: int = 0
    should_stop_daemon: bool = False
    retry_after_seconds: Optional[float] = None
    error_message: Optional[str] = None


class GracefulShutdown:
    """Signal handler for SIGINT / SIGTERM allowing clean loop termination."""

    def __init__(self) -> None:
        self.stop_event = threading.Event()
        self._previous_handlers: dict[int, object] = {}

    def install(self) -> None:
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                self._previous_handlers[sig] = signal.signal(sig, self._handle_signal)
            except (ValueError, OSError):
                pass

    def _handle_signal(self, signum: int, _frame: object) -> None:
        logger.info("Shutdown signal received (%s). Finishing current step cleanly...", signum)
        self.stop_event.set()

    def should_stop(self) -> bool:
        return self.stop_event.is_set()

    def wait(self, seconds: float) -> bool:
        """Sleep up to `seconds`, returning True early if stop was requested."""
        return self.stop_event.wait(timeout=max(0.0, seconds))


def resolve_companies_endpoint(config: TrackerConfig, db: Database) -> Optional[str]:
    """Return explicitly configured or browser-verified companies endpoint."""
    if config.companies_endpoint:
        return config.companies_endpoint
    verified = db.get_state("verified_companies_endpoint")
    if isinstance(verified, str) and verified.strip():
        return verified.strip()
    return None


def resolve_internship_filter_queries(
    config: TrackerConfig,
    db: Database,
) -> list[Optional[dict[str, Any]]]:
    """
    Return verified server-side type filter query param dicts if observed/configured,
    or [None] to retain local filtering over the unfiltered internships endpoint.
    """
    if config.internships_server_filter_params:
        return [dict(p) for p in config.internships_server_filter_params]
    verified = db.get_state("verified_internship_type_filter_params")
    if isinstance(verified, list) and verified and all(isinstance(p, dict) for p in verified):
        return [dict(p) for p in verified]
    return [None]


def _process_internships_page(
    *,
    db: Database,
    config: TrackerConfig,
    notifier: TelegramNotifier,
    run_id: int,
    raw_records: list[dict],
    is_baseline: bool,
    summary: RunSummary,
) -> None:
    parsed = PortalApiClient.parse_internships(raw_records)
    now = utc_now_iso()
    for record in parsed:
        # Unauthenticated public responses do not reflect user application history.
        if config.auth_mode == "public":
            record = replace(record, internship_applied=None)
        previous = db.get_internship(record.id)
        events = diff_internship(previous, record, is_baseline=is_baseline, detected_at=now)
        verified_company = db.get_company_for_internship(record)
        curr_eval = evaluate_internship_filter(record, config, company=verified_company)
        prev_eval = (
            evaluate_internship_filter(previous, config, company=None)
            if previous is not None
            else None
        )
        db.upsert_internship(record, seen_at=now)

        if previous is None:
            summary.new_internships += 1
        elif events:
            summary.updated_internships += 1

        new_event_tuple: Optional[tuple[int, ChangeEvent]] = None
        for event in events:
            enriched = ChangeEvent(
                entity_type=event.entity_type,
                entity_id=event.entity_id,
                event_type=event.event_type,
                summary=event.summary,
                dedupe_key=event.dedupe_key,
                detected_at=event.detected_at,
                field_name=event.field_name,
                old_value=event.old_value,
                new_value=event.new_value,
                internship=event.internship,
                company=verified_company,
                normalized_type=curr_eval.normalized_type,
                fee_unverified=curr_eval.fee_unverified,
                is_baseline=is_baseline,
            )
            event_id = db.record_change_event(run_id, enriched)
            if event.event_type == "NEW_INTERNSHIP":
                new_event_tuple = (event_id, enriched)

        if is_baseline:
            continue

        # Rule 1 & 2: Newly published Free or Stipend internship whose company is not under scrutiny
        if previous is None and new_event_tuple is not None:
            if curr_eval.should_notify:
                ev_id, ev_obj = new_event_tuple
                if notifier.notify_event(ev_id, ev_obj, filter_result=curr_eval):
                    summary.notifications_sent += 1
            else:
                logger.debug(
                    "Suppressed NEW_INTERNSHIP id=%s (%s): %s",
                    record.id,
                    record.title,
                    curr_eval.exclusion_reason,
                )
            continue

        # Rule 4: Existing internship transitioned from ineligible -> eligible
        if (
            previous is not None
            and prev_eval is not None
            and not prev_eval.should_notify
            and curr_eval.should_notify
        ):
            elig_event = ChangeEvent(
                entity_type="internship",
                entity_id=record.id,
                event_type="INTERNSHIP_BECAME_ELIGIBLE",
                summary=f"Internship became eligible (previously: {prev_eval.exclusion_reason})",
                dedupe_key=f"internship:{record.id}:became_eligible",
                detected_at=now,
                internship=record,
                company=verified_company,
                normalized_type=curr_eval.normalized_type,
                fee_unverified=curr_eval.fee_unverified,
                is_baseline=False,
            )
            elig_event_id = db.record_change_event(run_id, elig_event)
            if notifier.notify_event(elig_event_id, elig_event, filter_result=curr_eval):
                summary.notifications_sent += 1
        elif events:
            # Generic metadata updates are stored in SQLite and logged, but not sent to Telegram
            logger.debug(
                "Suppressed Telegram alert for internship id=%s metadata update (%d change event(s) stored in SQLite).",
                record.id,
                len(events),
            )


def _find_eligible_internships_for_cleared_company(
    *,
    company: CompanyRecord,
    db: Database,
    config: TrackerConfig,
    client: Optional[PortalApiClient],
    now: str,
) -> list[tuple[InternshipRecord, Any]]:
    """
    Gather internships belonging to a company that just cleared scrutiny from both SQLite
    and permitted public API (?company_id=...), returning only eligible Free/Stipend items.
    """
    by_id: dict[int, InternshipRecord] = {}
    for stored in db.get_internships_for_company(company):
        by_id[stored.id] = stored

    if client is not None:
        try:
            raw_list = client.fetch_company_internships(company.id)
            parsed = PortalApiClient.parse_internships(raw_list)
            for rec in parsed:
                if config.auth_mode == "public":
                    rec = replace(rec, internship_applied=None)
                if rec.company_id is None:
                    rec = replace(rec, company_id=company.id)
                db.upsert_internship(rec, seen_at=now)
                by_id[rec.id] = rec
        except (RequestBudgetExceeded, RateLimitError, TrackerClientError) as exc:
            logger.warning(
                "Company id=%s internship lookup fell back to local SQLite (%s).",
                company.id,
                exc,
            )

    eligible: list[tuple[InternshipRecord, Any]] = []
    for rec in sorted(by_id.values(), key=lambda r: r.id, reverse=True):
        f_res = evaluate_internship_filter(rec, config, company=company)
        if f_res.should_notify:
            eligible.append((rec, f_res))
    return eligible


def _process_companies_page(
    *,
    db: Database,
    config: TrackerConfig,
    notifier: TelegramNotifier,
    run_id: int,
    raw_records: list[dict],
    is_baseline: bool,
    summary: RunSummary,
    client: Optional[PortalApiClient] = None,
) -> None:
    parsed = PortalApiClient.parse_companies(raw_records)
    now = utc_now_iso()
    for record in parsed:
        previous = db.get_company(record.id)
        events = diff_company(previous, record, is_baseline=is_baseline, detected_at=now)
        db.upsert_company(record, seen_at=now)

        if previous is None:
            summary.new_companies += 1
        elif events:
            summary.updated_companies += 1

        clearance_event_id: Optional[int] = None
        for event in events:
            event_id = db.record_change_event(run_id, event)
            if event.event_type == "COMPANY_SCRUTINY_CLEARED":
                clearance_event_id = event_id
            elif not is_baseline:
                logger.debug(
                    "Stored suppressed company event %s for company id=%s (%s) in SQLite.",
                    event.event_type,
                    record.id,
                    record.name,
                )

        # Rule 3: Only notify when an existing company transitions True -> False AND has eligible Free/Stipend internships
        if (
            not is_baseline
            and config.notify_company_events
            and previous is not None
            and previous.is_under_scrutiny is True
            and record.is_under_scrutiny is False
            and clearance_event_id is not None
        ):
            eligible_items = _find_eligible_internships_for_cleared_company(
                company=record,
                db=db,
                config=config,
                client=client,
                now=now,
            )
            if eligible_items:
                if notifier.notify_company_clearance(
                    clearance_event_id, record, eligible_items, now
                ):
                    summary.notifications_sent += 1
            else:
                logger.info(
                    "Company id=%s (%s) cleared scrutiny but has 0 eligible Free/Stipend internships; suppressing Telegram alert.",
                    record.id,
                    record.name,
                )


def run_baseline(
    config: TrackerConfig,
    db: Database,
    client: PortalApiClient,
    notifier: TelegramNotifier,
    *,
    reset: bool = False,
    shutdown: Optional[GracefulShutdown] = None,
) -> RunSummary:
    """
    Create or resume an initial baseline sequentially with rate limiting.
    Suppresses per-item Telegram notifications to avoid alert floods.
    """
    filter_queries = resolve_internship_filter_queries(config, db)

    if reset:
        db.set_state("baseline_completed", False)
        db.set_state("baseline_internships_done", False)
        db.set_state("baseline_internships_next_page", 1)
        for q_idx in range(len(filter_queries)):
            db.set_state(f"baseline_internships_done:filter_{q_idx}", False)
            db.set_state(f"baseline_internships_next_page:filter_{q_idx}", 1)
        db.set_state("baseline_companies_done", False)
        db.set_state("baseline_companies_next_page", 1)

    if db.get_state("baseline_completed", False):
        logger.info("Baseline is already completed. Use --reset to rebuild baseline.")
        run_id = db.start_run("baseline")
        db.finish_run(run_id, status="completed")
        return RunSummary(run_id=run_id, status="completed")

    run_id = db.start_run("baseline")
    summary = RunSummary(run_id=run_id, status="running")

    # Allow baseline session budget across all internship queries + companies + order checks
    baseline_budget = max(
        config.max_requests_per_run,
        config.baseline_max_pages_per_session * (len(filter_queries) + 1) + 10,
    )
    object.__setattr__(client, "config", replace(config, max_requests_per_run=baseline_budget))
    client.reset_run_budget()

    try:
        # 1. Verify internships listing order and scan baseline pages per verified query
        all_internship_queries_done = True
        for q_idx, extra_params in enumerate(filter_queries):
            if shutdown and shutdown.should_stop():
                summary.status = "stopped"
                all_internship_queries_done = False
                break

            key_suffix = "" if extra_params is None else f":filter_{q_idx}"
            order_key = f"internships_listing_order{key_suffix}"
            total_key = f"internships_last_known_total_pages{key_suffix}"
            done_key = f"baseline_internships_done{key_suffix}"
            next_page_key = f"baseline_internships_next_page{key_suffix}"

            if not db.get_state(order_key):
                order, total_pages = client.verify_listing_order(
                    config.internships_endpoint, extra_params=extra_params
                )
                db.set_state(order_key, order)
                db.set_state(total_key, total_pages)

            if not db.get_state(done_key, False):
                next_page = int(db.get_state(next_page_key, 1))
                pages_processed_this_run = 0
                while pages_processed_this_run < config.baseline_max_pages_per_session:
                    if shutdown and shutdown.should_stop():
                        summary.status = "stopped"
                        break

                    page_res = client.fetch_internships_page(
                        page=next_page, extra_params=extra_params
                    )
                    summary.pages_fetched += 1
                    pages_processed_this_run += 1

                    _process_internships_page(
                        db=db,
                        config=config,
                        notifier=notifier,
                        run_id=run_id,
                        raw_records=page_res.records,
                        is_baseline=True,
                        summary=summary,
                    )

                    total_pages = page_res.pagination.total_pages
                    if total_pages is not None:
                        db.set_state(total_key, total_pages)

                    has_more = (
                        (total_pages is not None and next_page < total_pages)
                        or (total_pages is None and page_res.pagination.next_url is not None)
                    )
                    if not has_more:
                        db.set_state(done_key, True)
                        db.set_state(next_page_key, next_page)
                        logger.info(
                            "Internships baseline%s completed through page %d.",
                            f" ({extra_params})" if extra_params else "",
                            next_page,
                        )
                        break

                    next_page += 1
                    db.set_state(next_page_key, next_page)
                    if next_page % 10 == 0:
                        logger.info(
                            "Internships baseline%s progress: page %d/%s (%d records stored).",
                            f" ({extra_params})" if extra_params else "",
                            next_page - 1,
                            total_pages or "?",
                            summary.new_internships,
                        )

            if not db.get_state(done_key, False):
                all_internship_queries_done = False

        # 2. Scan companies baseline if endpoint is configured/verified
        companies_ep = resolve_companies_endpoint(config, db)
        if summary.status != "stopped" and companies_ep:
            if not db.get_state("companies_listing_order"):
                c_order, c_total_pages = client.verify_listing_order(companies_ep)
                db.set_state("companies_listing_order", c_order)
                db.set_state("companies_last_known_total_pages", c_total_pages)

            if not db.get_state("baseline_companies_done", False):
                c_next_page = int(db.get_state("baseline_companies_next_page", 1))
                c_pages_this_run = 0
                while c_pages_this_run < config.baseline_max_pages_per_session:
                    if shutdown and shutdown.should_stop():
                        summary.status = "stopped"
                        break

                    page_res = client.fetch_companies_page(companies_ep, page=c_next_page)
                    summary.pages_fetched += 1
                    c_pages_this_run += 1

                    _process_companies_page(
                        db=db,
                        config=config,
                        notifier=notifier,
                        run_id=run_id,
                        raw_records=page_res.records,
                        is_baseline=True,
                        summary=summary,
                    )

                    c_total = page_res.pagination.total_pages
                    if c_total is not None:
                        db.set_state("companies_last_known_total_pages", c_total)

                    has_more = (
                        (c_total is not None and c_next_page < c_total)
                        or (c_total is None and page_res.pagination.next_url is not None)
                    )
                    if not has_more:
                        db.set_state("baseline_companies_done", True)
                        db.set_state("baseline_companies_next_page", c_next_page)
                        logger.info("Companies baseline completed through page %d.", c_next_page)
                        break

                    c_next_page += 1
                    db.set_state("baseline_companies_next_page", c_next_page)
        elif not companies_ep:
            logger.warning("Companies endpoint not configured; skipping companies baseline.")

        companies_done = (not companies_ep) or bool(db.get_state("baseline_companies_done", False))
        if summary.status != "stopped" and all_internship_queries_done and companies_done:
            db.set_state("baseline_completed", True)
            summary.status = "completed"
        elif summary.status != "stopped":
            summary.status = "partial"

    except AuthenticationError as exc:
        summary.status = "auth_failed"
        summary.error_message = str(exc)
        summary.should_stop_daemon = True
        logger.error("Access restricted / authentication failed during baseline: %s", exc)
        alert_details = (
            "Public API access returned a restriction/auth error (401/403/CAPTCHA). Baseline stopped without bypassing restrictions."
            if config.auth_mode == "public"
            else "Portal session expired or unauthorized during baseline. Please run `python -m vtu_tracker login`."
        )
        notifier.send_system_alert(
            "VTU Tracker: Access Restricted — Baseline Stopped",
            alert_details,
            dedupe_key=f"auth_failed:baseline:{run_id}",
        )
    except RateLimitError as exc:
        summary.status = "rate_limited"
        summary.error_message = str(exc)
        logger.warning("Baseline paused due to rate limit: %s", exc)
    except RequestBudgetExceeded as exc:
        summary.status = "partial"
        summary.error_message = str(exc)
        logger.info("Baseline paused at request budget: %s", exc)
    except TrackerClientError as exc:
        summary.status = "error"
        summary.error_message = str(exc)
        logger.error("Baseline error: %s", exc)
    finally:
        object.__setattr__(client, "config", config)
        summary.requests_made = client.requests_made
        db.finish_run(
            run_id,
            status=summary.status,
            requests_made=summary.requests_made,
            pages_fetched=summary.pages_fetched,
            new_internships=summary.new_internships,
            updated_internships=summary.updated_internships,
            new_companies=summary.new_companies,
            updated_companies=summary.updated_companies,
            notifications_sent=summary.notifications_sent,
            error_message=summary.error_message,
        )

    return summary


def _select_incremental_pages(
    listing_order: str,
    total_pages: int,
    pages_per_check: int,
    *,
    cursor_key: str,
    db: Database,
) -> list[int]:
    """Choose incremental pages to poll based on verified listing order."""
    if total_pages <= 1 or listing_order == "single_page":
        return [1]

    count = min(pages_per_check, total_pages)
    if listing_order == "newest_first":
        return list(range(1, count + 1))

    if listing_order == "oldest_first":
        start = max(1, total_pages - count + 1)
        return list(range(total_pages, start - 1, -1))

    # Unknown order: check page 1, last page, and rotate through middle pages
    cursor = int(db.get_state(cursor_key, 2))
    selected = [1, total_pages]
    while len(selected) < max(count, 2) and len(selected) < total_pages:
        if cursor > total_pages:
            cursor = 1
        if cursor not in selected:
            selected.append(cursor)
        cursor += 1
    db.set_state(cursor_key, 1 if cursor > total_pages else cursor)
    return selected


def _select_reconcile_pages(
    *,
    total_pages: int,
    pages_per_run: int,
    cursor_key: str,
    db: Database,
    exclude_pages: set[int],
) -> list[int]:
    if total_pages <= 1 or pages_per_run <= 0:
        return []
    cursor = int(db.get_state(cursor_key, 1))
    if cursor < 1 or cursor > total_pages:
        cursor = 1

    pages: list[int] = []
    checked = 0
    while len(pages) < pages_per_run and checked < total_pages:
        if cursor not in exclude_pages:
            pages.append(cursor)
        cursor = 1 if cursor >= total_pages else cursor + 1
        checked += 1

    return pages


def _advance_reconcile_cursor(db: Database, cursor_key: str, fetched_page: int, total_pages: int) -> None:
    next_cursor = 1 if fetched_page >= total_pages else fetched_page + 1
    db.set_state(cursor_key, next_cursor)


def _allocate_reconcile_budgets(
    feed_older_pages: dict[str, int],
    total_budget: int,
    *,
    weights: Optional[dict[str, float]] = None,
) -> dict[str, int]:
    """Allocate reconciliation page budget proportionally (with optional priority weights)."""
    active = {k: v for k, v in feed_older_pages.items() if v > 0}
    allocations = {k: 0 for k in feed_older_pages}
    if not active or total_budget <= 0:
        return allocations

    weighted = {
        k: float(v) * (weights.get(k, 1.0) if weights else 1.0)
        for k, v in active.items()
    }
    total_weight = sum(weighted.values())
    budget = min(total_budget, sum(active.values()))

    remainders: list[tuple[float, str]] = []
    used = 0
    for key, older_count in active.items():
        exact = budget * (weighted[key] / total_weight) if total_weight > 0 else 0.0
        base = min(older_count, int(exact))
        allocations[key] = base
        used += base
        remainders.append((exact - int(exact), key))

    if budget >= len(active):
        for key, older_count in active.items():
            if allocations[key] == 0 and older_count > 0 and used < budget:
                allocations[key] = 1
                used += 1

    remainders.sort(key=lambda item: (-item[0], item[1]))
    while used < budget:
        progressed = False
        for _, key in remainders:
            if used >= budget:
                break
            if allocations[key] < active[key]:
                allocations[key] += 1
                used += 1
                progressed = True
        if not progressed:
            break

    return allocations


def run_monitoring_cycle(
    config: TrackerConfig,
    db: Database,
    client: PortalApiClient,
    notifier: TelegramNotifier,
    *,
    shutdown: Optional[GracefulShutdown] = None,
) -> RunSummary:
    """
    Execute one incremental monitoring cycle (and periodic reconciliation when due).
    Refuses to run before baseline completion to prevent notification floods.
    """
    if not db.get_state("baseline_completed", False):
        raise TrackerClientError(
            "Baseline is not completed yet. Run `python -m vtu_tracker baseline` first "
            "so initial records are stored without sending thousands of alerts."
        )

    completed_count = db.count_completed_runs()
    is_reconcile_due = (
        config.reconcile_every_n_runs > 0
        and (completed_count + 1) % config.reconcile_every_n_runs == 0
    )
    run_type = "reconcile" if is_reconcile_due else "incremental"
    run_id = db.start_run(run_type)
    summary = RunSummary(run_id=run_id, status="running")
    client.reset_run_budget()

    try:
        # Phase A1: Companies incremental check FIRST (so cleared companies send ONE consolidated
        # alert and mark their internships as notified before Phase A2 internship scans run).
        filter_queries = resolve_internship_filter_queries(config, db)
        reconcile_feeds: list[dict[str, Any]] = []

        companies_ep = resolve_companies_endpoint(config, db)
        if companies_ep and not (shutdown and shutdown.should_stop()):
            c_order = db.get_state("companies_listing_order")
            if not c_order:
                c_order, c_total = client.verify_listing_order(companies_ep)
                db.set_state("companies_listing_order", c_order)
                db.set_state("companies_last_known_total_pages", c_total)

            c_page1 = client.fetch_companies_page(companies_ep, page=1)
            summary.pages_fetched += 1
            c_total_pages = c_page1.pagination.total_pages or int(
                db.get_state("companies_last_known_total_pages", 1)
            )
            db.set_state("companies_last_known_total_pages", c_total_pages)

            _process_companies_page(
                db=db,
                config=config,
                notifier=notifier,
                run_id=run_id,
                raw_records=c_page1.records,
                is_baseline=False,
                summary=summary,
                client=client,
            )

            c_targets = _select_incremental_pages(
                c_order,
                c_total_pages,
                config.incremental_pages_per_check,
                cursor_key="companies_unknown_cursor",
                db=db,
            )
            c_fetched = {1}
            for page_num in c_targets:
                if shutdown and shutdown.should_stop():
                    break
                if page_num in c_fetched:
                    continue
                c_res = client.fetch_companies_page(companies_ep, page=page_num)
                summary.pages_fetched += 1
                c_fetched.add(page_num)
                _process_companies_page(
                    db=db,
                    config=config,
                    notifier=notifier,
                    run_id=run_id,
                    raw_records=c_res.records,
                    is_baseline=False,
                    summary=summary,
                    client=client,
                )

            reconcile_feeds.append(
                {
                    "key": "companies",
                    "kind": "companies",
                    "endpoint": companies_ep,
                    "total_pages": c_total_pages,
                    "cursor_key": "companies_reconcile_cursor",
                    "fetched_pages": c_fetched,
                }
            )

        # Phase A2: Internships incremental checks for all configured Free/Stipend feeds
        for q_idx, extra_params in enumerate(filter_queries):
            if shutdown and shutdown.should_stop():
                break

            key_suffix = "" if extra_params is None else f":filter_{q_idx}"
            order_key = f"internships_listing_order{key_suffix}"
            total_key = f"internships_last_known_total_pages{key_suffix}"
            unknown_cursor_key = f"internships_unknown_cursor{key_suffix}"
            reconcile_cursor_key = f"internships_reconcile_cursor{key_suffix}"

            i_order = db.get_state(order_key)
            if not i_order or i_order == "unknown":
                i_order, i_total = client.verify_listing_order(
                    config.internships_endpoint, extra_params=extra_params
                )
                db.set_state(order_key, i_order)
                db.set_state(total_key, i_total)

            # Fetch page 1 first (or discover latest total_pages cleanly)
            page1_res = client.fetch_internships_page(page=1, extra_params=extra_params)
            summary.pages_fetched += 1
            i_total_pages = page1_res.pagination.total_pages or int(db.get_state(total_key, 1))
            db.set_state(total_key, i_total_pages)

            _process_internships_page(
                db=db,
                config=config,
                notifier=notifier,
                run_id=run_id,
                raw_records=page1_res.records,
                is_baseline=False,
                summary=summary,
            )

            target_pages = _select_incremental_pages(
                i_order,
                i_total_pages,
                config.incremental_pages_per_check,
                cursor_key=unknown_cursor_key,
                db=db,
            )
            fetched_pages = {1}

            for page_num in target_pages:
                if shutdown and shutdown.should_stop():
                    break
                if page_num in fetched_pages:
                    continue
                res = client.fetch_internships_page(page=page_num, extra_params=extra_params)
                summary.pages_fetched += 1
                fetched_pages.add(page_num)
                _process_internships_page(
                    db=db,
                    config=config,
                    notifier=notifier,
                    run_id=run_id,
                    raw_records=res.records,
                    is_baseline=False,
                    summary=summary,
                )

            reconcile_feeds.append(
                {
                    "key": f"internships{key_suffix}",
                    "kind": "internships",
                    "extra_params": extra_params,
                    "total_pages": i_total_pages,
                    "cursor_key": reconcile_cursor_key,
                    "fetched_pages": fetched_pages,
                }
            )

        # Phase B: Periodic proportional reconciliation across older pages within request budget
        if is_reconcile_due and not (shutdown and shutdown.should_stop()):
            remaining_budget = max(0, config.max_requests_per_run - client.requests_made)
            total_reconcile_budget = min(config.reconcile_pages_per_run, remaining_budget)
            older_counts = {
                feed["key"]: max(0, feed["total_pages"] - len(feed["fetched_pages"]))
                for feed in reconcile_feeds
            }
            reconcile_weights = (
                {"companies": 3.0} if config.prioritize_company_reconciliation else None
            )
            allocations = _allocate_reconcile_budgets(
                older_counts, total_reconcile_budget, weights=reconcile_weights
            )

            for feed in reconcile_feeds:
                if shutdown and shutdown.should_stop():
                    break
                page_budget = allocations.get(feed["key"], 0)
                if page_budget <= 0:
                    continue
                rec_pages = _select_reconcile_pages(
                    total_pages=feed["total_pages"],
                    pages_per_run=page_budget,
                    cursor_key=feed["cursor_key"],
                    db=db,
                    exclude_pages=feed["fetched_pages"],
                )
                for page_num in rec_pages:
                    if shutdown and shutdown.should_stop():
                        break
                    if feed["kind"] == "internships":
                        res = client.fetch_internships_page(
                            page=page_num, extra_params=feed["extra_params"]
                        )
                        summary.pages_fetched += 1
                        _process_internships_page(
                            db=db,
                            config=config,
                            notifier=notifier,
                            run_id=run_id,
                            raw_records=res.records,
                            is_baseline=False,
                            summary=summary,
                        )
                    else:
                        c_res = client.fetch_companies_page(feed["endpoint"], page=page_num)
                        summary.pages_fetched += 1
                        _process_companies_page(
                            db=db,
                            config=config,
                            notifier=notifier,
                            run_id=run_id,
                            raw_records=c_res.records,
                            is_baseline=False,
                            summary=summary,
                            client=client,
                        )
                    _advance_reconcile_cursor(
                        db, feed["cursor_key"], page_num, feed["total_pages"]
                    )

        summary.status = "completed"

    except AuthenticationError as exc:
        summary.status = "auth_failed"
        summary.error_message = str(exc)
        summary.should_stop_daemon = True
        logger.error("Access restricted / authentication failure: %s", exc)
        alert_details = (
            "Public API access returned a restriction/auth error (401/403/CAPTCHA). Monitoring stopped without bypassing restrictions."
            if config.auth_mode == "public"
            else "Authentication failed (HTTP 401/403). Please re-login manually with `python -m vtu_tracker login` and restart monitoring."
        )
        notifier.send_system_alert(
            "VTU Tracker: Access Restricted / Session Expired — Monitoring Stopped",
            alert_details,
            dedupe_key=f"auth_failed:run:{run_id}",
        )
    except RateLimitError as exc:
        summary.status = "rate_limited"
        summary.retry_after_seconds = exc.retry_after_seconds
        summary.error_message = str(exc)
        logger.warning("Monitoring cycle paused by rate limit: %s", exc)
    except RequestBudgetExceeded as exc:
        summary.status = "completed"
        summary.error_message = str(exc)
        logger.info("Monitoring cycle reached per-run request budget cleanly: %s", exc)
    except TrackerClientError as exc:
        summary.status = "error"
        summary.error_message = str(exc)
        logger.error("Monitoring cycle error: %s", exc)
    finally:
        summary.requests_made = client.requests_made
        db.finish_run(
            run_id,
            status=summary.status,
            requests_made=summary.requests_made,
            pages_fetched=summary.pages_fetched,
            new_internships=summary.new_internships,
            updated_internships=summary.updated_internships,
            new_companies=summary.new_companies,
            updated_companies=summary.updated_companies,
            notifications_sent=summary.notifications_sent,
            error_message=summary.error_message,
        )

    return summary


def cmd_login(config: TrackerConfig, db: Database) -> int:
    """Open persistent browser for manual login and record verified endpoint metadata."""
    result = run_manual_login_and_inspect(config)
    db.set_state(
        "auth_inspection",
        {
            "uses_bearer_auth": result.uses_bearer_auth,
            "uses_cookie_auth": result.uses_cookie_auth,
            "observed_endpoints": list(result.observed_api_endpoints),
            "inspected_at": utc_now_iso(),
        },
    )
    if result.companies_endpoint:
        db.set_state("verified_companies_endpoint", result.companies_endpoint)
        print(f"Verified companies endpoint saved: {result.companies_endpoint}")
    else:
        print(
            "Companies endpoint was not observed during this session. "
            "If you browsed Companies, check VTU_COMPANIES_ENDPOINT in .env or re-run `login` and open the Companies page."
        )

    if result.internships_endpoint:
        print(f"Verified internships endpoint observed: {result.internships_endpoint}")

    if result.observed_type_filter_params:
        db.set_state(
            "verified_internship_type_filter_params",
            list(result.observed_type_filter_params),
        )
        print(
            f"Verified server-side internship Type filter params saved: {list(result.observed_type_filter_params)}"
        )
    else:
        print(
            "No server-side Type filter parameters were observed in internship requests; "
            "retaining local filtering over the internships endpoint."
        )

    print(
        f"Auth mechanisms observed: bearer_header={result.uses_bearer_auth}, cookies={result.uses_cookie_auth}"
    )
    print(f"Persistent browser profile saved at: {config.browser_profile_dir}")
    return 0


def cmd_status(config: TrackerConfig, db: Database) -> int:
    """Print local monitoring state and SQLite breakdowns without making API requests."""
    last_run = db.get_last_run()
    filter_queries = resolve_internship_filter_queries(config, db)
    stats = db.get_status_breakdown()
    by_scrutiny = stats["internships_by_company_scrutiny"]

    print("=== VTU Internship Tracker Status ===")
    print(f"Auth mode: {config.auth_mode}")
    print(f"Database: {config.sqlite_db_path}")
    if config.auth_mode == "playwright":
        print(f"Browser profile: {config.browser_profile_dir}")
    print(f"Allowed internship types: {', '.join(config.allowed_internship_types)}")
    print(
        "Server-side type filter: "
        + (
            str(filter_queries)
            if filter_queries != [None]
            else "None verified (using local filtering)"
        )
    )
    print(f"Baseline completed: {db.get_state('baseline_completed', False)}")
    print(f"Total internships stored: {db.count_internships()}")
    print(f"Total Free internships: {stats['total_free_internships']}")
    print(f"Total Stipend internships: {stats['total_stipend_internships']}")
    print(f"Total companies stored: {stats['total_companies']}")
    print(f"Companies under scrutiny: {stats['companies_under_scrutiny']}")
    print(f"Companies not under scrutiny: {stats['companies_not_under_scrutiny']}")
    print(f"Companies with unknown scrutiny status: {stats['companies_unknown_scrutiny']}")

    print("Company publication status breakdown:")
    if stats["company_status_breakdown"]:
        for status_label, count in stats["company_status_breakdown"].items():
            print(f"  - {status_label}: {count}")
    else:
        print("  - None")

    print("Free and Stipend internships by verified company scrutiny status:")
    print(
        f"  - Under scrutiny: Free={by_scrutiny['under_scrutiny']['free']}, "
        f"Stipend={by_scrutiny['under_scrutiny']['stipend']}"
    )
    print(
        f"  - Not under scrutiny: Free={by_scrutiny['not_under_scrutiny']['free']}, "
        f"Stipend={by_scrutiny['not_under_scrutiny']['stipend']}"
    )
    print(
        f"  - Unknown scrutiny status: Free={by_scrutiny['unknown_scrutiny']['free']}, "
        f"Stipend={by_scrutiny['unknown_scrutiny']['stipend']}"
    )
    print(
        f"  - Unverified company relationship: Free={by_scrutiny['unverified_company']['free']}, "
        f"Stipend={by_scrutiny['unverified_company']['stipend']}"
    )

    print(f"Notifications sent: {db.count_notifications('sent')}")
    print(f"Verified companies endpoint: {resolve_companies_endpoint(config, db) or 'Not verified yet'}")

    if filter_queries == [None]:
        internships_order_display = str(db.get_state("internships_listing_order", "Unverified"))
    else:
        order_parts = []
        for q_idx, extra_params in enumerate(filter_queries):
            label = (
                str(extra_params.get("internship_type"))
                if extra_params and "internship_type" in extra_params
                else f"filter_{q_idx}"
            )
            order_val = db.get_state(f"internships_listing_order:filter_{q_idx}", "Unverified")
            order_parts.append(f"{label}={order_val}")
        internships_order_display = ", ".join(order_parts)

    print(f"Internships listing order: {internships_order_display}")
    print(f"Companies listing order: {db.get_state('companies_listing_order', 'Unverified')}")
    if last_run:
        print(
            f"Last run #{last_run['id']} ({last_run['run_type']}): "
            f"status={last_run['status']}, started={last_run['started_at']}, "
            f"pages={last_run['pages_fetched']}, sent={last_run['notifications_sent']}"
        )
    else:
        print("Last run: None")
    return 0


def is_monitoring_past_end_date(
    config: TrackerConfig,
    today: Optional[date] = None,
) -> bool:
    """Return True if current local date is strictly after configured monitoring_end_date."""
    if config.monitoring_end_date is None:
        return False
    current_date = today or datetime.now().date()
    return current_date > config.monitoring_end_date


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="vtu_tracker",
        description="Read-only VTU internship monitoring CLI",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=None,
        help="Optional path to .env configuration file",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("login", help="Open persistent browser for manual portal login and traffic verification")

    baseline_p = sub.add_parser("baseline", help="Build initial SQLite baseline sequentially without alert flood")
    baseline_p.add_argument("--reset", action="store_true", help="Reset baseline checkpoint and rebuild")

    sub.add_parser("once", help="Run a single incremental/reconcile monitoring cycle")
    sub.add_parser("run", help="Run continuous monitoring loop until stopped or auth expires")
    sub.add_parser("status", help="Show local monitoring status and database counts")
    sub.add_parser("test-telegram", help="Send a test Telegram message")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    config = TrackerConfig.from_env(args.env_file)
    config.ensure_directories()
    setup_logging(config.log_level, config.log_file_path)

    with Database(config.sqlite_db_path) as db:
        if args.command == "login":
            return cmd_login(config, db)

        if args.command == "status":
            return cmd_status(config, db)

        notifier = TelegramNotifier(config, db)

        if args.command == "test-telegram":
            ok, err = notifier.send_test_message()
            if ok:
                print("Test Telegram notification sent successfully.")
                return 0
            print(f"Failed to send test Telegram notification: {err}")
            return 1

        shutdown = GracefulShutdown()
        shutdown.install()

        if args.command == "baseline":
            with PortalApiClient(config) as client:
                res = run_baseline(config, db, client, notifier, reset=args.reset, shutdown=shutdown)
            logger.info(
                "Baseline finished: status=%s pages=%d new_internships=%d new_companies=%d",
                res.status,
                res.pages_fetched,
                res.new_internships,
                res.new_companies,
            )
            return 0 if res.status in {"completed", "partial", "stopped"} else 1

        if args.command == "once":
            if is_monitoring_past_end_date(config):
                logger.info(
                    "Monitoring end date (%s) has passed. Scheduled monitoring stopped.",
                    config.monitoring_end_date,
                )
                return 0
            with PortalApiClient(config) as client:
                res = run_monitoring_cycle(config, db, client, notifier, shutdown=shutdown)
            logger.info(
                "Cycle finished: status=%s pages=%d new_internships=%d updated_internships=%d "
                "new_companies=%d updated_companies=%d sent=%d",
                res.status,
                res.pages_fetched,
                res.new_internships,
                res.updated_internships,
                res.new_companies,
                res.updated_companies,
                res.notifications_sent,
            )
            return 0 if res.status == "completed" else 1

        if args.command == "run":
            logger.info(
                "Starting VTU Internship Tracker (auth_mode=%s, poll_interval=%ds, max_requests_per_run=%d, end_date=%s)",
                config.auth_mode,
                config.poll_interval_seconds,
                config.max_requests_per_run,
                config.monitoring_end_date or "none",
            )
            with PortalApiClient(config) as client:
                while not shutdown.should_stop():
                    if is_monitoring_past_end_date(config):
                        logger.info(
                            "Monitoring end date (%s) has passed. Stopping scheduled monitoring cleanly.",
                            config.monitoring_end_date,
                        )
                        notifier.send_system_alert(
                            "VTU Tracker: Monitoring Window Ended",
                            f"Scheduled monitoring stopped after end date {config.monitoring_end_date}.",
                            dedupe_key=f"monitoring_ended:{config.monitoring_end_date}",
                        )
                        break
                    res = run_monitoring_cycle(config, db, client, notifier, shutdown=shutdown)
                    logger.info(
                        "Cycle #%d done: status=%s pages=%d new_int=%d upd_int=%d new_comp=%d upd_comp=%d sent=%d",
                        res.run_id,
                        res.status,
                        res.pages_fetched,
                        res.new_internships,
                        res.updated_internships,
                        res.new_companies,
                        res.updated_companies,
                        res.notifications_sent,
                    )
                    if res.should_stop_daemon:
                        logger.error("Stopping monitoring loop due to access/authentication failure.")
                        return 2
                    wait_seconds = max(
                        float(config.poll_interval_seconds),
                        float(res.retry_after_seconds or 0.0),
                    )
                    if shutdown.wait(wait_seconds):
                        break
            logger.info("Monitoring loop stopped cleanly.")
            return 0

    return 0


if __name__ == "__main__":
    sys.exit(main())
