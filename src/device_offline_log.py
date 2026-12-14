"""Track when smart devices go offline and come back online, in a CSV file (issue #156).

Each offline period is one row in the CSV file:

* ``Device Name``: the device's configured name.
* ``Went Offline``: when PowerController first saw the device offline.
* ``Back Online``: when it was seen online again (blank while still offline).
* ``Time Offline (mins)``: the length of the outage in whole minutes (blank while still offline).

A row with a blank ``Back Online`` is an *open* row. Open rows survive a restart: if a device is
still offline when PowerController starts, its existing open row is kept rather than a new one
being started.
"""

from __future__ import annotations

import datetime as dt
from typing import TYPE_CHECKING, Any

from config_schemas import ConfigSchema
from sc_foundation import CSVReader, DateHelper, SCCommon

if TYPE_CHECKING:
    from sc_foundation import SCLogger
    from sc_smart_device import SmartDeviceView

DEVICE_NAME = "Device Name"
WENT_OFFLINE = "Went Offline"
BACK_ONLINE = "Back Online"
MINUTES_OFFLINE = "Time Offline (mins)"
DATETIME_FORMAT = "%Y-%m-%d %H:%M:%S"
DEFAULT_OFFLINE_LOG_FILE = "logs/device_offline_log.csv"
DEFAULT_OFFLINE_LOG_MAX_DAYS = 365


class DeviceOfflineLog:
    """Record each smart device outage as a row in a CSV file."""

    def __init__(self, logger: SCLogger) -> None:
        """Create a disabled tracker; call configure() to enable it.

        Args:
            logger (SCLogger): Logger for status and error messages.
        """
        self.logger = logger
        self.file_name: str | None = None
        self.max_days: int = DEFAULT_OFFLINE_LOG_MAX_DAYS
        # Went Offline time of every device with an open row, keyed by device name.
        self.offline_since: dict[str, dt.datetime] = {}
        self._synced = False

    @property
    def enabled(self) -> bool:
        """bool: True if a log file is configured."""
        return bool(self.file_name)

    def configure(self, file_name: str | None, max_days: int | None = None) -> None:
        """Set (or change) the log file and retention.

        Called at startup and on each config reload. If the file changes, the open rows are
        re-read from the new file on the next update().

        Args:
            file_name (str | None): The CSV file name. Blank or None disables the log.
            max_days (int | None): Closed rows whose Back Online time is older than this are dropped.
        """
        file_name = file_name or None
        if file_name != self.file_name:
            self.file_name = file_name
            self.offline_since = {}
            self._synced = False
        self.max_days = int(max_days) if max_days else DEFAULT_OFFLINE_LOG_MAX_DAYS

    def update(self, view: SmartDeviceView, now: dt.datetime | None = None) -> None:
        """Open or close offline rows to match the devices' current online state.

        The first call after configure() loads the open rows from the file, so a device that was
        offline when PowerController last stopped keeps its original Went Offline time.

        Args:
            view (SmartDeviceView): A snapshot from a completed status refresh.
            now (dt.datetime | None): The current time. Defaults to DateHelper.now().
        """
        if not self.enabled:
            return
        now = (now or DateHelper.now()).replace(microsecond=0)
        startup = not self._synced
        if startup and not self._sync_from_file():
            return

        went_offline: list[str] = []
        came_online: dict[str, dt.datetime] = {}
        for device_id in view.get_device_id_list():
            name = view.get_device_name(device_id)
            online = view.get_device_online(device_id)
            if not online and name not in self.offline_since:
                went_offline.append(name)
            elif online and name in self.offline_since:
                came_online[name] = self.offline_since[name]
            elif startup and not online:
                self.logger.log_message(
                    f"Smart device {name} has been offline since {self.offline_since[name]:{DATETIME_FORMAT}} (before PowerController started).",
                    "summary",
                )

        if not went_offline and not came_online:
            return

        if not self._write_changes(went_offline, came_online, now):
            return

        for name in went_offline:
            self.offline_since[name] = now
            self.logger.log_message(f"Smart device {name} has gone offline; recorded in the device offline log.", "summary")
        for name, since in came_online.items():
            del self.offline_since[name]
            if startup:
                self.logger.log_message(
                    f"Smart device {name} came back online while PowerController was stopped (offline since {since:{DATETIME_FORMAT}}); "
                    "recording it as back online now.",
                    "summary",
                )
            else:
                self.logger.log_message(f"Smart device {name} is back online after {_minutes_between(since, now)} minutes.", "summary")

    # ── Internals ────────────────────────────────────────────────────────────

    def _csv_reader(self) -> CSVReader | None:
        """Return a CSVReader for the configured file, or None if it can't be resolved.

        Returns:
            CSVReader | None: The reader, or None on error (already logged).
        """
        file_path = SCCommon.select_file_location(self.file_name)  # pyright: ignore[reportArgumentType]
        if not file_path:
            self.logger.log_message(f"Unable to resolve the device offline log file {self.file_name}.", "error")
            return None
        return CSVReader(file_path, ConfigSchema().device_offline_log_config)

    def _read_rows(self, reader: CSVReader) -> list[dict[str, Any]] | None:
        """Read all rows from the file, converting the blank-able columns.

        Args:
            reader (CSVReader): The reader for the log file.

        Returns:
            list[dict] | None: The rows (empty if the file doesn't exist yet), or None on error.
        """
        try:
            raw_rows = reader.read_csv() or []
            rows = []
            for row in raw_rows:
                back_online = row.get(BACK_ONLINE) or ""
                minutes = row.get(MINUTES_OFFLINE) or ""
                rows.append({
                    DEVICE_NAME: row[DEVICE_NAME],
                    WENT_OFFLINE: row[WENT_OFFLINE],
                    BACK_ONLINE: DateHelper.extract(back_online, DATETIME_FORMAT) if back_online else None,
                    MINUTES_OFFLINE: int(float(minutes)) if minutes else None,
                })
        except (ImportError, TypeError, ValueError, KeyError, OSError) as e:
            self.logger.log_message(f"Error reading the device offline log {self.file_name}: {e}", "error")
            return None
        return rows

    def _sync_from_file(self) -> bool:
        """Load the open rows from the file into offline_since.

        Returns:
            bool: True if the file was read (or doesn't exist yet), False on error.
        """
        reader = self._csv_reader()
        if reader is None:
            return False
        rows = self._read_rows(reader)
        if rows is None:
            return False

        self.offline_since = {}
        for row in rows:
            if row[BACK_ONLINE] is None:
                name = row[DEVICE_NAME]
                if name not in self.offline_since or row[WENT_OFFLINE] > self.offline_since[name]:
                    self.offline_since[name] = row[WENT_OFFLINE]
        self._synced = True
        return True

    def _write_changes(self, went_offline: list[str], came_online: dict[str, dt.datetime], now: dt.datetime) -> bool:
        """Apply the new and closed rows to the file.

        Args:
            went_offline (list[str]): Devices to open a new row for.
            came_online (dict[str, dt.datetime]): Devices whose open rows should be closed (keyed by name).
            now (dt.datetime): The current time, used for new and closed rows.

        Returns:
            bool: True if the file was written, False on error (already logged).
        """
        reader = self._csv_reader()
        if reader is None:
            return False
        rows = self._read_rows(reader)
        if rows is None:
            return False

        for row in rows:
            if row[BACK_ONLINE] is None and row[DEVICE_NAME] in came_online:
                row[BACK_ONLINE] = now
                row[MINUTES_OFFLINE] = _minutes_between(row[WENT_OFFLINE], now)
        rows.extend({DEVICE_NAME: name, WENT_OFFLINE: now, BACK_ONLINE: None, MINUTES_OFFLINE: None} for name in went_offline)

        cutoff = now - dt.timedelta(days=self.max_days)
        rows = [row for row in rows if row[BACK_ONLINE] is None or row[BACK_ONLINE] >= cutoff]
        rows.sort(key=lambda row: (row[WENT_OFFLINE], row[DEVICE_NAME]))

        output = [
            {
                DEVICE_NAME: row[DEVICE_NAME],
                WENT_OFFLINE: row[WENT_OFFLINE],
                BACK_ONLINE: row[BACK_ONLINE].strftime(DATETIME_FORMAT) if row[BACK_ONLINE] else "",
                MINUTES_OFFLINE: "" if row[MINUTES_OFFLINE] is None else str(row[MINUTES_OFFLINE]),
            }
            for row in rows
        ]
        if not output:
            # Only possible if the file was emptied while a device was offline: nothing to close.
            return True
        try:
            reader.write_csv(output)
        except (ValueError, TypeError, OSError) as e:
            self.logger.log_message(f"Error writing the device offline log {self.file_name}: {e}", "error")
            return False
        return True


def _minutes_between(start: dt.datetime, end: dt.datetime) -> int:
    """Return the whole minutes from start to end (never negative).

    Args:
        start (dt.datetime): The start time.
        end (dt.datetime): The end time.

    Returns:
        int: The rounded number of minutes.
    """
    return max(0, round((end - start).total_seconds() / 60))
