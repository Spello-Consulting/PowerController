"""Tests for TeslaMate data-health alerting (issue #131).

These exercise ``Controller._check_teslamate_data_health`` against a lightweight stub ``self``,
asserting which notifiable issues are raised/cleared under each condition, plus the
``get_latest_data_timestamp`` DB helper's None/convert handling.
"""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace
from unittest.mock import MagicMock

import controller
from controller import PowerController
from sc_foundation import DateHelper


class _StubConfig:
    """Minimal config stub: returns the supplied default for any get()."""

    def get(self, *_args, default=None):  # noqa: D102
        return default


def _make_stub(**overrides):
    """Build a stub ``self`` with the attributes the health check reads."""
    stub = SimpleNamespace(
        tesla_import_enabled=True,
        tesla_health_alert_enabled=True,
        tesla_max_data_age_hours=36,
        tesla_last_health_check=None,
        report_critical_errors_delay=None,
        config=_StubConfig(),
        logger=MagicMock(),
    )
    for key, value in overrides.items():
        setattr(stub, key, value)
    return stub


def _run(stub):
    PowerController._check_teslamate_data_health(stub)  # noqa: SLF001


def _issue_types(mock_method):
    """Return the set of issue_type values a report/clear mock was called with."""
    return {call.kwargs.get("issue_type") for call in mock_method.call_args_list}


# ---------------------------------------------------------------------------
# Fresh / stale / recovery
# ---------------------------------------------------------------------------

def test_fresh_data_raises_no_stale_alert(monkeypatch):
    stub = _make_stub()
    fresh = DateHelper.now() - dt.timedelta(hours=1)
    monkeypatch.setattr(controller, "get_latest_teslamate_timestamp", lambda *a, **k: fresh, raising=False)

    _run(stub)

    assert "Stale data" not in _issue_types(stub.logger.report_notifiable_issue)
    # Reachable + fresh -> both issue types are cleared (recovery path).
    assert "Stale data" in _issue_types(stub.logger.clear_notifiable_issue)
    assert "Database unreachable" in _issue_types(stub.logger.clear_notifiable_issue)


def test_stale_data_raises_warning(monkeypatch):
    stub = _make_stub()
    stale = DateHelper.now() - dt.timedelta(hours=50)
    monkeypatch.setattr(controller, "get_latest_teslamate_timestamp", lambda *a, **k: stale, raising=False)

    _run(stub)

    assert "Stale data" in _issue_types(stub.logger.report_notifiable_issue)
    stub.logger.report_notifiable_issue.assert_called_once()
    # The entity is consistent for report and (unreachable) clear.
    assert stub.logger.report_notifiable_issue.call_args.kwargs["entity"] == "TeslaMate integration"


def test_just_within_threshold_is_not_stale(monkeypatch):
    stub = _make_stub(tesla_max_data_age_hours=36)
    latest = DateHelper.now() - dt.timedelta(hours=35, minutes=59)
    monkeypatch.setattr(controller, "get_latest_teslamate_timestamp", lambda *a, **k: latest, raising=False)

    _run(stub)

    assert "Stale data" not in _issue_types(stub.logger.report_notifiable_issue)
    assert "Stale data" in _issue_types(stub.logger.clear_notifiable_issue)


def test_recovery_clears_stale_after_data_returns(monkeypatch):
    stub = _make_stub()

    stale = DateHelper.now() - dt.timedelta(hours=50)
    monkeypatch.setattr(controller, "get_latest_teslamate_timestamp", lambda *a, **k: stale, raising=False)
    _run(stub)
    assert "Stale data" in _issue_types(stub.logger.report_notifiable_issue)

    # Data returns on the next cycle; reset the cadence gate so the check runs again.
    stub.tesla_last_health_check = None
    fresh = DateHelper.now()
    monkeypatch.setattr(controller, "get_latest_teslamate_timestamp", lambda *a, **k: fresh, raising=False)
    _run(stub)
    assert "Stale data" in _issue_types(stub.logger.clear_notifiable_issue)


# ---------------------------------------------------------------------------
# Unreachable / empty DB
# ---------------------------------------------------------------------------

def test_connection_error_raises_unreachable(monkeypatch):
    stub = _make_stub()

    def _boom(*_a, **_k):
        raise ConnectionError("no route to host")

    monkeypatch.setattr(controller, "get_latest_teslamate_timestamp", _boom, raising=False)

    _run(stub)

    assert "Database unreachable" in _issue_types(stub.logger.report_notifiable_issue)
    # We returned before evaluating staleness, so no Stale-data clear happened.
    assert "Stale data" not in _issue_types(stub.logger.clear_notifiable_issue)


def test_empty_database_is_not_stale(monkeypatch):
    stub = _make_stub()
    monkeypatch.setattr(controller, "get_latest_teslamate_timestamp", lambda *a, **k: None, raising=False)

    _run(stub)

    # Reachable -> unreachable alert cleared, but no stale alert either way.
    assert "Database unreachable" in _issue_types(stub.logger.clear_notifiable_issue)
    assert stub.logger.report_notifiable_issue.call_count == 0
    assert "Stale data" not in _issue_types(stub.logger.clear_notifiable_issue)


# ---------------------------------------------------------------------------
# Disabled paths
# ---------------------------------------------------------------------------

def test_health_alert_disabled_is_noop(monkeypatch):
    stub = _make_stub(tesla_health_alert_enabled=False)
    probe = MagicMock(side_effect=AssertionError("should not query when disabled"))
    monkeypatch.setattr(controller, "get_latest_teslamate_timestamp", probe, raising=False)

    _run(stub)

    probe.assert_not_called()
    stub.logger.report_notifiable_issue.assert_not_called()
    stub.logger.clear_notifiable_issue.assert_not_called()


def test_teslamate_disabled_is_noop(monkeypatch):
    stub = _make_stub(tesla_import_enabled=False)
    probe = MagicMock(side_effect=AssertionError("should not query when TeslaMate disabled"))
    monkeypatch.setattr(controller, "get_latest_teslamate_timestamp", probe, raising=False)

    _run(stub)

    probe.assert_not_called()
    stub.logger.report_notifiable_issue.assert_not_called()


def test_cadence_gate_skips_second_immediate_check(monkeypatch):
    stub = _make_stub()
    stale = DateHelper.now() - dt.timedelta(hours=50)
    monkeypatch.setattr(controller, "get_latest_teslamate_timestamp", lambda *a, **k: stale, raising=False)

    _run(stub)
    first_count = stub.logger.report_notifiable_issue.call_count
    # Immediate second call: within RefreshInterval, so it should be gated out.
    _run(stub)
    assert stub.logger.report_notifiable_issue.call_count == first_count


# ---------------------------------------------------------------------------
# DB helper
# ---------------------------------------------------------------------------

def _fake_db_with_row(row):
    from teslamate_charge_importer.db import TeslaMateDb

    db = TeslaMateDb(cfg=MagicMock())
    fake_cur = MagicMock()
    fake_cur.fetchone.return_value = row
    cursor_cm = MagicMock()
    cursor_cm.__enter__.return_value = fake_cur
    fake_conn = MagicMock()
    fake_conn.cursor.return_value = cursor_cm
    conn_cm = MagicMock()
    conn_cm.__enter__.return_value = fake_conn
    db.connect = lambda: conn_cm  # type: ignore[method-assign]
    return db


def test_db_latest_timestamp_none_when_empty():
    db = _fake_db_with_row((None,))
    assert db.get_latest_data_timestamp() is None


def test_db_latest_timestamp_converts_naive_to_local():
    naive_utc = dt.datetime(2026, 12, 2, 3, 30, 0)  # TeslaMate stores naive UTC
    db = _fake_db_with_row((naive_utc,))

    result = db.get_latest_data_timestamp(convert_to_local=True)

    assert result is not None
    assert result.tzinfo is not None
    # Same instant, just expressed in local time.
    assert result == naive_utc.replace(tzinfo=dt.UTC)
