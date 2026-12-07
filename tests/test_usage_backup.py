"""Tests for the Amber usage-data truncation guard and backup rotation (issue #136).

Covers:
- PricingManager._is_truncation — the pure decision used to refuse a shrinking write.
- PricingManager._inspect_usage_file — independent on-disk inspection of history.
- PricingManager._rotate_usage_backups — daily + monthly retention of dated backups.
- PricingManager._save_usage_data — the end-to-end guard, side file and backup behaviour.
"""

import datetime as dt
import errno
import sys
from pathlib import Path
from unittest.mock import MagicMock

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import pricing
from config_schemas import ConfigSchema
from local_enumerations import AmberAPIMode
from pricing import PricingManager
from sc_foundation import CSVReader, DateHelper

USAGE_SCHEMA = ConfigSchema().amber_usage_csv_config


# ---------------------------------------------------------------------------
# Helpers / fakes
# ---------------------------------------------------------------------------


class _FakeConfig:
    """Minimal config stand-in keyed on (section, key) tuples."""

    def __init__(self, values: dict) -> None:
        self._values = values

    def get(self, section: str, key: str | None = None, default=None):  # noqa: ANN001, ANN201
        if key is None:
            return self._values.get(section, default)
        return self._values.get((section, key), default)


def _usage_row(day: dt.date, hour: int, channel: str = "general") -> dict:
    """Build one hourly usage row in the format _save_usage_data() writes."""
    start = dt.datetime.combine(day, dt.time(hour, 0, 0))
    return {
        "Date": day,
        "Channel": channel,
        "StartDateTime": start,
        "EndDateTime": start + dt.timedelta(hours=1),
        "Minutes": 60,
        "Usage": 1.0,
        "Price": 10.0,
        "Cost": 0.1,
    }


def _write_usage_file(path: Path, rows: list[dict]) -> None:
    """Write usage rows to a CSV in the standard schema."""
    CSVReader(path, USAGE_SCHEMA).write_csv(rows)


def _make_pm(config_values: dict) -> PricingManager:
    """Build a PricingManager without running the network-touching initialiser."""
    pm = PricingManager.__new__(PricingManager)
    pm.logger = MagicMock()
    pm.config = _FakeConfig(config_values)
    pm.report_critical_errors_delay = None
    pm.usage_data = []
    pm.mode = AmberAPIMode.OFFLINE
    pm.concurrent_error_count = 0
    return pm


# ---------------------------------------------------------------------------
# _is_truncation
# ---------------------------------------------------------------------------


class TestIsTruncation:
    """The pure guard decision."""

    def test_empty_disk_never_truncates(self):
        # First run: nothing on disk to protect.
        assert PricingManager._is_truncation(0, 0, 0, None) is False

    def test_normal_append_not_truncation(self):
        # Disk has 200 days, new data has 200 days: a healthy rewrite.
        assert PricingManager._is_truncation(2000, 200, 200, None) is False

    def test_small_rollover_within_grace(self):
        # Losing a day or two to date rollover is allowed.
        assert PricingManager._is_truncation(2000, 200, 199, None) is False

    def test_big_drop_is_truncation(self):
        # Disk has 200 days but the write covers only 6: history would be lost.
        assert PricingManager._is_truncation(2000, 200, 6, None) is True

    def test_failed_read_short_write_is_truncation(self):
        # Read returned nothing (span 0) so only the freshly downloaded days remain.
        assert PricingManager._is_truncation(2000, 200, 0, None) is True

    def test_max_history_trim_not_truncation(self):
        # Retention caps the expected span, so trimming to it is legitimate.
        assert PricingManager._is_truncation(2000, 200, 30, 30) is False

    def test_drop_below_max_history_is_truncation(self):
        # Even with a 30-day cap, dropping to 6 days signals a lost read.
        assert PricingManager._is_truncation(2000, 200, 6, 30) is True


# ---------------------------------------------------------------------------
# _inspect_usage_file
# ---------------------------------------------------------------------------


class TestInspectUsageFile:
    """Independent on-disk inspection, used to spot a failed typed read."""

    def test_missing_file(self, tmp_path):
        pm = _make_pm({})
        assert pm._inspect_usage_file(tmp_path / "nope.csv") == (0, 0)

    def test_counts_rows_and_span(self, tmp_path):
        pm = _make_pm({})
        path = tmp_path / "usage.csv"
        rows = [_usage_row(dt.date(2026, 1, 1), 0), _usage_row(dt.date(2026, 1, 1), 1), _usage_row(dt.date(2026, 3, 2), 0)]
        _write_usage_file(path, rows)
        row_count, span_days = pm._inspect_usage_file(path)
        assert row_count == 3
        assert span_days == (dt.date(2026, 3, 2) - dt.date(2026, 1, 1)).days

    def test_header_only_file(self, tmp_path):
        pm = _make_pm({})
        path = tmp_path / "usage.csv"
        path.write_text("Date,Channel,StartDateTime,EndDateTime,Minutes,Usage,Price,Cost\n", encoding="utf-8")
        assert pm._inspect_usage_file(path) == (0, 0)


# ---------------------------------------------------------------------------
# _rotate_usage_backups
# ---------------------------------------------------------------------------


class TestRotateBackups:
    """Daily + monthly retention of dated backup files."""

    @staticmethod
    def _touch_backup(backup_dir: Path, stem: str, day: dt.date) -> Path:
        path = backup_dir / f"{stem}_{day:%Y%m%d}.csv"
        path.write_text("Date\n", encoding="utf-8")
        return path

    def test_keeps_daily_and_monthly_forever(self, tmp_path):
        pm = _make_pm({})
        src = tmp_path / "amber_usage_data.csv"
        backup_dir = tmp_path / "backups"
        backup_dir.mkdir()
        today = DateHelper.today()
        recent = self._touch_backup(backup_dir, src.stem, today)
        recent_old = self._touch_backup(backup_dir, src.stem, today - dt.timedelta(days=10))
        jan_first = self._touch_backup(backup_dir, src.stem, dt.date(2025, 1, 5))
        jan_later = self._touch_backup(backup_dir, src.stem, dt.date(2025, 1, 20))
        feb_only = self._touch_backup(backup_dir, src.stem, dt.date(2025, 2, 10))

        pm._rotate_usage_backups(src, backup_dir, backup_days=90, backup_months=-1)

        # Daily window keeps recent copies; monthly keeps the first of each old month.
        assert recent.exists()
        assert recent_old.exists()
        assert jan_first.exists()
        assert feb_only.exists()
        # The later January copy is neither recent nor the month's first, so it goes.
        assert not jan_later.exists()

    def test_no_monthly_retention_drops_old(self, tmp_path):
        pm = _make_pm({})
        src = tmp_path / "amber_usage_data.csv"
        backup_dir = tmp_path / "backups"
        backup_dir.mkdir()
        today = DateHelper.today()
        recent = self._touch_backup(backup_dir, src.stem, today)
        jan_first = self._touch_backup(backup_dir, src.stem, dt.date(2025, 1, 5))
        feb_only = self._touch_backup(backup_dir, src.stem, dt.date(2025, 2, 10))

        pm._rotate_usage_backups(src, backup_dir, backup_days=90, backup_months=0)

        assert recent.exists()
        assert not jan_first.exists()
        assert not feb_only.exists()

    def test_ignores_unrelated_files(self, tmp_path):
        pm = _make_pm({})
        src = tmp_path / "amber_usage_data.csv"
        backup_dir = tmp_path / "backups"
        backup_dir.mkdir()
        unrelated = backup_dir / "notes.txt"
        unrelated.write_text("keep me", encoding="utf-8")
        partial = backup_dir / "amber_usage_data.partial.csv"
        partial.write_text("Date\n", encoding="utf-8")

        pm._rotate_usage_backups(src, backup_dir, backup_days=0, backup_months=0)

        # Only files matching the dated backup pattern are ever touched.
        assert unrelated.exists()
        assert partial.exists()


# ---------------------------------------------------------------------------
# _save_usage_data — end-to-end
# ---------------------------------------------------------------------------


class TestSaveUsageData:
    """The guard, side file and backup behaviour of the full method."""

    def test_failed_read_does_not_truncate(self, tmp_path, monkeypatch):
        today = DateHelper.today()
        usage_file = tmp_path / "amber_usage_data.csv"
        history = [_usage_row(today - dt.timedelta(days=n), 0) for n in range(5, 205)]
        _write_usage_file(usage_file, history)
        original_bytes = usage_file.read_bytes()

        pm = _make_pm({
            ("AmberAPI", "UsageDataFile"): str(usage_file),
            ("AmberAPI", "UsageMaxDays"): -1,
        })
        # Simulate the read coming back empty even though the file is full.
        monkeypatch.setattr(pricing.CSVReader, "read_csv", lambda self: [])  # noqa: ARG005
        new_rows = [_usage_row(today - dt.timedelta(days=n), 0) for n in range(1, 7)]
        monkeypatch.setattr(pm, "_download_amber_usage_data", lambda start_date: new_rows)  # noqa: ARG005

        result = pm._save_usage_data()

        assert result is False
        # The good file is left exactly as it was.
        assert usage_file.read_bytes() == original_bytes
        # The short data is parked in a side file instead.
        side_file = tmp_path / "amber_usage_data.partial.csv"
        assert side_file.exists()
        # A notifiable issue was raised.
        issue_types = {call.kwargs.get("issue_type") for call in pm.logger.report_notifiable_issue.call_args_list}
        assert "Usage Data Truncation" in issue_types

    def test_normal_append_writes_and_backs_up(self, tmp_path, monkeypatch):
        today = DateHelper.today()
        usage_file = tmp_path / "amber_usage_data.csv"
        backup_dir = tmp_path / "backups"
        history = [_usage_row(today - dt.timedelta(days=n), 0) for n in range(2, 12)]
        _write_usage_file(usage_file, history)

        pm = _make_pm({
            ("AmberAPI", "UsageDataFile"): str(usage_file),
            ("AmberAPI", "UsageMaxDays"): -1,
            ("AmberAPI", "UsageBackupDir"): str(backup_dir),
            ("AmberAPI", "UsageBackupDays"): 90,
            ("AmberAPI", "UsageBackupMonths"): -1,
        })
        new_rows = [_usage_row(today - dt.timedelta(days=1), 0)]
        monkeypatch.setattr(pm, "_download_amber_usage_data", lambda start_date: new_rows)  # noqa: ARG005

        result = pm._save_usage_data()

        assert result is True
        # The new day is now in the file.
        written = CSVReader(usage_file, USAGE_SCHEMA).read_csv()
        assert any(row["Date"] == today - dt.timedelta(days=1) for row in written)
        # A dated backup of the pre-write file was created.
        backup = backup_dir / f"amber_usage_data_{today:%Y%m%d}.csv"
        assert backup.exists()
        pm.logger.report_notifiable_issue.assert_not_called()

    def test_backup_skips_unavailable_offbox_without_crashing(self, tmp_path, monkeypatch):
        """A dead backup mount must not crash the save (issue #141).

        A stale network mount makes even Path.exists() raise OSError [Errno 19], which
        previously propagated out of the backup step and killed the controller thread.
        The save must now complete, still back up the available location, and log the
        failed one as a warning.
        """
        today = DateHelper.today()
        usage_file = tmp_path / "amber_usage_data.csv"
        backup_dir = tmp_path / "backups"
        offbox_dir = "/mnt/macminiau/Backups/amber-data"
        history = [_usage_row(today - dt.timedelta(days=n), 0) for n in range(2, 12)]
        _write_usage_file(usage_file, history)

        pm = _make_pm({
            ("AmberAPI", "UsageDataFile"): str(usage_file),
            ("AmberAPI", "UsageMaxDays"): -1,
            ("AmberAPI", "UsageBackupDir"): str(backup_dir),
            ("AmberAPI", "UsageBackupOffboxDir"): offbox_dir,
            ("AmberAPI", "UsageBackupDays"): 90,
            ("AmberAPI", "UsageBackupMonths"): -1,
        })
        new_rows = [_usage_row(today - dt.timedelta(days=1), 0)]
        monkeypatch.setattr(pm, "_download_amber_usage_data", lambda start_date: new_rows)  # noqa: ARG005

        # The offbox mount is unavailable: probing it raises as a stale mount would.
        real_select = pricing.SCCommon.select_folder_location

        def fake_select(folder_path=None, create_folder=False):  # noqa: ANN001, ANN202, FBT002
            if folder_path == offbox_dir:
                raise OSError(errno.ENODEV, "No such device", offbox_dir)
            return real_select(folder_path, create_folder=create_folder)

        monkeypatch.setattr(pricing.SCCommon, "select_folder_location", fake_select)

        # Must complete normally despite the dead offbox mount.
        result = pm._save_usage_data()

        assert result is True
        # The available location was still backed up.
        assert (backup_dir / f"amber_usage_data_{today:%Y%m%d}.csv").exists()
        # The offbox failure was logged as a warning, not raised.
        warnings = [call.args[0] for call in pm.logger.log_message.call_args_list if call.args[1:2] == ("warning",)]
        assert any(offbox_dir in msg for msg in warnings)

    def test_first_run_creates_file_without_backup(self, tmp_path, monkeypatch):
        today = DateHelper.today()
        usage_file = tmp_path / "amber_usage_data.csv"
        backup_dir = tmp_path / "backups"

        pm = _make_pm({
            ("AmberAPI", "UsageDataFile"): str(usage_file),
            ("AmberAPI", "UsageMaxDays"): -1,
            ("AmberAPI", "UsageBackupDir"): str(backup_dir),
        })
        new_rows = [_usage_row(today - dt.timedelta(days=n), 0) for n in range(1, 4)]
        monkeypatch.setattr(pm, "_download_amber_usage_data", lambda start_date: new_rows)  # noqa: ARG005

        result = pm._save_usage_data()

        assert result is True
        assert usage_file.exists()
        # Nothing to back up on the first run (no prior file existed).
        assert not (backup_dir / f"amber_usage_data_{today:%Y%m%d}.csv").exists()
        pm.logger.report_notifiable_issue.assert_not_called()
