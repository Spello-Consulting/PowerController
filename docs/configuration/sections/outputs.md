# Configuration file - Outputs section

This is wehre the action happens. This section configures your switched outputs and energy meters and controls how they behave. You must define at least one Output for the app to work.

There are three fundametal types of Output device.

1. **smart device**: This the default - a specific output relay of a Shelly or Tasmota smart switch. 'smart device' type of outputs are used to switch electrical devices on and off.
2. **meter**: An energy meter. This is used to  monitor and log energy usage for a electrical circuit. 
3. **teslamate**: A special type of energy meter that imports Tesla vehicle charging data from using TeslaMate. Requires the [TeslaMate](teslamate.md) section to be properly configured.

The Output device type is set via the Mode key. 

There's a lot of keys in this section, but not all are applicable to all types:

| Setting | smart device | meter | teslamate |
|:--|:--|:--|:--|
| Name | ✓ | ✓ | ✓ |
| Type | ✓ | ✓ | ✓ |
| HideFromTempProbesSummary | ✓ |   |   |
| DeviceOutput | ✓ | ✓ |  |
| Mode | ✓ | ✓ | ✓ |
| Disable | ✓ |  |  |
| Schedule | ✓ | ✓ | ✓ |
| ConstraintSchedule | ✓ |   |   |
| AmberChannel | ✓ | ✓ | ✓ |
| CarID |   |   | ✓ |
| DaysOfHistory | ✓ | ✓ | ✓ |
| MinHours | ✓ |   |   |
| MinHoursAlert | ✓ |   |   |
| MaxHours | ✓ |   |   |
| TargetHours | ✓ |   |   |
| MonthlyTargetHours | ✓ |   |   |
| MaxShortfallHours | ✓ |   |   |
| MaxBestPrice | ✓ |   |   |
| MaxPriorityPrice | ✓ |   |   |
| DatesOff | ✓ |   |   |
| DeviceMeter | ✓ | ✓ |   |
| MaxDailyEnergyUse | ✓ | ✓ |   |
| MinDailyEnergyUse | ✓ | ✓ |   |
| DeviceInput | ✓ |   |   |
| DeviceInputMode | ✓ |   |   |
| StopOnExit | ✓ |   |   |
| MinOnTime | ✓ |   |   |
| MinOffTime | ✓ |   |   |
| ParentOutput | ✓ |   |   |
| TurnOnSequence | ✓ |   |   |
| TurnOffSequence | ✓ |   |   |
| MaxAppOnTime | ✓ |   |   |
| MaxAppOffTime | ✓ |   |   |
| UPSIntegration | ✓ |   |   |
| PowerOnThresholdWatts |  | ✓  |   |
| PowerOffThresholdWatts |  | ✓  |   |
| MinEnergyToLog |  | ✓  |   |
| HideFromWebApp | ✓ | ✓ | ✓ |
| HideFromViewerApp | ✓ | ✓ | ✓ |
| TempProbeConstraints | ✓ |   |   |
| WeatherConstraint | ✓ |   |   |

The complete list of keys applicable in this section are as follows:

Note: Required keys are shown in **bold**.

| Key | Description | 
|:--|:--|
| **Name** | A name for this output - used in the web interface. |
| Type | Configures what type of output this is as decribed above:<br>**smart device**: A fully functional smart switch output. <br>**meter**: An energy meter. <br>**teslamate**: Imports Tesla charging data from using TeslaMate.  |
| HideFromTempProbesSummary | If included and set to True, this output will be hidden from the "Smart Devices" section of the TempProbes page in the PowerControllerViewer app. |
| DeviceOutput | Specify the device output that controls this device - must match a Name in the SCSmartDevices: Devices: Outputs section. |
| Mode | Operating mode:<br>**BestPrice**: Run for target hours at best price<br>**Schedule**: Run according to schedule only. |
| Disable | If True, this output will be disabled and won't run, even if all other criteria are met. |
| Schedule | The operating schedule to use when in Schedule mode - must match a Name in the OperatingSchedules section. |
| ConstraintSchedule | An constraint schedule that limits when the output can run, even in BestPrice mode. |
| AmberChannel | The Amber pricing channel to use for this device, typically either **general** or **controlledLoad**. |
| CarID | The numeric ID of the Tesla you want to import data for. Leave blank to get data for all vehicles. You can get the CarID from the URL parameter car_id= in the TeslaMate "charges" dashboard. |
| DaysOfHistory | How many days of history to keep for this device |
| MinHours | Minimum number of hours to run each day |
| MinHoursAlert | If True, an email notification will be sent at the start of the day if the prior day's minimum hours condition was not met. |
| MaxHours | Maximum number of hours to run each day |
| TargetHours | Target number of hours to run each day. Set to -1 to run for all hours comply with the price and/or schedule constaints. |
| MonthlyTargetHours | Override the TargetHours for a specific month of the year |
| MaxShortfallHours | Maximum number of shortfall hours we can carry forward from previous days. Each day the carry-over is adjusted by that day's target hours minus the hours actually run, then capped to between -MaxShortfallHours (a credit from over-running) and +MaxShortfallHours. Anything beyond the cap is discarded rather than carried forward. Set to 0 to disable carry-over. |
| MaxBestPrice | The maximum price to run at when in BestPrice mode. |
| MaxPriorityPrice | The maximum price to run when we haven't run for the minimum number of hours (MinHours) yet. |
| DatesOff | Optional list of date ranges when the output should not run. A list of StartDate and EndDate pairs. Dates are in the format yyyy-mm-dd |
| DeviceMeter | The device meter to use to track energy usage - must match a Name in the SCSmartDevices: Devices: Meters section |
| MaxDailyEnergyUse | Maximum energy use expected in Wh per day. An email warning will be sent if this is exceeded. |
| MinDailyEnergyUse | Minimum energy use expected in Wh per day. An email warning will be sent if this is not met. |
| DeviceInput | The Shelly device input to used override the state of the output - must match a Name in the SCSmartDevices: Devices: Inputs section |
| DeviceInputMode | If a DeviceInput is specified, this controls how is is used. <br>**Ignore**: Ignore the state of the inputs.<br>**TurnOn**: Turn output on if input is off. <br>**TurnOff**: Turn output off if input is on. |
| StopOnExit | If True, attempt to turn off the outputs when the application exits |
| MinOnTime | Minimum minutes to stay on once turned on. |
| MinOffTime | Minimum minutes to stay off (prevent rapid cycling). Cannot be set if MaxffTime is set. |
| MaxOffTime | Maximum minutes to stay off. Cannot be set if MinffTime is set. Recommend using this in conjunction with MinOnTime, otherwise if the run plan requires the output to be off, it turn off again immediatly after turning on due to this trigger. |
| ParentOutput | This output is slaved to the designated parent output. In addition to the other criteria defined for this output, it'll only run when the parent is running. | 
| TurnOnSequence | Name of the output sequence to run when turning on this output. The sequence name must be defined in the [OutputSequences](output_sequences.md) section |
| TurnOffSequence | Name of the output sequence to run when turning off this output. |
| MaxAppOnTime | If we turned this output on via the app, revert to auto after this number of minutes.  |
| MaxAppOffTime | If we turned this output off via the app, revert to auto after this number of minutes.  |
| UPSIntegration | This section must contain two entries:<br>**UPS**: The name of the UPS, as defined in the UPSINtegrations section (see below).<br> **ActionIfUnhealthy**: One of: _TurnOn_ or _TurnOff_. |
| PowerOnThresholdWatts | Only applies to meter style outouts. The minimum power draw before we start recording energy use (output is considered "On"). |
| PowerOffThresholdWatts | Only applies to meter style outouts. The maximum power draw before this output will be considered "Off". |
| MinEnergyToLog | If a device run is logged with less than this number of Watts, the entry will be discarded. |
| HideFromWebApp | If True, this output will not be shown in the built-in web app. |
| HideFromViewerApp | If True, this output will not be shown in the PowerControllerViewer app. |
| TempProbeConstraints | List of temperature probe constraints that must be met for the output to run. Each entry must include:<br>**TempProbe**: The name of the temperature probe that constrains this output. Must be defined in the SCSmartDevices: Devices: TempProbes section.<br>**Condition**: Either _GreaterThan_ or _LessThan_<br>**Temperature**: The threshold temperature on degress C.<br>**FallBackTemp**: Optionally the temperature fall back limit that prevents hysteresis. For example, if Condition = GreaterThan and Temperature = 30 amd FallBackTemp = 25, then the output won't turn on until the probe temperature reaches 30c, but once on won't turn off until the temperature falls below 25C.<br>**AtLeastSeconds**: Optional. Requires the switching condition to have held contiguously for this many seconds before the output changes state, which debounces brief threshold crossings. For the example above with `AtLeastSeconds: 60`: while off, the output won't switch on until the probe has been at or above 30C continuously for 60 seconds; while on, it won't switch off until the probe has been below 25C (the fall-back limit, or the main Temperature when no FallBackTemp is set) continuously for 60 seconds. If the condition is interrupted the timer restarts. Omit, or set to 0, to switch immediately.<br>For a _GreaterThan_ condition, an unavailable probe reading (N/A, for example while the averaging window is short of `TempProbeMinSamples`) keeps an OFF output off. A running output treats N/A as a switch-off condition subject to `AtLeastSeconds`: it stays on through a brief gap in readings and switches off only if the reading stays unavailable (or below the switch-off limit) for that long. Without `AtLeastSeconds`, N/A switches a running output off immediately. For a _LessThan_ condition, an OFF output waits for a reading: it stays off while the probe reads N/A, as long as the probe should be reading (it has no `RequiresOutput`, or that output is on). This stops it switching on blind, for example straight after the pool pump restarts and before the pool probe has refilled its averaging window. If the probe is still N/A after 5 minutes, a warning is logged and the N/A is ignored so a dead probe can't keep the output off. A _LessThan_ N/A reading never switches a running output off, and is ignored while the probe's `RequiresOutput` is off. |
| WeatherConstraint | See below. |

Take a look at the [example configuration file](../example_config.md) for some real world examples.

## WeatherConstraint

One or more weather conditions can be specified that if true, will override the output to be either on or off. To use this feature, you must first configure the [Location](location.md) and [WeatherClient](weather_client.md) sections of the config file.

The WeatherConstraint key can define the weather conditions in any combination of sky conditions; preciptation and temperature. If any of these are true, the constaint to come into effect:
 
```yaml
Outputs:
  - Name: Test Output
    WeatherConstraint:
      SkyCondition: overcast, drizzle, rain, snow, thunderstorm
      TemperatureBelow: 20.0
      PrecipitationProbabilityAbove: 0.5
      ActionIfMatch: TurnOff
```
 
These keys define one or more weather criteria for the constraint to become in effect:
*  SkyCondition: A list of sky condition enumeration names, as defined in the `WeatherCondition` enum in the sc-weather-client library. If any of these match the current sky condition, we have a match.
*  TemperatureBelow: We have a match if the current temperature reading is below this number.
*  TemperatureAbove: We have a match if the current temperature reading is above this number.
*  PrecipitationProbabilityAbove: We have a match if the precip_probability key in the WeatherReading dataclass is greater than this number. 
*  PrecipitationProbabilityBelow: We have a match if the precip_probability key in the WeatherReading dataclass is less than this number. 

If multiple keys are provided (as in the example above), then we have a match if any of them match (i.e. OR combination).

The `ActionIfMatch` key defines what happens when we have a match:
* TurnOff: The output runplan is overridden and turned off
* TurnOn: The output runplan is overridden and turned on
