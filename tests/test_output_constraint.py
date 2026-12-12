"""Tests for OutputConstraint.describe_temp_probe_readings — debug-level diagnostic (Issue 128).

Strategy:
  - Build a real SmartDeviceView with named temp probes so OutputConstraint resolves the
    configured probe names to IDs exactly as it does in production.
  - Use a real TempProbeAverager with a controllable clock so sample counts and window
    spread in the diagnostic string are deterministic.
"""

import datetime as dt
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import temp_probe_averager as tpa_module
from cerberus import Validator
from config_schemas import ConfigSchema
from output_constraint import LESS_THAN_NA_MAX_WAIT_SECONDS, OutputConstraint
from sc_smart_device import SmartDeviceStatus, SmartDeviceView
from temp_probe_averager import TempProbeAverager

ROOF_ID = 1
POOL_ID = 2
OUTPUT_ID = 10
POOL_PUMP_OUTPUT_ID = 11


def _make_logger():
    m = MagicMock()
    m.log_message = MagicMock()
    return m


def _make_config(window):
    cfg = MagicMock()

    def _get(*keys, default=None):
        if keys == ("General", "TempProbeAveragingWindow"):
            return window
        return default

    cfg.get.side_effect = _get
    return cfg


def _make_view(roof_temp, pool_temp, reading_time=None, output_state=False, pool_requires=None, pool_pump_state=True):
    status = SmartDeviceStatus(
        devices=[{"ID": 1, "Name": "Dev", "Online": True, "ExpectOffline": False, "Temperature": None}],
        outputs=[
            {"ID": OUTPUT_ID, "Name": "Solar Pump Output", "DeviceID": 1, "State": output_state},
            {"ID": POOL_PUMP_OUTPUT_ID, "Name": "Pool Pump Output", "DeviceID": 1, "State": pool_pump_state},
        ],
        inputs=[],
        meters=[],
        temp_probes=[
            {"ID": ROOF_ID, "Name": "Temp Roof", "DeviceID": 1, "Temperature": roof_temp, "LastReadingTime": reading_time},
            {"ID": POOL_ID, "Name": "Temp Pool Water", "DeviceID": 1, "Temperature": pool_temp, "LastReadingTime": reading_time, "RequiresOutput": pool_requires},
        ],
    )
    return SmartDeviceView(snapshot=status)


class _Clock:
    def __init__(self, start: dt.datetime):
        self.current = start

    def now(self, tzinfo=None):  # noqa: ARG002 - matches DateHelper.now signature
        return self.current

    def advance(self, seconds: float) -> None:
        self.current += dt.timedelta(seconds=seconds)


@pytest.fixture
def clock(monkeypatch):
    c = _Clock(dt.datetime(2026, 1, 1, 12, 0, 0, tzinfo=dt.timezone.utc))
    monkeypatch.setattr(tpa_module.DateHelper, "now", c.now)
    return c


def _reading_time(clock, offset_seconds=0):
    return clock.current + dt.timedelta(seconds=offset_seconds)


def _make_constraint(averager, view, temp_probe_constraints):
    output_config = {
        "Name": "Solar Pump",
        "TempProbeConstraints": temp_probe_constraints,
    }
    return OutputConstraint(
        output_config=output_config,
        name="Solar Pump",
        logger=_make_logger(),
        ups_integration=None,
        weather_integration=None,
        device_output_id=OUTPUT_ID,
        view=view,
        temp_probe_averager=averager,
    )


# Averaging disabled -> get_current_temperature returns the raw point-in-time reading, so the view's
# probe temperature directly drives the constraint decision in these tests.
def _raw_averager():
    return TempProbeAverager(_make_config(0), _make_logger())


_ROOF_GT = [{"TempProbe": "Temp Roof", "Condition": "GreaterThan", "Temperature": 37.0, "FallBackTemp": 33.0}]
_ROOF_GT_NO_FB = [{"TempProbe": "Temp Roof", "Condition": "GreaterThan", "Temperature": 37.0}]
_POOL_LT = [{"TempProbe": "Temp Pool Water", "Condition": "LessThan", "Temperature": 31.0}]


_ROOF_AND_POOL = [
    {"TempProbe": "Temp Roof", "Condition": "GreaterThan", "Temperature": 37.0, "FallBackTemp": 33.0},
    {"TempProbe": "Temp Pool Water", "Condition": "LessThan", "Temperature": 31.0},
]


class TestDescribeTempProbeReadings:
    def test_no_constraints_returns_none(self, clock):  # noqa: ARG002
        averager = TempProbeAverager(_make_config(60), _make_logger())
        view = _make_view(20.0, 25.0)
        constraint = _make_constraint(averager, view, [])
        assert constraint.describe_temp_probe_readings(view) is None

    def test_summary_includes_both_probes(self, clock):  # noqa: ARG002
        averager = TempProbeAverager(_make_config(300), _make_logger())
        view = _make_view(20.0, 25.0, reading_time=None)
        constraint = _make_constraint(averager, view, _ROOF_AND_POOL)
        summary = constraint.describe_temp_probe_readings(view)
        assert summary is not None
        assert "Temp Roof" in summary
        assert "Temp Pool Water" in summary
        assert "GreaterThan 37.0" in summary
        assert "LessThan 31.0" in summary

    def test_summary_reports_average_and_sample_count(self, clock):
        averager = TempProbeAverager(_make_config(300), _make_logger())
        view = None
        for roof in (10.0, 20.0, 30.0):
            clock.advance(10)
            view = _make_view(roof, 25.0, reading_time=_reading_time(clock))
            averager.record(view)
        constraint = _make_constraint(averager, view, _ROOF_AND_POOL)
        summary = constraint.describe_temp_probe_readings(view)
        assert summary is not None
        # Averaged roof = mean(10,20,30) = 20.0 over 3 samples, raw = last reading (30.0).
        assert "avg=20.0°C" in summary
        assert "raw=30.0°C" in summary
        assert "samples=3" in summary
        assert "window=10.0–30.0°C" in summary

    def test_summary_handles_unavailable_probe(self, clock):  # noqa: ARG002
        averager = TempProbeAverager(_make_config(300), _make_logger())
        view = _make_view(None, 25.0, reading_time=None)
        constraint = _make_constraint(averager, view, _ROOF_AND_POOL)
        summary = constraint.describe_temp_probe_readings(view)
        assert summary is not None
        assert "Temp Roof" in summary
        assert "avg=N/A" in summary


class TestConstraintDecisionsNoDwell:
    """Equivalence guard: without AtLeastSeconds the refactored logic matches the original."""

    def _constraint(self, config):
        return _make_constraint(_raw_averager(), _make_view(35.0, 25.0), config)

    # GreaterThan with fallback (roof: on >=37, off <33, band 33..37) -------------------
    def test_gt_off_hot_permits_on(self):
        c = self._constraint(_ROOF_GT)
        assert c.are_there_temp_probe_constraints(_make_view(40.0, 25.0, output_state=False), True) == (False, None)

    def test_gt_off_band_stays_off(self):
        c = self._constraint(_ROOF_GT)
        assert c.are_there_temp_probe_constraints(_make_view(35.0, 25.0, output_state=False), True) == (True, False)

    def test_gt_off_cold_stays_off(self):
        c = self._constraint(_ROOF_GT)
        assert c.are_there_temp_probe_constraints(_make_view(30.0, 25.0, output_state=False), True) == (True, False)

    def test_gt_on_hot_stays_on(self):
        c = self._constraint(_ROOF_GT)
        assert c.are_there_temp_probe_constraints(_make_view(40.0, 25.0, output_state=True), False) == (False, None)

    def test_gt_on_band_stays_on(self):
        c = self._constraint(_ROOF_GT)
        assert c.are_there_temp_probe_constraints(_make_view(35.0, 25.0, output_state=True), False) == (False, None)

    def test_gt_on_cold_forces_off(self):
        c = self._constraint(_ROOF_GT)
        assert c.are_there_temp_probe_constraints(_make_view(30.0, 25.0, output_state=True), False) == (True, False)

    def test_gt_none_reading_stays_off(self):
        c = self._constraint(_ROOF_GT)
        assert c.are_there_temp_probe_constraints(_make_view(None, 25.0, output_state=False), True) == (True, False)

    # GreaterThan without fallback (off <37) --------------------------------------------
    def test_gt_no_fallback_on_below_set_forces_off(self):
        c = self._constraint(_ROOF_GT_NO_FB)
        assert c.are_there_temp_probe_constraints(_make_view(35.0, 25.0, output_state=True), False) == (True, False)

    def test_gt_no_fallback_on_hot_stays_on(self):
        c = self._constraint(_ROOF_GT_NO_FB)
        assert c.are_there_temp_probe_constraints(_make_view(40.0, 25.0, output_state=True), False) == (False, None)

    # LessThan without fallback (pool: on <=31, off >31) --------------------------------
    def test_lt_off_cool_permits_on(self):
        c = self._constraint(_POOL_LT)
        assert c.are_there_temp_probe_constraints(_make_view(25.0, 25.0, output_state=False), True) == (False, None)

    def test_lt_off_hot_stays_off(self):
        c = self._constraint(_POOL_LT)
        assert c.are_there_temp_probe_constraints(_make_view(25.0, 35.0, output_state=False), True) == (True, False)

    def test_lt_on_hot_forces_off(self):
        c = self._constraint(_POOL_LT)
        assert c.are_there_temp_probe_constraints(_make_view(25.0, 35.0, output_state=True), False) == (True, False)

    def test_lt_none_reading_while_on_ignored(self):
        c = self._constraint(_POOL_LT)
        assert c.are_there_temp_probe_constraints(_make_view(25.0, None, output_state=True), False) == (False, None)


_ROOF_GT_DWELL = [{"TempProbe": "Temp Roof", "Condition": "GreaterThan", "Temperature": 37.0, "FallBackTemp": 33.0, "AtLeastSeconds": 60}]


class TestConstraintDwell:
    """Issue 127: AtLeastSeconds requires the switch condition to hold contiguously."""

    def _constraint(self):
        return _make_constraint(_raw_averager(), _make_view(35.0, 25.0), _ROOF_GT_DWELL)

    def test_invalid_at_least_seconds_rejected(self, clock):  # noqa: ARG002
        bad = [{"TempProbe": "Temp Roof", "Condition": "GreaterThan", "Temperature": 37.0, "AtLeastSeconds": -5}]
        with pytest.raises(RuntimeError):
            _make_constraint(_raw_averager(), _make_view(35.0, 25.0), bad)

    def test_turn_on_blocked_until_hot_held(self, clock):
        c = self._constraint()
        # Hot, but not yet held for 60s -> stays off.
        assert c.are_there_temp_probe_constraints(_make_view(40.0, 25.0, output_state=False), True) == (True, False)
        clock.advance(30)
        assert c.are_there_temp_probe_constraints(_make_view(40.0, 25.0, output_state=False), True) == (True, False)
        clock.advance(31)  # total 61s hot -> permitted on
        assert c.are_there_temp_probe_constraints(_make_view(40.0, 25.0, output_state=False), True) == (False, None)

    def test_turn_on_timer_resets_when_hot_interrupted(self, clock):
        c = self._constraint()
        c.are_there_temp_probe_constraints(_make_view(40.0, 25.0, output_state=False), True)
        clock.advance(40)
        # Drops into the band (not hot) -> contiguous run broken, timer reset.
        c.are_there_temp_probe_constraints(_make_view(35.0, 25.0, output_state=False), True)
        clock.advance(40)
        # Hot again but only 40s contiguous -> still blocked.
        assert c.are_there_temp_probe_constraints(_make_view(40.0, 25.0, output_state=False), True) == (True, False)

    def test_turn_off_blocked_until_cold_held(self, clock):
        c = self._constraint()
        # ON and cold, but not yet held -> stays on.
        assert c.are_there_temp_probe_constraints(_make_view(30.0, 25.0, output_state=True), False) == (False, None)
        clock.advance(61)
        assert c.are_there_temp_probe_constraints(_make_view(30.0, 25.0, output_state=True), False) == (True, False)

    def test_turn_off_timer_resets_when_cold_interrupted(self, clock):
        c = self._constraint()
        c.are_there_temp_probe_constraints(_make_view(30.0, 25.0, output_state=True), False)
        clock.advance(40)
        # Back into the band -> cold run broken.
        c.are_there_temp_probe_constraints(_make_view(35.0, 25.0, output_state=True), False)
        clock.advance(40)
        assert c.are_there_temp_probe_constraints(_make_view(30.0, 25.0, output_state=True), False) == (False, None)


def _temp_probe_constraint_schema():
    """Return the TempProbeConstraints item schema as the config validator sees it."""
    outputs = ConfigSchema().validation["Outputs"]
    return outputs["schema"]["schema"]["TempProbeConstraints"]["schema"]["schema"]


class TestTempProbeConstraintSchema:
    """Regression guard: the config schema must accept every field the output honours.

    Issue 127 added the AtLeastSeconds field to OutputConstraint but originally not to
    the config schema, so SCConfigManager rejected a real config with
    'AtLeastSeconds - unknown field'. These tests fail if the schema drifts from the code.
    """

    def test_schema_accepts_at_least_seconds(self):
        item = {"TempProbe": "Temp Roof", "Condition": "GreaterThan", "Temperature": 37.0, "FallBackTemp": 33.0, "AtLeastSeconds": 60}
        validator = Validator({"c": {"type": "dict", "schema": _temp_probe_constraint_schema()}})
        assert validator.validate({"c": item}), validator.errors

    def test_schema_accepts_minimal_constraint_without_at_least_seconds(self):
        item = {"TempProbe": "Temp Pool Water", "Condition": "LessThan", "Temperature": 31.0}
        validator = Validator({"c": {"type": "dict", "schema": _temp_probe_constraint_schema()}})
        assert validator.validate({"c": item}), validator.errors

    def test_schema_rejects_negative_at_least_seconds(self):
        item = {"TempProbe": "Temp Roof", "Condition": "GreaterThan", "Temperature": 37.0, "AtLeastSeconds": -5}
        validator = Validator({"c": {"type": "dict", "schema": _temp_probe_constraint_schema()}})
        assert not validator.validate({"c": item})


_ROOF_GT_DWELL_120 = [{"TempProbe": "Temp Roof", "Condition": "GreaterThan", "Temperature": 37.0, "FallBackTemp": 33.0, "AtLeastSeconds": 120}]


class TestUnavailableReadingWhileOn:
    """Issue 147: an N/A GreaterThan reading on a running output honours AtLeastSeconds."""

    def _constraint(self, config=_ROOF_GT_DWELL_120):
        return _make_constraint(_raw_averager(), _make_view(40.0, 25.0), config)

    def test_brief_na_keeps_output_on(self, clock):
        c = self._constraint()
        assert c.are_there_temp_probe_constraints(_make_view(None, 25.0, output_state=True), False) == (False, None)
        clock.advance(60)
        assert c.are_there_temp_probe_constraints(_make_view(None, 25.0, output_state=True), False) == (False, None)

    def test_sustained_na_forces_off_after_dwell(self, clock):
        c = self._constraint()
        c.are_there_temp_probe_constraints(_make_view(None, 25.0, output_state=True), False)
        clock.advance(121)
        assert c.are_there_temp_probe_constraints(_make_view(None, 25.0, output_state=True), False) == (True, False)

    def test_recovered_reading_resets_dwell(self, clock):
        c = self._constraint()
        c.are_there_temp_probe_constraints(_make_view(None, 25.0, output_state=True), False)
        clock.advance(100)
        # Reading comes back hot -> force-off run broken.
        assert c.are_there_temp_probe_constraints(_make_view(45.0, 25.0, output_state=True), False) == (False, None)
        clock.advance(10)
        c.are_there_temp_probe_constraints(_make_view(None, 25.0, output_state=True), False)
        clock.advance(100)
        assert c.are_there_temp_probe_constraints(_make_view(None, 25.0, output_state=True), False) == (False, None)

    def test_na_then_cold_counts_as_contiguous_force_off(self, clock):
        # N/A followed by a reading below the fallback is one uninterrupted force-off run.
        c = self._constraint()
        c.are_there_temp_probe_constraints(_make_view(None, 25.0, output_state=True), False)
        clock.advance(70)
        assert c.are_there_temp_probe_constraints(_make_view(30.0, 25.0, output_state=True), False) == (False, None)
        clock.advance(55)
        assert c.are_there_temp_probe_constraints(_make_view(30.0, 25.0, output_state=True), False) == (True, False)

    def test_na_while_off_still_blocks_turn_on(self):
        c = self._constraint()
        assert c.are_there_temp_probe_constraints(_make_view(None, 25.0, output_state=False), True) == (True, False)

    def test_na_while_on_without_dwell_forces_off_immediately(self):
        c = self._constraint(_ROOF_GT)
        assert c.are_there_temp_probe_constraints(_make_view(None, 25.0, output_state=True), False) == (True, False)


class TestLessThanUnavailableWhileOff:
    """Issue 147: an OFF output waits (bounded) for a LessThan probe that should be reading."""

    def _constraint(self):
        return _make_constraint(_raw_averager(), _make_view(40.0, 25.0), _POOL_LT)

    @staticmethod
    def _check(c, pool_temp, output_state=False, pool_requires="Pool Pump Output", pool_pump_state=True):
        view = _make_view(40.0, pool_temp, output_state=output_state, pool_requires=pool_requires, pool_pump_state=pool_pump_state)
        return c.are_there_temp_probe_constraints(view, not output_state)

    def test_waits_while_required_output_on(self, clock):
        # The 2026-12-09 14:54 case: pool pump just restarted, pool window empty.
        c = self._constraint()
        assert self._check(c, None) == (True, False)
        clock.advance(120)
        assert self._check(c, None) == (True, False)

    def test_reading_arrives_and_decides(self, clock):
        c = self._constraint()
        self._check(c, None)
        clock.advance(60)
        assert self._check(c, 35.0) == (True, False)  # Too hot: stays off
        assert self._check(c, 25.0) == (False, None)  # Cool enough: may turn on

    def test_waits_without_requires_output(self, clock):  # noqa: ARG002
        c = self._constraint()
        assert self._check(c, None, pool_requires=None) == (True, False)

    def test_required_output_off_ignores_na(self, clock):  # noqa: ARG002
        # Probe isn't read while its required output is off (including a probe that needs
        # this very output to run), so waiting would deadlock: ignore as per Issue 45.
        c = self._constraint()
        assert self._check(c, None, pool_pump_state=False) == (False, None)

    def test_probe_requiring_this_output_ignores_na(self, clock):  # noqa: ARG002
        c = self._constraint()
        assert self._check(c, None, pool_requires="Solar Pump Output") == (False, None)

    def test_gives_up_after_max_wait_and_warns_once(self, clock):
        c = self._constraint()
        self._check(c, None)
        clock.advance(LESS_THAN_NA_MAX_WAIT_SECONDS)
        assert self._check(c, None) == (False, None)
        clock.advance(20)
        assert self._check(c, None) == (False, None)
        warnings = [call.args[0] for call in c.logger.log_message.call_args_list if call.args[1] == "warning"]
        assert len(warnings) == 1
        assert "Temp Pool Water" in warnings[0]

    def test_valid_reading_resets_wait(self, clock):
        c = self._constraint()
        self._check(c, None)
        clock.advance(LESS_THAN_NA_MAX_WAIT_SECONDS - 10)
        self._check(c, 25.0)  # Reading arrived -> wait cleared
        clock.advance(20)
        assert self._check(c, None) == (True, False)  # New wait starts from scratch

    def test_required_output_off_resets_wait(self, clock):
        c = self._constraint()
        self._check(c, None)
        clock.advance(LESS_THAN_NA_MAX_WAIT_SECONDS - 10)
        self._check(c, None, pool_pump_state=False)
        clock.advance(20)
        assert self._check(c, None) == (True, False)

    def test_on_output_resets_wait(self, clock):
        c = self._constraint()
        self._check(c, None)
        clock.advance(LESS_THAN_NA_MAX_WAIT_SECONDS + 10)
        self._check(c, None, output_state=True)
        assert self._check(c, None) == (True, False)
