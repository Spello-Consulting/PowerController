"""Tests for the device offline log (issue #156).

These drive ``DeviceOfflineLog`` with synthetic ``SmartDeviceView`` snapshots, an explicit
``now`` and a CSV file under ``tmp_path``, then read the file back to check its rows. The
controller's guard (only fresh, completed refreshes are logged) is tested with a stub ``self``.
"""

from __future__ import annotations

import csv
import datetime as dt
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import MagicMock

import pytest
from controller import PowerController
from device_offline_log import BACK_ONLINE, DEVICE_NAME, MINUTES_OFFLINE, WENT_OFFLINE, DeviceOfflineLog
from sc_foundation import DateHelper
from sc_smart_device import SmartDeviceStatus, SmartDeviceView

HEADER = [DEVICE_NAME, WENT_OFFLINE, BACK_ONLINE, MINUTES_OFFLINE]
T0 = cast("dt.datetime", DateHelper.extract("2026-12-15 09:00:00", "%Y-%m-%d %H:%M:%S"))


def _at(minutes: float) -> dt.datetime:
    """Return T0 plus a number of minutes."""
    return T0 + dt.timedelta(minutes=minutes)


def _fmt(when: dt.datetime) -> str:
    return when.strftime("%Y-%m-%d %H:%M:%S")


def _view(**online: bool) -> SmartDeviceView:
    """Build a view with one device per keyword (name -> online)."""
    devices = [{"ID": i, "Name": name.replace("_", " "), "Online": state} for i, (name, state) in enumerate(online.items(), start=1)]
    return SmartDeviceView(snapshot=SmartDeviceStatus(devices=devices, outputs=[], inputs=[], meters=[], temp_probes=[]))


def _read(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        assert reader.fieldnames == HEADER
        return list(reader)


def _write(path: Path, rows: list[list[str]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(HEADER)
        writer.writerows(rows)


@pytest.fixture
def log_path(tmp_path: Path) -> Path:
    return tmp_path / "device_offline_log.csv"


@pytest.fixture
def tracker(log_path: Path) -> DeviceOfflineLog:
    t = DeviceOfflineLog(MagicMock())
    t.configure(str(log_path), 365)
    return t


# ── Normal running ────────────────────────────────────────────────────────────


def test_all_online_writes_nothing(tracker: DeviceOfflineLog, log_path: Path) -> None:
    tracker.update(_view(Pool_Pump=True, Probe=True), now=_at(0))
    tracker.update(_view(Pool_Pump=True, Probe=True), now=_at(1))
    assert not log_path.exists()


def test_device_going_offline_opens_a_row(tracker: DeviceOfflineLog, log_path: Path) -> None:
    tracker.update(_view(Pool_Pump=True, Probe=True), now=_at(0))
    tracker.update(_view(Pool_Pump=False, Probe=True), now=_at(5))

    assert _read(log_path) == [{DEVICE_NAME: "Pool Pump", WENT_OFFLINE: _fmt(_at(5)), BACK_ONLINE: "", MINUTES_OFFLINE: ""}]


def test_device_coming_back_closes_the_row(tracker: DeviceOfflineLog, log_path: Path) -> None:
    tracker.update(_view(Pool_Pump=True), now=_at(0))
    tracker.update(_view(Pool_Pump=False), now=_at(5))
    tracker.update(_view(Pool_Pump=False), now=_at(20))
    tracker.update(_view(Pool_Pump=True), now=_at(47.4))

    assert _read(log_path) == [{DEVICE_NAME: "Pool Pump", WENT_OFFLINE: _fmt(_at(5)), BACK_ONLINE: _fmt(_at(47.4)), MINUTES_OFFLINE: "42"}]
    assert tracker.offline_since == {}


def test_repeated_offline_ticks_add_no_rows(tracker: DeviceOfflineLog, log_path: Path) -> None:
    for minute in range(10):
        tracker.update(_view(Pool_Pump=False), now=_at(minute))
    assert len(_read(log_path)) == 1


def test_two_outages_give_two_rows(tracker: DeviceOfflineLog, log_path: Path) -> None:
    tracker.update(_view(Pool_Pump=False, Probe=True), now=_at(0))
    tracker.update(_view(Pool_Pump=True, Probe=False), now=_at(10))
    tracker.update(_view(Pool_Pump=False, Probe=True), now=_at(30))

    rows = _read(log_path)
    assert [(r[DEVICE_NAME], r[WENT_OFFLINE], r[BACK_ONLINE], r[MINUTES_OFFLINE]) for r in rows] == [
        ("Pool Pump", _fmt(_at(0)), _fmt(_at(10)), "10"),
        ("Probe", _fmt(_at(10)), _fmt(_at(30)), "20"),
        ("Pool Pump", _fmt(_at(30)), "", ""),
    ]


# ── Startup ───────────────────────────────────────────────────────────────────


def test_startup_offline_with_open_row_keeps_it(tracker: DeviceOfflineLog, log_path: Path) -> None:
    _write(log_path, [["Pool Pump", _fmt(_at(-60)), "", ""]])

    tracker.update(_view(Pool_Pump=False), now=_at(0))
    assert len(_read(log_path)) == 1
    assert tracker.offline_since["Pool Pump"] == _at(-60)

    tracker.update(_view(Pool_Pump=True), now=_at(30))
    assert _read(log_path) == [{DEVICE_NAME: "Pool Pump", WENT_OFFLINE: _fmt(_at(-60)), BACK_ONLINE: _fmt(_at(30)), MINUTES_OFFLINE: "90"}]


def test_startup_offline_without_open_row_opens_one(tracker: DeviceOfflineLog, log_path: Path) -> None:
    _write(log_path, [["Pool Pump", _fmt(_at(-60)), _fmt(_at(-50)), "10"]])

    tracker.update(_view(Pool_Pump=False), now=_at(0))

    rows = _read(log_path)
    assert len(rows) == 2
    assert rows[1] == {DEVICE_NAME: "Pool Pump", WENT_OFFLINE: _fmt(_at(0)), BACK_ONLINE: "", MINUTES_OFFLINE: ""}


def test_startup_online_with_open_row_closes_it_now(tracker: DeviceOfflineLog, log_path: Path) -> None:
    _write(log_path, [["Pool Pump", _fmt(_at(-60)), "", ""]])

    tracker.update(_view(Pool_Pump=True), now=_at(0))

    assert _read(log_path) == [{DEVICE_NAME: "Pool Pump", WENT_OFFLINE: _fmt(_at(-60)), BACK_ONLINE: _fmt(_at(0)), MINUTES_OFFLINE: "60"}]


def test_open_rows_for_unknown_devices_are_left_alone(tracker: DeviceOfflineLog, log_path: Path) -> None:
    _write(log_path, [["Old Device", _fmt(_at(-60)), "", ""]])

    tracker.update(_view(Pool_Pump=False), now=_at(0))

    rows = _read(log_path)
    assert rows[0] == {DEVICE_NAME: "Old Device", WENT_OFFLINE: _fmt(_at(-60)), BACK_ONLINE: "", MINUTES_OFFLINE: ""}
    assert rows[1][DEVICE_NAME] == "Pool Pump"


# ── Retention, configuration and errors ──────────────────────────────────────


def test_retention_drops_old_closed_rows_only(log_path: Path) -> None:
    tracker = DeviceOfflineLog(MagicMock())
    tracker.configure(str(log_path), 30)
    _write(log_path, [
        ["Probe", _fmt(_at(-60 * 24 * 50)), _fmt(_at(-60 * 24 * 40)), "14400"],  # closed 40 days ago: dropped
        ["Garage", _fmt(_at(-60 * 24 * 50)), "", ""],                              # open: kept
        ["Probe", _fmt(_at(-60 * 24 * 20)), _fmt(_at(-60 * 24 * 19)), "1440"],    # closed 19 days ago: kept
    ])

    tracker.update(_view(Pool_Pump=False, Garage=False, Probe=True), now=_at(0))

    assert [(r[DEVICE_NAME], r[BACK_ONLINE] == "") for r in _read(log_path)] == [("Garage", True), ("Probe", False), ("Pool Pump", True)]


def test_blank_file_name_disables_the_log(tmp_path: Path) -> None:
    tracker = DeviceOfflineLog(MagicMock())
    tracker.configure("", 365)
    tracker.update(_view(Pool_Pump=False), now=_at(0))
    assert not tracker.enabled
    assert not list(tmp_path.iterdir())


def test_changing_the_file_resyncs(tracker: DeviceOfflineLog, log_path: Path, tmp_path: Path) -> None:
    tracker.update(_view(Pool_Pump=False), now=_at(0))
    assert "Pool Pump" in tracker.offline_since

    other = tmp_path / "other.csv"
    tracker.configure(str(other), 365)
    tracker.update(_view(Pool_Pump=False), now=_at(5))

    assert _read(other)[0][WENT_OFFLINE] == _fmt(_at(5))
    assert len(_read(log_path)) == 1


def test_reconfiguring_the_same_file_keeps_state(tracker: DeviceOfflineLog, log_path: Path) -> None:
    tracker.update(_view(Pool_Pump=False), now=_at(0))
    tracker.configure(str(log_path), 100)
    tracker.update(_view(Pool_Pump=False), now=_at(5))
    assert len(_read(log_path)) == 1
    assert tracker.max_days == 100


def test_unreadable_file_is_logged_and_retried(tracker: DeviceOfflineLog, log_path: Path) -> None:
    log_path.write_text("Wrong,Header\nx,y\n", encoding="utf-8")

    tracker.update(_view(Pool_Pump=False), now=_at(0))
    assert cast("MagicMock", tracker.logger).log_message.call_args.args[1] == "error"
    assert tracker.offline_since == {}

    _write(log_path, [])
    tracker.update(_view(Pool_Pump=False), now=_at(1))
    assert _read(log_path)[0][WENT_OFFLINE] == _fmt(_at(1))


# ── Controller wiring ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("view_is_fresh", "refresh_ok", "expected"),
    [(True, True, True), (True, False, False), (False, True, False), (False, False, False)],
)
def test_controller_only_logs_completed_fresh_refreshes(view_is_fresh: bool, refresh_ok: bool, expected: bool) -> None:
    stub = SimpleNamespace(device_offline_log=MagicMock(), _last_device_refresh_ok=refresh_ok)
    view = _view(Pool_Pump=False)

    PowerController._update_device_offline_log(stub, view, view_is_fresh=view_is_fresh)  # type: ignore[arg-type]  # noqa: SLF001

    assert stub.device_offline_log.update.called is expected
