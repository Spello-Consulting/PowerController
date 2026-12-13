# Configuration file - SCSmartDevices section

In this section you can configure one or more Shelly and/or Tasmota smart switches, one of which will be used to control or meter your electrical device. See this page for an example yaml file configuration:

[Example Smart Device Configuration](https://spello-consulting.github.io/sc-smart-device/example_config/)

## PowerController options

In addition to the device settings described in the Smart Device guide, PowerController reads
the following keys from the `SCSmartDevices` section:

| Key | Description |
|:--|:--|
| NotifyFirmwareUpdates | Set to True to email a notification when a firmware update has been available for one of your Shelly Gen2+ devices for 2 days or longer. Default False. |
| EmailAlertWhenNotSeenForHours | Email an alert when a device hasn't been seen (no status retrieved) for this many hours, and a recovery email when it comes back. Applies to every device unless overridden per device. Fractional hours are allowed; 0 or not set disables the alert. |

The following key can also be set on an individual device in `SCSmartDevices.Devices`:

| Key | Description |
|:--|:--|
| EmailAlertWhenNotSeenForHours | Overrides the global value for this device. Set to 0 to never alert for this device. |

## Firmware-update monitoring

Shelly Gen2 (and later) devices report whether a newer stable firmware version is available.

At startup PowerController logs the firmware version of each such device (at debug level), noting
any available update. When `NotifyFirmwareUpdates` is enabled, it then checks each device at
startup and once a day while running, and emails a notification for any device whose firmware
update has been available for **2 days or longer**.

The notification is sent once per device while the update remains outstanding. Because this is
tracked in memory only, restarting PowerController resets the timer, so a device that still needs
updating is notified again about 2 days after each restart. A matching "resolved" email is sent
once the device is brought up to date.

These alerts use the same notification mechanism as other critical warnings, so they require a
configured email sender (see the [Email](email.md) section).

## Device "not seen" alerts

PowerController records when it last successfully retrieved each device's status. If a device
hasn't been seen for longer than its `EmailAlertWhenNotSeenForHours` threshold (it may be offline
or unreachable), one alert email is sent. When the device is seen again, one recovery email
follows.

The threshold for each device is worked out as follows:

1. If the device has its own `EmailAlertWhenNotSeenForHours`, that value is used (`0` disables
   the alert for that device).
2. Otherwise the global `SCSmartDevices.EmailAlertWhenNotSeenForHours` is used.
3. If neither is set, no alert is sent for the device.

`ExpectOffline: True` doesn't affect these alerts. It only means a device may be offline
temporarily, so a device that stays unseen past its threshold is still reported.

```yaml
SCSmartDevices:
  EmailAlertWhenNotSeenForHours: 6        # All devices
  Devices:
    - Name: Garage Probe
      EmailAlertWhenNotSeenForHours: 48   # Longer threshold for this device
    - Name: Spare Plug
      EmailAlertWhenNotSeenForHours: 0    # Never alert
```

The last-seen time is held in memory only. A device that hasn't been seen since PowerController
started is measured from the start time, so after a restart an offline device is reported once its
threshold has passed since the restart.

These alerts also require a configured email sender (see the [Email](email.md) section).

## More information

See the [Smart Device Getting Started guide](https://spello-consulting.github.io/sc-smart-device/) for details on how to configure this section.