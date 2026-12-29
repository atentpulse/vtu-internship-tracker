"""Telegram Bot API notifier with IST timestamps, consolidated clearance alerts, and deduplication."""

from __future__ import annotations

import html
import json
import logging
import socket
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from vtu_tracker.config import TrackerConfig
from vtu_tracker.db import Database
from vtu_tracker.filters import FilterResult, evaluate_internship_filter, normalize_internship_type, parse_fee_amount
from vtu_tracker.eligibility import period_key
from vtu_tracker.models import ChangeEvent, CompanyRecord, InternshipRecord, utc_now_iso

logger = logging.getLogger("vtu_tracker.telegram")

IST_TZ = timezone(timedelta(hours=5, minutes=30), name="IST")
TELEGRAM_MAX_LENGTH = 4000


def format_ist_timestamp(iso_timestamp: Optional[str] = None) -> str:
    """Convert an ISO timestamp (or current time) into readable IST string."""
    if iso_timestamp:
        raw = iso_timestamp.strip()
        try:
            normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
            dt = datetime.fromisoformat(normalized)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(IST_TZ).strftime("%Y-%m-%d %H:%M:%S IST")
        except ValueError:
            return raw
    return datetime.now(IST_TZ).strftime("%Y-%m-%d %H:%M:%S IST")


def resolve_internship_link(record: InternshipRecord, config: TrackerConfig) -> str:
    """
    Return direct verified internship link if template placeholders are satisfied;
    otherwise return the verified VTU portal URL.
    """
    template = config.internship_url_template
    if template:
        if "{slug}" in template and not record.slug:
            return config.portal_url
        try:
            return template.format(id=record.id, slug=record.slug or "")
        except (KeyError, ValueError):
            return config.portal_url
    return config.portal_url


def _format_fee_label(rec: InternshipRecord, fee_unverified: bool) -> str:
    raw_fee = rec.raw_data.get("fee", rec.fee) if rec.raw_data else rec.fee
    parsed = parse_fee_amount(raw_fee)
    if fee_unverified or parsed is None:
        if rec.fee:
            return f"Unverified ({rec.fee})"
        return "Unverified (not specified)"
    if parsed == 0.0:
        return f"{rec.fee} (No fee)" if rec.fee is not None else "0 (No fee)"
    return str(rec.fee)


def _format_eligibility_summary(rec: InternshipRecord, filter_res: Optional[FilterResult]) -> str:
    confirmed = ["Not under scrutiny"]
    if filter_res and filter_res.company_publication_status:
        confirmed.append(filter_res.company_publication_status)
    if filter_res and filter_res.company_application_enabled is True:
        confirmed.append("Applications enabled")

    unknowns: list[str] = []
    if filter_res:
        if "company_publication_status" in filter_res.unknown_eligibility_fields:
            unknowns.append("publication status unknown")
        if "application_enabled" in filter_res.unknown_eligibility_fields:
            unknowns.append("application flag unknown")
    if rec.internship_applied is None:
        unknowns.append("applied history unknown")
    unknowns.append("remaining seats unknown")

    return f"Confirmed ({', '.join(confirmed)}); Unknown ({', '.join(unknowns)})"


def format_internship_alert(
    event: ChangeEvent,
    config: TrackerConfig,
    *,
    filter_result: Optional[FilterResult] = None,
) -> str:
    """Format an actionable Free or Stipend internship notification in HTML with IST time."""
    rec = event.internship
    if rec is None:
        return f"<b>{html.escape(event.event_type)}</b>\n{html.escape(event.summary)}"

    norm_type = (
        (filter_result.normalized_type if filter_result else None)
        or event.normalized_type
        or normalize_internship_type(rec.type)
        or "Unknown"
    )
    is_stipend = norm_type.lower() == "stipend"
    is_newly_published = event.event_type == "NEW_INTERNSHIP"

    if is_stipend:
        heading = "NEW STIPEND INTERNSHIP" if is_newly_published else "STIPEND INTERNSHIP NOW ELIGIBLE"
    elif norm_type.lower() == "free":
        heading = "NEW FREE INTERNSHIP" if is_newly_published else "FREE INTERNSHIP NOW ELIGIBLE"
    else:
        heading = f"{norm_type.upper()} INTERNSHIP"

    fee_unverified = filter_result.fee_unverified if filter_result else event.fee_unverified
    link = resolve_internship_link(rec, config)
    fee_text = _format_fee_label(rec, fee_unverified)
    stipend_text = rec.stipend if rec.stipend is not None else "Not specified"
    location_text = rec.city if rec.city is not None else "Not specified"
    work_mode_text = rec.work_mode if rec.work_mode is not None else "Not specified"
    deadline_text = rec.deadline if rec.deadline is not None else "Not specified"
    positions_text = rec.format_total_positions()
    ist_time = format_ist_timestamp(event.detected_at)
    eligibility_text = _format_eligibility_summary(rec, filter_result)

    lines = [
        f"<b>{html.escape(heading)}</b>",
        f"<b>Company:</b> {html.escape(rec.company_name)}",
        f"<b>Role:</b> {html.escape(rec.title)}",
        f"<b>Type:</b> {html.escape(norm_type)}",
    ]

    if is_stipend:
        lines.append(f"<b>Stipend:</b> {html.escape(stipend_text)}")

    lines.extend(
        [
            f"<b>Fee:</b> {html.escape(fee_text)}",
            f"<b>Location:</b> {html.escape(location_text)} | <b>Mode:</b> {html.escape(work_mode_text)}",
            f"<b>Deadline:</b> {html.escape(deadline_text)}",
            f"<b>Listed positions:</b> {html.escape(positions_text)} (seat availability unknown)",
            f"<b>Eligibility:</b> {html.escape(eligibility_text)}",
            f"<b>Detected:</b> {html.escape(ist_time)}",
            f"<b>Apply link:</b> {html.escape(link)}",
        ]
    )
    return "\n".join(lines)


def format_company_clearance_alert(
    company: CompanyRecord,
    eligible_items: list[tuple[InternshipRecord, FilterResult]],
    config: TrackerConfig,
    detected_at: str,
    *, scrutiny_clearance: bool = True,
) -> str:
    """
    Format one consolidated Telegram notification when an existing company
    clears scrutiny and has eligible Free/Stipend internships.
    """
    status_label = company.status if company.status else "Unknown"
    ist_time = format_ist_timestamp(detected_at)

    header_lines = [
        "<b>COMPANY CLEARED SCRUTINY — ELIGIBLE INTERNSHIPS</b>",
        f"<b>Company:</b> {html.escape(company.name)}",
        f"<b>Status:</b> {html.escape(status_label)} | <b>Scrutiny:</b> Not under scrutiny",
        f"<b>Eligible internships found:</b> {len(eligible_items)}",
        f"<b>Detected:</b> {html.escape(ist_time)}",
        "<i>Note: Remaining seat availability is unknown; verify on portal before applying.</i>",
        "",
    ]

    blocks: list[str] = []
    for idx, (rec, f_res) in enumerate(eligible_items, start=1):
        itype = f_res.normalized_type or normalize_internship_type(rec.type) or "Unknown"
        fee_text = _format_fee_label(rec, f_res.fee_unverified)
        deadline_text = rec.deadline if rec.deadline is not None else "Not specified"
        location_text = rec.city if rec.city is not None else "Not specified"
        work_mode_text = rec.work_mode if rec.work_mode is not None else "Not specified"
        link = resolve_internship_link(rec, config)

        item_lines = [
            f"<b>{idx}. {html.escape(rec.title)}</b> ({html.escape(itype)})",
        ]
        if itype.lower() == "stipend":
            stipend_text = rec.stipend if rec.stipend is not None else "Not specified"
            item_lines.append(f"   <b>Stipend:</b> {html.escape(stipend_text)}")
        item_lines.extend(
            [
                f"   <b>Fee:</b> {html.escape(fee_text)} | <b>Deadline:</b> {html.escape(deadline_text)}",
                f"   <b>Location:</b> {html.escape(location_text)} | <b>Mode:</b> {html.escape(work_mode_text)}",
                f"   <b>Link:</b> {html.escape(link)}",
            ]
        )
        blocks.append("\n".join(item_lines))

    full_text = "\n".join(header_lines) + "\n\n".join(blocks)
    if len(full_text) <= TELEGRAM_MAX_LENGTH:
        return full_text

    # Trim safely if a company has unusually many listings so Telegram accepts the payload
    kept_blocks: list[str] = []
    current = "\n".join(header_lines)
    for idx, block in enumerate(blocks):
        candidate = current + ("\n\n" if kept_blocks else "") + block
        remaining = len(blocks) - (idx + 1)
        suffix = f"\n\n<i>...and {remaining} more eligible internship(s) on portal.</i>" if remaining > 0 else ""
        if len(candidate) + len(suffix) > TELEGRAM_MAX_LENGTH:
            omitted = len(blocks) - idx
            current += f"\n\n<i>...and {omitted} more eligible internship(s) on portal.</i>"
            return current
        kept_blocks.append(block)
        current = candidate
    return current


def format_company_alert(event: ChangeEvent, config: TrackerConfig) -> str:
    """Legacy/fallback formatter kept for compatibility in tests."""
    comp: Optional[CompanyRecord] = event.company
    company_name = comp.name if comp else f"Company #{event.entity_id}"
    status_text = comp.status if (comp and comp.status is not None) else "Not specified"
    scrutiny_text = (
        str(comp.is_under_scrutiny).lower()
        if (comp and comp.is_under_scrutiny is not None)
        else "Unknown"
    )
    count_text = (
        str(comp.internships_count)
        if (comp and comp.internships_count is not None)
        else "Unknown"
    )

    lines = [
        f"<b>COMPANY UPDATE</b> ({html.escape(event.event_type)})",
        f"<b>Company:</b> {html.escape(company_name)}",
        f"<b>Details:</b> {html.escape(event.summary)}",
        f"<b>Status:</b> {html.escape(status_text)} | <b>Under Scrutiny:</b> {html.escape(scrutiny_text)} | <b>Internships Count:</b> {html.escape(count_text)}",
        "<b>Note:</b> Company status updates do not guarantee available seats.",
        f"<b>Detected:</b> {html.escape(format_ist_timestamp(event.detected_at))}",
        f"<b>Portal link:</b> {html.escape(config.portal_url)}",
    ]
    return "\n".join(lines)


def format_event_message(
    event: ChangeEvent,
    config: TrackerConfig,
    *,
    filter_result: Optional[FilterResult] = None,
) -> str:
    if event.entity_type == "internship":
        return format_internship_alert(event, config, filter_result=filter_result)
    return format_company_alert(event, config)


class _SimpleHttpResponse:
    """Minimal HTTP response wrapper compatible with stdlib urllib and test mocks."""

    def __init__(self, status_code: int, body_text: str) -> None:
        self.status_code = status_code
        self._body_text = body_text

    def json(self) -> dict[str, Any]:
        return json.loads(self._body_text)


def _urllib_post(url: str, *, json_payload: dict[str, Any], timeout: int = 15) -> _SimpleHttpResponse:
    encoded = json.dumps(json_payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=encoded,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return _SimpleHttpResponse(resp.status, resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        body = err.read().decode("utf-8", errors="replace") if err.fp else "{}"
        return _SimpleHttpResponse(err.code, body)


class TelegramNotifier:
    """Telegram Bot API sender with SQLite deduplication."""

    def __init__(
        self,
        config: TrackerConfig,
        db: Database,
        *,
        post_fn: Optional[Callable[..., Any]] = None,
    ) -> None:
        self.config = config
        self.db = db
        self._post = post_fn or (
            lambda u, json=None, timeout=15: _urllib_post(
                u, json_payload=json or {}, timeout=timeout
            )
        )

    def is_configured(self) -> bool:
        return bool(
            self.config.telegram_enabled
            and self.config.telegram_bot_token
            and self.config.telegram_chat_id
        )

    def _send_raw_html(self, text: str) -> tuple[bool, Optional[str]]:
        if not self.config.telegram_enabled:
            return False, "telegram_disabled"
        if not self.config.telegram_bot_token or not self.config.telegram_chat_id:
            return False, "telegram_not_configured"

        url = f"https://api.telegram.org/bot{self.config.telegram_bot_token}/sendMessage"
        payload = {
            "chat_id": self.config.telegram_chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        try:
            response = self._post(url, json=payload, timeout=15)
        except Exception as exc:  # noqa: BLE001
            reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
            if isinstance(reason, (ConnectionRefusedError, socket.gaierror)):
                return False, f"Connection not established: {type(reason).__name__}"
            return False, f"Network error: {type(exc).__name__}"

        if response.status_code == 429:
            try:
                retry = max(1, int(response.json().get("parameters", {}).get("retry_after", 60)))
            except (ValueError, TypeError, AttributeError):
                retry = 60
            self.db.set_state("telegram_retry_not_before", (datetime.now(timezone.utc) + timedelta(seconds=retry)).isoformat())
        if response.status_code != 200:
            return False, f"Telegram API HTTP {response.status_code}"

        try:
            data = response.json()
            if not data.get("ok", False):
                return False, f"Telegram API error: {data.get('description', 'unknown')}"
        except ValueError:
            return False, "Invalid JSON from Telegram API"

        return True, None

    @staticmethod
    def eligible_dedupe_key(internship_id: int, period: int = 1) -> str:
        return period_key(internship_id, period)

    def _retry_allowed(self) -> bool:
        until = self.db.get_state("telegram_retry_not_before")
        return not until or datetime.now(timezone.utc) >= datetime.fromisoformat(until)

    def _send_periods(self, states: list[dict], message: str) -> bool:
        if not states or not self.is_configured() or not self._retry_allowed():
            return False
        if len(message) > TELEGRAM_MAX_LENGTH:
            logger.error("Eligibility alert exceeds Telegram limit; kept pending for review.")
            return False
        # Reserve the entire message before HTTP; a crash in flight is ambiguous.
        with self.db.transaction():
            for state in states:
                if not self.db.set_delivery(state["internship_id"], state["period"], "sending", expected="pending"):
                    raise RuntimeError("Eligibility delivery claim changed unexpectedly")
        ok, err = self._send_raw_html(message)
        ambiguous = bool(err and (err.startswith("Network error") or err == "Invalid JSON from Telegram API"))
        status = "sent" if ok else ("uncertain" if ambiguous else "failed")
        delivery = "sent" if ok else ("uncertain" if ambiguous else "pending")
        with self.db.transaction():
            for state in states:
                self.db.record_notification(dedupe_key=period_key(state["internship_id"], state["period"]),
                    event_id=state["event_id"], channel="telegram", status=status, message_text=message, error_message=err)
                self.db.set_delivery(state["internship_id"], state["period"], delivery, expected="sending")
        if not ok:
            logger.warning("Telegram eligibility delivery %s (%s); %s.", status, err,
                           "requires receipt review" if ambiguous else "will retry while eligible")
        return ok

    def _event_for_state(self, state: dict, rec: InternshipRecord, company: Optional[CompanyRecord]) -> ChangeEvent:
        stored = self.db.get_change_event(state["event_id"]) if state["event_id"] is not None else None
        return ChangeEvent(entity_type="internship", entity_id=rec.id,
            event_type=stored["event_type"] if stored else "INTERNSHIP_BECAME_ELIGIBLE",
            summary=stored["summary"] if stored else "Eligible internship",
            dedupe_key=period_key(rec.id, state["period"]),
            detected_at=stored["detected_at"] if stored else state["updated_at"], internship=rec, company=company)

    def _send_group(self, company: CompanyRecord, items: list[tuple[dict, InternshipRecord, FilterResult]],
                    detected_at: str, scrutiny_clearance: bool) -> int:
        # Split instead of marking omitted internships as sent when a long message is truncated.
        sent = 0
        chunk = []
        def render(group):
            return format_company_clearance_alert(company, [(r, f) for _, r, f in group],
                self.config, detected_at, scrutiny_clearance=scrutiny_clearance)
        def send(group):
            message = render(group)
            if "more eligible internship(s) on portal" in message:
                state, rec, f = group[0]
                message = format_internship_alert(self._event_for_state(state, rec, company), self.config, filter_result=f)
            return int(self._send_periods([state for state, _, _ in group], message))
        for item in items:
            trial = chunk + [item]
            if chunk and "more eligible internship(s) on portal" in render(trial):
                sent += send(chunk)
                chunk = [item]
            else:
                chunk = trial
        if chunk:
            sent += send(chunk)
        return sent

    def deliver_pending(self, *, only: Optional[set[tuple[int, int]]] = None) -> int:
        """One attempt per pending period per cycle; recheck eligibility before sending."""
        sent = 0
        groups = {}
        for state in self.db.pending_eligibilities():
            if only is not None and (state["internship_id"], state["period"]) not in only:
                continue
            rec = self.db.get_internship(state["internship_id"])
            if rec is None:
                continue
            company = self.db.get_company_for_internship(rec)
            result = evaluate_internship_filter(rec, self.config, company=company)
            if not result.should_notify:
                if result.exclusion_reason != "company_scrutiny_unknown":
                    self.db.store_eligibility(rec.id, period=state["period"], eligible=False,
                        reason=result.exclusion_reason, delivery="closed")
                continue
            if self.db.is_suspect_stale(rec.id):
                logger.debug("Deferring stale cached internship %s until it is observed again.", rec.id)
                continue
            if company and state["company_group_id"] == company.id:
                groups.setdefault(company.id, (company, []))[1].append((state, rec, result))
            else:
                event = self._event_for_state(state, rec, company)
                message = format_internship_alert(event, self.config, filter_result=result)
                sent += int(self._send_periods([state], message))
        for company, items in groups.values():
            events = [self._event_for_state(state, rec, company) for state, rec, _ in items]
            scrutiny = any("previously: company_under_scrutiny" in event.summary for event in events)
            sent += self._send_group(company, items, min(event.detected_at for event in events), scrutiny)
        return sent

    def _ensure_direct_period(self, internship_id: int, event_id: int, group: Optional[int] = None) -> Optional[dict]:
        # Compatibility for callers supplying an already-verified actionable event.
        state = self.db.eligibility_state(internship_id)
        if state is None:
            self.db.store_eligibility(internship_id, period=1, eligible=True, reason=None,
                                      delivery="pending", event_id=event_id, company_group_id=group)
            state = self.db.eligibility_state(internship_id)
        return state if state and state["eligible"] and state["delivery"] == "pending" else None

    def notify_event(self, event_id: int, event: ChangeEvent, *, filter_result: Optional[FilterResult] = None) -> bool:
        if (event.is_baseline or event.entity_type != "internship"
                or event.event_type not in {"NEW_INTERNSHIP", "INTERNSHIP_BECAME_ELIGIBLE"}
                or (filter_result and not filter_result.should_notify)):
            return False
        state = self._ensure_direct_period(event.entity_id, event_id)
        return bool(state and self._send_periods([state], format_event_message(event, self.config, filter_result=filter_result)))

    def notify_company_clearance(self, event_id: int, company: CompanyRecord,
                                 eligible_items: list[tuple[InternshipRecord, FilterResult]], detected_at: str) -> bool:
        items = []
        for rec, result in eligible_items:
            if result.should_notify:
                state = self._ensure_direct_period(rec.id, event_id, company.id)
                if state:
                    items.append((state, rec, result))
        return bool(items and self._send_group(company, items, detected_at, True))

    def send_system_alert(
        self,
        title: str,
        details: str,
        *,
        dedupe_key: Optional[str] = None,
    ) -> bool:
        """Send an operational/auth alert (e.g., session expired or monitoring cutoff)."""
        if dedupe_key and self.db.has_notification_been_sent(dedupe_key):
            return False

        text = (
            f"<b>{html.escape(title)}</b>\n"
            f"{html.escape(details)}\n"
            f"<b>Time:</b> {html.escape(format_ist_timestamp(utc_now_iso()))}\n"
            f"<b>Portal:</b> {html.escape(self.config.portal_url)}"
        )
        ok, err = self._send_raw_html(text)
        if dedupe_key:
            self.db.record_notification(
                dedupe_key=dedupe_key,
                event_id=None,
                channel="telegram",
                status="sent" if ok else "failed",
                message_text=text,
                error_message=err,
            )
        return ok

    def send_test_message(self) -> tuple[bool, Optional[str]]:
        """Send a test notification to confirm Telegram credentials."""
        text = (
            "<b>VTU Internship Tracker — Test Alert</b>\n"
            "Telegram notifications are configured and working.\n"
            f"<b>Time:</b> {html.escape(format_ist_timestamp(utc_now_iso()))}\n"
            f"<b>Portal:</b> {html.escape(self.config.portal_url)}"
        )
        return self._send_raw_html(text)
