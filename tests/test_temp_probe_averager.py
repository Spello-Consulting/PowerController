"""Tests for the TempProbeAverager — rolling-average temperature readings (Issue 123).

Strategy:
  - Build a real SmartDeviceView from a minimal SmartDeviceStatus so the averager
    exercises the same snapshot/accessor surface it uses in production.
  - Monkeypatch DateHelper.now() with a controllable clock so window pruning and
    de-duplication are deterministic.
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
from sc_smart_device import SmartDeviceStatus, SmartDeviceView
from temp_probe_averager import TempProbeAverager

PROBE_ID = 1

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_logger():
    m = MagicMock()
    m.log_message = MagicMock()
    return m


def _make_config(window, min_samples=None, polling=None):
    """Build a mock SCConfigManager returning the supplied averaging window / min samples / poll."""
    cfg = MagicMock()

    def _get(*keys, default=None):
        if keys == ("General", "TempProbeAveragingWindow"):
            return window
        if keys == ("General", "TempProbeMinSamples"):
            return min_samples if min_samples is not None else default
        if keys == ("General", "PollingInterval"):
            return polling if polling is not None else default
        return default

    cfg.get.side_effect = _get
    return cfg


def _warnings(logger):
    """Return the messages logged at 'warning' level on a mock logger."""
    return [call.args[0] for call in logger.log_message.call_args_list if len(call.args) >= 2 and call.args[1] == "warning"]


def _make_view(temperature, reading_time=None, probe_id=PROBE_ID):
    """Build a real SmartDeviceView with a single temp probe reading."""
    status = SmartDeviceStatus(
        devices=[{"ID": 1, "Name": "Dev", "Online": True, "ExpectOffline": False, "Temperature": None}],
        outputs=[],
        inputs=[],
        meters=[],
        temp_probes=[{
            "ID": probe_id,
            "Name": "Temp Roof",
            "DeviceID": 1,
            "Temperature": temperature,
            "LastReadingTime": reading_time,
        }],
    )
    return SmartDeviceView(snapshot=status)


class _Clock:
    """A controllable monotonic-ish clock for monkeypatching DateHelper.now()."""

    def __init__(self, start: dt.datetime):
        self.current = start

    def now(self, tzinfo=None):  # noqa: ARG002 - matches DateHelper.now signature
        return self.current

    def advance(self, seconds: float) -> None:
        self.current += dt.timedelta(seconds=seconds)


@pytest.fixture
def clock(monkeypatch):
    """Install a controllable clock in place of DateHelper.now() for the averager module."""
    c = _Clock(dt.datetime(2026, 1, 1, 12, 0, 0, tzinfo=dt.timezone.utc))
    monkeypatch.setattr(tpa_module.DateHelper, "now", c.now)
    return c


def _reading_time(clock, offset_seconds=0):
    return clock.current + dt.timedelta(seconds=offset_seconds)


# ---------------------------------------------------------------------------
# Disabled behaviour (window 0 / null)
# ---------------------------------------------------------------------------


class TestDisabled:
    def test_zero_window_disabled(self):
        avg = TempProbeAverager(_make_config(0), _make_logger())
        assert avg.enabled is False

    def test_null_window_disabled(self):
        avg = TempProbeAverager(_make_config(None), _make_logger())
        assert avg.enabled is False

    def test_disabled_returns_point_in_time(self, clock):
        avg = TempProbeAverager(_make_config(0), _make_logger())
        view = _make_view(25.0, _reading_time(clock))
        # record() is a no-op when disabled; get_current_temperature returns the raw value.
        avg.record(view)
        assert avg.get_current_temperature(view, PROBE_ID) == 25.0

    def test_disabled_record_keeps_no_samples(self, clock):
        avg = TempProbeAverager(_make_config(0), _make_logger())
        avg.record(_make_view(25.0, _reading_time(clock)))
        assert avg._samples == {}


# ---------------------------------------------------------------------------
# Averaging behaviour (window > 0)
# ---------------------------------------------------------------------------


class TestAveraging:
    def test_single_reading_equals_value(self, clock):
        avg = TempProbeAverager(_make_config(300), _make_logger())
        view = _make_view(25.0, _reading_time(clock))
        avg.record(view)
        assert avg.get_current_temperature(view, PROBE_ID) == 25.0

    def test_median_of_in_window_samples(self, clock):
        avg = TempProbeAverager(_make_config(300), _make_logger())
        for i, temp in enumerate((20.0, 30.0, 40.0)):
            clock.advance(10)
            view = _make_view(temp, _reading_time(clock))
            avg.record(view)
        assert avg.get_current_temperature(view, PROBE_ID) == pytest.approx(30.0)

    def test_brief_spike_is_damped(self, clock):
        """The core bug: a brief spike must not drag the window value over the threshold."""
        avg = TempProbeAverager(_make_config(300), _make_logger())
        view = None
        for temp in (25.0, 25.0, 25.0, 60.0, 25.0):
            clock.advance(10)
            view = _make_view(temp, _reading_time(clock))
            avg.record(view)
        result = avg.get_current_temperature(view, PROBE_ID)
        # Median is 25.0 — the lone 60°C spike is ignored entirely.
        assert result == pytest.approx(25.0)
        assert result < 40.0

    def test_minority_outliers_do_not_trip_threshold(self, clock):
        """Up to a minority of in-range-but-wrong samples must not cross a threshold."""
        avg = TempProbeAverager(_make_config(300), _make_logger())
        view = None
        # Two bogus 50°C reads among four good 20°C reads: median stays at 20.
        for temp in (20.0, 20.0, 20.0, 20.0, 50.0, 50.0):
            clock.advance(10)
            view = _make_view(temp, _reading_time(clock))
            avg.record(view)
        result = avg.get_current_temperature(view, PROBE_ID)
        assert result == pytest.approx(20.0)
        assert result < 37.0

    def test_old_samples_pruned(self, clock):
        avg = TempProbeAverager(_make_config(60), _make_logger())
        # A high reading that will fall outside the 60s window.
        view_old = _make_view(100.0, _reading_time(clock))
        avg.record(view_old)
        # Advance past the window and feed steady 20°C readings.
        view = None
        for _ in range(3):
            clock.advance(30)
            view = _make_view(20.0, _reading_time(clock))
            avg.record(view)
        # The 100°C sample is now older than 60s and must be pruned.
        assert avg.get_current_temperature(view, PROBE_ID) == pytest.approx(20.0)

    def test_duplicate_reading_time_not_resampled(self, clock):
        avg = TempProbeAverager(_make_config(300), _make_logger())
        rt = _reading_time(clock)
        view = _make_view(25.0, rt)
        # Same physical reading seen on several ticks.
        for _ in range(5):
            clock.advance(10)
            avg.record(_make_view(25.0, rt))
        assert len(avg._samples[PROBE_ID]) == 1
        assert avg.get_current_temperature(view, PROBE_ID) == 25.0

    def test_new_reading_time_resamples(self, clock):
        avg = TempProbeAverager(_make_config(300), _make_logger())
        for temp in (20.0, 40.0):
            clock.advance(10)
            avg.record(_make_view(temp, _reading_time(clock)))
        assert len(avg._samples[PROBE_ID]) == 2

    def test_no_reading_time_samples_every_tick(self, clock):
        """Probes with no LastReadingTime cannot be de-duped, so each tick is a sample."""
        avg = TempProbeAverager(_make_config(300), _make_logger())
        for temp in (10.0, 20.0, 30.0):
            clock.advance(10)
            avg.record(_make_view(temp, reading_time=None))
        assert len(avg._samples[PROBE_ID]) == 3

    def test_unavailable_probe_returns_none(self, clock):
        avg = TempProbeAverager(_make_config(300), _make_logger())
        view = _make_view(None, _reading_time(clock))
        avg.record(view)
        assert avg.get_current_temperature(view, PROBE_ID) is None

    def test_none_reading_adds_no_sample(self, clock):
        """A rejected/unavailable reading (None) must never enter the window (Issue 129)."""
        avg = TempProbeAverager(_make_config(300), _make_logger())
        view = None
        for _ in range(3):
            clock.advance(10)
            view = _make_view(None, _reading_time(clock))
            avg.record(view)
        # No numeric sample was ever buffered, and the probe reads as unavailable.
        assert not avg._samples.get(PROBE_ID)
        assert avg.get_current_temperature(view, PROBE_ID) is None

    def test_enabled_no_samples_returns_none(self, clock):
        avg = TempProbeAverager(_make_config(300), _make_logger())
        view = _make_view(25.0, _reading_time(clock))
        # No record() called yet -> no samples -> fail safe as unavailable (no raw fallback).
        assert avg.get_current_temperature(view, PROBE_ID) is None

    def test_under_min_samples_returns_none(self, clock):
        avg = TempProbeAverager(_make_config(300, min_samples=3), _make_logger())
        view = None
        for temp in (20.0, 22.0):  # only 2 samples, min is 3
            clock.advance(10)
            view = _make_view(temp, _reading_time(clock))
            avg.record(view)
        assert avg.get_current_temperature(view, PROBE_ID) is None

    def test_at_min_samples_returns_median(self, clock):
        avg = TempProbeAverager(_make_config(300, min_samples=3), _make_logger())
        view = None
        for temp in (20.0, 22.0, 24.0):  # exactly 3 samples
            clock.advance(10)
            view = _make_view(temp, _reading_time(clock))
            avg.record(view)
        assert avg.get_current_temperature(view, PROBE_ID) == pytest.approx(22.0)

    def test_min_samples_floored_at_one(self):
        avg = TempProbeAverager(_make_config(300, min_samples=0), _make_logger())
        assert avg.min_samples == 1


# ---------------------------------------------------------------------------
# Reinitialisation on config change
# ---------------------------------------------------------------------------


class TestWindowSampleStats:
    """Diagnostic accessor used for debug-level state-change logging (Issue 128)."""

    def test_disabled_returns_empty_stats(self, clock):
        avg = TempProbeAverager(_make_config(0), _make_logger())
        avg.record(_make_view(25.0, _reading_time(clock)))
        assert avg.get_window_sample_stats(PROBE_ID) == (0, None, None)

    def test_no_samples_returns_empty_stats(self):
        avg = TempProbeAverager(_make_config(300), _make_logger())
        assert avg.get_window_sample_stats(PROBE_ID) == (0, None, None)

    def test_stats_reflect_in_window_samples(self, clock):
        avg = TempProbeAverager(_make_config(300), _make_logger())
        for temp in (20.0, 30.0, 40.0):
            clock.advance(10)
            avg.record(_make_view(temp, _reading_time(clock)))
        count, win_min, win_max = avg.get_window_sample_stats(PROBE_ID)
        assert count == 3
        assert win_min == pytest.approx(20.0)
        assert win_max == pytest.approx(40.0)

    def test_stats_prune_expired_samples(self, clock):
        avg = TempProbeAverager(_make_config(60), _make_logger())
        # A high reading that will age out of the 60s window.
        avg.record(_make_view(100.0, _reading_time(clock)))
        for _ in range(3):
            clock.advance(30)
            avg.record(_make_view(20.0, _reading_time(clock)))
        count, win_min, win_max = avg.get_window_sample_stats(PROBE_ID)
        # Only the recent 20°C samples remain; the 100°C spike is pruned.
        assert win_max == pytest.approx(20.0)
        assert count >= 1


class TestLastValidTemperature:
    """get_last_valid_temperature keeps the last good reading after the live window drains (Issue 133)."""

    def test_disabled_returns_raw_and_reading_time(self, clock):
        avg = TempProbeAverager(_make_config(0), _make_logger())
        rt = _reading_time(clock)
        view = _make_view(25.0, rt)
        avg.record(view)
        temp, ts = avg.get_last_valid_temperature(view, PROBE_ID)
        assert temp == 25.0
        assert ts == rt

    def test_disabled_unavailable_returns_none_pair(self, clock):
        avg = TempProbeAverager(_make_config(0), _make_logger())
        view = _make_view(None, _reading_time(clock))
        avg.record(view)
        assert avg.get_last_valid_temperature(view, PROBE_ID) == (None, None)

    def test_never_established_returns_none_pair(self, clock):
        avg = TempProbeAverager(_make_config(300), _make_logger())
        view = _make_view(25.0, _reading_time(clock))
        # No record() has run, so no valid reading has ever been established.
        assert avg.get_last_valid_temperature(view, PROBE_ID) == (None, None)

    def test_returns_current_median_while_valid(self, clock):
        avg = TempProbeAverager(_make_config(300), _make_logger())
        view = None
        for temp in (20.0, 30.0, 40.0):
            clock.advance(10)
            view = _make_view(temp, _reading_time(clock))
            avg.record(view)
        temp, ts = avg.get_last_valid_temperature(view, PROBE_ID)
        assert temp == pytest.approx(30.0)
        assert ts == clock.current

    def test_under_min_samples_never_establishes(self, clock):
        avg = TempProbeAverager(_make_config(300, min_samples=3), _make_logger())
        view = None
        for temp in (20.0, 22.0):  # only 2 samples, min is 3
            clock.advance(10)
            view = _make_view(temp, _reading_time(clock))
            avg.record(view)
        assert avg.get_last_valid_temperature(view, PROBE_ID) == (None, None)

    def test_retains_value_after_window_drains(self, clock):
        """A probe that stops reporting: the live value drains to None, last valid persists."""
        avg = TempProbeAverager(_make_config(60), _make_logger())
        rt = _reading_time(clock)
        established_at = clock.current
        view = _make_view(25.0, rt)
        avg.record(view)
        # The probe freezes: the same physical reading is seen on later ticks (de-duped) while
        # the clock runs past the 60s window, so the sole sample ages out of the window.
        for _ in range(4):
            clock.advance(30)
            avg.record(_make_view(25.0, rt))
        # The live reading has drained to None (so a constraint fails safe) ...
        assert avg.get_current_temperature(view, PROBE_ID) is None
        # ... but the last valid reading persists, timestamped at the last tick it was valid
        # (established_at + the 60s window, the final tick the lone sample was still in range).
        temp, ts = avg.get_last_valid_temperature(view, PROBE_ID)
        assert temp == 25.0
        assert ts == established_at + dt.timedelta(seconds=60)

    def test_disable_clears_last_valid(self, clock):
        config = _make_config(300)
        avg = TempProbeAverager(config, _make_logger())
        avg.record(_make_view(25.0, _reading_time(clock)))
        assert avg._last_valid
        config.get.side_effect = lambda *keys, default=None: 0 if keys == ("General", "TempProbeAveragingWindow") else default
        avg.initialise()
        assert avg._last_valid == {}


class TestReinitialise:
    def test_enable_via_reinitialise(self):
        config = _make_config(0)
        avg = TempProbeAverager(config, _make_logger())
        assert avg.enabled is False
        config.get.side_effect = lambda *keys, default=None: 300 if keys == ("General", "TempProbeAveragingWindow") else default
        avg.initialise()
        assert avg.enabled is True
        assert avg.window_seconds == 300

    def test_disable_clears_samples(self, clock):
        config = _make_config(300)
        avg = TempProbeAverager(config, _make_logger())
        avg.record(_make_view(25.0, _reading_time(clock)))
        assert avg._samples
        config.get.side_effect = lambda *keys, default=None: 0 if keys == ("General", "TempProbeAveragingWindow") else default
        avg.initialise()
        assert avg.enabled is False
        assert avg._samples == {}


class TestMinSamplesReachabilityWarning:
    """Startup guard: warn when TempProbeMinSamples can never be met for the window/poll rate."""

    def test_warns_when_min_samples_unreachable(self):
        # 60s window at a 10s poll holds at most 60//10 + 1 = 7 samples, so 20 is unreachable.
        logger = _make_logger()
        TempProbeAverager(_make_config(60, min_samples=20, polling=10), logger)
        warnings = _warnings(logger)
        assert any("TempProbeMinSamples" in w for w in warnings)
        msg = next(w for w in warnings if "TempProbeMinSamples" in w)
        assert "7 sample" in msg  # the computed ceiling
        assert "200s" in msg  # suggested window = min_samples * polling

    def test_no_warning_when_reachable(self):
        # 300s window at a 10s poll holds ~31 samples, so 20 is comfortably reachable.
        logger = _make_logger()
        TempProbeAverager(_make_config(300, min_samples=20, polling=10), logger)
        assert not any("TempProbeMinSamples" in w for w in _warnings(logger))

    def test_no_warning_at_boundary(self):
        # min_samples exactly equal to the ceiling (7) is reachable -> no warning.
        logger = _make_logger()
        TempProbeAverager(_make_config(60, min_samples=7, polling=10), logger)
        assert not any("TempProbeMinSamples" in w for w in _warnings(logger))

    def test_no_warning_when_averaging_disabled(self):
        # Window 0 disables averaging entirely; min_samples is irrelevant, so no warning.
        logger = _make_logger()
        TempProbeAverager(_make_config(0, min_samples=20, polling=10), logger)
        assert not any("TempProbeMinSamples" in w for w in _warnings(logger))

    def test_uses_default_poll_interval_when_unset(self):
        # PollingInterval unset -> default 30s; 60s window holds 60//30 + 1 = 3, so 20 warns.
        logger = _make_logger()
        TempProbeAverager(_make_config(60, min_samples=20), logger)
        warnings = _warnings(logger)
        assert any("TempProbeMinSamples" in w and "30s PollingInterval" in w for w in warnings)


# ---------------------------------------------------------------------------
# Issue 147: runtime sample-headroom warning (measured sample interval)
# ---------------------------------------------------------------------------


def _feed(avg, clock, count, interval, temp=40.0):
    """Record ``count`` fresh readings spaced ``interval`` seconds apart."""
    for _ in range(count):
        clock.advance(interval)
        avg.record(_make_view(temp, _reading_time(clock)))


def _headroom_warnings(logger):
    return [w for w in _warnings(logger) if "leaves little headroom" in w]


class TestRuntimeSampleHeadroomWarning:
    """Warn when TempProbeMinSamples exceeds half the samples the window really holds."""

    def test_warns_for_sydney_settings_at_real_tick_rate(self, clock):
        # Prod Sydney before Issue 147: 90s window, min 4, ~18.5s between readings.
        # 90 // 18.5 + 1 = 5 samples; 4 > 5 // 2 -> no headroom.
        logger = _make_logger()
        avg = TempProbeAverager(_make_config(90, min_samples=4, polling=10), logger)
        _feed(avg, clock, 12, 18.5)
        warnings = _headroom_warnings(logger)
        assert len(warnings) == 1
        assert "Temp Roof" in warnings[0]
        assert "about 5 sample(s)" in warnings[0]
        # (2 * 4 - 1) * 18.5 = 129.5 -> 130s
        assert "at least 130s" in warnings[0]

    def test_no_warning_with_wider_window(self, clock):
        # Issue 147 config: 180s window -> 180 // 18.5 + 1 = 10 samples; 4 <= 5.
        logger = _make_logger()
        avg = TempProbeAverager(_make_config(180, min_samples=4, polling=10), logger)
        _feed(avg, clock, 25, 18.5)
        assert _headroom_warnings(logger) == []

    def test_no_warning_before_enough_intervals(self, clock):
        logger = _make_logger()
        avg = TempProbeAverager(_make_config(90, min_samples=4, polling=10), logger)
        _feed(avg, clock, 9, 18.5)  # 9 samples -> 8 intervals, below the 10 needed
        assert _headroom_warnings(logger) == []

    def test_warns_only_once(self, clock):
        logger = _make_logger()
        avg = TempProbeAverager(_make_config(90, min_samples=4, polling=10), logger)
        _feed(avg, clock, 30, 18.5)
        assert len(_headroom_warnings(logger)) == 1

    def test_rearmed_after_initialise(self, clock):
        logger = _make_logger()
        avg = TempProbeAverager(_make_config(90, min_samples=4, polling=10), logger)
        _feed(avg, clock, 12, 18.5)
        avg.initialise()
        _feed(avg, clock, 1, 18.5)
        assert len(_headroom_warnings(logger)) == 2

    def test_min_samples_one_never_warns(self, clock):
        logger = _make_logger()
        avg = TempProbeAverager(_make_config(30, min_samples=1, polling=10), logger)
        _feed(avg, clock, 15, 25.0)
        assert _headroom_warnings(logger) == []

    def test_gaps_longer_than_window_ignored(self, clock):
        # A probe that pauses (e.g. its required output is off) produces long gaps; they
        # must not count as its sample rate. 10s readings with occasional 1h gaps -> fine.
        logger = _make_logger()
        avg = TempProbeAverager(_make_config(90, min_samples=4, polling=10), logger)
        for _ in range(4):
            _feed(avg, clock, 5, 10.0)
            _feed(avg, clock, 1, 3600.0)
        assert _headroom_warnings(logger) == []

    def test_repeat_reading_not_counted_as_interval(self, clock):
        # De-duplicated ticks (same LastReadingTime) append no sample and so add no interval.
        logger = _make_logger()
        avg = TempProbeAverager(_make_config(90, min_samples=4, polling=10), logger)
        view = _make_view(40.0, _reading_time(clock))
        for _ in range(15):
            clock.advance(5)
            avg.record(view)
        assert avg._sample_intervals == {}
