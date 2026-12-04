"""Tests for temp-probe reporting: the last-valid grace in logging and the Data API (Issue 133).

These exercise the controller wiring that consumes
``TempProbeAverager.get_last_valid_temperature`` — the part that keeps a probe's last good
reading visible for the ``TempProbeLogging.LastReadingWithinMinutes`` grace period after its
output switches off, and then drops it to N/A. The averager itself is faked so these tests
cover only the controller's grace logic and the parity between the logger and the Data API.

Strategy (mirrors test_state_save.py): build a ``PowerController`` with ``object.__new__`` and
set just the attributes the methods under test touch, with a fixed clock patched onto
``DateHelper.now``.
"""

from __future__ import annotations

# This test module exercises private controller internals and lives outside a package.
# ruff: noqa: INP001, SLF001
import datetime as dt
import sys
from pathlib import Path
from threading import Lock
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import controller as controller_module
from controller import PowerController

FIXED_NOW = dt.datetime(2026, 1, 1, 12, 0, 0, tzinfo=dt.timezone.utc)
PROBE_ID = 1


@pytest.fixture
def fixed_clock(monkeypatch):
    """Freeze DateHelper.now() at FIXED_NOW for the controller module."""
    monkeypatch.setattr(controller_module.DateHelper, "now", lambda tzinfo=None: FIXED_NOW)  # noqa: ARG005
    return FIXED_NOW


class _FakeAverager:
    """Minimal stand-in exposing only get_last_valid_temperature.

    Deliberately a plain class (not a MagicMock) so that a mistaken call to
    get_current_temperature would raise AttributeError rather than pass silently.
    """

    def __init__(self, temperature: float | None, valid_time: dt.datetime | None):
        self._temperature = temperature
        self._valid_time = valid_time
        self.probe_ids: list[int] = []

    def get_last_valid_temperature(self, view, probe_id):  # noqa: ANN001, ANN201, ARG002
        self.probe_ids.append(probe_id)
        return self._temperature, self._valid_time


def _make_view() -> MagicMock:
    view = MagicMock()
    view.get_temp_probe_id.return_value = PROBE_ID
    view.get_temp_probe_reading_time.return_value = FIXED_NOW
    return view


# ---------------------------------------------------------------------------
# _apply_last_reading_grace (shared by the logger and the Data API)
# ---------------------------------------------------------------------------


class TestApplyLastReadingGrace:
    @staticmethod
    def _ctl(grace_minutes):
        ctl = object.__new__(PowerController)
        ctl.temp_probe_logging = {"last_reading_within_minutes": grace_minutes}
        return ctl

    def test_none_temperature_passes_through(self):
        ctl = self._ctl(5)
        assert ctl._apply_last_reading_grace(None, FIXED_NOW, FIXED_NOW) is None

    def test_none_valid_time_keeps_temperature(self):
        # No timestamp to age against (e.g. averaging disabled with no reading time): keep it.
        ctl = self._ctl(5)
        assert ctl._apply_last_reading_grace(24.5, None, FIXED_NOW) == 24.5

    def test_grace_disabled_keeps_old_reading(self):
        ctl = self._ctl(0)
        old = FIXED_NOW - dt.timedelta(hours=10)
        assert ctl._apply_last_reading_grace(24.5, old, FIXED_NOW) == 24.5

    def test_within_grace_keeps_reading(self):
        ctl = self._ctl(5)
        recent = FIXED_NOW - dt.timedelta(minutes=2)
        assert ctl._apply_last_reading_grace(24.5, recent, FIXED_NOW) == 24.5

    def test_at_grace_boundary_keeps_reading(self):
        # Exactly at the limit is within grace (strictly-greater-than invalidates).
        ctl = self._ctl(5)
        boundary = FIXED_NOW - dt.timedelta(minutes=5)
        assert ctl._apply_last_reading_grace(24.5, boundary, FIXED_NOW) == 24.5

    def test_past_grace_invalidates(self):
        ctl = self._ctl(5)
        stale = FIXED_NOW - dt.timedelta(minutes=10)
        assert ctl._apply_last_reading_grace(24.5, stale, FIXED_NOW) is None


# ---------------------------------------------------------------------------
# _log_temp_probes
# ---------------------------------------------------------------------------


def _log_controller(averager: _FakeAverager, grace_minutes: int, probes: list[dict]) -> PowerController:
    ctl = object.__new__(PowerController)
    ctl.logger = MagicMock()
    ctl.temp_probe_averager = averager
    ctl.temp_probe_logging = {
        "enabled": True,
        "probes": probes,
        "logging_interval": 60,
        "last_reading_within_minutes": grace_minutes,
        "saved_state_file_max_days": 0,  # skip history append
        "history_data_file_name": "",  # skip CSV
        "history_data_file_max_days": 0,
        "last_log_time": None,
        "history": [],
    }
    return ctl


class TestLogTempProbes:
    def test_logs_last_valid_value_within_grace(self, fixed_clock):
        averager = _FakeAverager(24.5, FIXED_NOW - dt.timedelta(minutes=2))
        probes = [{"ProbeID": PROBE_ID, "Name": "Temp Roof", "DisplayName": "Roof"}]
        ctl = _log_controller(averager, grace_minutes=180, probes=probes)

        ctl._log_temp_probes(_make_view())

        # The logged value is the last-valid reading (proving get_last_valid_temperature is used).
        assert probes[0]["Temperature"] == 24.5
        assert averager.probe_ids == [PROBE_ID]

    def test_invalidates_when_last_valid_older_than_grace(self, fixed_clock):
        averager = _FakeAverager(24.5, FIXED_NOW - dt.timedelta(minutes=200))
        probes = [{"ProbeID": PROBE_ID, "Name": "Temp Roof", "DisplayName": "Roof"}]
        ctl = _log_controller(averager, grace_minutes=180, probes=probes)

        ctl._log_temp_probes(_make_view())

        assert probes[0]["Temperature"] is None

    def test_keeps_old_reading_when_grace_disabled(self, fixed_clock):
        averager = _FakeAverager(24.5, FIXED_NOW - dt.timedelta(hours=12))
        probes = [{"ProbeID": PROBE_ID, "Name": "Temp Roof", "DisplayName": "Roof"}]
        ctl = _log_controller(averager, grace_minutes=0, probes=probes)

        ctl._log_temp_probes(_make_view())

        assert probes[0]["Temperature"] == 24.5


# ---------------------------------------------------------------------------
# _refresh_api_data_if_needed — Data API parity with the logger
# ---------------------------------------------------------------------------


def _api_controller(averager: _FakeAverager, grace_minutes: int) -> PowerController:
    ctl = object.__new__(PowerController)
    ctl.logger = MagicMock()
    ctl.temp_probe_averager = averager
    ctl.temp_probe_logging = {"history": [], "last_reading_within_minutes": grace_minutes}
    ctl._data_api_config = {
        "Enable": True,
        "Outputs": [],
        "Meters": [],
        "TempProbes": [{"Name": "Temp Roof", "DisplayName": "Roof"}],
        "EnergyPrices": {},
        "TempProbeHistoryDays": 7,
    }
    ctl._data_api_next_refresh = FIXED_NOW - dt.timedelta(hours=1)
    ctl.outputs = []
    ctl.ups_integration = MagicMock()
    ctl.ups_integration.get_dataapi_data.return_value = []
    ctl._data_api_lock = Lock()
    return ctl


class TestDataApiParity:
    def test_reports_last_valid_within_grace(self, fixed_clock):
        averager = _FakeAverager(24.5, FIXED_NOW - dt.timedelta(minutes=2))
        ctl = _api_controller(averager, grace_minutes=180)

        ctl._refresh_api_data_if_needed(_make_view())

        probes = ctl.data_api_data["TempProbes"]
        assert len(probes) == 1
        assert probes[0]["Temperature"] == 24.5

    def test_invalidates_past_grace_like_logger(self, fixed_clock):
        # Parity with _log_temp_probes: the same grace drops the Data API value to None, so
        # the live endpoint and the logged history agree after the grace expires.
        averager = _FakeAverager(24.5, FIXED_NOW - dt.timedelta(minutes=200))
        ctl = _api_controller(averager, grace_minutes=180)

        ctl._refresh_api_data_if_needed(_make_view())

        probes = ctl.data_api_data["TempProbes"]
        assert probes[0]["Temperature"] is None
        # The physical reading time is still reported for staleness display.
        assert probes[0]["LastReadingTime"] is not None
