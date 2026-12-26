"""End-to-end mocked tests for actionable-only notifications, eligibility transitions, suppression, and reconciliation."""

from dataclasses import replace
from datetime import date
from urllib.parse import parse_qs, urlparse

import pytest

from vtu_tracker.client import PortalApiClient, TrackerClientError
from vtu_tracker.config import TrackerConfig
from vtu_tracker.db import Database
from vtu_tracker.models import CompanyRecord, InternshipRecord
from vtu_tracker.monitor import (
    cmd_status,
    is_monitoring_past_end_date,
    run_baseline,
    run_monitoring_cycle,
)
from vtu_tracker.telegram_notifier import TelegramNotifier


class _MockTelegramResponse:
    def __init__(self, status_code=200):
        self.status_code = status_code

    def json(self):
        return {"ok": True}


def _make_config(tmp_path) -> TrackerConfig:
    return TrackerConfig(
        auth_mode="public",
        sqlite_db_path=tmp_path / "monitor.db",
        browser_profile_dir=tmp_path / "profile",
        log_file_path=tmp_path / "tracker.log",
        companies_endpoint="https://vtuapi.internyet.in/api/v2/companies",
        internships_server_filter_params=(),
        telegram_bot_token="123456:DUMMY",
        telegram_chat_id="42",
        telegram_enabled=True,
        request_delay_seconds=0.2,
        request_jitter_seconds=0.0,
        incremental_pages_per_check=1,
        reconcile_every_n_runs=0,
        filter_exclude_expired=True,
        filter_exclude_applied=True,
    )


def _comp_obj(
    name: str,
    slug: str,
    *,
    scrutiny: bool = False,
    status_label: str = "Published",
    app_enabled: bool = True,
) -> dict:
    return {
        "name": name,
        "slug": slug,
        "is_under_scrutiny": scrutiny,
        "is_application_enabled": app_enabled,
        "status": {"value": 2, "label": status_label},
    }


def test_baseline_stores_records_without_telegram_flood(tmp_path):
    cfg = _make_config(tmp_path)
    sent_messages = []

    internships_pages = {
        1: {
            "data": [
                {
                    "id": 1,
                    "title": "Marketing Intern",
                    "company": _comp_obj("Alpha", "alpha", scrutiny=False),
                    "deadline": "2026-12-31",
                    "fee": "0",
                    "type": "Free",
                    "total_positions": None,
                }
            ],
            "meta": {
                "pagination": {"total": 2, "current_page": 1, "last_page": 2},
                "links": {"next": "...?page=2"},
            },
        },
        2: {
            "data": [
                {
                    "id": 2,
                    "title": "Paid Bootcamp",
                    "company": _comp_obj("Beta", "beta", scrutiny=False),
                    "deadline": "2026-12-31",
                    "fee": "2500",
                    "type": "Paid",
                    "total_positions": 5,
                }
            ],
            "meta": {"pagination": {"total": 2, "current_page": 2, "last_page": 2}, "links": {}},
        },
    }
    companies_pages = {
        1: {
            "data": [
                {
                    "id": 10,
                    "name": "Alpha",
                    "slug": "alpha",
                    "is_under_scrutiny": True,
                    "status": {"value": 2, "label": "Published"},
                    "internships_count": 1,
                }
            ],
            "meta": {"pagination": {"total": 1, "current_page": 1, "last_page": 1}, "links": {}},
        }
    }

    def transport(url, _headers, _timeout):
        parsed = urlparse(url)
        page = int(parse_qs(parsed.query).get("page", ["1"])[0])
        if parsed.path.endswith("/internships"):
            return 200, {}, internships_pages[page]
        if parsed.path.endswith("/companies"):
            return 200, {}, companies_pages[page]
        return 404, {}, {}

    def post_fn(url, json=None, timeout=15):
        sent_messages.append(json["text"])
        return _MockTelegramResponse(200)

    with Database(cfg.sqlite_db_path) as db:
        client = PortalApiClient(cfg, sleep_fn=lambda _s: None, transport=transport)
        notifier = TelegramNotifier(cfg, db, post_fn=post_fn)
        res = run_baseline(cfg, db, client, notifier)

        assert res.status == "completed"
        assert res.new_internships == 2
        assert res.new_companies == 1
        assert res.notifications_sent == 0
        assert len(sent_messages) == 0
        assert db.get_state("baseline_completed") is True


def test_incremental_refuses_before_baseline(tmp_path):
    cfg = _make_config(tmp_path)
    with Database(cfg.sqlite_db_path) as db:
        client = PortalApiClient(cfg, sleep_fn=lambda _s: None, transport=lambda *_: (200, {}, {}))
        notifier = TelegramNotifier(cfg, db, post_fn=lambda *_, **__: _MockTelegramResponse(200))
        with pytest.raises(TrackerClientError, match="Baseline is not completed"):
            run_monitoring_cycle(cfg, db, client, notifier)


def test_actionable_only_notifications_and_suppressions(tmp_path):
    cfg = replace(_make_config(tmp_path), auth_mode="playwright")
    sent_messages = []
    state = {"phase": "baseline"}

    def transport(url, _headers, _timeout):
        parsed = urlparse(url)
        qs = parse_qs(parsed.query)
        page = int(qs.get("page", ["1"])[0])
        company_id_q = qs.get("company_id", [None])[0]

        if parsed.path.endswith("/internships") and company_id_q == "10":
            # Company #10 cleared scrutiny -> returns its existing #8 + brand-new #9 (also on page 2!)
            return 200, {}, {
                "data": [
                    {
                        "id": 8,
                        "title": "Cleared Existing Stipend",
                        "company": _comp_obj("Alpha", "alpha", scrutiny=False),
                        "deadline": "2026-12-31",
                        "fee": "0",
                        "stipend": "15000",
                        "type": "Stipend",
                        "slug": "10-cleared-existing",
                    },
                    {
                        "id": 9,
                        "title": "Simultaneous New Free",
                        "company": _comp_obj("Alpha", "alpha", scrutiny=False),
                        "deadline": "2026-12-31",
                        "fee": "0",
                        "type": "Free",
                        "slug": "10-simultaneous-new",
                    },
                ],
                "meta": {"pagination": {"current_page": 1, "last_page": 1}, "links": {}},
            }

        if parsed.path.endswith("/internships") and company_id_q == "20":
            # Company #20 cleared scrutiny -> only Paid internship (0 eligible!)
            return 200, {}, {
                "data": [
                    {
                        "id": 12,
                        "title": "Paid Only",
                        "company": _comp_obj("Beta", "beta", scrutiny=False),
                        "deadline": "2026-12-31",
                        "fee": "5000",
                        "type": "Paid",
                    }
                ],
                "meta": {"pagination": {"current_page": 1, "last_page": 1}, "links": {}},
            }

        if parsed.path.endswith("/internships"):
            if page == 1:
                return 200, {}, {
                    "data": [
                        {
                            "id": 1,
                            "title": "Old Free Intern",
                            "company": _comp_obj("OldCo", "oldco", scrutiny=False),
                            "deadline": "2026-12-31",
                            "fee": "0",
                            "type": "Free",
                        }
                    ],
                    "meta": {
                        "pagination": {"total": 2, "current_page": 1, "last_page": 2},
                        "links": {"next": "...?page=2"},
                    },
                }
            if page == 2:
                records = [
                    {
                        "id": 2,
                        "title": "Already Eligible Free",
                        "company": _comp_obj("OldCo", "oldco", scrutiny=False),
                        "deadline": "2026-12-31",
                        "fee": "0",
                        "type": "Free",
                        "work_mode": "Onsite",
                        "slug": "1-already-eligible",
                    },
                    {
                        "id": 8,
                        "title": "Cleared Existing Stipend",
                        "company": _comp_obj("Alpha", "alpha", scrutiny=(state["phase"] == "baseline")),
                        "deadline": "2026-12-31",
                        "fee": "0",
                        "stipend": "15000",
                        "type": "Stipend",
                        "slug": "10-cleared-existing",
                    },
                    {
                        "id": 13,
                        "title": "Fee Drops To Zero",
                        "company": _comp_obj("OldCo", "oldco", scrutiny=False),
                        "deadline": "2026-12-31",
                        "fee": "500" if state["phase"] == "baseline" else "0",
                        "type": "Free",
                        "slug": "1-fee-drops",
                    },
                ]
                if state["phase"] == "live":
                    # Generic metadata update on #2 -> MUST BE SUPPRESSED
                    records[0]["work_mode"] = "Remote"
                    records.extend(
                        [
                            # Rule 1/2: Eligible new Stipend internship -> NOTIFY
                            {
                                "id": 3,
                                "title": "Eligible New Stipend",
                                "company": _comp_obj("OldCo", "oldco", scrutiny=False),
                                "city": "Bengaluru",
                                "deadline": "2026-12-31",
                                "fee": None,
                                "stipend": "18000",
                                "type": "Stipend",
                                "work_mode": "Hybrid",
                                "slug": "1-eligible-new-stipend",
                            },
                            # Also seen on page 2, already covered by Company #10 consolidated clearance -> DEDUPLICATED
                            {
                                "id": 9,
                                "title": "Simultaneous New Free",
                                "company": _comp_obj("Alpha", "alpha", scrutiny=False),
                                "deadline": "2026-12-31",
                                "fee": "0",
                                "type": "Free",
                                "slug": "10-simultaneous-new",
                            },
                            # Under scrutiny company -> SUPPRESSED
                            {
                                "id": 11,
                                "title": "Under Scrutiny Free",
                                "company": _comp_obj("Gamma", "gamma", scrutiny=True),
                                "deadline": "2026-12-31",
                                "fee": "0",
                                "type": "Free",
                            },
                            # Paid -> SUPPRESSED
                            {
                                "id": 4,
                                "title": "Paid Training Program",
                                "company": _comp_obj("Beta", "beta", scrutiny=False),
                                "deadline": "2026-12-31",
                                "fee": "3000",
                                "type": "Paid",
                            },
                            # Already applied -> SUPPRESSED
                            {
                                "id": 7,
                                "title": "Already Applied Free",
                                "company": _comp_obj("Delta", "delta", scrutiny=False),
                                "deadline": "2026-12-31",
                                "fee": "0",
                                "type": "Free",
                                "internship_applied": True,
                            },
                        ]
                    )
                return 200, {}, {
                    "data": records,
                    "meta": {"pagination": {"current_page": 2, "last_page": 2}, "links": {}},
                }

        if parsed.path.endswith("/companies"):
            if state["phase"] == "baseline":
                comps = [
                    {
                        "id": 10,
                        "name": "Alpha",
                        "slug": "alpha",
                        "is_under_scrutiny": True,
                        "status": {"value": 2, "label": "Published"},
                        "internships_count": 1,
                    },
                    {
                        "id": 20,
                        "name": "Beta",
                        "slug": "beta",
                        "is_under_scrutiny": True,
                        "status": {"value": 2, "label": "Published"},
                        "internships_count": 1,
                    },
                    {
                        "id": 30,
                        "name": "Delta",
                        "slug": "delta",
                        "is_under_scrutiny": False,
                        "status": {"value": 2, "label": "Published"},
                        "internships_count": 5,
                    },
                ]
            else:
                comps = [
                    # Alpha clears scrutiny & has 2 eligible internships -> 1 consolidated alert
                    {
                        "id": 10,
                        "name": "Alpha",
                        "slug": "alpha",
                        "is_under_scrutiny": False,
                        "status": {"value": 2, "label": "Published"},
                        "internships_count": 2,
                    },
                    # Beta clears scrutiny & has 0 eligible internships -> SUPPRESSED
                    {
                        "id": 20,
                        "name": "Beta",
                        "slug": "beta",
                        "is_under_scrutiny": False,
                        "status": {"value": 2, "label": "Published"},
                        "internships_count": 1,
                    },
                    # Delta enters scrutiny, status Published->Re-submitted, count decreases -> SUPPRESSED
                    {
                        "id": 30,
                        "name": "Delta",
                        "slug": "delta",
                        "is_under_scrutiny": True,
                        "status": {"value": 4, "label": "Re-submitted"},
                        "internships_count": 2,
                    },
                    # New company without eligible internships -> SUPPRESSED
                    {
                        "id": 40,
                        "name": "Epsilon New",
                        "slug": "epsilon-new",
                        "is_under_scrutiny": False,
                        "status": {"value": 2, "label": "Published"},
                        "internships_count": 0,
                    },
                ]
            return 200, {}, {
                "data": comps,
                "meta": {"pagination": {"current_page": 1, "last_page": 1}, "links": {}},
            }
        return 404, {}, {}

    def post_fn(url, json=None, timeout=15):
        sent_messages.append(json["text"])
        return _MockTelegramResponse(200)

    with Database(cfg.sqlite_db_path) as db:
        client = PortalApiClient(cfg, sleep_fn=lambda _s: None, transport=transport)
        notifier = TelegramNotifier(cfg, db, post_fn=post_fn)

        base_res = run_baseline(cfg, db, client, notifier)
        assert base_res.status == "completed"
        assert len(sent_messages) == 0

        state["phase"] = "live"
        live_res = run_monitoring_cycle(cfg, db, client, notifier)
        assert live_res.status == "completed"

        # Expected notifications (EXACTLY 3):
        # 1) Consolidated alert for Alpha (#8 + #9)
        # 2) #13 became eligible (fee 500 -> 0)
        # 3) #3 new eligible Stipend internship
        # All others suppressed (Beta 0 eligible, Delta Re-submitted/entering scrutiny/count drop,
        # Epsilon new company, #2 generic work_mode update, #9 duplicate, #11 under scrutiny, #4 Paid, #7 applied)
        assert live_res.notifications_sent == 3
        assert len(sent_messages) == 3
        assert any("COMPANY CLEARED SCRUTINY" in m and "Cleared Existing Stipend" in m and "Simultaneous New Free" in m for m in sent_messages)
        assert any("FREE INTERNSHIP NOW ELIGIBLE" in m and "Fee Drops To Zero" in m for m in sent_messages)
        assert any("NEW STIPEND INTERNSHIP" in m and "Eligible New Stipend" in m for m in sent_messages)
        assert not any("Beta" in m for m in sent_messages)
        assert not any("Epsilon" in m for m in sent_messages)
        assert not any("Already Eligible Free" in m for m in sent_messages)
        assert not any("Under Scrutiny Free" in m for m in sent_messages)
        assert not any("Re-submitted" in m for m in sent_messages)

        # Verify suppressed changes were still recorded in SQLite change_events!
        rows = db._conn.execute("SELECT event_type FROM change_events WHERE is_baseline = 0").fetchall()
        recorded_types = {r[0] for r in rows}
        assert "COMPANY_STATUS_CHANGED" in recorded_types
        assert "COMPANY_INTERNSHIPS_COUNT_CHANGED" in recorded_types
        assert "COMPANY_SCRUTINY_CHANGED" in recorded_types
        assert "NEW_COMPANY" in recorded_types
        assert "INTERNSHIP_WORK_MODE_CHANGED" in recorded_types


def test_verified_server_side_type_filter_params_used_when_present(tmp_path):
    cfg = _make_config(tmp_path)
    requested_urls = []

    def transport(url, _headers, _timeout):
        requested_urls.append(url)
        return 200, {}, {
            "data": [],
            "meta": {"pagination": {"total": 0, "current_page": 1, "last_page": 1}, "links": {}},
        }

    with Database(cfg.sqlite_db_path) as db:
        db.set_state("baseline_completed", True)
        db.set_state(
            "verified_internship_type_filter_params",
            [{"type": "Free"}, {"type": "Stipend"}],
        )
        client = PortalApiClient(cfg, sleep_fn=lambda _s: None, transport=transport)
        notifier = TelegramNotifier(cfg, db, post_fn=lambda *_, **__: _MockTelegramResponse(200))
        res = run_monitoring_cycle(cfg, db, client, notifier)

        assert res.status == "completed"
        assert any("type=Free" in u for u in requested_urls)
        assert any("type=Stipend" in u for u in requested_urls)


def test_auth_failure_stops_monitoring_and_alerts(tmp_path):
    cfg = replace(_make_config(tmp_path), companies_endpoint=None)
    sent_messages = []

    def post_fn(url, json=None, timeout=15):
        sent_messages.append(json["text"])
        return _MockTelegramResponse(200)

    with Database(cfg.sqlite_db_path) as db:
        db.set_state("baseline_completed", True)
        db.set_state("internships_listing_order", "newest_first")

        client = PortalApiClient(
            cfg,
            sleep_fn=lambda _s: None,
            transport=lambda *_: (401, {}, {"message": "Expired"}),
        )
        notifier = TelegramNotifier(cfg, db, post_fn=post_fn)
        res = run_monitoring_cycle(cfg, db, client, notifier)

        assert res.status == "auth_failed"
        assert res.should_stop_daemon is True
        assert len(sent_messages) == 1
        assert "Access Restricted" in sent_messages[0]


def test_config_from_env_preserves_telegram_and_uses_public_defaults(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "TELEGRAM_BOT_TOKEN=999:KEEP_ME\n"
        "TELEGRAM_CHAT_ID=777888\n"
        "VTU_COMPANIES_ENDPOINT=\n"
        "INTERNSHIPS_SERVER_FILTER_PARAMS=\n"
        "VTU_INTERNSHIP_URL_TEMPLATE=\n",
        encoding="utf-8",
    )
    for k in (
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_CHAT_ID",
        "VTU_AUTH_MODE",
        "VTU_COMPANIES_ENDPOINT",
        "INTERNSHIPS_SERVER_FILTER_PARAMS",
        "VTU_INTERNSHIP_URL_TEMPLATE",
    ):
        monkeypatch.delenv(k, raising=False)

    cfg = TrackerConfig.from_env(env_file)
    assert cfg.auth_mode == "public"
    assert cfg.telegram_bot_token == "999:KEEP_ME"
    assert cfg.telegram_chat_id == "777888"
    assert cfg.companies_endpoint == "https://vtuapi.internyet.in/api/v2/companies"
    assert cfg.internships_server_filter_params == (
        {"internship_type": "Free"},
        {"internship_type": "Stipend"},
    )
    assert cfg.internship_url_template == "https://vtu.internyet.in/internships/{slug}"
    assert cfg.monitoring_end_date == date(2026, 12, 31)
    assert cfg.poll_interval_seconds == 300
    assert cfg.reconcile_every_n_runs == 1
    assert cfg.prioritize_company_reconciliation is True


def test_public_mode_treats_internship_applied_as_unknown_and_respects_end_date(tmp_path):
    cfg = replace(_make_config(tmp_path), companies_endpoint=None)
    sent_messages = []

    def transport(url, _headers, _timeout):
        return 200, {}, {
            "data": [
                {
                    "id": 9001,
                    "title": "Public Free Listing",
                    "company": _comp_obj("PublicCo", "public-co", scrutiny=False),
                    "deadline": "2026-12-31",
                    "fee": "0",
                    "type": "Free",
                    "slug": "9001-public-free",
                    "internship_applied": False,
                }
            ],
            "meta": {"pagination": {"current_page": 1, "last_page": 1}, "links": {}},
        }

    def post_fn(url, json=None, timeout=15):
        sent_messages.append(json["text"])
        return _MockTelegramResponse(200)

    with Database(cfg.sqlite_db_path) as db:
        db.set_state("baseline_completed", True)
        db.set_state("internships_listing_order", "single_page")
        client = PortalApiClient(cfg, sleep_fn=lambda _s: None, transport=transport)
        notifier = TelegramNotifier(cfg, db, post_fn=post_fn)
        res = run_monitoring_cycle(cfg, db, client, notifier)
        assert res.status == "completed"
        stored = db.get_internship(9001)
        assert stored is not None
        assert stored.internship_applied is None
        assert len(sent_messages) == 1

    assert is_monitoring_past_end_date(cfg, today=date(2026, 12, 31)) is False
    assert is_monitoring_past_end_date(cfg, today=date(2027, 1, 1)) is True


def test_cmd_status_prints_sqlite_breakdowns_without_api_calls(tmp_path, capsys):
    cfg = _make_config(tmp_path)
    with Database(cfg.sqlite_db_path) as db:
        db.upsert_company(
            CompanyRecord.from_api(
                {
                    "id": 10,
                    "name": "Alpha",
                    "slug": "alpha",
                    "is_under_scrutiny": True,
                    "status": {"value": 1, "label": "Under Review"},
                }
            )
        )
        db.upsert_internship(
            InternshipRecord.from_api(
                {
                    "id": 200,
                    "title": "Free Role",
                    "type": "Free",
                    "company": {"name": "Alpha", "slug": "alpha"},
                }
            )
        )
        rc = cmd_status(cfg, db)
        assert rc == 0

    out = capsys.readouterr().out
    assert "Total Free internships: 1" in out
    assert "Total Stipend internships: 0" in out
    assert "Total companies stored: 1" in out
    assert "Companies under scrutiny: 1" in out
    assert "Companies not under scrutiny: 0" in out
    assert "Companies with unknown scrutiny status: 0" in out
    assert "Under Review: 1" in out
    assert "Under scrutiny: Free=1, Stipend=0" in out


def test_cmd_status_displays_per_filter_listing_orders(tmp_path, capsys):
    cfg = replace(
        _make_config(tmp_path),
        internships_server_filter_params=(
            {"internship_type": "Free"},
            {"internship_type": "Stipend"},
        ),
    )
    with Database(cfg.sqlite_db_path) as db:
        db.set_state("internships_listing_order:filter_0", "newest_first")
        db.set_state("internships_listing_order:filter_1", "newest_first")
        db.set_state("companies_listing_order", "newest_first")
        rc = cmd_status(cfg, db)
        assert rc == 0

    out = capsys.readouterr().out
    assert "Internships listing order: Free=newest_first, Stipend=newest_first" in out
    assert "Companies listing order: newest_first" in out


def test_reconcile_covers_older_companies_and_internships_within_budget(tmp_path):
    cfg = TrackerConfig(
        auth_mode="public",
        sqlite_db_path=tmp_path / "reconcile.db",
        log_file_path=tmp_path / "reconcile.log",
        companies_endpoint="https://vtuapi.internyet.in/api/v2/companies",
        internships_server_filter_params=(
            {"internship_type": "Free"},
            {"internship_type": "Stipend"},
        ),
        telegram_bot_token="123456:DUMMY",
        telegram_chat_id="42",
        telegram_enabled=True,
        request_delay_seconds=0.2,
        request_jitter_seconds=0.0,
        max_requests_per_run=25,
        incremental_pages_per_check=3,
        reconcile_every_n_runs=1,
        reconcile_pages_per_run=15,
    )
    sent_messages = []

    def transport(url, _headers, _timeout):
        parsed = urlparse(url)
        qs = parse_qs(parsed.query)
        page = int(qs.get("page", ["1"])[0])
        itype = qs.get("internship_type", [None])[0]
        comp_id_q = qs.get("company_id", [None])[0]

        if parsed.path.endswith("/internships") and comp_id_q == "8001":
            return 200, {}, {
                "data": [
                    {
                        "id": 8801,
                        "title": "Cleared Company Stipend",
                        "company": _comp_obj("Older Scrutiny Co", "older-scrutiny-co", scrutiny=False),
                        "deadline": "2026-12-31",
                        "fee": "0",
                        "stipend": "20000",
                        "type": "Stipend",
                        "slug": "8001-cleared-stipend",
                    }
                ],
                "meta": {"pagination": {"current_page": 1, "last_page": 1}, "links": {}},
            }

        if parsed.path.endswith("/internships"):
            total_pages = 43 if itype == "Free" else 16
            records = []
            if itype == "Free" and page == 4:
                # Older internship transitions from fee=500 -> fee=0 (becomes eligible!)
                records.append(
                    {
                        "id": 7001,
                        "title": "Older Free Internship",
                        "company": _comp_obj("OlderCo", "older-co", scrutiny=False),
                        "deadline": "2026-12-31",
                        "fee": "0",
                        "type": "Free",
                        "slug": "70-older-free",
                    }
                )
            return 200, {}, {
                "data": records,
                "meta": {"pagination": {"current_page": page, "last_page": total_pages}, "links": {}},
            }

        if parsed.path.endswith("/companies"):
            records = []
            if page == 4:
                records.append(
                    {
                        "id": 8001,
                        "name": "Older Scrutiny Co",
                        "slug": "older-scrutiny-co",
                        "is_under_scrutiny": False,
                        "status": {"value": 2, "label": "Published"},
                        "internships_count": 1,
                    }
                )
            return 200, {}, {
                "data": records,
                "meta": {"pagination": {"current_page": page, "last_page": 74}, "links": {}},
            }
        return 404, {}, {}

    def post_fn(url, json=None, timeout=15):
        sent_messages.append(json["text"])
        return _MockTelegramResponse(200)

    with Database(cfg.sqlite_db_path) as db:
        db.set_state("baseline_completed", True)
        db.set_state("internships_listing_order:filter_0", "newest_first")
        db.set_state("internships_listing_order:filter_1", "newest_first")
        db.set_state("companies_listing_order", "newest_first")

        db.upsert_internship(
            InternshipRecord(
                id=7001,
                title="Older Free Internship",
                company_name="OlderCo",
                deadline="2026-12-31",
                fee="500",
                type="Free",
                raw_data={
                    "id": 7001,
                    "fee": "500",
                    "type": "Free",
                    "company": _comp_obj("OlderCo", "older-co", scrutiny=False),
                },
            )
        )
        db.upsert_company(
            CompanyRecord(
                id=8001,
                name="Older Scrutiny Co",
                slug="older-scrutiny-co",
                is_under_scrutiny=True,
                status="Under Review",
                internships_count=1,
            )
        )

        client = PortalApiClient(cfg, sleep_fn=lambda _s: None, transport=transport)
        notifier = TelegramNotifier(cfg, db, post_fn=post_fn)
        res = run_monitoring_cycle(cfg, db, client, notifier)

        assert res.status == "completed"
        # 9 incremental + 15 reconcile + 1 company_id=8001 lookup = 25 <= max_requests_per_run=25
        assert res.requests_made == 25
        assert db.get_state("internships_reconcile_cursor:filter_0") == 6
        assert db.get_state("internships_reconcile_cursor:filter_1") == 5
        assert db.get_state("companies_reconcile_cursor") == 16
        assert res.notifications_sent == 2
        assert any("FREE INTERNSHIP NOW ELIGIBLE" in m and "Older Free Internship" in m for m in sent_messages)
        assert any("COMPANY CLEARED SCRUTINY" in m and "Cleared Company Stipend" in m for m in sent_messages)
