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
"""

import datetime as dt
from collections import deque
from statistics import median

from sc_foundation import DateHelper, SCConfigManager, SCLogger
from sc_smart_device import SmartDeviceView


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

        if self.enabled:
            self.logger.log_message(f"Temp probe averaging enabled with a {self.window_seconds} second rolling window (median; min {self.min_samples} sample(s)).", "debug")
            self._warn_if_min_samples_unreachable()
        else:
            # Disabled: drop any buffered samples so a later re-enable starts clean.
            self._samples.clear()
            self._last_reading_time.clear()
            self.logger.log_message("Temp probe averaging disabled; using point-in-time readings.", "debug")

    def _warn_if_min_samples_unreachable(self) -> None:
        """Warn when ``TempProbeMinSamples`` can never be met for the window and poll rate.

        A sample is appended at most once per main-loop tick (every ``PollingInterval``
        seconds) and samples older than the window are pruned, so the window can hold at most
        ``floor(window / polling) + 1`` samples. When ``TempProbeMinSamples`` exceeds that, no
        probe ever reaches the threshold in :meth:`get_temperature` and every probe reads as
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

            # De-duplicate: skip when this is the same physical reading as last time. When
            # the probe exposes no reading time we cannot de-dup, so we sample every tick.
            if reading_time is not None and self._last_reading_time.get(probe_id) == reading_time:
                self._prune(buffer, now)
                continue
            self._last_reading_time[probe_id] = reading_time

            if raw_temp is not None:
                try:
                    buffer.append((now, float(raw_temp)))
                except (ValueError, TypeError):
                    pass

            self._prune(buffer, now)

    def get_temperature(self, view: SmartDeviceView, probe_id: int) -> float | None:
        """Return the probe temperature, as a rolling window median when enabled.

        This is the single accessor every consumer uses in place of
        ``view.get_temp_probe_temperature()``.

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

        buffer = self._samples.get(probe_id)
        if buffer:
            self._prune(buffer, DateHelper.now())
            temps = [temp for _, temp in buffer]
            if len(temps) >= self.min_samples:
                # Median (not mean) so a minority of in-range-but-wrong samples that pass the
                # source-level MinTemp/MaxTemp filter cannot drag the value over a threshold.
                return round(median(temps), 1)

        # Enabled but too few in-window samples to trust: fail safe as unavailable rather
        # than falling back to a lone/raw point-in-time reading.
        return None

    def get_window_sample_stats(self, probe_id: int) -> tuple[int, float | None, float | None]:
        """Return diagnostic stats for a probe's current in-window samples.

        Intended for observability/logging (for example when an output changes state), so
        the sample count and spread behind an averaged value are visible. Expired samples
        are pruned first, so the stats match what :meth:`get_temperature` would average.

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
