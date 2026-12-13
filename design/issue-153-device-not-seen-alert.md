# Email alert when a smart device hasn't been seen for X hours

**Status:** Approved — implemented
**Issue:** [Spello-Consulting/PowerController#153](https://github.com/Spello-Consulting/PowerController/issues/153)
**Depends on:** [Spello-Consulting/sc-smart-device#14](https://github.com/Spello-Consulting/sc-smart-device/issues/14) (`LastSeen`), released in sc-smart-device **v3.4.3**
**Classification:** Major change (feature branch + tests + docs + PR)
**Branch:** `issue-153-device-not-seen-alert`

---

## 1. Problem

When a smart device goes offline or becomes unreachable, PowerController logs warnings but
only emails about it in one narrow case: when it tries to turn an output on and the device is
offline (`outputs.py`, "Device Offline"). A device that drops off the network, such as a temp
probe or a meter, can stay offline for days without anyone hearing about it.

## 2. Goal

1. Send **one** email when a device hasn't been seen (no status successfully retrieved) for more
   than X hours.
2. Send **one** recovery email when the device is seen again.
3. X can be set globally with `SCSmartDevices.EmailAlertWhenNotSeenForHours` and overridden per
   device with `SCSmartDevices.Devices[x].EmailAlertWhenNotSeenForHours`.

Nothing changes when neither key is set.

## 3. The dependency: `LastSeen` (sc-smart-device#14)

Released in sc-smart-device v3.4.3 (verified on PyPI):

* Each device snapshot gains `LastSeen`, the local, timezone-aware datetime of the last
  successful status retrieval. It is **`None` until the device has been seen once**, and it is
  not updated when a status request fails.
* `SmartDeviceView.get_device_last_seen(device_id) -> dt.datetime | None`.
* It is runtime-only and not persisted. Simulated devices get a fresh `LastSeen` on every
  refresh, so they never trigger an alert.

## 4. Design

### 4.1 Reuse `report_notifiable_issue` / `clear_notifiable_issue`

As the issue asks, and in line with #131 and #139:

* The X-hour window is measured from `LastSeen`, not from when PowerController first noticed
  the device offline. So I only report once `now - LastSeen >= X`, passing **`send_delay=0`**.
  The first report records the issue and the next tick (one polling interval later) sends the
  email. After that it is sent once until cleared.
* When the device has been seen within the window, I call `clear_notifiable_issue`. That
  sends the "issue resolved" email **only if** the alert email was sent, which gives the
  recovery email the issue asks for with no extra code.
* Entity `"Smart device '<name>'"`, issue type `"Not seen"`. This is deliberately separate from
  the existing `"Device <name>" / "Device Offline"` issue in `outputs.py`, so the two never
  clear each other.

The email reads, for example:
`Smart device 'Pool Pump': Device has not been seen for 6.3 hours (last seen 2026-12-13 09:12, alert threshold 6 hours).`

### 4.2 Resolving the threshold per device

```text
device value set?   -> use it (0 = disabled for this device)
else global set?    -> use it, unless the device has ExpectOffline: true
else                -> disabled
```

The device config is looked up by `Name` in `SCSmartDevices.Devices`, the same way
`_monitor_device_internal_temps` finds `DeviceAlertTemp`.

**Decision to confirm: `ExpectOffline`.** sc-smart-device already lets a device be marked
`ExpectOffline: true`, meaning "this device may be offline regularly, don't warn". I recommend
that the **global** threshold skips those devices, while an explicit **per-device** threshold
still applies. That way you can opt one in, e.g. "it's often offline, but tell me after 48 hours".

### 4.3 A device not seen since startup (`LastSeen is None`)

`LastSeen` isn't persisted, so a device that is offline when PowerController starts has
`LastSeen = None`. In that case I measure from the controller's **start time** (a new
`self._started_at`, set in `__init__`). So the alert goes out X hours after a restart if the device
never appears. Because of the restart, the email says "not seen since PowerController started at
…" rather than giving a last-seen time. The same applies after a restart while a device is
already offline: the clock restarts, the same way #139 behaves.

### 4.4 Where it runs

A new method `_check_devices_not_seen(view)` in `src/controller.py`, called from
`_run_scheduler_tick` right after `_check_shelly_firmware_status(view)`. It's cheap, a loop
over the devices, so it runs on every tick and needs no cadence gate. If the tick reused the
last snapshot (sequence in flight), `LastSeen` is just slightly older, which is harmless.

```python
def _check_devices_not_seen(self, view: SmartDeviceView) -> None:
    now = DateHelper.now()
    global_hours = self.config.get("SCSmartDevices", "EmailAlertWhenNotSeenForHours", default=None)
    device_configs = {d.get("Name"): d for d in self.config.get("SCSmartDevices", "Devices", default=[]) or []}
    for device_id in view.get_device_id_list():
        name = view.get_device_name(device_id)
        hours = self._resolve_not_seen_threshold(device_configs.get(name, {}), global_hours,
                                                 view.get_device_expect_offline(device_id))
        entity, issue_type = f"Smart device '{name}'", "Not seen"
        if not hours:
            self.logger.clear_notifiable_issue(entity=entity, issue_type=issue_type)  # disabled via config reload
            continue
        last_seen = view.get_device_last_seen(device_id)
        reference = last_seen or self._started_at
        if now - reference >= dt.timedelta(hours=hours):
            self.logger.report_notifiable_issue(entity=entity, issue_type=issue_type, send_delay=0, message=...)
        else:
            self.logger.clear_notifiable_issue(entity=entity, issue_type=issue_type)
```

The config is read on each call (not cached in `_initialise`), so a config reload takes effect
straight away. Calling `clear` when the feature is disabled means turning it off mid-outage
clears the tracked issue (and sends a resolved email if an alert went out). That's acceptable,
and it stops a stale issue being left behind.

## 5. Configuration

`src/config_schemas.py`, under `SCSmartDevices`:

```python
"EmailAlertWhenNotSeenForHours": {"type": "number", "required": False, "nullable": True, "min": 0, "max": 720},
# and under Devices -> schema -> schema, next to DeviceAlertTemp:
"EmailAlertWhenNotSeenForHours": {"type": "number", "required": False, "nullable": True, "min": 0, "max": 720},
```

Fractional hours are allowed (e.g. `0.5`), and `0` disables. Example:

```yaml
SCSmartDevices:
  EmailAlertWhenNotSeenForHours: 6        # all devices
  Devices:
    - Name: Garage Probe
      ExpectOffline: true
      EmailAlertWhenNotSeenForHours: 48   # opted in despite ExpectOffline
    - Name: Spare Plug
      EmailAlertWhenNotSeenForHours: 0    # never alert
```

Emails go out only if the `Email` section is configured, as with every other notifiable issue.

## 6. Dependency bump

Raise `sc-smart-device` in `pyproject.toml` from `>=3.4.2` to `>=3.4.3` (the first release
with `LastSeen`), then run `uv lock --upgrade-package sc-smart-device`.

## 7. Tests

New `tests/test_device_not_seen.py`, following the `test_firmware_monitoring.py` stub pattern:
call `PowerController._check_devices_not_seen(stub, view)` with a `SimpleNamespace` stub (a mock
logger, a config, `_started_at`) and a synthetic view.

1. No global or per-device setting → no report and no clear.
2. Global 6h, last seen 7h ago → `report_notifiable_issue` with `send_delay=0` and the right entity.
3. Global 6h, last seen 1h ago → `clear_notifiable_issue` (recovery path).
4. A per-device value overrides the global value (device 12h, global 6h, seen 7h ago → clear).
5. Per-device `0` disables the alert even when a global value is set.
6. `ExpectOffline` device: the global value is ignored and a per-device value is honoured.
7. `LastSeen is None`: measured from `_started_at`, below the threshold → clear, above → report,
   and the message mentions the start time.
8. Fractional hours (0.5h) work.

## 8. Docs

* `docs/configuration/sections/devices.md`: document both keys, the precedence order, the
  `ExpectOffline` interaction and the restart behaviour.
* `README.md`: add a feature bullet.
* `config_example.yaml` was not changed: it still uses the old `ShellyDevices` section and needs a separate refresh.

## 9. Out of scope

* Persisting `LastSeen` across restarts.
* Showing last-seen in the webapp, viewer or Data API.
* Changing the existing output-triggered "Device Offline" notification.
