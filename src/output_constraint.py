"""Helper class for evaluating output constraints."""
import datetime as dt

from sc_foundation import DateHelper, SCLogger
from sc_smart_device import SmartDeviceView
from sc_weather.models import WeatherCondition

from local_enumerations import UPSMode, WeatherMode
from temp_probe_averager import TempProbeAverager
from ups_integration import UPSIntegration
from weather_integration import WeatherIntegration

# Issue 147: the longest a LessThan constraint will hold an OFF output off while waiting for a
# probe that should be reading (its RequiresOutput, if any, is on) to deliver a valid value.
# After this the N/A reading is ignored again (Issue 45), so a dead probe cannot keep the
# output off forever.
LESS_THAN_NA_MAX_WAIT_SECONDS = 300


class OutputConstraint:
    """Evaluates constraint conditions for an output device."""

    def __init__(self, output_config: dict, name: str, logger: SCLogger, ups_integration: UPSIntegration, weather_integration: WeatherIntegration, device_output_id: int, view: SmartDeviceView, temp_probe_averager: TempProbeAverager):
        self.output_config = output_config
        self.name = name
        self.logger = logger
        self.ups_integration = ups_integration
        self.weather_integration = weather_integration
        self.device_output_id = device_output_id
        self.temp_probe_averager = temp_probe_averager

        # Per-constraint contiguous-hold timers for the optional AtLeastSeconds dwell
        # (Issue 127). Keyed "<probe_id>:on" / "<probe_id>:off"; value is when the condition
        # most recently became contiguously true, or None when it is currently false.
        self._dwell_since: dict[str, dt.datetime | None] = {}

        # Issue 147: when each LessThan probe started reading N/A while it should have been
        # reading (keyed by probe id), and the probes whose wait has already been logged as
        # given up.
        self._na_wait_since: dict[int, dt.datetime] = {}
        self._na_wait_expired_logged: set[int] = set()

        self.dates_off: list[dict] = []
        dates_off_list = output_config.get("DatesOff", [])
        for date_range in dates_off_list:
            start_date = date_range.get("StartDate")
            end_date = date_range.get("EndDate")
            if not start_date or not end_date:
                raise RuntimeError(f"Invalid date range in DatesOff for output {name}.")
            self.dates_off.append({"StartDate": start_date, "EndDate": end_date})

        self.temp_probe_constraints: list[dict[str, str | int | float]] = []
        for constraint in output_config.get("TempProbeConstraints", []):
            temp_probe_name = constraint.get("TempProbe")
            condition = constraint.get("Condition")
            temperature = constraint.get("Temperature")
            fall_back_temp = constraint.get("FallBackTemp")
            if not temp_probe_name or condition not in {"GreaterThan", "LessThan"} or not isinstance(temperature, (int, float)):
                raise RuntimeError(f"Invalid TempProbeConstraint in output {name}.")
            temp_probe_id = view.get_temp_probe_id(temp_probe_name)
            if not temp_probe_id:
                raise RuntimeError(f"TempProbe {temp_probe_name} not found for output {name}.")
            if condition == "GreaterThan" and fall_back_temp and fall_back_temp >= temperature:
                raise RuntimeError(f"Invalid FallBackTemp for TempProbeConstraint in output {name}. For a GreaterThan constraint, FallBackTemp must be less than the main Temperature.")
            if condition == "LessThan" and fall_back_temp and fall_back_temp <= temperature:
                raise RuntimeError(f"Invalid FallBackTemp for TempProbeConstraint in output {name}. For a LessThan constraint, FallBackTemp must be greater than the main Temperature.")
            at_least_seconds = constraint.get("AtLeastSeconds")
            if at_least_seconds is not None and (isinstance(at_least_seconds, bool) or not isinstance(at_least_seconds, (int, float)) or at_least_seconds < 0):
                raise RuntimeError(f"Invalid AtLeastSeconds for TempProbeConstraint in output {name}. Must be a non-negative number of seconds.")
            constraint["ProbeID"] = temp_probe_id
            self.temp_probe_constraints.append(constraint)

        # Parse the optional WeatherConstraint
        self.weather_constraint: dict | None = None
        weather_config = output_config.get("WeatherConstraint")
        if weather_config:
            action = weather_config.get("ActionIfMatch")
            if action not in {"TurnOn", "TurnOff"}:
                raise RuntimeError(f"Invalid or missing ActionIfMatch in WeatherConstraint for output {name}. Must be TurnOn or TurnOff.")

            sky_conditions: set[WeatherCondition] = set()
            sky_condition_str = weather_config.get("SkyCondition")
            if sky_condition_str:
                for token in sky_condition_str.split(","):
                    if not token.strip():
                        continue
                    condition = self._parse_sky_condition(token)
                    if condition is None:
                        raise RuntimeError(f"Invalid SkyCondition '{token.strip()}' in WeatherConstraint for output {name}. Must be one of: {', '.join(c.name for c in WeatherCondition)}.")
                    sky_conditions.add(condition)

            self.weather_constraint = {
                "sky_conditions": sky_conditions,
                "temperature_below": weather_config.get("TemperatureBelow"),
                "temperature_above": weather_config.get("TemperatureAbove"),
                "precip_above": weather_config.get("PrecipitationProbabilityAbove"),
                "precip_below": weather_config.get("PrecipitationProbabilityBelow"),
                "action": action,
            }

    @staticmethod
    def _parse_sky_condition(token: str) -> WeatherCondition | None:
        """Resolve a configured sky condition token to a WeatherCondition, matching by enum name or value (case-insensitive).

        Args:
            token (str): The configured sky condition token (e.g. "overcast" or "OVERCAST").

        Returns:
            WeatherCondition | None: The matching WeatherCondition, or None if the token is invalid.
        """
        cleaned = token.strip()
        if not cleaned:
            return None
        if cleaned.upper() in WeatherCondition.__members__:
            return WeatherCondition[cleaned.upper()]
        for condition in WeatherCondition:
            if condition.value == cleaned.lower():
                return condition
        return None

    def get_dates_off(self) -> list[dict]:
        """Return the parsed DatesOff list."""
        return self.dates_off

    def is_today_excluded(self) -> bool:
        """Check if today falls within any specified DatesOff range which states that the output should be off.

        Returns:
            result(bool): True if today is excluded, False otherwise.
        """
        today = DateHelper.today()
        for rng in self.dates_off:
            if rng["StartDate"] <= today <= rng["EndDate"]:
                return True
        return False

    def get_ups_health_status(self) -> UPSMode:
        """Get the current UPS health status.

        Returns:
            UPSMode: The current UPS health status.
        """
        if not self.ups_integration:
            return UPSMode.AUTO

        ups_config = self.output_config.get("UPSIntegration", {})
        if not ups_config:
            return UPSMode.AUTO

        ups_name = ups_config.get("UPS")
        ups_action = ups_config.get("ActionIfUnhealthy")
        if not ups_name or not ups_action or ups_action not in {"TurnOff", "TurnOn"}:
            self.logger.log_message(f"Output {self.name} has an invalid UPSIntegration configuration. UPS and ActionIfUnhealthy are required. Defaulting to AUTO mode.", "error")
            return UPSMode.AUTO

        try:
            ups_status = self.ups_integration.is_ups_healthy(ups_name)
        except RuntimeError as e:
            self.logger.log_message(f"Error checking UPS status for {self.name}: {e}", "error")
            return UPSMode.AUTO
        else:
            if not ups_status and ups_action == "TurnOff":
                self.logger.log_message(f"UPS {ups_name} is unhealthy. Output {self.name} will turn OFF based on UPSIntegration configuration.", "debug")
                return UPSMode.TURN_OFF
            if not ups_status and ups_action == "TurnOn":
                self.logger.log_message(f"UPS {ups_name} is unhealthy. Output {self.name} will turn ON based on UPSIntegration configuration.", "debug")
                return UPSMode.TURN_ON

        return UPSMode.AUTO

    def get_weather_constraint_status(self) -> WeatherMode:
        """Evaluate the weather constraint against the current weather reading.

        Criteria (sky condition, temperature, precipitation probability) are combined with OR logic:
        if any configured criterion matches, the constraint is in effect and the configured ActionIfMatch applies.

        Returns:
            WeatherMode: TURN_ON or TURN_OFF if the constraint is in effect, otherwise AUTO.
        """
        if not self.weather_integration or not self.weather_constraint:
            return WeatherMode.AUTO

        reading = self.weather_integration.get_current_reading()
        if reading is None:
            # No weather data available yet, so the constraint cannot apply.
            return WeatherMode.AUTO

        constraint = self.weather_constraint
        matched_reason: str | None = None

        current_condition = reading.sky.icon_info.condition_key
        if constraint["sky_conditions"] and current_condition in constraint["sky_conditions"]:
            matched_reason = f"sky condition '{current_condition.value}' matches"

        temperature = reading.temperature.reading
        if matched_reason is None and temperature is not None:
            if constraint["temperature_below"] is not None and temperature < constraint["temperature_below"]:
                matched_reason = f"temperature {temperature}°C is below {constraint['temperature_below']}°C"
            elif constraint["temperature_above"] is not None and temperature > constraint["temperature_above"]:
                matched_reason = f"temperature {temperature}°C is above {constraint['temperature_above']}°C"

        precip = reading.precip_probability
        if matched_reason is None and precip is not None:
            if constraint["precip_above"] is not None and precip > constraint["precip_above"]:
                matched_reason = f"precipitation probability {precip} is above {constraint['precip_above']}"
            elif constraint["precip_below"] is not None and precip < constraint["precip_below"]:
                matched_reason = f"precipitation probability {precip} is below {constraint['precip_below']}"

        if matched_reason is None:
            return WeatherMode.AUTO

        if constraint["action"] == "TurnOff":
            self.logger.log_message(f"Weather constraint for output {self.name} matched ({matched_reason}). Output will turn OFF.", "debug")
            return WeatherMode.TURN_OFF

        self.logger.log_message(f"Weather constraint for output {self.name} matched ({matched_reason}). Output will turn ON.", "debug")
        return WeatherMode.TURN_ON

    def describe_temp_probe_readings(self, view: SmartDeviceView) -> str | None:
        """Build a human-readable diagnostic of the current temp-probe constraint readings.

        Intended for ``debug``-level logging when an output changes state, so the averaged
        value, raw point-in-time value and in-window sample stats behind a constraint
        decision are visible in production logs. The per-tick trace in
        :meth:`are_there_temp_probe_constraints` is logged at ``all`` verbosity, which
        production log levels suppress; this summary surfaces the same facts at the moments
        that matter (an output switching on or off).

        Args:
            view (SmartDeviceView): The current smart-device snapshot.

        Returns:
            str | None: A formatted summary, one segment per constraint, or ``None`` if this
            output has no temp-probe constraints.
        """
        if not self.temp_probe_constraints:
            return None

        segments: list[str] = []
        for constraint in self.temp_probe_constraints:
            probe_name = constraint.get("TempProbe", "Unknown Probe")
            probe_id = constraint.get("ProbeID")
            condition = constraint.get("Condition")
            set_temp = constraint.get("Temperature")
            fall_back_temp = constraint.get("FallBackTemp")

            if not isinstance(probe_id, int):
                segments.append(f"{probe_name}: invalid probe id")
                continue

            averaged = self.temp_probe_averager.get_current_temperature(view, probe_id)
            raw = view.get_temp_probe_temperature(probe_id)
            count, win_min, win_max = self.temp_probe_averager.get_window_sample_stats(probe_id)

            averaged_str = f"{averaged:.1f}°C" if averaged is not None else "N/A"
            raw_str = f"{raw:.1f}°C" if raw is not None else "N/A"
            window_str = f"{win_min:.1f}–{win_max:.1f}°C" if win_min is not None and win_max is not None else "N/A"
            fall_back_str = f"{fall_back_temp}°C" if fall_back_temp is not None else "none"

            segments.append(
                f"{probe_name} [{condition} {set_temp}°C, fallback {fall_back_str}]: "
                f"avg={averaged_str} raw={raw_str} samples={count} window={window_str}"
            )

        return "; ".join(segments)

    def are_there_temp_probe_constraints(self, view: SmartDeviceView, new_output_state: bool) -> tuple[bool, bool | None]:  # noqa: ARG002, PLR0912
        """Evaluate the temperature probe constraints to see if they require the output to be off.

        An unavailable (``None``) reading is handled per condition. ``LessThan`` keeps an OFF
        output off while the probe should be reading, for up to
        ``LESS_THAN_NA_MAX_WAIT_SECONDS``, and otherwise ignores it (Issues 45 and 147).
        ``GreaterThan`` keeps an OFF output off. For an ON output it counts as a
        force-off condition subject to the ``AtLeastSeconds`` dwell (Issue 147). A brief gap
        in readings therefore does not switch a running output off, while a sustained outage
        still fails safe.

        Args:
            view (SmartDeviceView): The current view of the smart devices.
            new_output_state (bool): The proposed new state of the output (True for ON, False for OFF).

        Returns:
            tuple: A tuple containing two booleans. The first boolean is True if a temperature constraint applied, False otherwise.
                   The second boolean indicates the state to override to if a constraint is applied (True for ON, False for OFF). None if no constraint applied.
        """
        current_output_state = view.get_output_state(self.device_output_id)
        for constraint in self.temp_probe_constraints:
            probe_name = constraint.get("TempProbe", "Unknown Probe")
            probe_id = constraint.get("ProbeID")
            condition = constraint.get("Condition")
            set_temp = constraint.get("Temperature")
            fall_back_temp = constraint.get("FallBackTemp")

            if not probe_id or not isinstance(probe_id, int) or not set_temp or not isinstance(set_temp, int | float) or condition not in {"GreaterThan", "LessThan"}:
                continue

            probe_temp = self.temp_probe_averager.get_current_temperature(view, probe_id)
            at_least_seconds = constraint.get("AtLeastSeconds")
            on_key, off_key = f"{probe_id}:on", f"{probe_id}:off"

            self.logger.log_message(f"Checking constraint: output {self.name}; probe: {probe_name}; condition: {condition}; set temp: {set_temp}°C; fall back temp: {fall_back_temp}°C; at least: {at_least_seconds}s; probe reads: {probe_temp}", "all")

            if condition == "GreaterThan":
                if probe_temp is None:
                    if not current_output_state:
                        # Issue 45: If temp probe = N/A for greater than condition, constraint exists.
                        self._reset_dwell(on_key, off_key)
                        self.logger.log_message(f"Output {self.name} cannot turn on because temperature probe {probe_name} reading is not available.", "all")
                        return True, False
                    # Issue 147: the output is ON. Treat N/A as a force-off condition that is
                    # subject to the AtLeastSeconds dwell, so a brief gap in readings (e.g. a
                    # drained averaging window) does not switch a running output off. A sustained
                    # outage still fails safe once the dwell elapses; without AtLeastSeconds the
                    # output turns off immediately, as before.
                    permit_on = False
                    force_off = True
                else:
                    # permit_on: hot enough to allow/keep on; force_off: cold enough to drop out.
                    permit_on = probe_temp >= set_temp
                    force_off = probe_temp < set_temp if fall_back_temp is None else probe_temp < float(fall_back_temp)
            elif condition == "LessThan":
                if probe_temp is None:
                    self._reset_dwell(on_key, off_key)
                    if current_output_state:
                        self._clear_na_wait(probe_id)
                    elif self._wait_for_less_than_reading(view, probe_id, probe_name):
                        # Issue 147: the probe should be reading but isn't yet (e.g. its window
                        # is still refilling after its required output restarted). Don't turn on
                        # blind: the limit might already be exceeded.
                        return True, False
                    # Issue 45: otherwise ignore temp probe = N/A for less than condition.
                    self.logger.log_message(f"Temperature probe {probe_name} not available for output {self.name}.", "all")
                    continue
                self._clear_na_wait(probe_id)
                permit_on = probe_temp <= set_temp
                force_off = probe_temp > set_temp if fall_back_temp is None else probe_temp > float(fall_back_temp)
            else:
                continue

            # Issue 127: the optional AtLeastSeconds requires the permit-on / force-off
            # condition to have held contiguously before the output may switch. When unset
            # (or zero) the gate is transparent, reproducing the original behaviour.
            permit_on_held, force_off_held = self._evaluate_dwell(on_key, off_key, permit_on, force_off, at_least_seconds)

            if current_output_state:  # Currently ON: stays on unless the force-off condition has held.
                if force_off and force_off_held:
                    reading_text = f"{probe_temp:.1f}°C" if probe_temp is not None else "N/A"
                    self.logger.log_message(f"Output {self.name}: temperature probe {probe_name} reading {reading_text} has met the switch-off condition; output must turn off.", "all")
                    return True, False
                continue  # No constraint: stay on (within range, or force-off not yet held long enough).

            # Currently OFF: may only turn on once the permit-on condition has held.
            if permit_on and permit_on_held:
                continue  # No constraint: the output is permitted to turn on.
            self.logger.log_message(f"Output {self.name}: temperature probe {probe_name} reading {probe_temp:.1f}°C does not (yet) meet the switch-on condition; output must remain off.", "all")
            return True, False

        return False, None

    def _wait_for_less_than_reading(self, view: SmartDeviceView, probe_id: int, probe_name: str) -> bool:
        """Decide whether an OFF output must wait for a LessThan probe that reads N/A.

        Waiting only makes sense when the probe is expected to deliver readings. A probe with
        a ``RequiresOutput`` that is currently off is not read at all (sc-smart-device skips
        it). That covers a probe that only reads once this very output runs, where waiting
        would deadlock. In that case the N/A is ignored as before (Issue 45).

        Otherwise the output is held off while the probe is N/A, for at most
        ``LESS_THAN_NA_MAX_WAIT_SECONDS`` of continuous N/A. After that a warning is logged
        once and the N/A is ignored again, so a dead probe cannot keep the output off
        forever.

        Args:
            view (SmartDeviceView): The current view of the smart devices.
            probe_id (int): The temperature probe ID.
            probe_name (str): The temperature probe name, for logging.

        Returns:
            bool: True if the output must stay off while waiting for a reading.
        """
        required_output = view.get_temp_probe_value(probe_id, "RequiresOutput")
        if required_output:
            required_output_id = view.get_output_id(required_output)
            if required_output_id and not view.get_output_state(required_output_id):
                self._clear_na_wait(probe_id)
                return False

        now = DateHelper.now()
        since = self._na_wait_since.setdefault(probe_id, now)
        waited = (now - since).total_seconds()
        if waited < LESS_THAN_NA_MAX_WAIT_SECONDS:
            self.logger.log_message(f"Output {self.name} cannot turn on yet: waiting for a reading from temperature probe {probe_name} ({waited:.0f}s so far).", "all")
            return True

        if probe_id not in self._na_wait_expired_logged:
            self._na_wait_expired_logged.add(probe_id)
            self.logger.log_message(
                f"Temperature probe {probe_name} has been unavailable for {LESS_THAN_NA_MAX_WAIT_SECONDS}s while it should be reading. "
                f"Ignoring its LessThan constraint for output {self.name} until it reports again.",
                "warning",
            )
        return False

    def _clear_na_wait(self, probe_id: int) -> None:
        """Clear the LessThan N/A wait state for a probe (it is reading, or not expected to).

        Args:
            probe_id (int): The temperature probe ID.
        """
        self._na_wait_since.pop(probe_id, None)
        self._na_wait_expired_logged.discard(probe_id)

    def _evaluate_dwell(self, on_key: str, off_key: str, permit_on: bool, force_off: bool, at_least_seconds: str | int | float | None) -> tuple[bool, bool]:
        """Update dwell timers and report whether each condition has held long enough.

        When ``at_least_seconds`` is unset or not positive the dwell gate is transparent:
        the timers are cleared and both conditions report as immediately satisfied, so the
        caller reproduces the original (un-gated) constraint behaviour.

        Args:
            on_key (str): Timer key for the permit-on condition.
            off_key (str): Timer key for the force-off condition.
            permit_on (bool): Whether the permit-on condition currently holds.
            force_off (bool): Whether the force-off condition currently holds.
            at_least_seconds (str | int | float | None): The configured dwell, if any.

        Returns:
            tuple[bool, bool]: ``(permit_on_held, force_off_held)``.
        """
        if isinstance(at_least_seconds, bool) or not isinstance(at_least_seconds, (int, float)) or at_least_seconds <= 0:
            self._reset_dwell(on_key, off_key)
            return permit_on, force_off

        now = DateHelper.now()
        return (
            self._dwell_satisfied(on_key, permit_on, float(at_least_seconds), now),
            self._dwell_satisfied(off_key, force_off, float(at_least_seconds), now),
        )

    def _dwell_satisfied(self, key: str, condition_true: bool, at_least_seconds: float, now: dt.datetime) -> bool:
        """Track contiguous satisfaction of a dwell condition and report whether it has held long enough.

        The stored "since" timestamp for ``key`` is set when the condition first becomes
        true and cleared when it becomes false, so only an uninterrupted run counts.

        Args:
            key (str): The dwell timer key.
            condition_true (bool): Whether the condition currently holds.
            at_least_seconds (float): The required contiguous hold, in seconds.
            now (dt.datetime): The current time.

        Returns:
            bool: True once the condition has been continuously true for at least
            ``at_least_seconds``.
        """
        if not condition_true:
            self._dwell_since[key] = None
            return False
        since = self._dwell_since.get(key)
        if since is None:
            since = now
            self._dwell_since[key] = since
        return (now - since).total_seconds() >= at_least_seconds

    def _reset_dwell(self, *keys: str) -> None:
        """Clear the dwell timers for the given keys (the conditions are not currently held).

        Args:
            *keys (str): The dwell timer keys to clear.
        """
        for key in keys:
            self._dwell_since[key] = None
