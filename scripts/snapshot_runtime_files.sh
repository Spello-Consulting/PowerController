#!/bin/bash

# Snapshot the app's runtime files (logs, state, config) into timestamped
# folders and prune old snapshots on a tiered retention schedule.
#
# Configuration comes from the deployment environment file (.env.target by
# default) rather than being hard coded here — see the SNAPSHOT_* variables
# below. Any value already present in the environment takes precedence over the
# file, and anything unset falls back to the defaults in this script, so the
# script still works with no configuration at all.
#
# Retention tiers (oldest wins — a snapshot is kept by the first tier it falls
# into):
#   1. Keep ALL snapshots from the past SNAPSHOT_MAX_HOURS hours.
#   2. Beyond that, up to SNAPSHOT_MAX_DAYS days, keep the last snapshot per day.
#   3. Beyond that, up to SNAPSHOT_MAX_MONTHS months, keep the last per month.
#   4. Delete anything older than SNAPSHOT_MAX_MONTHS months.
#
# Snapshots are written to the local SNAPSHOT_DIR and, when configured and
# available, mirrored to SNAPSHOT_REMOTE_DIR (e.g. a mounted backup share). The
# same retention is applied independently to each target.

# Change directory to the project root (parent of this script's directory).
cd "$(dirname "$0")/.." || exit 1

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# Load SNAPSHOT_* settings from the deployment environment file. Only lines of
# the form SNAPSHOT_NAME=value are read; everything else (including op:// secret
# references) is ignored, so the file is never sourced/executed. A value already
# set in the environment is left untouched (environment wins over file).
load_env_snapshot_vars() {
    local env_file="$1"
    [[ -f "$env_file" ]] || return 0

    local line key val
    while IFS= read -r line || [[ -n "$line" ]]; do
        [[ "$line" =~ ^[[:space:]]*(SNAPSHOT_[A-Za-z0-9_]+)=(.*)$ ]] || continue
        key="${BASH_REMATCH[1]}"
        val="${BASH_REMATCH[2]}"
        val="${val%$'\r'}"  # tolerate CRLF line endings

        # Strip a single layer of surrounding single or double quotes.
        if [[ "$val" =~ ^\"(.*)\"[[:space:]]*$ ]]; then
            val="${BASH_REMATCH[1]}"
        elif [[ "$val" =~ ^\'(.*)\'[[:space:]]*$ ]]; then
            val="${BASH_REMATCH[1]}"
        fi

        # Environment wins over the file: only set the variable if it is unset.
        if [[ -z "${!key:-}" ]]; then
            export "$key=$val"
        fi
    done < "$env_file"
}

# Pick the environment file: explicit override, else the deployment pointer,
# else a plain .env if present.
ENV_FILE="${SNAPSHOT_ENV_FILE:-}"
if [[ -z "$ENV_FILE" ]]; then
    if [[ -f ".env.target" ]]; then
        ENV_FILE=".env.target"
    elif [[ -f ".env" ]]; then
        ENV_FILE=".env"
    fi
fi
[[ -n "$ENV_FILE" ]] && load_env_snapshot_vars "$ENV_FILE"

# Apply defaults for anything still unset (preserves the previous hard-coded
# behaviour out of the box).
SNAPSHOT_DIR="${SNAPSHOT_DIR:-snapshots}"
SNAPSHOT_FILES="${SNAPSHOT_FILES:-logs/* system_state.json config.yaml}"
SNAPSHOT_MAX_HOURS="${SNAPSHOT_MAX_HOURS:-72}"
SNAPSHOT_MAX_DAYS="${SNAPSHOT_MAX_DAYS:-30}"
SNAPSHOT_MAX_MONTHS="${SNAPSHOT_MAX_MONTHS:-12}"
SNAPSHOT_REMOTE_DIR="${SNAPSHOT_REMOTE_DIR:-}"

# Split the whitespace-separated file list into an array of glob patterns.
read -r -a SNAPSHOT_FILES_ARR <<< "$SNAPSHOT_FILES"

# Single timestamp (YYYYMMDD_HHMMSS) shared by all targets in this run.
CURRENT_DATETIME=$(date +"%Y%m%d_%H%M%S")

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

# Convert a snapshot's YYYYMMDD / HHMMSS parts to a Unix epoch, cross-platform.
get_snapshot_time() {
    local date_part="$1"
    local time_part="$2"

    local year="${date_part:0:4}"
    local month="${date_part:4:2}"
    local day="${date_part:6:2}"
    local hour="${time_part:0:2}"
    local minute="${time_part:2:2}"
    local second="${time_part:4:2}"

    if date --version >/dev/null 2>&1; then
        # GNU date (Linux)
        date -d "$year-$month-$day $hour:$minute:$second" +%s 2>/dev/null
    else
        # BSD date (macOS)
        date -j -f "%Y-%m-%d %H:%M:%S" "$year-$month-$day $hour:$minute:$second" +%s 2>/dev/null
    fi
}

# Is the remote backup location available (mounted and writable)?
remote_available() {
    local dir="$1"
    if [[ -d "$dir" ]]; then
        [[ -w "$dir" ]]
    else
        # The directory doesn't exist yet; it can be created only if its parent
        # (typically the mount point) exists and is writable. This avoids
        # silently writing into an unmounted mount-point path.
        local parent
        parent="$(dirname "$dir")"
        [[ -d "$parent" && -w "$parent" ]]
    fi
}

# Write a snapshot of the configured files into a timestamped folder under the
# given base directory, preserving relative paths. Returns non-zero on failure.
snapshot_to_target() {
    local base_dir="$1"

    if ! mkdir -p "$base_dir"; then
        echo "Error: could not create snapshot directory: $base_dir" >&2
        return 1
    fi

    local stamp_dir="$base_dir/$CURRENT_DATETIME"
    mkdir -p "$stamp_dir"

    local pattern file rel_path dest
    local copied=0

    shopt -s nullglob
    for pattern in "${SNAPSHOT_FILES_ARR[@]}"; do
        for file in $pattern; do
            if [[ -f "$file" ]]; then
                # Strip any leading slash so absolute paths don't escape base_dir.
                rel_path="${file#/}"
                dest="$stamp_dir/$rel_path"
                mkdir -p "$(dirname "$dest")"
                cp -a "$file" "$dest"
                echo "Snapshot created for $file -> $dest"
                copied=1
            fi
        done
    done
    shopt -u nullglob

    if [[ $copied -eq 0 ]]; then
        echo "Warning: no files matched any pattern; no snapshot written to $base_dir"
        rmdir "$stamp_dir" 2>/dev/null
    fi
}

# Apply the tiered retention policy to the given base directory.
cleanup_target() {
    local base_dir="$1"
    [[ -d "$base_dir" ]] || return 0

    local now max_hours_s max_days_s max_months_s
    now=$(date +%s)
    max_hours_s=$((SNAPSHOT_MAX_HOURS * 3600))
    max_days_s=$((SNAPSHOT_MAX_DAYS * 86400))
    # Average Gregorian month ≈ 30.436875 days; precise enough for a cutoff.
    max_months_s=$((SNAPSHOT_MAX_MONTHS * 2629800))

    local seen_days="" seen_months=""
    local snapshot name date_part time_part month_part stime age

    # Process newest-first so the first snapshot seen for a given day/month is
    # the latest one — the one we keep.
    while IFS= read -r snapshot; do
        [[ -d "$snapshot" ]] || continue
        name=$(basename "$snapshot")
        [[ "$name" =~ ^([0-9]{8})_([0-9]{6})$ ]] || continue

        date_part="${BASH_REMATCH[1]}"
        time_part="${BASH_REMATCH[2]}"
        month_part="${date_part:0:6}"

        stime=$(get_snapshot_time "$date_part" "$time_part")
        if [[ -z "$stime" ]]; then
            echo "Warning: could not parse timestamp for $name, skipping"
            continue
        fi
        age=$((now - stime))

        if (( age <= max_hours_s )); then
            :  # Tier 1: keep all recent snapshots.
        elif (( age <= max_days_s )); then
            # Tier 2: keep the last snapshot of each day.
            if [[ "$seen_days" == *"|$date_part|"* ]]; then
                echo "Deleting non-last snapshot of the day: $name"
                rm -rf "$snapshot"
            else
                seen_days="${seen_days}|${date_part}|"
            fi
        elif (( age <= max_months_s )); then
            # Tier 3: keep the last snapshot of each month.
            if [[ "$seen_months" == *"|$month_part|"* ]]; then
                echo "Deleting non-last snapshot of the month: $name"
                rm -rf "$snapshot"
            else
                seen_months="${seen_months}|${month_part}|"
            fi
        else
            # Tier 4: older than the monthly window — delete.
            echo "Deleting snapshot older than $SNAPSHOT_MAX_MONTHS months: $name"
            rm -rf "$snapshot"
        fi
    done < <(ls -1d "$base_dir"/*/ 2>/dev/null | sort -r)

    # Remove any directories left empty by the copy or cleanup.
    find "$base_dir" -type d -empty -delete 2>/dev/null
}

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

# Build the list of target base directories: local always, remote when available.
TARGETS=("$SNAPSHOT_DIR")
if [[ -n "$SNAPSHOT_REMOTE_DIR" ]]; then
    if remote_available "$SNAPSHOT_REMOTE_DIR"; then
        TARGETS+=("$SNAPSHOT_REMOTE_DIR")
        echo "Remote backup location available: $SNAPSHOT_REMOTE_DIR"
    else
        echo "Remote backup location not available, skipping: $SNAPSHOT_REMOTE_DIR"
    fi
fi

for target in "${TARGETS[@]}"; do
    echo "--- Snapshotting to: $target ---"
    if snapshot_to_target "$target"; then
        cleanup_target "$target"
    fi
done

echo "Snapshot cleanup complete:"
echo "  - Kept all snapshots from the past $SNAPSHOT_MAX_HOURS hours"
echo "  - Kept last snapshot of each day for the past $SNAPSHOT_MAX_DAYS days"
echo "  - Kept last snapshot of each month for the past $SNAPSHOT_MAX_MONTHS months"
echo "  - Deleted snapshots older than $SNAPSHOT_MAX_MONTHS months"
