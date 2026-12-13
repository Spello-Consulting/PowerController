"""Tests for the smart device "not seen" email alert (issue #153).

These exercise ``PowerController._check_devices_not_seen`` against a lightweight stub ``self``
and a synthetic ``SmartDeviceView``, asserting when the notifiable issue is reported (alert) or
cleared (recovery), and how the global and per-device settings combine.
"""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from controller import NOT_SEEN_ISSUE_TYPE, PowerController, resolve_not_seen_threshold
from sc_foundation import DateHelper
from sc_smart_device import SmartDeviceStatus, SmartDeviceView


class _StubConfig:
    """Config stub holding just the SCSmartDevices section."""

    def __init__(self, global_hours: float | None = None, devices: list[dict] | None = None) -> None:
        self.section: dict[str, Any] = {"EmailAlertWhenNotSeenForHours": global_hours, "Devices": devices or []}

    def get(self, section: str, key: str | None = None, default: Any = None) -> Any:
        if section != "SCSmartDevices":
            return default
        if key is None:
            return self.section
        value = self.section.get(key)
        return default if value is None else value


def _device(
    device_id: int = 1,
    name: str = "Pool Pump",
    *,
    last_seen_hours_ago: float | None = 0.0,
    expect_offline: bool = False,
) -> dict:
    """Build a device snapshot dict with the fields the check reads."""
    last_seen = None if last_seen_hours_ago is None else DateHelper.now() - dt.timedelta(hours=last_seen_hours_ago)
    return {
        "ID": device_id,
        "Name": name,
        "Online": last_seen_hours_ago is not None and last_seen_hours_ago < 0.1,
        "ExpectOffline": expect_offline,
        "LastSeen": last_seen,
    }


def _make_view(devices: list[dict]) -> SmartDeviceView:
    """Wrap device dicts in a SmartDeviceView with empty component lists."""
    return SmartDeviceView(snapshot=SmartDeviceStatus(devices=devices, outputs=[], inputs=[], meters=[], temp_probes=[]))


def _make_stub(config: _StubConfig, started_hours_ago: float = 100.0) -> SimpleNamespace:
    """Build a stub ``self`` with the attributes the check reads."""
    return SimpleNamespace(
        config=config,
        logger=MagicMock(),
        _started_at=DateHelper.now() - dt.timedelta(hours=started_hours_ago),
    )


def _run(stub: SimpleNamespace, view: SmartDeviceView) -> None:
    PowerController._check_devices_not_seen(stub, view)  # type: ignore[arg-type]  # noqa: SLF001


def _reported(stub: SimpleNamespace) -> bool:
    return stub.logger.report_notifiable_issue.called


def _cleared(stub: SimpleNamespace) -> bool:
    return stub.logger.clear_notifiable_issue.called


# ── Threshold resolution ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("device_config", "global_hours", "expected"),
    [
        ({}, None, None),                                    # nothing configured
        ({}, 6, 6.0),                                        # global applies
        ({}, 0, None),                                       # global 0 = disabled
        ({"EmailAlertWhenNotSeenForHours": 12}, 6, 12.0),    # device overrides global
        ({"EmailAlertWhenNotSeenForHours": 0}, 6, None),     # device 0 disables
        ({"EmailAlertWhenNotSeenForHours": 48}, None, 48.0),  # device only, no global
        ({"EmailAlertWhenNotSeenForHours": 0.5}, None, 0.5),  # fractional hours
    ],
)
def test_resolve_not_seen_threshold(device_config: dict, global_hours: float | None, expected: float | None) -> None:
    assert resolve_not_seen_threshold(device_config, global_hours) == expected


# ── The check itself ──────────────────────────────────────────────────────────


def test_not_configured_never_reports() -> None:
    stub = _make_stub(_StubConfig())
    _run(stub, _make_view([_device(last_seen_hours_ago=500)]))
    assert not _reported(stub)


def test_global_threshold_exceeded_reports_alert() -> None:
    stub = _make_stub(_StubConfig(global_hours=6))
    _run(stub, _make_view([_device(name="Pool Pump", last_seen_hours_ago=7)]))

    stub.logger.report_notifiable_issue.assert_called_once()
    kwargs = stub.logger.report_notifiable_issue.call_args.kwargs
    assert kwargs["entity"] == "Smart device 'Pool Pump'"
    assert kwargs["issue_type"] == NOT_SEEN_ISSUE_TYPE
    assert kwargs["send_delay"] == 0
    assert "7.0 hours" in kwargs["message"]
    assert "last seen" in kwargs["message"]
    assert not _cleared(stub)


def test_seen_within_threshold_clears_for_recovery() -> None:
    stub = _make_stub(_StubConfig(global_hours=6))
    _run(stub, _make_view([_device(name="Pool Pump", last_seen_hours_ago=1)]))

    assert not _reported(stub)
    stub.logger.clear_notifiable_issue.assert_called_once_with(entity="Smart device 'Pool Pump'", issue_type=NOT_SEEN_ISSUE_TYPE)


def test_device_override_beats_global() -> None:
    config = _StubConfig(global_hours=6, devices=[{"Name": "Pool Pump", "EmailAlertWhenNotSeenForHours": 12}])
    stub = _make_stub(config)
    _run(stub, _make_view([_device(name="Pool Pump", last_seen_hours_ago=7)]))
    assert not _reported(stub)
    assert _cleared(stub)


def test_device_zero_disables_alert() -> None:
    config = _StubConfig(global_hours=6, devices=[{"Name": "Spare Plug", "EmailAlertWhenNotSeenForHours": 0}])
    stub = _make_stub(config)
    _run(stub, _make_view([_device(name="Spare Plug", last_seen_hours_ago=500)]))
    assert not _reported(stub)


def test_expect_offline_device_still_alerts() -> None:
    """ExpectOffline only means "may be offline temporarily"; it must not suppress the alert."""
    config = _StubConfig(global_hours=6, devices=[{"Name": "Garage Probe", "EmailAlertWhenNotSeenForHours": 48}])
    stub = _make_stub(config)
    view = _make_view([
        _device(1, "Shed Plug", last_seen_hours_ago=10, expect_offline=True),     # global applies
        _device(2, "Garage Probe", last_seen_hours_ago=50, expect_offline=True),  # per-device applies
        _device(3, "Spare Plug", last_seen_hours_ago=1, expect_offline=True),     # within threshold
    ])
    _run(stub, view)

    reported = [c.kwargs["entity"] for c in stub.logger.report_notifiable_issue.call_args_list]
    cleared = [c.kwargs["entity"] for c in stub.logger.clear_notifiable_issue.call_args_list]
    assert reported == ["Smart device 'Shed Plug'", "Smart device 'Garage Probe'"]
    assert cleared == ["Smart device 'Spare Plug'"]


def test_never_seen_measured_from_startup_below_threshold() -> None:
    stub = _make_stub(_StubConfig(global_hours=6), started_hours_ago=2)
    _run(stub, _make_view([_device(last_seen_hours_ago=None)]))
    assert not _reported(stub)
    assert _cleared(stub)


def test_never_seen_measured_from_startup_above_threshold() -> None:
    stub = _make_stub(_StubConfig(global_hours=6), started_hours_ago=8)
    _run(stub, _make_view([_device(last_seen_hours_ago=None)]))

    stub.logger.report_notifiable_issue.assert_called_once()
    assert "since PowerController started" in stub.logger.report_notifiable_issue.call_args.kwargs["message"]


def test_fractional_hours_threshold() -> None:
    stub = _make_stub(_StubConfig(global_hours=0.5))
    _run(stub, _make_view([_device(1, "A", last_seen_hours_ago=0.75), _device(2, "B", last_seen_hours_ago=0.25)]))

    reported = [c.kwargs["entity"] for c in stub.logger.report_notifiable_issue.call_args_list]
    cleared = [c.kwargs["entity"] for c in stub.logger.clear_notifiable_issue.call_args_list]
    assert reported == ["Smart device 'A'"]
    assert cleared == ["Smart device 'B'"]
