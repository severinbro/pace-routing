#!/usr/bin/env bash
# Stream each stereo camera briefly on its own once per boot, before the first
# software-synced capture. Without this, the first synced start after every
# cold boot failed on both CSI ports ("Failed to start media pipeline: -32",
# rpicam "failed to start camera"); every later start worked (5/5 reboots,
# 2026-12-03). The marker lives in /dev/shm, which is cleared at boot.
# Call it while holding data/.record.lock so the preview cannot use the cameras.
set -Euo pipefail

marker="${HALO_CAMERA_WARM_MARKER:-/dev/shm/halo-cameras-warm}"
[[ -e "$marker" ]] && exit 0

config="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)/config/capture.env"
camera_index() {
  local value
  value="$(sed -n "s/^$1=\([0-9]\+\)\s*$/\1/p" "$config" 2>/dev/null | tail -n 1)"
  echo "${value:-$2}"
}

ok=true
for camera in "$(camera_index LEFT_CAMERA_INDEX 0)" "$(camera_index RIGHT_CAMERA_INDEX 1)"; do
  if timeout 20 rpicam-hello --camera "$camera" --timeout 300 --nopreview >/dev/null 2>&1; then
    echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) [warm_cameras.sh] Camera $camera warmed up."
  else
    echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) [warm_cameras.sh] WARNING: camera $camera warm-up failed; capture continues." >&2
    ok=false
  fi
done
# Only remember success, so a failed warm-up is retried on the next recording.
if [[ "$ok" == true ]]; then
  touch "$marker"
fi
exit 0
