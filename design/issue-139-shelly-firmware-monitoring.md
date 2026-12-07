# Shelly device firmware monitoring

**Status:** Approved — implemented
**Issue:** [Spello-Consulting/PowerController#139](https://github.com/Spello-Consulting/PowerController/issues/139)
**Classification:** Major change (feature branch + tests + docs + PR)
**Branch:** `issue-139-shelly-firmware-monitoring`

---

## 1. Problem

`sc-smart-device` v3.4.0
([PR #11](https://github.com/Spello-Consulting/sc-smart-device/pull/11)) now reports the
firmware status of each Shelly Gen2+ device in the `SmartDeviceView`. PowerController does
nothing with it. Shelly devices that fall behind on firmware can misbehave (e.g. the
`-113` webhook crash loop already seen in prod), so we want to surface outdated firmware
and nudge the operator to update.

## 2. Goal

1. **Startup log** — at startup, log (DEBUG) the firmware status of each configured Shelly
   Gen2+ device: the running firmware ID, and, if an upgrade is available, the new version.
2. **Update notification** — at startup and then once per day, check each Shelly Gen2+
   device. If an upgrade has been available for **2 days or longer**, email a notification
   for that device, subject to:
   * only when the new `SCSmartDevices.NotifyFirmwareUpdates` config flag is `True`;
   * tracked in runtime memory — the email is sent **once** per device while the condition
     holds; and
   * because the tracking is runtime-only, a restart resets the clock, so a device still
     needing an update is re-notified ~2 days after each app restart.

Behaviour is unchanged when `NotifyFirmwareUpdates` is `False` (the default) or there are no
Shelly Gen2+ devices.

## 3. The firmware API (v3.4.0)

`SmartDeviceView` exposes, per device id:

| Method | Returns |
| --- | --- |
| `get_device_firmware(id)` | running version string (`ver`), or `None` |
| `get_device_firmware_id(id)` | full `fw_id` (Gen2+ only), or `None` |
| `get_device_update_available(id)` | `bool` — a newer **stable** version is available |
| `get_device_available_firmware(id)` | the available stable version string, or `None` |

**Identifying a "Shelly device (Gen2 and later)":** the device snapshot carries
`Protocol == "RPC"` for Shelly Gen2+ (Gen1 Shelly is `"REST"`; Tasmota devices have no
`Protocol` key). We read it via `view.get_device_value(id, "Protocol")`. `FirmwareID` is only
populated for exactly these devices, so this filter and the firmware fields line up. The
filter is config-/model-derived, so it is known even while a device is offline.

## 4. Key design decision — reuse `report_notifiable_issue`

PowerController already has a warn-once/auto-recover notification mechanism in `SCLogging`:
`report_notifiable_issue(entity, issue_type, send_delay, message)` and
`clear_notifiable_issue(entity, issue_type)`. The TeslaMate health alert (issue #131) uses it.

Its semantics are an exact fit for this issue:

* the **first** time an `(entity, issue_type)` is reported it records `first_reported` (in
  runtime memory) and sends nothing;
* on a later report where `now - first_reported >= send_delay`, it sends the email **once**
  (then suppresses repeats until cleared);
* the runtime list is lost on restart → the 2-day clock restarts → re-notification ~2 days
  after a restart. This matches the issue's stated behaviour verbatim.

So we set `send_delay = 2 days` and report the issue on every (daily) check where an update
is available, and **clear** it when the device is confirmed up to date again.

**Trade-off to confirm:** `clear_notifiable_issue` sends a short *"issue resolved"* email **if**
a notification email had already been sent. That means: update available ≥2 days → email sent;
later the device is updated → a one-line "firmware update resolved" email is also sent. This is
not asked for in the issue, but it is consistent with the TeslaMate pattern and is arguably
useful confirmation.

* **Recommended:** reuse `report`/`clear` and accept the (bonus) resolved email — DRY,
  consistent, already battle-tested.
* **Alternative:** a small bespoke `dict[str, datetime]` runtime tracker that sends only the
  "update available" email and never a resolved one. More code, duplicates existing logic.

> I'll implement the **Recommended** option unless you prefer the alternative.

## 5. Configuration

One new key under the existing `SCSmartDevices` block
([config_schemas.py:29](../src/config_schemas.py)):

```yaml
SCSmartDevices:
  NotifyFirmwareUpdates: true   # default false; email when a Shelly Gen2+ update is 2+ days old
```

Added to `ConfigSchema.validation["SCSmartDevices"]["schema"]` as
`{"type": "boolean", "required": False, "nullable": True}`. (This block is deep-merged with the
library's `smart_devices_validator`; the library ignores unknown keys, so passing it through to
`SCSmartDevice` is harmless.)

## 6. Implementation

All in [src/controller.py](../src/controller.py).

**Module constants** (near `TRIM_LOGFILE_INTERVAL`):

```python
FIRMWARE_CHECK_INTERVAL = dt.timedelta(hours=24)       # how often we re-check
FIRMWARE_UPDATE_NOTIFY_DELAY = dt.timedelta(days=2)    # "available for 2 days or longer"
```

**`__init__`** — add runtime state:

```python
self._firmware_last_check: dt.datetime | None = None   # None => startup (do the DEBUG log + first check)
```

**`_initialise`** — read the flag (so a config reload picks it up):

```python
self.notify_firmware_updates = bool(self.config.get("SCSmartDevices", "NotifyFirmwareUpdates", default=False))
```

**New method `_check_shelly_firmware_status(self, view)`**, called from
`_run_scheduler_tick` right after `_check_teslamate_data_health()` (the view there is a fresh
refresh):

```python
def _check_shelly_firmware_status(self, view: SmartDeviceView) -> None:
    now = DateHelper.now()
    is_startup = self._firmware_last_check is None
    if not is_startup and (now - self._firmware_last_check) < FIRMWARE_CHECK_INTERVAL:
        return                      # daily cadence gate
    self._firmware_last_check = now

    send_delay = int(FIRMWARE_UPDATE_NOTIFY_DELAY.total_seconds())
    for device_id in view.get_device_id_list():
        if view.get_device_value(device_id, "Protocol") != "RPC":
            continue                # only Shelly Gen2+ devices
        name = view.get_device_name(device_id)
        online = view.get_device_online(device_id)
        update_available = view.get_device_update_available(device_id)
        current_fw = view.get_device_firmware(device_id)
        available_fw = view.get_device_available_firmware(device_id)
        entity, issue_type = f"Shelly device '{name}'", "Firmware update available"

        if is_startup:              # Goal 1: one-time DEBUG log of firmware status
            self.logger.log_message(<status line>, "debug")

        if not online:
            continue                # don't report/clear on stale offline data
        if update_available:
            if self.notify_firmware_updates:
                self.logger.report_notifiable_issue(entity=entity, issue_type=issue_type,
                                                     send_delay=send_delay, message=<...>)
        else:
            self.logger.clear_notifiable_issue(entity=entity, issue_type=issue_type)
```

Notes:
* `report_notifiable_issue` itself enforces the 2-day delay and the send-once semantics, so we
  simply report every daily tick while the update is available.
* Offline devices are skipped for report/clear so we never act on stale state; their startup
  line notes the status is unknown.
* The DEBUG startup line reads e.g.
  `Shelly device 'Pool Pump' firmware 1.4.4 (fw_id 20231219-...); update available: 1.5.0`
  or `... up to date`, or `... offline, firmware status unknown`.

## 7. Tests

New `tests/test_firmware_monitoring.py`, following the `test_teslamate_health.py` stub pattern
(call `PowerController._check_shelly_firmware_status(stub, view)` with a `SimpleNamespace` stub
and a synthetic `SmartDeviceView`). A small helper builds a device snapshot with the firmware
fields + `Protocol`.

Cases:
1. Startup DEBUG log emitted for a Gen2+ device, naming the available version.
2. Tasmota device (no `Protocol`) is ignored — no log, no report.
3. Gen1 Shelly (`Protocol == "REST"`) is ignored.
4. Update available + flag on → `report_notifiable_issue` called once, `send_delay == 172800`,
   entity `"Shelly device '<name>'"`.
5. Update available + flag off → no `report_notifiable_issue`.
6. No update + online → `clear_notifiable_issue` called.
7. Offline device → neither report nor clear; startup line still logged.
8. Daily cadence gate: an immediate second call makes no further report.

## 8. Docs

* `README.md` — add a feature bullet for Shelly firmware-update monitoring/notification.
* mkdocs config reference (`docs/…`) — document `SCSmartDevices.NotifyFirmwareUpdates`.

## 9. Out of scope

* No auto-update/installation of firmware — notification only.
* Gen1 Shelly / Tasmota firmware notifications (the issue targets Shelly Gen2+).
* Surfacing firmware status in the webapp / viewer / Data API.
