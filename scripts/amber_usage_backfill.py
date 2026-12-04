# ruff: noqa: INP001
"""Rebuild the Amber usage data CSV from the Amber API.

PowerController only downloads the last 7 days of usage on each run, so if
``AmberAPI.UsageDataFile`` is lost or truncated, this script can be used to
re-download whatever usage the Amber API still holds and write it in the same
format (hourly rows, local time) that ``PricingManager._save_usage_data()``
produces.

Note:
    The Amber ``/usage`` endpoint only retains roughly the last 90 days of
    usage. Requests for older dates return no records, so gaps older than that
    must be filled from a NEM12 meter data export instead.

Example:
    The API key is read from ``AMBER_API_KEY``; use ``op run`` to supply it::

        op run --env-file=.env.target -- uv run python scripts/amber_usage_backfill.py \\
            --start 2026-09-07 --output logs/amber_usage_backfill.csv \\
            --merge logs/amber_usage_data.csv
"""

import argparse
import datetime as dt
import os
import sys
import time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from config_schemas import ConfigSchema  # noqa: E402
from local_enumerations import USAGE_AGGREGATION_INTERVAL  # noqa: E402
from sc_foundation import CSVReader, DateHelper  # type: ignore[import-untyped]  # noqa: E402

DEFAULT_BASE_URL = "https://api.amber.com.au/v1"
DEFAULT_TIMEZONE = "Australia/Sydney"
MAX_WINDOW_DAYS = 7  # Days of usage requested per API call
REQUEST_PAUSE_SECONDS = 1.0  # Pause between calls to stay under the API rate limit
MAX_RETRIES = 6
HTTP_TOO_MANY_REQUESTS = 429

UsageRow = dict[str, Any]


class AmberClient:
    """Minimal Amber API client for downloading usage data."""

    def __init__(self, api_key: str, base_url: str = DEFAULT_BASE_URL, timeout: int = 30) -> None:
        """Create the client.

        Args:
            api_key: The Amber API key.
            base_url: The Amber API base URL.
            timeout: Request timeout in seconds.
        """
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update({"accept": "application/json", "Authorization": f"Bearer {api_key}"})

    def get(self, path: str, params: dict[str, str] | None = None) -> list[dict[str, Any]]:
        """GET a JSON list from the API, waiting and retrying when rate limited.

        Args:
            path: The API path, starting with ``/``.
            params: Optional query parameters.

        Returns:
            The decoded JSON response.

        Raises:
            RuntimeError: If the request is still rate limited after all retries.
        """
        for _ in range(MAX_RETRIES):
            response = self.session.get(f"{self.base_url}{path}", params=params, timeout=self.timeout)
            if response.status_code == HTTP_TOO_MANY_REQUESTS:
                wait = int(response.headers.get("retry-after", "60"))
                print(f"  Rate limited, waiting {wait}s", flush=True)
                time.sleep(wait)
                continue
            response.raise_for_status()
            data: list[dict[str, Any]] = response.json()
            return data
        msg = f"Amber API still rate limited after {MAX_RETRIES} attempts: {path}"
        raise RuntimeError(msg)

    def active_site_id(self) -> str:
        """Return the ID of the first active site on the account.

        Returns:
            The site ID.

        Raises:
            RuntimeError: If the account has no active site.
        """
        for site in self.get("/sites"):
            if site.get("status") == "active":
                return str(site["id"])
        msg = "No active Amber site found."
        raise RuntimeError(msg)

    def usage(self, site_id: str, start: dt.date, end: dt.date) -> list[dict[str, Any]]:
        """Download raw usage records, in windows of up to 7 days.

        Args:
            site_id: The Amber site ID.
            start: First date to download (inclusive).
            end: Last date to download (inclusive).

        Returns:
            The raw usage records returned by the API.
        """
        records: list[dict[str, Any]] = []
        window_start = start
        while window_start <= end:
            window_end = min(window_start + dt.timedelta(days=MAX_WINDOW_DAYS - 1), end)
            data = self.get(f"/sites/{site_id}/usage", {"startDate": window_start.isoformat(), "endDate": window_end.isoformat()})
            print(f"{window_start} to {window_end}: {len(data)} records", flush=True)
            records.extend(data)
            window_start = window_end + dt.timedelta(days=1)
            time.sleep(REQUEST_PAUSE_SECONDS)
        return records


def utc_string_to_local(utc_time_str: str, tz: ZoneInfo) -> dt.datetime:
    """Convert an Amber UTC timestamp to a naive local datetime.

    Args:
        utc_time_str: Timestamp such as ``2026-09-26T16:25:01Z``.
        tz: The local timezone.

    Returns:
        The local time, without tzinfo and truncated to the minute.
    """
    utc_dt = dt.datetime.strptime(utc_time_str, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.UTC)
    return utc_dt.astimezone(tz).replace(tzinfo=None, second=0, microsecond=0)


def convert_records(records: list[dict[str, Any]], tz: ZoneInfo, skip_date: dt.date | None = None) -> list[UsageRow]:
    """Convert raw API records into usage rows, de-duplicated and sorted.

    Mirrors ``PricingManager._download_amber_usage_data()``.

    Args:
        records: Raw usage records from the Amber API.
        tz: The local timezone.
        skip_date: Optional date to skip (today, whose data is incomplete).

    Returns:
        Usage rows sorted by date, channel and start time.
    """
    rows: dict[tuple[str, dt.datetime], UsageRow] = {}
    for entry in records:
        entry_date = dt.date.fromisoformat(entry["date"])
        if entry_date == skip_date:
            continue
        start = utc_string_to_local(entry["startTime"], tz)
        rows[entry["channelType"], start] = {
            "Date": entry_date,
            "Channel": entry["channelType"],
            "StartDateTime": start,
            "EndDateTime": utc_string_to_local(entry["endTime"], tz),
            "Minutes": int(entry["duration"]),
            "Usage": float(entry["kwh"]),
            "Price": float(entry["perKwh"]),
            "Cost": float(entry["cost"]) / 100.0,  # Convert from cents to AUD
        }
    return sorted(rows.values(), key=lambda r: (r["Date"], r["Channel"], r["StartDateTime"]))


def aggregate_hourly(rows: list[UsageRow]) -> list[UsageRow]:
    """Aggregate sub-hourly rows into hourly rows.

    Mirrors the aggregation in ``PricingManager._save_usage_data()``. Rows must be
    sorted by date, channel and start time.

    Args:
        rows: Usage rows.

    Returns:
        The aggregated rows. Rows already an hour or longer are passed through.
    """
    aggregated: list[UsageRow] = []
    i = 0
    while i < len(rows):
        row = rows[i]
        if int(row["Minutes"]) >= USAGE_AGGREGATION_INTERVAL:
            aggregated.append(row)
            i += 1
            continue
        usage, cost, minutes, end_time = row["Usage"], row["Cost"], int(row["Minutes"]), row["EndDateTime"]
        j = i + 1
        while j < len(rows):
            nxt = rows[j]
            if nxt["Date"] != row["Date"] or nxt["Channel"] != row["Channel"] or nxt["StartDateTime"].hour != row["StartDateTime"].hour:
                break
            usage += nxt["Usage"]
            cost += nxt["Cost"]
            minutes += int(nxt["Minutes"])
            end_time = nxt["EndDateTime"]
            j += 1
        aggregated.append({
            "Date": row["Date"],
            "Channel": row["Channel"],
            "StartDateTime": row["StartDateTime"],
            "EndDateTime": end_time,
            "Minutes": minutes,
            "Usage": usage,
            "Price": cost / usage * 100 if usage > 0 else 0,
            "Cost": cost,
        })
        i = j
    return aggregated


def merge_rows(existing: list[UsageRow], new: list[UsageRow]) -> list[UsageRow]:
    """Merge two sets of usage rows, keyed on channel and start time.

    Args:
        existing: Rows from an existing usage file. CSVReader stamps every datetime
            with the current UTC offset (wrong across daylight saving), but the
            wall-clock value is right, so the tzinfo is simply dropped.
        new: Newly downloaded rows. These win where both sets have the same slot.

    Returns:
        The merged rows, sorted by date, channel and start time.
    """
    existing = [
        {**r, "StartDateTime": r["StartDateTime"].replace(tzinfo=None), "EndDateTime": r["EndDateTime"].replace(tzinfo=None)}
        for r in existing
    ]
    merged = {(r["Channel"], r["StartDateTime"]): r for r in existing}
    merged.update({(r["Channel"], r["StartDateTime"]): r for r in new})
    return sorted(merged.values(), key=lambda r: (r["Date"], r["Channel"], r["StartDateTime"]))


def parse_args() -> argparse.Namespace:
    """Parse the command line.

    Returns:
        The parsed arguments.
    """
    yesterday = DateHelper.today() - dt.timedelta(days=1)
    parser = argparse.ArgumentParser(description="Rebuild the Amber usage data CSV from the Amber API.")
    parser.add_argument("--start", type=dt.date.fromisoformat, required=True, help="First date to download (YYYY-MM-DD).")
    parser.add_argument("--end", type=dt.date.fromisoformat, default=yesterday, help="Last date to download (YYYY-MM-DD). Default: yesterday.")
    parser.add_argument("--output", type=Path, required=True, help="CSV file to write.")
    parser.add_argument("--merge", type=Path, help="Existing usage CSV to merge with. Downloaded rows replace matching rows.")
    parser.add_argument("--timezone", default=DEFAULT_TIMEZONE, help=f"Local timezone. Default: {DEFAULT_TIMEZONE}.")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL, help=f"Amber API base URL. Default: {DEFAULT_BASE_URL}.")
    return parser.parse_args()


def main() -> int:
    """Run the backfill.

    Returns:
        The process exit code.
    """
    args = parse_args()
    api_key = os.environ.get("AMBER_API_KEY")
    if not api_key:
        print("AMBER_API_KEY is not set. Run this script via `op run --env-file=.env.target -- ...`.", file=sys.stderr)
        return 1
    if args.end < args.start:
        print("--end must be on or after --start.", file=sys.stderr)
        return 1

    tz = ZoneInfo(args.timezone)
    client = AmberClient(api_key, args.base_url)
    site_id = client.active_site_id()
    records = client.usage(site_id, args.start, args.end)
    rows = aggregate_hourly(convert_records(records, tz, skip_date=DateHelper.today()))
    if rows:
        print(f"Downloaded {len(rows)} hourly rows from {rows[0]['Date']} to {rows[-1]['Date']}.")
    else:
        print("The Amber API returned no usage for this range (it only keeps about 90 days).")

    schema = ConfigSchema().amber_usage_csv_config  # type: ignore[no-untyped-call]
    if args.merge:
        existing = CSVReader(args.merge, schema).read_csv() or []
        print(f"Merging with {len(existing)} rows from {args.merge}.")
        rows = merge_rows(existing, rows)

    if not rows:
        print("Nothing to write.")
        return 1
    CSVReader(args.output, schema).write_csv(rows)
    print(f"Wrote {len(rows)} rows to {args.output}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
