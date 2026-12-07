# Configuration file - AmberAPI section

Integration with the Amber Electric API to download real time energy prices for your home. To setup this section, you need to have an energy provider account with Amber Electric. Login to https://app.amber.com.au/developers/ and generate a new token to get your API key.

| Key | Description | 
|:--|:--|
| APIKey | Your Amber API key for used authentication (see above). Alternatively, you can set this via the set the AMBER_API_KEY environment variable. | 
| Mode | Operating mode for the Amber integration:<br>**Live**: Attempt to download prices<br>**Offline**: Pretend Amber API is offline, use cached prices. Useful for testing. <br>**Disabled**: Use the relevant operating schedule for prices. | 
| APIURL | Base URL for API requests. This the servers URL on the Amber developer's page, currently: https://api.amber.com.au/v1 |
| Timeout | Number of seconds to wait for Amber to respond to an API call. | 
| MaxConcurrentErrors | Send an email notification if we get this number of concurrent errors from Amber. |
| RefreshInterval | How often to refresh the pricing data from Amber (in minutes). |
| UsageDataFile | Set to the name of a CSV file to log hourly energy usage and costs as reported by Amber. |
| UsageMaxDays | Maximum number of days to keep in the usage data file. Set to `-1` to keep history forever. |
| UsageBackupDir | Directory for dated backups of the usage file (for example `logs/backups`). A copy named `amber_usage_data_YYYYMMDD.csv` is made once a day before the file is rewritten. Omit to disable backups. |
| UsageBackupDays | Keep daily backups for this many days (default 90). |
| UsageBackupMonths | Keep the first backup of each calendar month for this many months. `-1` (the default) keeps monthly backups forever. |
| UsageBackupOffboxDir | Optional second backup location, such as a synced folder, so a lost SD card or deployment folder doesn't take the backups with it. |
| PricesCacheFile | The name of the file to cache Amber pricing data. | 

## Protecting the usage history

`UsageDataFile` is the only long-term record of your interval usage. Only the last 7 days are downloaded on each run, and the Amber `/usage` endpoint keeps just the most recent ~90 days, so any history lost from this file older than that window **cannot be re-downloaded** (historical *prices* are still available from Amber, but usage is not).

To guard against accidental loss, PowerController:

- **Refuses to overwrite the file with less history.** If the existing file can't be read, or the data about to be written covers a much shorter date range than what is already on disk, the write is skipped. The new (short) data is written to a side file (`amber_usage_data.partial.csv`) instead, and a notifiable issue is raised so you get an email alert. The good file is left untouched.
- **Keeps dated backups.** When `UsageBackupDir` is set, the file is copied to a dated backup once a day before it is rewritten, with daily and monthly retention controlled by `UsageBackupDays` and `UsageBackupMonths`.

Backing up is best-effort: if a configured backup location is unavailable when the backup runs (for example an off-box location on a network mount that has gone stale), PowerController logs a warning, skips that location and carries on. A missing backup destination never interrupts normal operation.

### Recovering lost usage history

1. **From the Amber API (last ~90 days).** Use the `scripts/amber_usage_backfill.py` script to rebuild the CSV from whatever the API still holds. The API key is read from `AMBER_API_KEY`, so supply it with `op run`:

    ```bash
    op run --env-file=.env.target -- uv run python scripts/amber_usage_backfill.py \
        --start 2026-09-07 --output logs/amber_usage_backfill.csv \
        --merge logs/amber_usage_data.csv
    ```

    The `--merge` option merges the downloaded rows into a copy of the existing file (downloaded rows win where they overlap), writing the result to `--output`. Review it, then move it into place as `UsageDataFile`.

2. **From a dated backup.** If a good backup exists in `UsageBackupDir` (or `UsageBackupOffboxDir`), copy the most recent good `amber_usage_data_YYYYMMDD.csv` back over `UsageDataFile`.

3. **For gaps older than ~90 days.** The API can no longer supply this data. Request a **NEM12** meter-data export from your retailer or distributor, convert its interval reads into the usage CSV columns (`Date`, `Channel`, `StartDateTime`, `EndDateTime`, `Minutes`, `Usage`, `Price`, `Cost`) using local time, and merge it in ahead of the API-sourced rows.