# Configuration file - SCSmartDevices section

In this section you can configure one or more Shelly and/or Tasmota smart switches, one of which will be used to control or meter your electrical device. See this page for an example yaml file configuration:

[Example Smart Device Configuration](https://spello-consulting.github.io/sc-smart-device/example_config/)

## PowerController options

In addition to the device settings described in the Smart Device guide, PowerController reads
the following keys from the `SCSmartDevices` section:

| Key | Description |
|:--|:--|
| NotifyFirmwareUpdates | Set to True to email a notification when a firmware update has been available for one of your Shelly Gen2+ devices for 2 days or longer. Default False. |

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

## More information

See the [Smart Device Getting Started guide](https://spello-consulting.github.io/sc-smart-device/) for details on how to configure this section.