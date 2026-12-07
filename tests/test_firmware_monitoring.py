"""Tests for Shelly firmware-update monitoring (issue #139).

These exercise ``PowerController._check_shelly_firmware_status`` against a lightweight stub
``self`` and a synthetic ``SmartDeviceView``, asserting which devices are logged at startup and
which notifiable issues are raised/cleared under each condition.
"""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace
from unittest.mock import MagicMock

from controller import PowerController
from sc_foundation import DateHelper
from sc_smart_device import SmartDeviceStatus, SmartDeviceView

# 2 days, in seconds — the delay report_notifiable_issue must be given.
EXPECTED_SEND_DELAY = 2 * 24 * 60 * 60


def _device(
    device_id: int = 1,
    name: str = "Pool Pump",
    *,
    protocol: str | None = "RPC",
    online: bool = True,
    update_available: bool = False,
    firmware: str | None = "1.4.4",
    firmware_id: str | None = "20231219-134356/1.4.4-g1234",
    available_firmware: str | None = None,
    simulate: bool = False,
) -> dict:
    """Build a device snapshot dict with the firmware fields the check reads."""
    device: dict = {
        "ID": device_id,
        "Name": name,
        "Online": online,
        "Simulate": simulate,
        "UpdateAvailable": update_available,
        "Firmware": firmware,
        "FirmwareID": firmware_id,
        "AvailableFirmware": available_firmware,
    }
    if protocol is not None:  # Tasmota devices carry no Protocol key at all.
        device["Protocol"] = protocol
    return device


def _make_view(devices: list[dict]) -> SmartDeviceView:
    """Wrap device dicts in a SmartDeviceView with empty component lists."""
    return SmartDeviceView(snapshot=SmartDeviceStatus(devices=devices, outputs=[], inputs=[], meters=[], temp_probes=[]))


def _make_stub(**overrides):
    """Build a stub ``self`` with the attributes the firmware check reads."""
    stub = SimpleNamespace(
        notify_firmware_updates=True,
        _firmware_last_check=None,
        logger=MagicMock(),
    )
    for key, value in overrides.items():
        setattr(stub, key, value)
    return stub


def _run(stub, view):
    PowerController._check_shelly_firmware_status(stub, view)  # noqa: SLF001


def _issue_types(mock_method):
    """Return the set of issue_type values a report/clear mock was called with."""
    return {call.kwargs.get("issue_type") for call in mock_method.call_args_list}


def _debug_messages(logger):
    """Return the debug log messages emitted."""
    return [call.args[0] for call in logger.log_message.call_args_list if len(call.args) >= 2 and call.args[1] == "debug"]


# ---------------------------------------------------------------------------
# Startup logging (Goal 1)
# ---------------------------------------------------------------------------

def test_startup_logs_firmware_and_available_update():
    stub = _make_stub()
    view = _make_view([_device(update_available=True, firmware="1.4.4", available_firmware="1.5.0")])

    _run(stub, view)

    messages = _debug_messages(stub.logger)
    assert any("Pool Pump" in m and "update available: 1.5.0" in m for m in messages)


def test_startup_logs_up_to_date_device():
    stub = _make_stub()
    view = _make_view([_device(update_available=False)])

    _run(stub, view)

    assert any("up to date" in m for m in _debug_messages(stub.logger))


def test_startup_logs_offline_device_as_unknown():
    stub = _make_stub()
    view = _make_view([_device(online=False, update_available=True, available_firmware="1.5.0")])

    _run(stub, view)

    assert any("offline" in m and "firmware status unknown" in m for m in _debug_messages(stub.logger))


def test_startup_logs_unknown_firmware_on_online_device():
    # A real online device whose one-off GetDeviceInfo fetch has not yet populated the
    # firmware version must not be logged as a bogus "firmware None ... up to date".
    stub = _make_stub()
    view = _make_view([_device(firmware=None, firmware_id=None, update_available=False)])

    _run(stub, view)

    messages = _debug_messages(stub.logger)
    assert any("firmware status not yet available" in m for m in messages)
    assert not any("up to date" in m for m in messages)


# ---------------------------------------------------------------------------
# Device-type filtering
# ---------------------------------------------------------------------------

def test_tasmota_device_is_ignored():
    stub = _make_stub()
    view = _make_view([_device(protocol=None, update_available=True, available_firmware="1.5.0")])

    _run(stub, view)

    assert _debug_messages(stub.logger) == []
    stub.logger.report_notifiable_issue.assert_not_called()
    stub.logger.clear_notifiable_issue.assert_not_called()


def test_gen1_shelly_rest_device_is_ignored():
    stub = _make_stub()
    view = _make_view([_device(protocol="REST", update_available=True, available_firmware="1.5.0")])

    _run(stub, view)

    assert _debug_messages(stub.logger) == []
    stub.logger.report_notifiable_issue.assert_not_called()
    stub.logger.clear_notifiable_issue.assert_not_called()


def test_simulated_device_is_ignored():
    # A simulated RPC device has no real firmware (Firmware/FirmwareID are None); it must be
    # skipped entirely so it is neither logged nor notified/cleared.
    stub = _make_stub()
    view = _make_view([_device(simulate=True, firmware=None, firmware_id=None, update_available=True, available_firmware="1.5.0")])

    _run(stub, view)

    assert _debug_messages(stub.logger) == []
    stub.logger.report_notifiable_issue.assert_not_called()
    stub.logger.clear_notifiable_issue.assert_not_called()


# ---------------------------------------------------------------------------
# Notification (Goal 2)
# ---------------------------------------------------------------------------

def test_update_available_reports_issue_with_two_day_delay():
    stub = _make_stub(notify_firmware_updates=True)
    view = _make_view([_device(name="Pool Pump", update_available=True, available_firmware="1.5.0")])

    _run(stub, view)

    stub.logger.report_notifiable_issue.assert_called_once()
    kwargs = stub.logger.report_notifiable_issue.call_args.kwargs
    assert kwargs["entity"] == "Shelly device 'Pool Pump'"
    assert kwargs["issue_type"] == "Firmware update available"
    assert kwargs["send_delay"] == EXPECTED_SEND_DELAY
    stub.logger.clear_notifiable_issue.assert_not_called()


def test_update_available_but_notify_disabled_sends_nothing():
    stub = _make_stub(notify_firmware_updates=False)
    view = _make_view([_device(update_available=True, available_firmware="1.5.0")])

    _run(stub, view)

    stub.logger.report_notifiable_issue.assert_not_called()
    stub.logger.clear_notifiable_issue.assert_not_called()


def test_up_to_date_device_clears_any_tracked_issue():
    stub = _make_stub()
    view = _make_view([_device(name="Pool Pump", update_available=False)])

    _run(stub, view)

    stub.logger.report_notifiable_issue.assert_not_called()
    assert "Firmware update available" in _issue_types(stub.logger.clear_notifiable_issue)
    assert stub.logger.clear_notifiable_issue.call_args.kwargs["entity"] == "Shelly device 'Pool Pump'"


def test_offline_device_is_neither_reported_nor_cleared():
    stub = _make_stub()
    view = _make_view([_device(online=False, update_available=True, available_firmware="1.5.0")])

    _run(stub, view)

    stub.logger.report_notifiable_issue.assert_not_called()
    stub.logger.clear_notifiable_issue.assert_not_called()


# ---------------------------------------------------------------------------
# Cadence gate
# ---------------------------------------------------------------------------

def test_cadence_gate_skips_second_immediate_check():
    stub = _make_stub()
    view = _make_view([_device(update_available=True, available_firmware="1.5.0")])

    _run(stub, view)
    first_count = stub.logger.report_notifiable_issue.call_count
    # Immediate second call: within FIRMWARE_CHECK_INTERVAL, so it should be gated out.
    _run(stub, view)
    assert stub.logger.report_notifiable_issue.call_count == first_count


def test_check_runs_again_after_interval_elapses():
    stub = _make_stub()
    view = _make_view([_device(update_available=True, available_firmware="1.5.0")])

    _run(stub, view)
    # Pretend the last check was over a day ago so the cadence gate reopens.
    stub._firmware_last_check = DateHelper.now() - dt.timedelta(hours=25)  # noqa: SLF001
    _run(stub, view)

    assert stub.logger.report_notifiable_issue.call_count == 2  # noqa: PLR2004
