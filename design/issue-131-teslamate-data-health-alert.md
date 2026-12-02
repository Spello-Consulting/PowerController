# TeslaMate data-health alerting

**Status:** Approved — implemented
**Issue:** [Spello-Consulting/PowerController#131](https://github.com/Spello-Consulting/PowerController/issues/131)
**Classification:** Major change (feature branch + tests + docs + PR)
**Branch:** `issue-131-teslamate-data-health-alert`

---

## 1. Problem

The Sydney production TeslaMate instance silently stopped collecting vehicle data for
**~6 months** (last charge 2026-05-10, last position 2026-06-12) because the old TeslaMate
build was getting `403 forbidden` from the Tesla API on every poll. PowerController's
`teslamate_charge_importer` kept reading the (reachable) TeslaMate database and simply served
progressively staler data. **Nothing alerted us** — the outage was only noticed months later
by eye.

PowerController already imports charging data on a timer
(`_import_teslamate_charging_data_if_needed()`, [controller.py:1439](../src/controller.py)),
and already has a warn/recover notification mechanism (`SCLogging.report_notifiable_issue` /
`clear_notifiable_issue`). We just never check whether the data coming back is actually fresh.

## 2. Goal

When the TeslaMate integration is enabled, detect and alert on two failure modes, and
auto-recover when the integration comes back:

1. **TeslaMate DB unreachable** — PowerController cannot connect to the TeslaMate Postgres DB.
2. **TeslaMate data stale** — the DB is reachable, but no new data has landed for longer than a
   configurable threshold (the real failure that happened here).

Behaviour when TeslaMate is disabled, or when the feature is turned off, is unchanged.

## 3. Key design decision — what counts as "stale"?

The original idea was "no **charging** data in X days". The problem: **charging is intermittently
sparse by design**. If the car isn't plugged in for a week (travel, etc.), a charging-only check
raises a false "integration down" alert, forcing X up to 7–10 days and making real outages slow
to detect.

The actual outage stopped **all** data streams — `positions`, `states`, `drives` and `charges`.
So the fastest, most reliable "is the integration alive?" signal is the **freshness of the
newest row across the live tables**, independent of whether the car charged.

**Recommendation:** key the health alert on **overall TeslaMate data freshness**
(`max()` over `positions.date` and `states.start_date`), thresholded at ~1–2 days. This fires
within a day of an outage and never false-alarms just because the car didn't charge.

> A separate, longer-threshold "car hasn't charged in Y days" alert could be added later if
> wanted, but that answers a *different* question ("is my charger/routine working?") and is out
> of scope here.

## 4. Configuration

New keys under the existing `TeslaMate` section
([config_schemas.py:358](../src/config_schemas.py)); reuse the existing
`General.ReportCriticalErrorsDelay` for the email debounce.

```yaml
TeslaMate:
  Enable: true
  # ... existing keys ...
  DataHealthAlertEnable: true   # default true when TeslaMate is enabled; false disables all alerts below
  MaxDataAgeHours: 36           # stale if newest TeslaMate row is older than this; configurable X
```

Schema additions:

| Key | Type | Required | Nullable | Bounds | Default |
|-----|------|----------|----------|--------|---------|
| `DataHealthAlertEnable` | boolean | No | Yes | — | `True` (when TeslaMate enabled) |
| `MaxDataAgeHours` | number | No | Yes | `min: 1, max: 2160` (90d) | `36` |

Hours (not days) gives finer control; `MaxDataAgeHours` is the user-facing "X".

## 5. Design

### 5.1 New DB query — latest-data timestamp

Add to `TeslaMateDb` ([db.py](../src/teslamate_charge_importer/db.py)), following the existing
module-level SQL-constant + method pattern:

```python
LATEST_DATA_QUERY = """
SELECT greatest(
    (SELECT max(date)       FROM positions),
    (SELECT max(start_date) FROM states)
) AS latest;
"""

def get_latest_data_timestamp(self, convert_to_local: bool = True) -> dt.datetime | None:
    """Return the most recent data timestamp across the live TeslaMate tables.

    Returns None if the database holds no data yet (fresh install).

    Raises:
        ConnectionError: If unable to connect to the TeslaMate database.
    """
```

- Raises `ConnectionError` on connect failure, exactly like `get_sessions_since` — so the caller
  can distinguish *unreachable* from *stale*.
- Returns `None` when both tables are empty (fresh install) — callers must not treat `None` as stale.
- **Timezone:** interpret the returned `timestamp`-without-tz column consistently with the existing
  importer (see `_start_ts_from_date` / `convert_to_local`). For a multi-hour threshold a ±UTC-offset
  error is immaterial, but we keep it consistent to avoid surprises near the boundary.

A module-level helper mirroring `get_charging_data_as_dict(...)` builds the DB from config:

```python
def get_latest_teslamate_timestamp(config) -> dt.datetime | None: ...
```

### 5.2 New controller method — `_check_teslamate_data_health()`

Called from the main loop near [controller.py:655](../src/controller.py), **separate** from
`_import_teslamate_charging_data_if_needed()` (that method early-returns when an import isn't due;
the health check must run every cycle). Gated by its own refresh cadence (reuse `RefreshInterval`).

```python
def _check_teslamate_data_health(self) -> None:
    if not self.tesla_import_enabled or not self.tesla_health_alert_enabled:
        return
    # (respect a check cadence, e.g. RefreshInterval)
    try:
        latest = get_latest_teslamate_timestamp(self.config)
    except ConnectionError as e:
        # Failure mode 1: unreachable
        self.logger.report_notifiable_issue(
            entity="TeslaMate integration", issue_type="Database unreachable",
            send_delay=(self.report_critical_errors_delay or 0) * 60,
            message=f"Cannot connect to the TeslaMate database: {e}")
        return
    # Reachable -> clear any unreachable alert
    self.logger.clear_notifiable_issue(entity="TeslaMate integration", issue_type="Database unreachable")

    if latest is None:
        return  # fresh install / no data yet -> not "stale"

    age = DateHelper.now() - latest
    if age > dt.timedelta(hours=self.tesla_max_data_age_hours):
        self.logger.report_notifiable_issue(
            entity="TeslaMate integration", issue_type="Stale data",
            send_delay=(self.report_critical_errors_delay or 0) * 60,
            message=(f"No new TeslaMate data for {age.total_seconds() / 3600:.1f} h "
                     f"(latest {latest:%Y-%m-%d %H:%M}, threshold {self.tesla_max_data_age_hours} h)."))
    else:
        self.logger.clear_notifiable_issue(entity="TeslaMate integration", issue_type="Stale data")
```

### 5.3 Notifications (warn + recover come for free)

`report_notifiable_issue` dedupes (one warning email per `entity`+`issue_type`) and uses
`send_delay` to debounce. `clear_notifiable_issue`
([sc_logging.py:647](../.venv/lib/python3.13/site-packages/sc_foundation/sc_logging.py)) sends a
"resolved" email **only if** a warning was previously sent — i.e. the recovery email the spec asks
for, automatically, with no extra code. This matches the existing Device-Offline / temp-threshold
alerts, keeping behaviour consistent.

Two issue types are used, so unreachable and stale are tracked and recovered independently:

| Entity | Issue type | Raised when | Cleared when |
|--------|-----------|-------------|--------------|
| `TeslaMate integration` | `Database unreachable` | `ConnectionError` on query | next successful query |
| `TeslaMate integration` | `Stale data` | newest row older than `MaxDataAgeHours` | fresh data within threshold |

### 5.4 Also surface import connection failures

Today, `_import_teslamate_charging_data_if_needed()` catches `ConnectionError` and only *logs* it
([controller.py:1483](../src/controller.py)). The new `Database unreachable` issue covers this
centrally via the health check, so a DB outage is no longer silent. No change needed to the import
method's own flow.

## 6. State / restart behaviour

`SCLogging.notifiable_issues` is an **in-memory** list. If PowerController restarts mid-outage,
`email_sent` is lost, so the next cycle re-sends **one** warning (and a post-restart recovery still
works). For an alert that fires at most ~once per outage this is acceptable.

**Decision for review:** accept the occasional duplicate warning on restart (simplest), or persist a
small `TeslaHealth` marker in `system_state.json` (alongside the existing `TeslaChargeData`) to
suppress it. Recommend **accept** for v1.

## 7. Edge cases

- **Fresh install / empty DB:** `get_latest_data_timestamp()` returns `None` → never treated as stale.
- **Car genuinely idle:** overall-freshness signal (positions/states update while parked/asleep polling)
  keeps advancing, so no false alarm — the whole reason for choosing it over charging-only.
- **Feature disabled:** `DataHealthAlertEnable: false` → method returns immediately, no queries, no alerts.
- **TeslaMate disabled:** gated by `self.tesla_import_enabled`, as today.
- **Transient DB blip:** `send_delay` (via `ReportCriticalErrorsDelay`) debounces so a one-cycle hiccup
  doesn't email.

## 8. Testing (pytest, per project conventions)

New tests mirroring the existing meter-reading / staleness patterns in the suite:

- Fresh data (age < threshold) → **no** alert; any existing alert **cleared** (recovery path).
- Age > threshold → **exactly one** `Stale data` warning (second cycle does not re-send).
- Stale → fresh transition → `clear_notifiable_issue` called (recovery email path).
- `ConnectionError` from the query → `Database unreachable` warning; success next cycle → cleared.
- Empty DB (`None`) → no alert.
- `DataHealthAlertEnable: false` and TeslaMate disabled → method no-ops (no DB calls).

Mock `TeslaMateDb` / the timestamp helper and assert on `report_notifiable_issue` /
`clear_notifiable_issue` calls (entity, issue_type), as existing notification tests do.

## 9. Documentation

- README / mkdocs: document `DataHealthAlertEnable` and `MaxDataAgeHours` under the TeslaMate
  integration section, including that it emails on stale/unreachable and auto-recovers.
- Note the dependency on `General.ReportCriticalErrorsDelay` and a configured email sender.

## 10. Open questions for review

1. **Signal:** agree on overall-freshness (positions/states) over charging-only? _(recommended)_
2. **Default `MaxDataAgeHours`:** 36 h a good default, or tighter (e.g. 12–24 h)?
3. **Restart dedupe:** accept occasional duplicate warning (recommended) or persist a marker?
4. **Issue number:** create a GitHub issue to track this before implementation?
