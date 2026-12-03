# Configuration file - General section

General settings for the Power Controller application.

| Key | Description | 
|:--|:--|
| Label | The label (name) that your installation. Used in the email subject and web viewer app |
| PollingInterval | Number of seconds to sleep between each check of the run plan and possible changes to outputs. Recommended 30 seconds or more. |
| TempProbeAveragingWindow | Optional rolling window, in seconds, for temperature probe readings. When greater than zero, every use of a probe temperature (output `TempProbeConstraints`, `TempProbeLogging`, and the viewer/data API) uses the trailing **median** over this many seconds instead of the instantaneous reading. This smooths brief temperature spikes that would otherwise immediately flip an output; the median also ignores a minority of outlier readings outright. Output `TempProbeConstraints` use the *current* window value and read N/A once the window drains (so a constraint fails safe), whereas `TempProbeLogging` and the viewer/data API report the *last valid* window value, retaining it for the `TempProbeLogging.LastReadingWithinMinutes` grace period after fresh readings stop and then reading N/A. The logged history and the live data API apply the same grace, so they stay in agreement. Set to `0`, leave blank, or omit to disable (point-in-time readings are used). |
| TempProbeMinSamples | Optional. Minimum number of in-window samples required before the rolling median above is trusted. When fewer samples are present (for example just after startup, or after a run of unavailable/out-of-range readings), the probe reads as unavailable rather than falling back to a single raw reading. For a `GreaterThan` constraint this fails safe — the output stays off. Defaults to `1` (floored at `1`); omit to accept any non-empty window. Pair with per-probe `MinTemp`/`MaxTemp` bounds (configured in the `SCSmartDevices` device section; see the sc-smart-device docs) to reject out-of-range readings at source. |
| ReportCriticalErrorsDelay | Some critical errors can trigger email notifications - for example the AmberAPI not responding. This is the time in minutes for an issue to persist before we send an email notification. Leave blank to disable. |
| PrintToConsole | Print some basic information to the console during startup and operation |
| DefaultPrice | A default price to use if the Amber API is not available and there is no schedule price defined |
| CurrencySymbol | The character to use for the "major" denomination of your currency, for example "$" |
| SubunitSymbol | The character to use for the "minor" denomination of your currency (i.e. 1/100th of the major unit), for example "¢" |