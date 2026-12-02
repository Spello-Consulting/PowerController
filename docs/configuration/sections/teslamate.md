# Configuration file - TeslaMate section

This can be used to import Tesla charging data from a local network instance of [TeslaMate ](https://docs.teslamate.org/docs/installation/docker).  

To use this feature, you must enable the optional teslamate package:
`uv sync --extra teslamate`

or pass the same option to the launch.sh script:
`launch.sh --uvextra teslamate`

If you want to limit data imports to home charging, first set a geofence name in the TeslaMaste dashboard (Home > Dashboards > TeslaMate > Charges) and then set this geofence name in the GeofenceName config parameter.

| Key | Description | 
|:--|:--|
| Enable | Set to True to enable integration with the TeslaMate database. | 
| RefreshInterval| How often to refresh the TeslaMate data (in minutes). | 
| Host| The host address of the TeslaMate database (or use the TESLAMATE_DB_HOST environment variable).| 
| Port| The port number of the TeslaMate database (or use the TESLAMATE_DB_PORT environment variable). | 
| DatabaseName | The name of the TeslaMate database (or use the TESLAMATE_DB_NAME environment variable). | 
| DBUsername | The username to connect to the TeslaMate database (or use the TESLAMATE_DB_USER environment variable). | 
| DBPassword |  The password to connect to the TeslaMate database (or use the TESLAMATE_DB_PASSWORD environment variable). | 
| DataHealthAlertEnable | Set to True (the default) to email a warning when TeslaMate stops collecting data, and an automatic recovery notice when it resumes. Set to False to disable these alerts. | 
| MaxDataAgeHours | How old (in hours) the newest TeslaMate data may be before it is considered stale and a warning is sent. Default 36. | 

## Data-health alerting

TeslaMate is a live logger: it only records vehicle data while it is running and connected to
the Tesla API. If it silently loses that connection (for example, an expired token or an API
change), PowerController would otherwise keep importing progressively staler data with no
indication that anything is wrong.

When `DataHealthAlertEnable` is on, PowerController monitors two things on each refresh and raises
an email alert (and a matching recovery email once resolved):

- **Database unreachable** — the TeslaMate database cannot be reached.
- **Stale data** — the database is reachable but no new data has arrived for more than
  `MaxDataAgeHours`, which usually means TeslaMate has lost its connection to the vehicle.

Freshness is judged on TeslaMate's overall activity (the newest `positions`/`states` record), not
on charging sessions, so normal gaps between charges never trigger a false alarm.

These alerts use the same notification mechanism as other critical warnings, so they require a
configured email sender and honour the `General > ReportCriticalErrorsDelay` setting (the delay
before a warning email is sent).
