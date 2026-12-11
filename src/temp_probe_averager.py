"""Rolling-median temperature readings for smart-device temperature probes.

This module smooths the point-in-time temperature readings provided by the
``sc-smart-device`` package. A brief temperature spike on a probe can otherwise
immediately flip an output (for example a roof probe spike turning a solar pump on).
When a rolling window is configured via ``General.TempProbeAveragingWindow``, every
consumer of probe temperature in the app reads the trailing **median** of the window
instead of the raw instantaneous value.

Robustness (Issue 129). The window value is deliberately resilient to transient bad
readings, in layers:

* Egregiously out-of-range readings are rejected at source by ``sc-smart-device`` when a
  probe declares ``MinTemp``/``MaxTemp`` (sc-smart-device #7); a rejected reading arrives
  as ``None`` with its ``LastReadingTime`` unchanged, so it is de-duplicated here and never
  enters the window.
* The window value is the **median**, not the mean, so a minority of in-range-but-wrong
  samples cannot drag it across a constraint threshold.
* Below ``General.TempProbeMinSamples`` in-window samples the value is treated as
  **unavailable** (``None``) rather than trusting a thin window or falling back to a lone
  raw reading. For a ``GreaterThan`` ("only run if hot") constraint this fails safe — the
  output stays off — rather than acting on a single unsmoothed value.

The averager's only data source is the temp-probe readings taken from the
``sc-smart-device`` ``SmartDeviceView`` snapshot; it is unrelated to the weather or UPS
integrations and only mirrors their controller-wiring lifecycle (construct once, re-read
on config change via :meth:`initialise`, tick once per main loop via :meth:`record`).

Current vs last-valid (Issue 133). Some probes only report fresh readings while their
associated output runs (for example a roof probe read off the pool-pump circuit). When the
output switches off the probe stops delivering new readings, the averaging window drains
within minutes and :meth:`get_current_temperature` correctly falls to ``None`` - this is
what a constraint wants (it fails safe). But temperature *logging* and the Data API want to
keep reporting the last good reading for a grace period (``TempProbeLogging``'s
``LastReadingWithinMinutes``), not lose it the moment the window empties. The averager
therefore also remembers each probe's **last valid** averaged reading and when it was
established, exposed via :meth:`get_last_valid_temperature`. Consumers pick the accessor
that suits them: constraints use the current value, logging and the Data API use the last
valid value.
"""

import datetime as dt
import math
from collections import deque
from statistics import median

from sc_foundation import DateHelper, SCConfigManager, SCLogger
from sc_smart_device import SmartDeviceView

# Issue 147: runtime sample-headroom check. The real interval between new readings is
# tracked per probe (the last _INTERVAL_HISTORY intervals); once _HEADROOM_MIN_INTERVALS
# have been seen, a warning is logged if TempProbeMinSamples is more than half the samples
# the window can actually hold.
_INTERVAL_HISTORY = 20
_HEADROOM_MIN_INTERVALS = 10


class TempProbeAverager:
    """Maintains per-probe rolling buffers and returns averaged probe temperatures."""

    def __init__(self, config: SCConfigManager, logger: SCLogger) -> None:
        """Initialise the averager from configuration.

        Args:
            config (SCConfigManager): The configuration manager for the system.
            logger (SCLogger): The logger for the system.
        """
        self.config = config
        self.logger = logger
        self.enabled: bool = False
        self.window_seconds: int = 0
        self.min_samples: int = 1

        # Per-probe rolling buffers of (recorded_at, temperature) samples, and the last
        # physical reading time seen for each probe (used to de-duplicate repeat ticks).
        self._samples: dict[int, deque[tuple[dt.datetime, float]]] = {}
        self._last_reading_time: dict[int, dt.datetime | None] = {}

        # Per-probe last valid averaged reading as (established_at, temperature), used by
        # get_last_valid_temperature so logging and the Data API can keep reporting a recent
        # reading after the live window has drained (Issue 133).
        self._last_valid: dict[int, tuple[dt.datetime, float]] = {}

        # Issue 147: per-probe observed intervals (seconds) between appended samples, the
        # time of each probe's last appended sample, and whether the headroom warning has
        # been logged since the last (re)initialise.
        self._sample_intervals: dict[int, deque[float]] = {}
        self._last_sample_at: dict[int, dt.datetime] = {}
        self._probe_names: dict[int, str] = {}
        self._headroom_warned: bool = False

        self.initialise()

    def initialise(self) -> None:
        """Read the config and (re)initialise the averaging window.

        Averaging is enabled when ``General.TempProbeAveragingWindow`` is greater than
        zero; a value of ``0``, ``null`` or an absent key disables it and the point-in-time
        values are used instead.

        ``General.TempProbeMinSamples`` (default ``1``, floored at ``1``) sets the minimum
        number of in-window samples required before the median is trusted; below it the
        probe reads as unavailable.
        """
        window = self.config.get("General", "TempProbeAveragingWindow", default=0) or 0
        try:
            self.window_seconds = int(window)
        except (ValueError, TypeError):
            self.window_seconds = 0
        self.enabled = self.window_seconds > 0

        min_samples = self.config.get("General", "TempProbeMinSamples", default=1)
        try:
            self.min_samples = max(1, int(min_samples))
        except (ValueError, TypeError):
            self.min_samples = 1

        # Re-arm the runtime headroom warning so a config change is re-checked (Issue 147).
        self._headroom_warned = False

        if self.enabled:
            self.logger.log_message(f"Temp probe averaging enabled with a {self.window_seconds} second rolling window (median; min {self.min_samples} sample(s)).", "debug")
            self._warn_if_min_samples_unreachable()
        else:
            # Disabled: drop any buffered samples so a later re-enable starts clean.
            self._samples.clear()
            self._sample_intervals.clear()
            self._last_sample_at.clear()
            self._last_reading_time.clear()
            self._last_valid.clear()
            self.logger.log_message("Temp probe averaging disabled; using point-in-time readings.", "debug")

    def _warn_if_min_samples_unreachable(self) -> None:
        """Warn when ``TempProbeMinSamples`` can never be met for the window and poll rate.

        A sample is appended at most once per main-loop tick (every ``PollingInterval``
        seconds) and samples older than the window are pruned, so the window can hold at most
        ``floor(window / polling) + 1`` samples. When ``TempProbeMinSamples`` exceeds that, no
        probe ever reaches the threshold in :meth:`get_current_temperature` and every probe reads as
        permanently unavailable - a ``GreaterThan`` constraint would keep its output off and a
        ``LessThan`` gate would be silently ignored. This is a configuration mistake the app
        cannot otherwise surface, so it is logged at startup.
        """
        polling = int(self.config.get("General", "PollingInterval", default=30) or 30)
        if polling <= 0:
            return  # Cannot reason about the sample rate; nothing useful to warn.

        max_reachable = self.window_seconds // polling + 1
        if self.min_samples <= max_reachable:
            return

        needed_window = self.min_samples * polling
        self.logger.log_message(
            f"TempProbeMinSamples ({self.min_samples}) can never be reached: a "
            f"{self.window_seconds}s averaging window at a {polling}s PollingInterval holds at "
            f"most {max_reachable} sample(s), so every temp probe will read as unavailable "
            f"(outputs with a GreaterThan constraint stay off; LessThan gates are ignored). "
            f"Lower TempProbeMinSamples to {max_reachable} or less, or widen "
            f"TempProbeAveragingWindow to at least {needed_window}s.",
            "warning",
        )

    def record(self, view: SmartDeviceView) -> None:
        """Record the current reading for each probe in the snapshot.

        Called once per main-loop tick, before any consumer reads a probe temperature. A
        new sample is appended only when the probe reports a new physical reading (its
        ``LastReadingTime`` has changed), so a reading that persists across several ticks is
        counted once. Samples older than the configured window are pruned.

        Each tick the window still holds at least ``self.min_samples`` samples, the current
        median is remembered as the probe's last valid reading (Issue 133), so
        :meth:`get_last_valid_temperature` can keep reporting it after the window later
        drains.

        Args:
            view (SmartDeviceView): The current smart-device snapshot.
        """
        if not self.enabled:
            return

        now = DateHelper.now()
        for probe in view.get_json_snapshot().get("temp_probes", []):
            probe_id = probe.get("ID")
            if probe_id is None:
                continue
            raw_temp = probe.get("Temperature")
            reading_time = probe.get("LastReadingTime")

            buffer = self._samples.setdefault(probe_id, deque())

            # De-duplicate: only append when this is a new physical reading. When the probe
            # exposes no reading time we cannot de-dup, so we sample every tick.
            is_new_reading = reading_time is None or self._last_reading_time.get(probe_id) != reading_time
            if is_new_reading:
                self._last_reading_time[probe_id] = reading_time
                if raw_temp is not None:
                    try:
                        buffer.append((now, float(raw_temp)))
                        self._track_sample_interval(probe_id, probe.get("Name"), now)
                    except (ValueError, TypeError):
                        pass

            # _window_median prunes expired samples; remember the median as the last valid
            # reading whenever the window is still trustworthy.
            median_value = self._window_median(probe_id, now)
            if median_value is not None:
                self._last_valid[probe_id] = (now, median_value)

        self._check_sample_headroom()

    def _track_sample_interval(self, probe_id: int, probe_name: str | None, now: dt.datetime) -> None:
        """Record the interval since the probe's previous appended sample.

        Intervals longer than the averaging window are ignored. They reflect the probe pausing
        (for example while its required output is off), not its normal sample rate.

        Args:
            probe_id (int): The integer temperature probe ID.
            probe_name (str | None): The probe's name, used in the headroom warning.
            now (dt.datetime): The time the new sample was appended.
        """
        if probe_name:
            self._probe_names[probe_id] = probe_name
        previous = self._last_sample_at.get(probe_id)
        self._last_sample_at[probe_id] = now
        if previous is None:
            return
        interval = (now - previous).total_seconds()
        if 0 < interval <= self.window_seconds:
            self._sample_intervals.setdefault(probe_id, deque(maxlen=_INTERVAL_HISTORY)).append(interval)

    def _check_sample_headroom(self) -> None:
        """Warn once if ``TempProbeMinSamples`` leaves too little headroom at the real sample rate.

        The startup check (:meth:`_warn_if_min_samples_unreachable`) assumes one sample per
        ``PollingInterval``. In practice a main-loop tick can take much longer (a full device
        refresh), so the window holds fewer samples than configured. If ``TempProbeMinSamples``
        is more than half of what the window really holds, losing a couple of readings (for
        example while an output sequence runs) makes the probe read as unavailable. That
        switched the Sydney Solar Pump off repeatedly (Issue 147). This check uses the measured
        median interval between new readings and logs a single warning per (re)initialise.
        """
        if self._headroom_warned or self.min_samples <= 1:
            return

        for probe_id, intervals in self._sample_intervals.items():
            if len(intervals) < _HEADROOM_MIN_INTERVALS:
                continue
            typical_interval = median(intervals)
            if typical_interval <= 0:
                continue
            capacity = int(self.window_seconds // typical_interval) + 1
            if self.min_samples <= capacity // 2:
                continue

            probe_name = self._probe_names.get(probe_id, f"ID {probe_id}")
            needed_window = math.ceil((2 * self.min_samples - 1) * typical_interval)
            self.logger.log_message(
                f"TempProbeMinSamples ({self.min_samples}) leaves little headroom for temp probe {probe_name}: "
                f"new readings arrive about every {typical_interval:.0f}s, so the {self.window_seconds}s averaging "
                f"window holds only about {capacity} sample(s). Missing a couple of readings (for example while an "
                f"output sequence runs) will make the probe read as unavailable. Widen TempProbeAveragingWindow to at "
                f"least {needed_window}s or lower TempProbeMinSamples to {max(1, capacity // 2)}.",
                "warning",
            )
            self._headroom_warned = True
            return

    def _window_median(self, probe_id: int, now: dt.datetime) -> float | None:
        """Return the current in-window median for a probe, or ``None`` if untrustworthy.

        Expired samples are pruned first. The **median** (not mean) is used so a minority of
        in-range-but-wrong samples that pass the source-level MinTemp/MaxTemp filter cannot
        drag the value over a threshold. ``None`` is returned when there are fewer than
        ``self.min_samples`` in-window samples, so a ``GreaterThan`` constraint fails safe
        rather than acting on a thin window (Issue 129).

        Args:
            probe_id (int): The integer temperature probe ID.
            now (dt.datetime): The current time to measure the window against.

        Returns:
            float | None: The rolling-window median rounded to 1 decimal place, or ``None``
            when the window is empty or holds fewer than ``self.min_samples`` samples.
        """
        buffer = self._samples.get(probe_id)
        if not buffer:
            return None
        self._prune(buffer, now)
        temps = [temp for _, temp in buffer]
        if len(temps) >= self.min_samples:
            return round(median(temps), 1)
        return None

    def get_current_temperature(self, view: SmartDeviceView, probe_id: int) -> float | None:
        """Return the probe's current temperature, as a rolling window median when enabled.

        This is the accessor for consumers that need the value *right now* - chiefly output
        temperature constraints, which must fail safe when the live reading is unavailable.
        For consumers that should keep reporting a recent reading after the window drains
        (logging, the Data API), use :meth:`get_last_valid_temperature` instead.

        When averaging is disabled the raw point-in-time reading is returned. When enabled,
        the **median** of the in-window samples is returned, but only once at least
        ``self.min_samples`` samples are present; below that the probe reads as unavailable
        (``None``). There is deliberately no fall-back to the raw instantaneous reading when
        the window is thin, so a ``GreaterThan`` constraint fails safe rather than acting on
        an unsmoothed value (Issue 129).

        Args:
            view (SmartDeviceView): The current smart-device snapshot.
            probe_id (int): The integer temperature probe ID.

        Returns:
            float | None: The rolling-window median when averaging is enabled and at least
            ``self.min_samples`` in-window samples exist; the raw reading when averaging is
            disabled; otherwise ``None`` (probe unavailable / window too thin to trust).
            Non-``None`` values are rounded to 1 decimal place.
        """
        if not self.enabled:
            disabled_value: float | None = view.get_temp_probe_temperature(probe_id)
            return round(disabled_value, 1) if disabled_value is not None else None

        return self._window_median(probe_id, DateHelper.now())

    def get_last_valid_temperature(self, view: SmartDeviceView, probe_id: int) -> tuple[float | None, dt.datetime | None]:
        """Return the probe's last valid averaged reading and when it was established.

        Unlike :meth:`get_current_temperature`, this does not fall to ``None`` the moment the
        averaging window drains: it returns the most recent median that was trustworthy, so a
        probe that has stopped delivering fresh readings (for example when its output has
        switched off) keeps reporting its last good value. Logging and the Data API use this,
        together with the returned timestamp, to apply their own staleness grace period
        (``TempProbeLogging.LastReadingWithinMinutes``) rather than losing the reading
        immediately (Issue 133).

        When averaging is disabled this mirrors the point-in-time behaviour: the raw reading
        and its physical ``LastReadingTime`` are returned (or ``(None, None)`` when the raw
        reading is unavailable).

        Args:
            view (SmartDeviceView): The current smart-device snapshot.
            probe_id (int): The integer temperature probe ID.

        Returns:
            tuple[float | None, dt.datetime | None]: ``(temperature, established_at)`` for the
            last valid reading. ``(None, None)`` when no valid reading has ever been
            established. The temperature is rounded to 1 decimal place.
        """
        if not self.enabled:
            raw: float | None = view.get_temp_probe_temperature(probe_id)
            if raw is None:
                return None, None
            return round(raw, 1), view.get_temp_probe_reading_time(probe_id)

        last_valid = self._last_valid.get(probe_id)
        if last_valid is None:
            return None, None
        established_at, temperature = last_valid
        return temperature, established_at

    def get_window_sample_stats(self, probe_id: int) -> tuple[int, float | None, float | None]:
        """Return diagnostic stats for a probe's current in-window samples.

        Intended for observability/logging (for example when an output changes state), so
        the sample count and spread behind an averaged value are visible. Expired samples
        are pruned first, so the stats match what :meth:`get_current_temperature` would average.

        Args:
            probe_id (int): The integer temperature probe ID.

        Returns:
            tuple[int, float | None, float | None]: ``(sample_count, minimum, maximum)`` for
            the samples currently inside the averaging window. ``(0, None, None)`` when
            averaging is disabled or there are no in-window samples. Non-``None`` values are
            rounded to 1 decimal place.
        """
        if not self.enabled:
            return 0, None, None

        buffer = self._samples.get(probe_id)
        if not buffer:
            return 0, None, None

        self._prune(buffer, DateHelper.now())
        temps = [temp for _, temp in buffer]
        if not temps:
            return 0, None, None
        return len(temps), round(min(temps), 1), round(max(temps), 1)

    def _prune(self, buffer: deque[tuple[dt.datetime, float]], now: dt.datetime) -> None:
        """Drop samples older than the configured window from the left of the buffer.

        Args:
            buffer (deque): The probe's rolling sample buffer.
            now (dt.datetime): The current time to measure the window against.
        """
        cutoff = DateHelper.add_datetime(now, seconds=-self.window_seconds)
        while buffer and buffer[0][0] < cutoff:
            buffer.popleft()
