"""Telegram Bot API notifier with IST timestamps, consolidated clearance alerts, and deduplication."""

from __future__ import annotations

import hashlib
import html
import json
import logging
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from vtu_tracker.config import TrackerConfig
from vtu_tracker.db import Database
from vtu_tracker.filters import FilterResult, normalize_internship_type, parse_fee_amount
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
            return False, f"Network error: {type(exc).__name__}"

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
    def eligible_dedupe_key(internship_id: int) -> str:
        return f"internship_eligible:{internship_id}"

    def notify_event(
        self,
        event_id: int,
        event: ChangeEvent,
        *,
        filter_result: Optional[FilterResult] = None,
    ) -> bool:
        """
        Send Telegram alert for an actionable internship ChangeEvent unless baseline or already sent.
        Records both event.dedupe_key and internship_eligible:{id} to prevent cross-trigger duplicates.
        """
        if event.is_baseline:
            return False

        if self.db.has_notification_been_sent(event.dedupe_key):
            logger.debug("Skipping duplicate notification for %s", event.dedupe_key)
            return False

        if event.entity_type == "internship":
            elig_key = self.eligible_dedupe_key(event.entity_id)
            if self.db.has_notification_been_sent(elig_key):
                logger.debug("Skipping already-notified eligible internship %s", elig_key)
                return False

        message = format_event_message(event, self.config, filter_result=filter_result)
        ok, err = self._send_raw_html(message)
        status = (
            "sent"
            if ok
            else ("skipped" if err in {"telegram_disabled", "telegram_not_configured"} else "failed")
        )
        self.db.record_notification(
            dedupe_key=event.dedupe_key,
            event_id=event_id,
            channel="telegram",
            status=status,
            message_text=message,
            error_message=err,
        )
        if ok and event.entity_type == "internship":
            self.db.record_notification(
                dedupe_key=self.eligible_dedupe_key(event.entity_id),
                event_id=event_id,
                channel="telegram",
                status="sent",
                message_text=message,
                error_message=None,
            )
        if not ok and status == "failed":
            logger.error("Failed sending Telegram notification (%s): %s", event.dedupe_key, err)
        return ok

    def notify_company_clearance(
        self,
        event_id: int,
        company: CompanyRecord,
        eligible_items: list[tuple[InternshipRecord, FilterResult]],
        detected_at: str,
    ) -> bool:
        """
        Send one consolidated notification for a company that cleared scrutiny and has
        eligible unnotified Free/Stipend internships.
        """
        if not eligible_items:
            return False

        unnotified = [
            (rec, f_res)
            for rec, f_res in eligible_items
            if not self.db.has_notification_been_sent(self.eligible_dedupe_key(rec.id))
        ]
        if not unnotified:
            logger.debug(
                "All eligible internships for cleared company id=%s were already notified; suppressing duplicate alert.",
                company.id,
            )
            return False

        ids_sig = ",".join(str(rec.id) for rec, _ in sorted(unnotified, key=lambda x: x[0].id))
        digest = hashlib.sha256(ids_sig.encode("utf-8")).hexdigest()[:12]
        dedupe_key = f"company:{company.id}:scrutiny_cleared:{digest}"
        if self.db.has_notification_been_sent(dedupe_key):
            return False

        message = format_company_clearance_alert(company, unnotified, self.config, detected_at)
        ok, err = self._send_raw_html(message)
        status = (
            "sent"
            if ok
            else ("skipped" if err in {"telegram_disabled", "telegram_not_configured"} else "failed")
        )
        self.db.record_notification(
            dedupe_key=dedupe_key,
            event_id=event_id,
            channel="telegram",
            status=status,
            message_text=message,
            error_message=err,
        )
        if ok:
            for rec, _ in unnotified:
                self.db.record_notification(
                    dedupe_key=self.eligible_dedupe_key(rec.id),
                    event_id=event_id,
                    channel="telegram",
                    status="sent",
                    message_text=message,
                    error_message=None,
                )
        elif status == "failed":
            logger.error("Failed sending consolidated company clearance alert (%s): %s", dedupe_key, err)
        return ok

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
