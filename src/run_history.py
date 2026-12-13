"""RunHistory class is used to manage the history of executed run plans."""

import datetime as dt

from org_enums import (
    RunPlanTargetHours,
    StateReasonOff,
    StateReasonOn,
    SystemState,
)
from sc_foundation import DateHelper, SCLogger

from local_enumerations import OutputStatusData


class RunHistory:
    """Manages the history of executed run plans for an output device."""

    # Public Functions ============================================================================
    def __init__(self, logger: SCLogger, output_config: dict, saved_history: dict | None = None):
        """Initializes the RunHistory.

        Args:
            logger (SCLogger): The logger for the system.
            output_config (dict): The configuration for the output device.
            saved_history (dict | None): The history object deserialized from json data, used to initialise the RunHistory. If None, an empty history is created.
        """
        self.logger = logger
        self.output_config = output_config
        self.last_tick = DateHelper.now()
        self.run_plan_target_mode = RunPlanTargetHours.ALL_HOURS if output_config.get("TargetHours") == -1 else RunPlanTargetHours.NORMAL
        self.output_name = output_config.get("Name") or "Unknown"
        self.dates_off = []
        self.history: dict
        if saved_history is None:
            self.history = self._create_history_object()
        else:
            self.history = saved_history

        # Fixup for any missing keys in the saved history
        if "ActualDays" not in self.history["CurrentTotals"]:
            self.history["CurrentTotals"]["ActualDays"] = 0
            self.history["EarlierTotals"]["ActualDays"] = 0
            self.history["AlltimeTotals"]["ActualDays"] = 0

        # Now set the min / max / target hours. May throw runtime error
        self.initialise(output_config)

    def initialise(self, output_config: dict):
        """Initialise or reinitialise the configured values for this object.

        Args:
            output_config (dict): The configuration for the output device.
        """
        self.output_config = output_config
        self.run_plan_target_mode = RunPlanTargetHours.ALL_HOURS if output_config.get("TargetHours") == -1 else RunPlanTargetHours.NORMAL
        self.output_name = output_config.get("Name") or "Unknown"
        self.max_shortfall_hours = 0 if self.run_plan_target_mode == RunPlanTargetHours.ALL_HOURS else output_config.get("MaxShortfallHours", 0) or 0
        self._max_history_days = output_config.get("DaysOfHistory", 7)

    def tick(self, status_data: OutputStatusData) -> bool:
        """Perform periodic updates to the run history.

        Args:
            status_data (OutputStatusData): The status data for the associated output.

        Returns:
            bool: True if we rolled over to a new day, False otherwise.
        """
        have_rolled = False
        if self._have_rolled_over_to_new_day():
            have_rolled = True
            # Handle removal of oldest day if beyond threshold
            oldest_day = self.history["DailyData"][0]
            if self.history["HistoryDays"] > self._max_history_days:
                # Add totals for rolling off days to EarlierTotals
                self.history["EarlierTotals"]["EnergyUsed"] += oldest_day["EnergyUsed"]
                self.history["EarlierTotals"]["TotalCost"] += oldest_day["TotalCost"]
                self.history["EarlierTotals"]["ActualHours"] += oldest_day["ActualHours"]
                self.history["EarlierTotals"]["ActualDays"] += 1
                self.history["EarlierTotals"]["AveragePrice"] = self.history["EarlierTotals"]["TotalCost"] / (self.history["EarlierTotals"]["EnergyUsed"] / 1000) if self.history["EarlierTotals"]["EnergyUsed"] > 0 else 0
                self.history["EarlierTotals"]["HourlyEnergyUsed"] = (self.history["EarlierTotals"]["EnergyUsed"] / (self.history["EarlierTotals"]["ActualDays"] * 24)) if self.history["EarlierTotals"]["ActualDays"] > 0 else 0.0

                # Now remove the oldest day
                self.history["DailyData"].pop(0)

            if self.history["DailyData"]:
                # Capture the day that just ended before the rollover handler can
                # append a new day for today (which it does when the output is still
                # on across midnight). Issue 145: the alert must report on this day,
                # not on the freshly-created current day.
                completed_day = self.history["DailyData"][-1]
                self._handle_open_run_day_rollover(completed_day, status_data)

                # Check the energy usage for the day that just ended and send email if needed
                self._check_yesterday_energy_usage(completed_day)

        self._update_totals(status_data)
        self.last_tick = DateHelper.now()

        return have_rolled

    def get_current_day(self) -> dict | None:
        """Get the current day object if there is one.

        Returns:
            dict | None: The current day object or None if there is no current day.
        """
        if not self.history["DailyData"]:
            return None
        last_day = self.history["DailyData"][-1]
        if last_day["Date"] == DateHelper.today():
            return last_day
        return None

    def get_current_run(self) -> dict | None:
        """Get the current active run if there is one.

        Returns:
            dict | None: The current active run object or None if there is no active run.
        """
        if not self.history["DailyData"]:
            return None
        last_day = self.history["DailyData"][-1]
        if not last_day["DeviceRuns"]:
            return None
        last_run = last_day["DeviceRuns"][-1]
        if last_run["EndTime"] is None:
            return last_run
        return None

    def get_last_run(self) -> dict | None:
        """Get the current active run if there is one, or the prior run if not.

        Returns:
            dict | None: The current active run or prior object. None if there have been no runs today.
        """
        if not self.history["DailyData"]:
            return None
        last_day = self.history["DailyData"][-1]
        if not last_day["DeviceRuns"]:
            return None
        last_run = last_day["DeviceRuns"][-1]
        return last_run

    def start_run(
        self,
        new_system_state: SystemState,
        reason: StateReasonOn,
        status_data: OutputStatusData,
        start_time: dt.datetime | None = None,
    ):
        """Add a new run instance to the history.

        Args:
            new_system_state (SystemState): The system state when the run started.
            reason (StateReasonOn): The reason why the output was turned on.
            status_data (OutputStatusData): The status data for the associated output.
            start_time (dt.datetime | None): Optional start time for the run. If None, uses now.
        """
        start_time = DateHelper.now() if start_time is None else start_time

        current_run = self.get_current_run()
        if current_run is not None:
            if current_run["SystemState"] == new_system_state and current_run["ReasonStarted"] == reason:
                # Already running with the same state and reason, no action needed
                return
            # Stop the current run before starting a new one
            self.stop_run(StateReasonOff.STATUS_CHANGE, status_data)

        new_run = self._create_run_object(start_time, status_data)
        new_run["SystemState"] = new_system_state
        new_run["ReasonStarted"] = reason

        # Find or create today's day object and append the new run
        today = DateHelper.today()
        if not self.history["DailyData"] or self.history["DailyData"][-1]["Date"] != today:
            day_obj = self._create_day_object(today, status_data)
            self.history["DailyData"].append(day_obj)
        self.history["DailyData"][-1]["DeviceRuns"].append(new_run)

        self._update_totals(status_data)

    def stop_run(self, reason: StateReasonOff, status_data: OutputStatusData, stop_time: dt.datetime | None = None):
        """Stop the current active run and update its details.

        Args:
            reason (StateReasonOff): The reason why the output was turned off.
            status_data (OutputStatusData): The status data for the associated output.
            stop_time (dt.datetime | None): The time when the run was stopped. Defaults to now if not provided.
        """
        current_run = self.get_current_run()
        if current_run is None:
            # No active run to stop
            return

        self.min_energy_to_log = self.output_config.get("MinEnergyToLog", 0) or 0

        # Calculate the totals for this run
        effective_end_time = DateHelper.now() if stop_time is None else stop_time
        self._calculate_values_for_open_run(status_data, effective_end_time)  # This will calculate energy used, actual hours, average price
        current_run["EndTime"] = effective_end_time
        current_run["ReasonStopped"] = reason

        # If the energy used is below the minimum to log and this is a meter entry, remove this run from history
        # Issue 56
        if current_run["EnergyUsed"] < self.min_energy_to_log and status_data.output_type == "meter":
            # Remove this run from the history as it didn't use enough energy to log
            today = DateHelper.today()
            if self.history["DailyData"] and self.history["DailyData"][-1]["Date"] == today:
                day_runs = self.history["DailyData"][-1]["DeviceRuns"]
                if day_runs and day_runs[-1] == current_run:
                    day_runs.pop()

        self._update_totals(status_data)

    def break_run(self, reason: StateReasonOff, status_data: OutputStatusData):
        """Break the current active run into a new run entry because of a status change.

        Args:
            reason (StateReasonOff): The reason why the output was turned off.
            status_data (OutputStatusData): The status data for the associated output.
        """
        current_run = self.get_current_run()
        if current_run is None:
            # No active run to break
            return

        current_system_state = current_run["SystemState"]
        current_reason_on = current_run["ReasonStarted"]

        # We can't call stop_run() because we want to skip calling _calculate_values_for_open_run()
        current_run["EndTime"] = DateHelper.now()
        current_run["ReasonStopped"] = reason

        # Now immediately start a new run with the same state and reason
        self.start_run(current_system_state, current_reason_on, status_data)

    def get_actual_hours(self) -> float:
        """Returns the total actual hours from the run history."""
        if self.history["DailyData"]:
            return self.history["DailyData"][-1]["ActualHours"]
        return 0.0

    def get_prior_shortfall(self) -> tuple[float, float]:
        """Returns the total prior shortfall from the run history. Amount is adjusted for any maximum shortfall hours configured.

        Returns:
            tuple[float, float]: The prior shortfall hours and the maximum shortfall hours.
        """
        if self.run_plan_target_mode == RunPlanTargetHours.ALL_HOURS:
            return 0.0, 0.0

        if self.history["DailyData"]:
            return self.history["DailyData"][-1]["PriorShortfall"], self.max_shortfall_hours
        return 0.0, self.max_shortfall_hours

    def get_hourly_energy_used(self) -> float:
        """Returns the average hourly energy used from the run history. Returns data for the most recent day or prior day if today has only recently started."""
        if self.history["DailyData"]:
            for day in reversed(self.history["DailyData"]):
                if day["ActualHours"] >= 2 and day["HourlyEnergyUsed"] > 0.0:
                    return day["HourlyEnergyUsed"]
        return 0.0

    def get_daily_usage_data(self, name: str | None = None) -> list[dict]:
        """Returns a list of historic usage data for each day in the run history.

        Data is returned in a CSV friendly format.
        Note: Energy usage is returned in kWh.

        Args:
            name (str | None): Optional name for the data set.

        Returns:
            list[dict]: A list of dictionaries containing date, energy used (kWh), total cost ($), average price (c/kWh), and actual hours for each day.
        """
        if not self.history["DailyData"]:
            return []

        usage_list = []
        for day in self.history["DailyData"]:
            usage_list.append({
                "Date": day["Date"],
                "OutputName": self.output_name if name is None else name,
                "ActualHours": day["ActualHours"],
                "TargetHours": day["TargetHours"] or -1,
                "EnergyUsed": day["EnergyUsed"] / 1000,  # Convert to kWh
                "TotalCost": day["TotalCost"],
                "AveragePrice": day["AveragePrice"],
            })
        return usage_list

    def get_energy_usage(self, hours: int = 24) -> dict:
        """Returns the energy usage for the most recent specified hours.

        The data is returned in the following structure:
        {
            "Hours": 24,
            "EnergyUsed": 0.0,  # Energy used in Wh
            "TotalCost": 0.0,   # Total cost in $
            "AveragePrice": 0.0 # Average price in c/kWh
        }

        Args:
            hours (int): The number of hours to look back for energy usage. Defaults to 24.

        Returns:
            dict: The energy usage data as described above.
        """
        energy_used = 0.0
        total_cost = 0.0

        if not self.history["DailyData"]:
            return {
                "Hours": hours,
                "EnergyUsed": energy_used,
                "TotalCost": total_cost,
                "AveragePrice": 0.0
            }

        cutoff_time = DateHelper.now() - dt.timedelta(hours=hours)

        for day in reversed(self.history["DailyData"]):
            for run in reversed(day["DeviceRuns"]):
                run_end_time = run["EndTime"] or DateHelper.now()
                if run_end_time < cutoff_time:
                    break

                run_start_time = run["StartTime"]

                # Check if the run spans the cutoff time
                if run_start_time < cutoff_time <= run_end_time:
                    # Pro-rate the energy and cost based on the portion after cutoff
                    total_duration = (run_end_time - run_start_time).total_seconds()
                    duration_after_cutoff = (run_end_time - cutoff_time).total_seconds()

                    if total_duration > 0:
                        fraction = duration_after_cutoff / total_duration
                        energy_used += run["EnergyUsed"] * fraction
                        total_cost += run["TotalCost"] * fraction
                else:
                    # Run is entirely after cutoff, include it fully
                    energy_used += run["EnergyUsed"]
                    total_cost += run["TotalCost"]

        average_price = self.calc_price(energy_used, total_cost)

        return {
            "Hours": hours,
            "EnergyUsed": energy_used,
            "TotalCost": total_cost,
            "AveragePrice": average_price
        }

    @staticmethod
    def calc_cost(energy_used: float, price: float) -> float:
        """Calculate the cost in $ given energy used in Wh and price in c/kWh.

        Args:
            energy_used (float): The energy used in Wh.
            price (float): The price in c/kWh.

        Returns:
            float: Total cost in $.
        """
        return (energy_used / 1000) * (price / 100) if energy_used > 0 else 0

    @staticmethod
    def calc_price(energy_used: float, total_cost: float) -> float:
        """Calculate the average price in c/kWh given energy used in Wh and total cost in cents.

        Args:
            energy_used (float): The energy used in Wh.
            total_cost (float): The total cost in $.

        Returns:
            float: The average price in c/kWh.
        """
        return (total_cost / (energy_used / 1000)) * 100 if energy_used > 0 else 0

    def get_days_of_history(self) -> int:
        """Get the configured number of days of history to maintain.

        Returns:
            int: The number of days of history.
        """
        return self._max_history_days

    # Private Functions ============================================================================
    @staticmethod
    def _create_history_object() -> dict:
        """Return a new empty history object. This is the parent object holding data for all days and the summaries."""
        new_history = {
            "LastUpdate": DateHelper.now(),   # When was this object last updated?
            "HistoryDays": 0,  # How many days of history so we have = len(self['DailyData'])
            "LastStartTime": None,   # StartTime of the most recent event if event is open
            "LastMeterRead": 0,  # Most recently available meter read
            "CurrentPrice": 0.0,  # Most recently available current price
            "CurrentTotals": {    # Totals for all the days in the current history
                "EnergyUsed": 0,  # Energy used (in Wh)
                "HourlyEnergyUsed": 0.0,  # Average energy used per hour in Wh
                "TotalCost": 0.0,  # Total cost in $
                "AveragePrice": 0.0,  # Average price in c/kWh
                "ActualHours": 0.0,
                "ActualDays": 0,
                "ActualHoursPerDay": 0.0

            },
            "EarlierTotals": {   # Totals for all the days prior to the current history that have rolled off
                "EnergyUsed": 0,
                "HourlyEnergyUsed": 0.0,  # Average energy used per hour in Wh
                "TotalCost": 0.0,
                "AveragePrice": 0.0,
                "ActualHours": 0.0,
                "ActualDays": 0,
            },
            "AlltimeTotals": {   # Sum of CurrentTotals and EarlierTotals
                "EnergyUsed": 0,
                "HourlyEnergyUsed": 0.0,  # Average energy used per hour in Wh
                "TotalCost": 0.0,
                "AveragePrice": 0.0,
                "ActualHours": 0.0,
                "ActualDays": 0
            },
            "DailyData": []  # List of day objects as created by _create_day_object
        }
        return new_history

    @staticmethod
    def _create_day_object(obj_date: dt.date, status_data: OutputStatusData):
        """Create the object that represents a single day of date within the run history.

        Args:
            obj_date (dt.date): The date for the history day object.
            status_data (OutputStatusData): The status data for the associated output.

        Returns:
            dict: The created history day object.
        """
        new_day = {
            "Date": obj_date,
            "TargetHours": status_data.target_hours,
            "PriorShortfall": 0.0,  # Total shortfall hours carried over from prior days
            "ActualHours": 0.0,  # Total hours actually run on this day
            "EnergyUsed": 0,   # Energy used (in Wh) on this day
            "HourlyEnergyUsed": 0.0,  # Average energy used per hour in Wh
            "TotalCost": 0.0,  # Total cost incurred for the energy used on this day in $
            "AveragePrice": 0.0,  # Average price paid in c/kWh for the energy on this day
            "DeviceRuns": []  # The individual run instances for this day
        }
        return new_day

    @staticmethod
    def _create_run_object(start_time: dt.datetime, status_data: OutputStatusData) -> dict:
        """Create the object that represents a single run instance within the run history.

        Args:
            start_time (dt.datetime | None): The start time of the run.
            status_data (OutputStatusData): The status data for the associated output.

        Returns:
            dict: The created run object.
        """
        new_run = {
            "SystemState": None,       # SystemState enum value when the run started
            "StartTime": start_time,    # Datetime object, not just time
            "ReasonStarted": None,    # StateReasonOn enum value why the output was turned on
            "EndTime": None,            # Datetime object, not just time
            "ReasonStopped": None,    # StateReasonOff enum value why the output was turned
            "ActualHours": 0.0,
            "MeterReadAtStart": status_data.meter_reading,
            "PriorMeterRead": status_data.meter_reading,     # This should only be changed by _calculate_values_for_open_run()
            "LastActualPrice": 0.0,
            "EnergyUsed": 0,        # Energy used (in Wh)
            "TotalCost": 0.0,       # Total cost in $
            "AveragePrice": 0.0,    # Average price in c/kWh
        }
        return new_run

    def _calculate_values_for_open_run(self, status_data: OutputStatusData, current_time: dt.datetime | None = None):
        """Calculate the values for the current open run.

        Args:
            status_data (OutputStatusData): The status data for the associated output.
            current_time (dt.datetime | None): The time to use for duration calculations. If None, uses now.
        """
        current_run = self.get_current_run()
        if current_run is None:
            return

        current_time = DateHelper.now() if current_time is None else current_time
        current_run["ActualHours"] = (current_time - current_run["StartTime"]).total_seconds() / 3600.0

        last_meter_read = current_run["PriorMeterRead"]
        current_run["LastActualPrice"] = status_data.current_price

        if last_meter_read > 0 and not status_data.meter_reading:
            # Deal with the case where we had a prior read but now don't - possible dues to comms error
            self.logger.log_message(f"Meter reading for {self.output_name} output is no longer available. Last known reading was {last_meter_read:.2f}.", "warning")

        elif status_data.meter_reading > 0 and status_data.meter_reading < last_meter_read:
            # Meter has been reset or replaced, so we can't calculate energy used
            current_run["PriorMeterRead"] = status_data.meter_reading
            self.logger.log_message(f"Meter reading for {self.output_name} output has decreased from {last_meter_read:.2f} to {status_data.meter_reading:.2f}. Assuming meter reset or replacement.", "warning")

            # End the current run and start a new one with the new meter reading
            self.break_run(StateReasonOff.METER_RESET, status_data)

        elif status_data.meter_reading > 0 and last_meter_read == 0.0 and status_data.expect_offline is False:   # Issue 65
            self.logger.log_message(f"Meter reading for {self.output_name} is {status_data.meter_reading:.2f} but the prior read was zero. This is not expected.", "error")

        elif status_data.meter_reading > 0.0 and last_meter_read > 0.0 and status_data.meter_reading > last_meter_read:
            # We have used some energy since the last call to this func
            energy_used = status_data.meter_reading - last_meter_read
            current_run["EnergyUsed"] += energy_used
            current_run["TotalCost"] += self.calc_cost(energy_used, status_data.current_price)
            current_run["AveragePrice"] = self.calc_price(current_run["EnergyUsed"], current_run["TotalCost"])

        if status_data.meter_reading and status_data.meter_reading > 0:   # Issue 65
            # Make a note of the most recent read so that we don't re-do this code
            current_run["PriorMeterRead"] = status_data.meter_reading

    def _update_totals(self, status_data: OutputStatusData):  # noqa: PLR0915
        """Update all the running totals in the history object.

        Args:
            status_data (OutputStatusData): The status data for the associated output.
        """
        # If we don't have a day entry for today, create it
        if not self.history["DailyData"] or self.history["DailyData"][-1]["Date"] != DateHelper.today():
            new_day = self._create_day_object(DateHelper.today(), status_data)
            self.history["DailyData"].append(new_day)

        # If we currently have a run open, calculate energy used, actual hours, average price
        self._calculate_values_for_open_run(status_data)

        # Reset the CurrentTotals
        self.history["CurrentTotals"]["EnergyUsed"] = 0
        self.history["CurrentTotals"]["TotalCost"] = 0.0
        self.history["CurrentTotals"]["AveragePrice"] = 0.0
        self.history["CurrentTotals"]["ActualHours"] = 0.0
        self.history["CurrentTotals"]["ActualDays"] = 0
        self.history["CurrentTotals"]["ActualHoursPerDay"] = 0.0

        # Set a default for the AlltimeTotals in case we don't have anything to process
        self.history["AlltimeTotals"]["EnergyUsed"] = self.history["EarlierTotals"]["EnergyUsed"] or 0
        self.history["AlltimeTotals"]["TotalCost"] = self.history["EarlierTotals"]["TotalCost"] or 0
        self.history["AlltimeTotals"]["ActualHours"] = self.history["EarlierTotals"]["ActualHours"] or 0
        self.history["AlltimeTotals"]["ActualDays"] = self.history["EarlierTotals"]["ActualDays"] or 0
        self.history["AlltimeTotals"]["AveragePrice"] = self.history["EarlierTotals"]["AveragePrice"] or 0
        self.history["AlltimeTotals"]["HourlyEnergyUsed"] = self.history["EarlierTotals"].get("HourlyEnergyUsed", 0.0)

        # Now iterate through each day if we have anything to do
        # Set the prior_shortfall to be the current value for the earliest day
        oldest_day = self.history["DailyData"][0]
        running_shortfall = oldest_day["PriorShortfall"] if self.run_plan_target_mode == RunPlanTargetHours.NORMAL else 0.0

        for day in self.history["DailyData"]:
            # Issue 152: clamp the running total itself, not just the stored copy, so that
            # hidden shortfall (or credit) beyond MaxShortfallHours isn't carried forward
            running_shortfall = max(-self.max_shortfall_hours, min(self.max_shortfall_hours, running_shortfall))
            day["PriorShortfall"] = running_shortfall

            # Issue 53: make sure target hours is up to date
            if day["Date"] == DateHelper.today():
                day["TargetHours"] = status_data.target_hours

            # Reset the totals for this day
            day["ActualHours"] = 0.0
            day["EnergyUsed"] = 0
            day["HourlyEnergyUsed"] = 0.0
            day["TotalCost"] = 0.0
            day["AveragePrice"] = 0.0

            # Loop through each device run (including any open run) and update the daily totals
            for run in day["DeviceRuns"]:
                day["ActualHours"] += run["ActualHours"]
                day["EnergyUsed"] += run["EnergyUsed"]
                day["TotalCost"] += run["TotalCost"]

            # Hourly energy used is simply energy used divided by actual hours
            day["HourlyEnergyUsed"] = day["EnergyUsed"] / day["ActualHours"] if day["ActualHours"] > 0 else 0.0

            # Now calculate average price for this day
            day["AveragePrice"] = self.calc_price(day["EnergyUsed"], day["TotalCost"])

            # Now add the day's totals to the global CurrentTotals
            self.history["CurrentTotals"]["EnergyUsed"] += day["EnergyUsed"]
            self.history["CurrentTotals"]["TotalCost"] += day["TotalCost"]
            self.history["CurrentTotals"]["ActualHours"] += day["ActualHours"]
            self.history["CurrentTotals"]["ActualDays"] += 1

            # Adjust running_shortfall for the next day. Issue 152: use the day's own target
            # (which may differ by month), falling back to the current target if not recorded.
            day_target = day.get("TargetHours")
            if day_target is None:
                day_target = status_data.target_hours
            if day_target is not None:
                running_shortfall += day_target - day["ActualHours"]

        # Calculate the remaining values for CurrentTotals
        self.history["HistoryDays"] = len(self.history["DailyData"])
        self.history["CurrentTotals"]["HourlyEnergyUsed"] = (self.history["CurrentTotals"]["EnergyUsed"] / (self.history["CurrentTotals"]["ActualDays"] * 24)) if self.history["CurrentTotals"]["ActualDays"] > 0 else 0.0
        self.history["CurrentTotals"]["AveragePrice"] = self.calc_price(self.history["CurrentTotals"]["EnergyUsed"], self.history["CurrentTotals"]["TotalCost"])
        self.history["CurrentTotals"]["ActualHoursPerDay"] = self.history["CurrentTotals"]["ActualHours"] / self.history["HistoryDays"] if self.history["HistoryDays"] > 0 else 0.0

        # Finally calculate the values for AlltimeTotals
        self.history["AlltimeTotals"]["EnergyUsed"] = self.history["CurrentTotals"]["EnergyUsed"] + self.history["EarlierTotals"]["EnergyUsed"]
        self.history["AlltimeTotals"]["TotalCost"] = self.history["CurrentTotals"]["TotalCost"] + self.history["EarlierTotals"]["TotalCost"]
        self.history["AlltimeTotals"]["ActualHours"] = self.history["CurrentTotals"]["ActualHours"] + self.history["EarlierTotals"]["ActualHours"]
        self.history["AlltimeTotals"]["ActualDays"] = self.history["CurrentTotals"]["ActualDays"] + self.history["EarlierTotals"]["ActualDays"]
        self.history["AlltimeTotals"]["AveragePrice"] = self.calc_price(self.history["AlltimeTotals"]["EnergyUsed"], self.history["AlltimeTotals"]["TotalCost"])
        self.history["AlltimeTotals"]["HourlyEnergyUsed"] = (self.history["AlltimeTotals"]["EnergyUsed"] / (self.history["AlltimeTotals"]["ActualDays"] * 24)) if self.history["AlltimeTotals"]["ActualDays"] > 0 else 0.0

        self.history["LastUpdate"] = DateHelper.now()
        current_run = self.get_current_run()
        self.history["LastStartTime"] = current_run["StartTime"] if current_run else None
        self.history["LastMeterRead"] = status_data.meter_reading
        self.history["CurrentPrice"] = status_data.current_price

    def _have_rolled_over_to_new_day(self) -> bool:
        """Check if the current date has rolled over to a new day compared to the last update.

        Returns:
            bool: True if a new day has started, False otherwise.
        """
        if not self.history["DailyData"]:
            return False
        last_date = self.history["DailyData"][-1]["Date"]
        current_date = DateHelper.now().date()
        return current_date > last_date

    def _check_yesterday_energy_usage(self, completed_day: dict) -> None:
        """Check whether the completed day's energy use fell outside the configured limits.

        Sends an email alert when the day's energy consumption exceeded
        ``MaxDailyEnergyUse`` or fell below ``MinDailyEnergyUse``. Energy values are
        reported in Wh (the unit stored on the day object).

        Args:
            completed_day (dict): The day object for the day that just ended.
        """
        # Issue 145: report the actual energy for the completed day, in Wh, with the
        # date, and a subject/body that names the specific alert condition.
        prior_energy_used = completed_day.get("EnergyUsed", 0) or 0
        upper_threshold = self.output_config.get("MaxDailyEnergyUse", 0) or 0
        lower_threshold = self.output_config.get("MinDailyEnergyUse", 0) or 0
        output_name = self.output_config.get("Name") or "Unknown"
        date_str = DateHelper.format(completed_day["Date"], "%d/%m/%Y")

        if upper_threshold > 0 and prior_energy_used > upper_threshold:
            warning_msg = (
                f"{output_name} output used {prior_energy_used:,.0f} Wh on {date_str}, "
                f"which exceeded the expected upper limit of {upper_threshold:,.0f} Wh."
            )
            self.logger.log_message(warning_msg, "warning")

            # Send an email notification if configured
            self.logger.send_email("High Energy Usage Alert", warning_msg)

        # Issue 34: Add support for MinDailyEnergyUse
        if lower_threshold > 0 and prior_energy_used < lower_threshold:
            warning_msg = (
                f"{output_name} output used {prior_energy_used:,.0f} Wh on {date_str}, "
                f"which was less than the expected lower limit of {lower_threshold:,.0f} Wh."
            )
            self.logger.log_message(warning_msg, "warning")

            # Send an email notification if configured
            self.logger.send_email("Low Energy Usage Alert", warning_msg)

    def _estimate_meter_read_at_midnight(
        self,
        last_run: dict,
        status_data: OutputStatusData,
        start_of_day: dt.datetime,
        current_time: dt.datetime,
    ) -> float:
        """Estimate the meter reading at midnight by pro-rating between ticks.

        Args:
            last_run (dict): The last open run object for the prior day.
            status_data (OutputStatusData): Current status snapshot.
            start_of_day (dt.datetime): Start of the new day (midnight).
            current_time (dt.datetime): Time associated with the current snapshot.

        Returns:
            float: Estimated meter reading at midnight.
        """
        meter_at_midnight = status_data.meter_reading
        prior_meter_read = last_run.get("PriorMeterRead") or 0.0
        if not (
            prior_meter_read > 0
            and status_data.meter_reading > prior_meter_read
            and self.last_tick < start_of_day <= current_time
        ):
            return meter_at_midnight

        total_s = (current_time - self.last_tick).total_seconds()
        before_s = (start_of_day - self.last_tick).total_seconds()
        if total_s <= 0 or before_s < 0 or before_s > total_s:
            return meter_at_midnight

        fraction = before_s / total_s
        return prior_meter_read + (status_data.meter_reading - prior_meter_read) * fraction

    def _handle_open_run_day_rollover(self, last_day: dict, status_data: OutputStatusData) -> None:
        """Close an open run at day end, and start a new run at day start if the device is still on."""
        if status_data.send_min_hours_alerts:
            self._check_min_hours_alerts(last_day, status_data)
        if not last_day.get("DeviceRuns"):
            return
        if last_day["DeviceRuns"][-1].get("EndTime") is not None:
            return

        end_time = DateHelper.combine(last_day["Date"], dt.time(23, 59, 59))
        last_run = last_day["DeviceRuns"][-1]
        current_time = DateHelper.now()
        start_of_day = DateHelper.combine(DateHelper.today(), dt.time(0, 0, 0))

        if status_data.output_type != "meter":
            self.stop_run(StateReasonOff.DAY_END, status_data, end_time)
            # Issue 71: If the device is still on, start a new run for the new day
            if status_data.is_on:
                self.start_run(
                    last_run.get("SystemState") or SystemState.AUTO,
                    StateReasonOn.DAY_START,
                    status_data,
                    start_time=start_of_day,
                )
            return

        meter_at_midnight = self._estimate_meter_read_at_midnight(last_run, status_data, start_of_day, current_time)

        stop_status = OutputStatusData(
            meter_reading=meter_at_midnight,
            power_draw=status_data.power_draw,
            is_on=status_data.is_on,
            target_hours=status_data.target_hours,
            current_price=status_data.current_price,
            output_type=status_data.output_type,
        )
        self.stop_run(StateReasonOff.DAY_END, stop_status, end_time)

        start_status = OutputStatusData(
            meter_reading=meter_at_midnight,
            power_draw=status_data.power_draw,
            is_on=True,
            target_hours=status_data.target_hours,
            current_price=status_data.current_price,
            output_type=status_data.output_type,
        )
        self.start_run(
            last_run.get("SystemState") or SystemState.AUTO,
            StateReasonOn.DAY_START,
            start_status,
            start_time=start_of_day,
        )

        if not status_data.is_on:
            self.stop_run(StateReasonOff.STATUS_CHANGE, status_data, current_time)

    def _check_min_hours_alerts(self, last_day: dict, status_data: OutputStatusData):   # Issue 86
        """Send an email alert if the minimum hours we not met.

        Look at the ActualHours value for the run history day passed. If it's 
        less than the status_data.min_hours and we haven't already sent an alert, send 
        one. 

        Record the alert sent by adding a 'MinHoursAlertSent' key to the last_day dict.
        
        Args:
            last_day (dict): The last day that was just completed.
        """
        alert_recorded = last_day.get("MinHoursAlertSent", False) or False
        last_day_hours = last_day.get("ActualHours", 0) or 0
        if last_day_hours < status_data.min_hours and status_data.send_min_hours_alerts and not alert_recorded:  # pyright: ignore[reportOperatorIssue]
            # We were less than min hours and alert is required but not yet sent
            output_name = self.output_config.get("Name", "Unknown")
            subject = f"Minimum hours not achieved for output {output_name}"
            last_day_date_str = DateHelper.format(last_day.get("Date"), "%d/%m/%Y") # pyright: ignore[reportArgumentType]
            body = f"Output {output_name} run for a total of {last_day_hours:.2f} hours on {last_day_date_str} which less less than the minimum of {status_data.min_hours:.2f} hours"
            self.logger.send_email(subject = subject, body=body )

            # record that we have sent
            last_day["MinHoursAlertSent"] = True
