"""Tests for device-status refresh around output action sequences (Issue 147).

Before Issue 147 the main loop skipped the blocking device refresh whenever *any* output
had an unconfirmed action, even after its sequence had already finished in the
SmartDeviceWorker. The refresh that ``_evaluate_conditions`` then ran was never fed to the
temp-probe averager. So every output switch (e.g. the Sydney Solar Fan flapping) cost every
probe a sample, which could drain the Temp Roof window below ``TempProbeMinSamples`` and
switch the Solar Pump off.

Strategy (mirrors test_temp_probe_reporting.py): build a ``PowerController`` with
``object.__new__`` and set just the attributes the methods under test touch.
"""

from __future__ import annotations

# This test module exercises private controller internals and lives outside a package.
# ruff: noqa: INP001, SLF001
import sys
from pathlib import Path
from unittest.mock import MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from controller import PowerController


def _make_output(pending_request_id: str | None = None, has_pending: bool = True) -> MagicMock:
    """Build a mock OutputManager, optionally with a pending action carrying a worker request id."""
    output = MagicMock()
    if has_pending:
        action = MagicMock()
        action.worker_request_id = pending_request_id
        output.get_action_request.return_value = action
    else:
        output.get_action_request.return_value = None
    output.evaluate_conditions.return_value = None  # No new action requested
    return output


def _make_controller(outputs: list[MagicMock], results: dict[str, object]) -> PowerController:
    """Build a controller whose worker reports ``results`` (request id -> result) as finished."""
    ctl = object.__new__(PowerController)
    ctl.outputs = outputs
    ctl.logger = MagicMock()
    ctl.smart_device_worker = MagicMock()
    ctl.smart_device_worker.get_result.side_effect = results.get
    ctl.temp_probe_averager = MagicMock()
    ctl._smart_device_sequence_requests = {}
    ctl.set_wake_event = MagicMock()
    return ctl


def _ok_result() -> MagicMock:
    result = MagicMock()
    result.ok = True
    return result


class TestHasInFlightSequences:
    def test_no_pending_actions(self):
        ctl = _make_controller([_make_output(has_pending=False)], {})
        assert ctl._has_in_flight_sequences() is False

    def test_pending_without_result_is_in_flight(self):
        ctl = _make_controller([_make_output("req-1")], {})
        assert ctl._has_in_flight_sequences() is True

    def test_pending_with_result_is_not_in_flight(self):
        # The sequence has finished; only the output's confirmation is outstanding.
        ctl = _make_controller([_make_output("req-1")], {"req-1": _ok_result()})
        assert ctl._has_in_flight_sequences() is False

    def test_one_of_several_still_running(self):
        outputs = [_make_output("req-1"), _make_output("req-2"), _make_output(has_pending=False)]
        ctl = _make_controller(outputs, {"req-1": _ok_result()})
        assert ctl._has_in_flight_sequences() is True

    def test_pending_without_request_id_is_ignored(self):
        ctl = _make_controller([_make_output(None)], {})
        assert ctl._has_in_flight_sequences() is False


class TestEvaluateConditionsRefresh:
    def test_fresh_view_not_refreshed_again(self):
        output = _make_output("req-1")
        ctl = _make_controller([output], {"req-1": _ok_result()})
        ctl._refresh_device_statuses = MagicMock()
        view = MagicMock()

        assert ctl._evaluate_conditions(view, view_is_fresh=True) is True

        ctl._refresh_device_statuses.assert_not_called()
        output.record_action_complete.assert_called_once()
        assert output.record_action_complete.call_args.args[1] is view

    def test_stale_view_refreshed_and_recorded(self):
        output = _make_output("req-1")
        ctl = _make_controller([output], {"req-1": _ok_result()})
        fresh_view = MagicMock()
        ctl._refresh_device_statuses = MagicMock(return_value=fresh_view)

        assert ctl._evaluate_conditions(MagicMock(), view_is_fresh=False) is True

        ctl._refresh_device_statuses.assert_called_once()
        ctl.temp_probe_averager.record.assert_called_once_with(fresh_view)
        assert output.record_action_complete.call_args.args[1] is fresh_view

    def test_still_pending_output_skipped(self):
        output = _make_output("req-1")
        ctl = _make_controller([output], {})
        ctl._refresh_device_statuses = MagicMock()

        assert ctl._evaluate_conditions(MagicMock(), view_is_fresh=False) is False

        ctl._refresh_device_statuses.assert_not_called()
        output.evaluate_conditions.assert_not_called()
