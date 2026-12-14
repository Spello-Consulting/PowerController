# Keep track of when smart devices go offline

**Status:** Implemented — awaiting review
**Issue:** [Spello-Consulting/PowerController#156](https://github.com/Spello-Consulting/PowerController/issues/156)
**Classification:** Major change (feature branch + tests + docs + PR)
**Branch:** `issue-156-device-offline-log`

---

## 1. Goal

Record every period a smart device is offline in a CSV file, one row per period:

| Column | Example | Notes |
|---|---|---|
| `Device Name` | `Pool Pump` | The device's `Name` from `SCSmartDevices.Devices`. |
| `Went Offline` | `2026-12-15 09:12:30` | When PowerController first saw the device offline. |
| `Back Online` | `2026-12-15 09:47:00` | Blank while the device is still offline. |
| `Time Offline (mins)` | `34` | Whole minutes, blank while the device is still offline. |

* When a device goes offline, append a row with `Device Name` and `Went Offline`.
* When it comes back online, complete that row with `Back Online` and `Time Offline (mins)`.
* At startup, a device that is offline gets a new row **only if it has no open row** (a row with
  a blank `Back Online`). An open row means the device was already offline when PowerController
  last stopped, so its original `Went Offline` time is kept and logged.

## 2. Where "online" comes from

`SmartDeviceView.get_device_online(device_id)`, the `Online` flag sc-smart-device sets on every
status refresh. All devices are tracked, including `ExpectOffline` devices (that flag only means
a device may be offline for a while; the log is still useful for them).

### 2.1 Only trust a fresh snapshot

Before the first successful refresh, sc-smart-device reports every device with `Online = False`.
If the first refresh times out, `_refresh_device_statuses` falls back to that snapshot, which would
log a false outage for every device. So the tracker is only updated when the tick's view comes
from a refresh that completed:

* `_refresh_device_statuses` records whether the refresh completed in
  `self._last_device_refresh_ok`.
* `_run_scheduler_tick` calls `_update_device_offline_log(view, view_is_fresh)`, which updates the
  tracker only when `view_is_fresh and self._last_device_refresh_ok`.
  A tick that reuses the last snapshot while a sequence is in flight is skipped too: it carries no
  new information and the next fresh tick catches up.

## 3. Design

### 3.1 New module `src/device_offline_log.py`

A small, self-contained class so it can be unit-tested without a `PowerController`:

```python
class DeviceOfflineLog:
    def __init__(self, logger: SCLogger) -> None: ...
    def configure(self, file_name: str | None, max_days: int) -> None: ...
    def update(self, view: SmartDeviceView, now: dt.datetime | None = None) -> None: ...
```

* `configure` is called from `_initialise`, so it runs at startup and on every config reload. A
  change of file forces a fresh sync from that file on the next `update`. A blank file name turns
  the feature off.
* In memory it keeps `offline_since: dict[str, dt.datetime]`, the `Went Offline` time of each
  device that has an open row.
* **First `update` (sync):** read the CSV and load every open row into `offline_since` (if a
  device somehow has several, the latest wins). Then process the devices as below. Open rows found
  for an offline device are logged as "offline since … (before PowerController started)".
* **Every `update`:** for each device in the view:
  * offline and not in `offline_since` → append a new open row, add to `offline_since`;
  * online and in `offline_since` → close its open row (`Back Online = now`, minutes =
    `round((now - went_offline) / 60s)`), remove from `offline_since`;
  * otherwise nothing.

  A device that is **online at startup but has an open row** came back while PowerController was
  stopped. The real return time is unknown, so the row is closed at the startup time (the first
  moment it was seen online) and an info message says so.
* The file is only written when something changes, which is rare, so each change is a simple
  read-modify-write of the whole file through `CSVReader` (`read_csv` / `write_csv`). The file
  stays sorted by `Went Offline`, then `Device Name`.
* Open rows for devices that are no longer configured are left alone.
* **Retention:** closed rows whose `Back Online` is older than `OfflineLogMaxDays` are dropped when
  the file is written. Open rows are never dropped.
* Errors reading or writing the file are logged as errors and never stop the main loop. If the
  file can't be read at sync, the sync is retried on the next tick.

### 3.2 CSV column types

`CSVReader` can't parse a blank `datetime` or `int` cell, so `Back Online` and
`Time Offline (mins)` are declared as `str` in `ConfigSchema.device_offline_log_config`, and the
tracker converts them itself (`DateHelper.extract` / `int`). `Went Offline` is a normal
`datetime` column with format `%Y-%m-%d %H:%M:%S`.

### 3.3 Controller changes (`src/controller.py`)

* `__init__`: `self.device_offline_log = DeviceOfflineLog(self.logger)` and
  `self._last_device_refresh_ok = False`.
* `_initialise`: `self.device_offline_log.configure(...)` from the config.
* `_refresh_device_statuses`: set `self._last_device_refresh_ok = done`.
* `_run_scheduler_tick`: call `self._update_device_offline_log(view, view_is_fresh)` next to
  `_check_devices_not_seen(view)`; that method applies the guard in 2.1.

Nothing is needed at shutdown: open rows stay open, which is exactly what the startup logic expects.

## 4. Configuration

Two new optional keys under `SCSmartDevices`:

```yaml
SCSmartDevices:
  OfflineLogFile: logs/device_offline_log.csv   # Default. Set to blank to disable.
  OfflineLogMaxDays: 365                        # Default. Closed rows older than this are dropped.
```

The feature is on by default (the issue reads as an always-on log), writing to
`logs/device_offline_log.csv`. Schema in `src/config_schemas.py`:

```python
"OfflineLogFile": {"type": "string", "required": False, "nullable": True},
"OfflineLogMaxDays": {"type": "number", "required": False, "nullable": True, "min": 1, "max": 3650},
```

## 5. Tests

New `tests/test_device_offline_log.py`, driving `DeviceOfflineLog` with a synthetic
`SmartDeviceView` (same helper pattern as `test_device_not_seen.py`), an explicit `now`, and a
`tmp_path` CSV file:

1. All devices online → no file written.
2. Device goes offline → one open row with the right name and time.
3. Device comes back → the row is closed with `Back Online` and minutes.
4. Repeated ticks while offline don't add rows.
5. Two outages → two rows.
6. Startup, device offline, open row exists → no new row; original `Went Offline` is kept and
   closed correctly when the device returns.
7. Startup, device offline, no open row → new row.
8. Startup, device online, open row exists → row closed at the startup time.
9. Open rows for unknown devices are left untouched.
10. Retention drops old closed rows but keeps old open rows.
11. Blank file name → disabled, nothing written.
12. `configure` with a new file re-syncs from that file.
13. Reconfiguring the same file keeps the in-memory state.
14. An unreadable file is logged as an error and the sync is retried on the next tick.
15. Controller wiring: `_update_device_offline_log` only updates on a fresh view from a completed
    refresh (stub `self`, all four combinations).

## 6. Docs

* `docs/configuration/sections/devices.md`: document the two keys and the CSV format.
* `README.md`: feature bullet.
* Example configs (`configs/*.yaml`): add the keys with comments.

## 7. Out of scope

* Showing the offline history in the webapp, viewer or Data API.
* Emailing about outages (already covered by #153).
* Back-filling outages from before this feature existed.
