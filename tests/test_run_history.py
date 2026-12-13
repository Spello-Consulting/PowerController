"""Tests for RunHistory — tracking of per-output run activity and energy consumption."""

import datetime as dt
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from org_enums import RunPlanTargetHours, StateReasonOff, StateReasonOn, SystemState
from sc_foundation import DateHelper

from local_enumerations import OutputStatusData
from run_history import RunHistory

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_logger():
    m = MagicMock()
    m.log_message = MagicMock()
    return m


def _basic_config(target_hours=-1, days_of_history=7, min_energy_to_log=0):
    return {
        "Name": "Test Output",
        "TargetHours": target_hours,
        "DaysOfHistory": days_of_history,
        "MinEnergyToLog": min_energy_to_log,
        "MaxShortfallHours": 0,
    }


def _status(meter_reading=0.0, power_draw=0.0, is_on=False, current_price=20.0,
            target_hours=None, output_type="smart device", expect_offline=False) -> OutputStatusData:
    return OutputStatusData(
        meter_reading=meter_reading,
        power_draw=power_draw,
        is_on=is_on,
        target_hours=target_hours,
        current_price=current_price,
        output_type=output_type,
        expect_offline=expect_offline,
    )


def _make_history(config=None, saved=None) -> RunHistory:
    return RunHistory(_make_logger(), config or _basic_config(), saved)


# ---------------------------------------------------------------------------
# Static helper methods
# ---------------------------------------------------------------------------

class TestStaticHelpers:
    def test_calc_cost_basic(self):
        # 1000 Wh at 10 c/kWh = $0.10
        assert RunHistory.calc_cost(1000, 10.0) == pytest.approx(0.10, rel=1e-6)

    def test_calc_cost_zero_energy(self):
        assert RunHistory.calc_cost(0, 30.0) == 0

    def test_calc_cost_large_usage(self):
        # 5000 Wh (5 kWh) at 30 c/kWh = $1.50
        assert RunHistory.calc_cost(5000, 30.0) == pytest.approx(1.50, rel=1e-6)

    def test_calc_price_basic(self):
        # 1000 Wh used, $0.10 cost → 10 c/kWh
        assert RunHistory.calc_price(1000, 0.10) == pytest.approx(10.0, rel=1e-6)

    def test_calc_price_zero_energy(self):
        assert RunHistory.calc_price(0, 1.0) == 0

    def test_calc_price_roundtrip(self):
        energy = 3500.0  # Wh
        price_cents = 25.5  # c/kWh
        cost = RunHistory.calc_cost(energy, price_cents)
        recovered = RunHistory.calc_price(energy, cost)
        assert recovered == pytest.approx(price_cents, rel=1e-6)


# ---------------------------------------------------------------------------
# Initialisation
# ---------------------------------------------------------------------------

class TestInitialisation:
    def test_empty_history_created(self):
        rh = _make_history()
        assert rh.history["DailyData"] == []
        assert rh.history["HistoryDays"] == 0

    def test_target_hours_minus_one_sets_all_hours_mode(self):
        rh = _make_history(_basic_config(target_hours=-1))
        assert rh.run_plan_target_mode == RunPlanTargetHours.ALL_HOURS

    def test_normal_target_hours_mode(self):
        cfg = {
            "Name": "Test",
            "TargetHours": 4,
            "MinHours": 2,
            "MaxHours": 6,
            "DaysOfHistory": 7,
            "MaxShortfallHours": 0,
        }
        rh = RunHistory(_make_logger(), cfg)
        assert rh.run_plan_target_mode == RunPlanTargetHours.NORMAL

    def test_saved_history_restored(self):
        rh = _make_history()
        st = _status(meter_reading=100.0, is_on=True)
        rh.start_run(SystemState.AUTO, StateReasonOn.ACTIVE_RUN_PLAN, st)
        saved = rh.history
        rh2 = _make_history(saved=saved)
        assert rh2.history["DailyData"] == saved["DailyData"]


# ---------------------------------------------------------------------------
# start_run / stop_run / get_current_run
# ---------------------------------------------------------------------------

class TestRunLifecycle:
    def test_start_run_creates_day_and_run(self):
        rh = _make_history()
        st = _status(meter_reading=500.0, is_on=True)
        rh.start_run(SystemState.AUTO, StateReasonOn.ACTIVE_RUN_PLAN, st)
        assert rh.get_current_day() is not None
        assert rh.get_current_run() is not None

    def test_start_run_twice_same_state_no_duplicate(self):
        rh = _make_history()
        st = _status(meter_reading=500.0, is_on=True)
        rh.start_run(SystemState.AUTO, StateReasonOn.ACTIVE_RUN_PLAN, st)
        rh.start_run(SystemState.AUTO, StateReasonOn.ACTIVE_RUN_PLAN, st)
        assert len(rh.get_current_day()["DeviceRuns"]) == 1

    def test_start_run_different_state_closes_old_starts_new(self):
        rh = _make_history()
        st = _status(meter_reading=500.0, is_on=True)
        rh.start_run(SystemState.AUTO, StateReasonOn.ACTIVE_RUN_PLAN, st)
        rh.start_run(SystemState.APP_OVERRIDE, StateReasonOn.APP_MODE_ON, st)
        runs = rh.get_current_day()["DeviceRuns"]
        assert len(runs) == 2
        assert runs[0]["EndTime"] is not None  # first run was closed

    def test_stop_run_sets_end_time(self):
        rh = _make_history()
        st = _status(meter_reading=500.0, is_on=True)
        rh.start_run(SystemState.AUTO, StateReasonOn.ACTIVE_RUN_PLAN, st)
        rh.stop_run(StateReasonOff.INACTIVE_RUN_PLAN, st)
        assert rh.get_current_run() is None
        last = rh.get_last_run()
        assert last["EndTime"] is not None
        assert last["ReasonStopped"] == StateReasonOff.INACTIVE_RUN_PLAN

    def test_stop_run_when_no_run_is_noop(self):
        rh = _make_history()
        st = _status()
        # Should not raise
        rh.stop_run(StateReasonOff.INACTIVE_RUN_PLAN, st)

    def test_get_current_run_none_when_stopped(self):
        rh = _make_history()
        assert rh.get_current_run() is None

    def test_get_last_run_returns_most_recent(self):
        rh = _make_history()
        st = _status(meter_reading=500.0, is_on=True)
        rh.start_run(SystemState.AUTO, StateReasonOn.ACTIVE_RUN_PLAN, st)
        rh.stop_run(StateReasonOff.INACTIVE_RUN_PLAN, st)
        rh.start_run(SystemState.APP_OVERRIDE, StateReasonOn.APP_MODE_ON, st)
        rh.stop_run(StateReasonOff.APP_MODE_OFF, st)
        last = rh.get_last_run()
        assert last["ReasonStarted"] == StateReasonOn.APP_MODE_ON


# ---------------------------------------------------------------------------
# Energy accumulation
# ---------------------------------------------------------------------------

class TestEnergyAccumulation:
    def test_energy_accumulated_across_ticks(self):
        rh = _make_history()
        # Start a run at meter reading 1000
        st1 = _status(meter_reading=1000.0, is_on=True, current_price=20.0)
        rh.start_run(SystemState.AUTO, StateReasonOn.ACTIVE_RUN_PLAN, st1)

        # Tick with higher meter reading (100 Wh used)
        st2 = _status(meter_reading=1100.0, is_on=True, current_price=20.0)
        rh.tick(st2)

        current_run = rh.get_current_run()
        assert current_run["EnergyUsed"] == pytest.approx(100.0, rel=1e-3)

    def test_cost_calculated_from_energy_and_price(self):
        rh = _make_history()
        # PriorMeterRead must be > 0 for energy calculation to work
        st1 = _status(meter_reading=5000.0, is_on=True, current_price=30.0)
        rh.start_run(SystemState.AUTO, StateReasonOn.ACTIVE_RUN_PLAN, st1)

        # 1000 Wh at 30 c/kWh = $0.30
        st2 = _status(meter_reading=6000.0, is_on=True, current_price=30.0)
        rh.tick(st2)
        rh.stop_run(StateReasonOff.INACTIVE_RUN_PLAN, st2)

        last = rh.get_last_run()
        assert last["EnergyUsed"] == pytest.approx(1000.0, rel=1e-3)
        assert last["TotalCost"] == pytest.approx(0.30, rel=1e-2)

    def test_meter_reset_detected_and_breaks_run(self):
        rh = _make_history()
        st1 = _status(meter_reading=1000.0, is_on=True)
        rh.start_run(SystemState.AUTO, StateReasonOn.ACTIVE_RUN_PLAN, st1)

        # Meter reading drops → reset detected
        st2 = _status(meter_reading=500.0, is_on=True)
        rh.tick(st2)
        # After meter reset, a new run should be started automatically
        current = rh.get_current_run()
        # Either no run or a new run (break_run was called)
        assert current is None or current["MeterReadAtStart"] == 500.0


# ---------------------------------------------------------------------------
# MinEnergyToLog filtering
# ---------------------------------------------------------------------------

class TestMinEnergyToLog:
    def test_run_below_min_energy_removed_for_meter_type(self):
        cfg = _basic_config(min_energy_to_log=50)
        rh = RunHistory(_make_logger(), cfg)
        st1 = _status(meter_reading=100.0, is_on=True, output_type="meter")
        rh.start_run(SystemState.AUTO, StateReasonOn.ACTIVE_RUN_PLAN, st1)
        # Only 10 Wh used (below the 50 Wh threshold)
        st2 = _status(meter_reading=110.0, is_on=True, output_type="meter")
        rh.stop_run(StateReasonOff.INACTIVE_RUN_PLAN, st2)
        # Run should have been removed
        day = rh.get_current_day()
        if day:
            assert len(day["DeviceRuns"]) == 0

    def test_run_above_min_energy_kept_for_meter_type(self):
        cfg = _basic_config(min_energy_to_log=50)
        rh = RunHistory(_make_logger(), cfg)
        st1 = _status(meter_reading=100.0, is_on=True, output_type="meter")
        rh.start_run(SystemState.AUTO, StateReasonOn.ACTIVE_RUN_PLAN, st1)
        # 200 Wh used (above the 50 Wh threshold)
        st2 = _status(meter_reading=300.0, is_on=True, output_type="meter")
        rh.stop_run(StateReasonOff.INACTIVE_RUN_PLAN, st2)
        day = rh.get_current_day()
        assert day is not None
        assert len(day["DeviceRuns"]) == 1

    def test_min_energy_filter_not_applied_for_smart_device_type(self):
        """MinEnergyToLog is only applied to meter-type outputs, not smart device."""
        cfg = _basic_config(min_energy_to_log=500)
        rh = RunHistory(_make_logger(), cfg)
        st1 = _status(meter_reading=100.0, is_on=True, output_type="smart device")
        rh.start_run(SystemState.AUTO, StateReasonOn.ACTIVE_RUN_PLAN, st1)
        # Only 10 Wh used, but output_type="smart device" so not filtered
        st2 = _status(meter_reading=110.0, is_on=True, output_type="smart device")
        rh.stop_run(StateReasonOff.INACTIVE_RUN_PLAN, st2)
        day = rh.get_current_day()
        assert day is not None
        assert len(day["DeviceRuns"]) == 1


# ---------------------------------------------------------------------------
# get_actual_hours
# ---------------------------------------------------------------------------

class TestGetActualHours:
    def test_no_history_returns_zero(self):
        rh = _make_history()
        assert rh.get_actual_hours() == 0.0

    def test_actual_hours_accumulate(self):
        rh = _make_history()
        now = DateHelper.now()
        one_hour_ago = now - dt.timedelta(hours=1)
        st = _status(meter_reading=0.0, is_on=True)
        rh.start_run(SystemState.AUTO, StateReasonOn.ACTIVE_RUN_PLAN, st,
                     start_time=one_hour_ago)
        rh.tick(st)
        actual = rh.get_actual_hours()
        assert actual == pytest.approx(1.0, abs=0.05)


# ---------------------------------------------------------------------------
# get_energy_usage
# ---------------------------------------------------------------------------

class TestGetEnergyUsage:
    def test_empty_history_returns_zeros(self):
        rh = _make_history()
        result = rh.get_energy_usage(hours=24)
        assert result["EnergyUsed"] == 0.0
        assert result["TotalCost"] == 0.0
        assert result["AveragePrice"] == 0.0

    def test_energy_within_window_included(self):
        rh = _make_history()
        now = DateHelper.now()
        # PriorMeterRead must be > 0 for energy calculation to work
        st1 = _status(meter_reading=10000.0, is_on=True, current_price=20.0)
        rh.start_run(SystemState.AUTO, StateReasonOn.ACTIVE_RUN_PLAN, st1,
                     start_time=now - dt.timedelta(hours=2))
        st2 = _status(meter_reading=12000.0, is_on=True, current_price=20.0)
        rh.stop_run(StateReasonOff.INACTIVE_RUN_PLAN, st2,
                    stop_time=now - dt.timedelta(hours=1))
        result = rh.get_energy_usage(hours=24)
        assert result["EnergyUsed"] == pytest.approx(2000.0, rel=1e-3)


# ---------------------------------------------------------------------------
# get_daily_usage_data
# ---------------------------------------------------------------------------

class TestGetDailyUsageData:
    def test_empty_returns_empty_list(self):
        rh = _make_history()
        assert rh.get_daily_usage_data() == []

    def test_returns_row_per_day(self):
        rh = _make_history()
        st = _status(meter_reading=0.0, is_on=True)
        rh.start_run(SystemState.AUTO, StateReasonOn.ACTIVE_RUN_PLAN, st)
        rh.stop_run(StateReasonOff.INACTIVE_RUN_PLAN, st)
        data = rh.get_daily_usage_data()
        assert len(data) >= 1
        row = data[0]
        assert "Date" in row
        assert "EnergyUsed" in row
        assert "ActualHours" in row

    def test_custom_name_in_result(self):
        rh = _make_history()
        st = _status(is_on=True)
        rh.start_run(SystemState.AUTO, StateReasonOn.ACTIVE_RUN_PLAN, st)
        rh.stop_run(StateReasonOff.INACTIVE_RUN_PLAN, st)
        data = rh.get_daily_usage_data(name="CustomName")
        assert data[0]["OutputName"] == "CustomName"


# ---------------------------------------------------------------------------
# get_prior_shortfall
# ---------------------------------------------------------------------------

class TestGetPriorShortfall:
    def test_all_hours_mode_returns_zero_shortfall(self):
        rh = _make_history(_basic_config(target_hours=-1))
        shortfall, max_sf = rh.get_prior_shortfall()
        assert shortfall == 0.0
        assert max_sf == 0.0


# ---------------------------------------------------------------------------
# Shortfall carry-over across days (Issue 152)
# ---------------------------------------------------------------------------

def _shortfall_config(target_hours=7, max_shortfall=2):
    return {
        "Name": "Pool Pump",
        "TargetHours": target_hours,
        "MinHours": 3,
        "MaxHours": 10,
        "DaysOfHistory": 30,
        "MaxShortfallHours": max_shortfall,
    }


def _history_with_days(actual_hours: list[float], target_hours: list[float | None] | None = None,
                       seed_shortfall: float = 0.0, config: dict | None = None) -> RunHistory:
    """Build a RunHistory whose DailyData ends today, one closed run per day.

    Args:
        actual_hours: Hours run on each day, oldest first. The last entry is today.
        target_hours: Recorded TargetHours for each day. Defaults to 7 for every day.
        seed_shortfall: PriorShortfall stored on the oldest day.
        config: Output config. Defaults to _shortfall_config().

    Returns:
        RunHistory: The history with its totals recalculated.
    """
    rh = RunHistory(_make_logger(), config or _shortfall_config())
    today = DateHelper.today()
    n = len(actual_hours)
    targets = target_hours if target_hours is not None else [7.0] * n
    for i, (hours, target) in enumerate(zip(actual_hours, targets, strict=True)):
        day_date = today - dt.timedelta(days=n - 1 - i)
        day = RunHistory._create_day_object(day_date, _status(target_hours=target))
        start = dt.datetime.combine(day_date, dt.time(6, 0))
        day["DeviceRuns"].append({
            "StartTime": start,
            "EndTime": start + dt.timedelta(hours=hours),
            "ActualHours": hours,
            "EnergyUsed": 0,
            "TotalCost": 0.0,
        })
        rh.history["DailyData"].append(day)
    rh.history["DailyData"][0]["PriorShortfall"] = seed_shortfall
    rh._update_totals(_status(target_hours=targets[-1]))
    return rh


class TestShortfallCarryOver:
    def test_shortfall_clamped_at_max(self):
        # 5h/day against a 7h target: shortfall builds but never exceeds 2
        rh = _history_with_days([5.0, 5.0, 5.0, 5.0])
        priors = [d["PriorShortfall"] for d in rh.history["DailyData"]]
        assert priors == pytest.approx([0.0, 2.0, 2.0, 2.0])

    def test_shortfall_does_not_accumulate_hidden_excess(self):
        # Issue 152: after several days pinned at the max, running 8.43h (1.43h over target)
        # should leave 2 - 1.43 = 0.57h, not a value driven by hidden excess shortfall.
        rh = _history_with_days([5.0, 5.0, 5.0, 8.43, 0.0])
        shortfall, max_sf = rh.get_prior_shortfall()
        assert max_sf == 2
        assert shortfall == pytest.approx(0.57)

    def test_credit_does_not_accumulate_hidden_excess(self):
        # Overrunning by 3h a day caps at -2; one 5h day should then bring it back to 0
        rh = _history_with_days([10.0, 10.0, 10.0, 5.0, 0.0])
        shortfall, _ = rh.get_prior_shortfall()
        assert shortfall == pytest.approx(0.0)

    def test_sydney_pool_pump_history_issue_152(self):
        # Real Sydney pool pump actuals 29 Nov - 12 Dec 2026, today (13 Dec) at 0h so far
        actuals = [9.212, 8.324, 5.606, 5.907, 5.0, 4.998, 5.086, 5.59,
                   6.956, 7.286, 6.761, 7.496, 7.536, 8.431, 0.0]
        rh = _history_with_days(actuals, seed_shortfall=-2.0)
        priors = [d["PriorShortfall"] for d in rh.history["DailyData"]]
        # Previously reported 1.811 for today; correct carry-over is a small credit
        assert priors[-1] == pytest.approx(-0.510, abs=1e-3)
        assert all(-2.0 <= p <= 2.0 for p in priors)

    def test_dropping_oldest_day_does_not_change_later_shortfall(self):
        # Because each day's PriorShortfall is the clamped running total, recalculating
        # from a later starting day (as happens when old days roll off) gives the same result.
        actuals = [9.0, 9.0, 9.0, 5.0, 4.0, 6.0, 8.0, 0.0]
        full = _history_with_days(actuals)
        later_seed = full.history["DailyData"][3]["PriorShortfall"]
        trimmed = _history_with_days(actuals[3:], seed_shortfall=later_seed)
        assert trimmed.get_prior_shortfall()[0] == pytest.approx(full.get_prior_shortfall()[0])

    def test_each_day_uses_its_own_target(self):
        # Day 1 target 5h, ran 5h: no shortfall. Day 2 target 7h, ran 6h: 1h shortfall.
        # Using today's 7h target for day 1 would wrongly add 2h.
        rh = _history_with_days([5.0, 6.0, 0.0], target_hours=[5.0, 7.0, 7.0])
        assert rh.get_prior_shortfall()[0] == pytest.approx(1.0)

    def test_missing_day_target_falls_back_to_current_target(self):
        rh = _history_with_days([6.0, 0.0], target_hours=[None, 7.0])
        assert rh.get_prior_shortfall()[0] == pytest.approx(1.0)

    def test_zero_max_shortfall_disables_carry_over(self):
        rh = _history_with_days([2.0, 2.0, 0.0], config=_shortfall_config(max_shortfall=0))
        assert rh.get_prior_shortfall()[0] == 0.0


# ---------------------------------------------------------------------------
# Midnight rollover via tick()
# ---------------------------------------------------------------------------

class TestMidnightRollover:
    def test_tick_with_same_day_no_rollover(self):
        rh = _make_history()
        st = _status(is_on=False)
        rolled = rh.tick(st)
        assert rolled is False

    def test_history_day_count_increments(self):
        rh = _make_history()
        st = _status(is_on=True, meter_reading=100.0)
        rh.start_run(SystemState.AUTO, StateReasonOn.ACTIVE_RUN_PLAN, st)
        rh.stop_run(StateReasonOff.INACTIVE_RUN_PLAN, st)
        # Simulate the next day by backdating the date on the last daily entry
        # (_have_rolled_over_to_new_day compares DailyData[-1]["Date"] to today)
        rh.history["DailyData"][-1]["Date"] = DateHelper.today() - dt.timedelta(days=1)
        st2 = _status(is_on=False)
        rolled = rh.tick(st2)
        assert rolled is True
        assert rh.history["HistoryDays"] >= 1


# ---------------------------------------------------------------------------
# Daily energy-usage alerts (Issue 145 / Issue 34)
# ---------------------------------------------------------------------------

class TestYesterdayEnergyUsageAlert:
    @staticmethod
    def _config(min_use=None, max_use=None):
        cfg = _basic_config()
        cfg["Name"] = "Hot Water"
        if min_use is not None:
            cfg["MinDailyEnergyUse"] = min_use
        if max_use is not None:
            cfg["MaxDailyEnergyUse"] = max_use
        return cfg

    def test_low_usage_alert_reports_actual_wh_and_date(self):
        rh = _make_history(self._config(min_use=40000))
        day = {"Date": dt.date(2026, 12, 8), "EnergyUsed": 4660.0}
        rh._check_yesterday_energy_usage(day)

        rh.logger.send_email.assert_called_once()
        subject, body = rh.logger.send_email.call_args.args[0], rh.logger.send_email.call_args.args[1]
        assert subject == "Low Energy Usage Alert"
        assert body == (
            "Hot Water output used 4,660 Wh on 08/12/2026, "
            "which was less than the expected lower limit of 40,000 Wh."
        )

    def test_high_usage_alert_reports_actual_wh_and_date(self):
        rh = _make_history(self._config(max_use=4000))
        day = {"Date": dt.date(2026, 12, 8), "EnergyUsed": 4660.0}
        rh._check_yesterday_energy_usage(day)

        rh.logger.send_email.assert_called_once()
        subject, body = rh.logger.send_email.call_args.args[0], rh.logger.send_email.call_args.args[1]
        assert subject == "High Energy Usage Alert"
        assert body == (
            "Hot Water output used 4,660 Wh on 08/12/2026, "
            "which exceeded the expected upper limit of 4,000 Wh."
        )

    def test_no_alert_when_within_limits(self):
        rh = _make_history(self._config(min_use=1000, max_use=10000))
        day = {"Date": dt.date(2026, 12, 8), "EnergyUsed": 4660.0}
        rh._check_yesterday_energy_usage(day)
        rh.logger.send_email.assert_not_called()

    def test_no_alert_when_no_limits_configured(self):
        rh = _make_history(self._config())
        day = {"Date": dt.date(2026, 12, 8), "EnergyUsed": 0.0}
        rh._check_yesterday_energy_usage(day)
        rh.logger.send_email.assert_not_called()

    def test_rollover_reports_completed_day_not_new_day(self):
        """Issue 145: when the output runs across midnight a new day is appended, but
        the alert must report the day that just ended, not the fresh 0 Wh day."""
        rh = _make_history(self._config(min_use=40000))
        st1 = _status(meter_reading=5000.0, is_on=True, output_type="meter")
        rh.start_run(SystemState.AUTO, StateReasonOn.ACTIVE_RUN_PLAN, st1)
        # Accumulate 4660 Wh on the (soon to be) completed day.
        st2 = _status(meter_reading=9660.0, is_on=True, output_type="meter")
        rh.tick(st2)

        # Backdate the current day so the next tick triggers a rollover with the
        # device still on (which appends a new day for today).
        yesterday = DateHelper.today() - dt.timedelta(days=1)
        rh.history["DailyData"][-1]["Date"] = yesterday

        st3 = _status(meter_reading=9660.0, is_on=True, output_type="meter")
        rolled = rh.tick(st3)

        assert rolled is True
        # A new day for today should have been appended ahead of the completed day.
        assert len(rh.history["DailyData"]) == 2
        completed_day = rh.history["DailyData"][-2]
        assert completed_day["Date"] == yesterday
        assert completed_day["EnergyUsed"] == pytest.approx(4660.0, rel=1e-3)

        rh.logger.send_email.assert_called_once()
        subject, body = rh.logger.send_email.call_args.args[0], rh.logger.send_email.call_args.args[1]
        assert subject == "Low Energy Usage Alert"
        assert "4,660 Wh" in body
        assert "used 0 Wh" not in body
        assert DateHelper.format(yesterday, "%d/%m/%Y") in body
