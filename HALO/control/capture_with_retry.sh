#!/usr/bin/env bash
# Run the capture command given as arguments; retry it once if the stereo
# cameras failed to start within the first seconds.
#
# The first capture-container run after every cold boot fails on both CSI
# ports (rp1-cfe "Failed to start media pipeline: -32", rpicam "failed to
# start camera"); every later run works. Seen in 7 of 7 reboots on
# 2026-12-03. A host-side warm-up (single or synced) did not prevent it.
# Run from HALO/ while holding data/.record.lock.
set -Euo pipefail

STARTUP_WINDOW_SECONDS="${HALO_CAMERA_RETRY_WINDOW:-30}"
stop_file="data/.ui_stop"

log() { echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) [capture_with_retry.sh] $*"; }

camera_start_failure() {
  # Newest partial session created since $1 whose camera log shows the startup failure.
  local since="$1" dir
  while IFS= read -r dir; do
    if grep -qs 'failed to start camera' "$dir/logs/left.log" "$dir/logs/right.log"; then
      echo "$dir"
      return 0
    fi
  done < <(find data/sessions -maxdepth 1 -type d -name '.*.partial' -newer "$since" 2>/dev/null | sort -r)
  return 1
}

marker="$(mktemp data/.capture_start.XXXXXX)"
trap 'rm -f "$marker"' EXIT
started=$SECONDS
"$@"
status=$?
elapsed=$(( SECONDS - started ))

if (( status != 0 && elapsed <= STARTUP_WINDOW_SECONDS )) && [[ ! -e "$stop_file" ]] \
   && failed_dir="$(camera_start_failure "$marker")"; then
  log "Cameras failed to start after ${elapsed}s (known first-start-after-boot failure); retrying once."
  for side in left right; do
    log "--- $side.log of failed attempt $(basename "$failed_dir"):"
    grep -E 'ERROR|failed|Sync mode' "$failed_dir/logs/$side.log" 2>/dev/null | tail -n 4
  done
  rm -rf -- "$failed_dir"
  touch "$marker"
  "$@"
  status=$?
fi
exit "$status"
