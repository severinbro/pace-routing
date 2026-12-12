#!/usr/bin/env bash
# Run the capture command given as arguments; retry it (up to twice, after a
# short pause) if the stereo cameras failed to start within the first seconds.
#
# The first capture after a cold boot used to fail (rp1-cfe "Failed to start
# media pipeline: -32", rpicam "failed to start camera") in 7 of 7 reboots on
# 2026-12-03. Cause: a second libcamera camera manager (the readiness check's
# rpicam-hello --list-cameras, and the sync server started 0.5 s after the
# client) reset the media links during the client's stream start. Readiness
# now reads sysfs and the server waits for "Camera started!" of the client.
# This retry stays as a safety net for other transient start failures.
# Run from AMBIT/ while holding data/cameras/.record.lock.
set -Euo pipefail

STARTUP_WINDOW_SECONDS="${HALO_CAMERA_RETRY_WINDOW:-30}"
RETRY_DELAY_SECONDS="${HALO_CAMERA_RETRY_DELAY:-3}"
MAX_RETRIES="${HALO_CAMERA_MAX_RETRIES:-2}"
stop_file="data/cameras/.ui_stop"

log() { echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) [capture_with_retry.sh] $*"; }

camera_start_failure() {
  # Newest partial session created since $1 whose camera log shows the startup failure.
  local since="$1" dir
  while IFS= read -r dir; do
    if grep -qs 'failed to start camera' "$dir/logs/left.log" "$dir/logs/right.log"; then
      echo "$dir"
      return 0
    fi
  done < <(find data/cameras/sessions -maxdepth 1 -type d -name '.*.partial' -newer "$since" 2>/dev/null | sort -r)
  return 1
}

marker="$(mktemp data/cameras/.capture_start.XXXXXX)"
trap 'rm -f "$marker"' EXIT
attempt=0
while true; do
  touch "$marker"
  started=$SECONDS
  "$@"
  status=$?
  elapsed=$(( SECONDS - started ))
  (( status != 0 && attempt < MAX_RETRIES && elapsed <= STARTUP_WINDOW_SECONDS )) || break
  [[ ! -e "$stop_file" ]] || break
  failed_dir="$(camera_start_failure "$marker")" || break
  attempt=$(( attempt + 1 ))
  log "Cameras failed to start after ${elapsed}s (known first-start-after-boot failure); retry $attempt/$MAX_RETRIES in ${RETRY_DELAY_SECONDS}s."
  for side in left right; do
    log "--- $side.log of failed attempt $(basename "$failed_dir"):"
    grep -E 'ERROR|failed|Sync mode' "$failed_dir/logs/$side.log" 2>/dev/null | tail -n 4
  done
  rm -rf -- "$failed_dir"
  sleep "$RETRY_DELAY_SECONDS"
done
exit "$status"
