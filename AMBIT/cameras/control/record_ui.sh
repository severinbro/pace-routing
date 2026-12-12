#!/usr/bin/env bash
set -Eeuo pipefail
cd "$(dirname "$0")/../.."   # AMBIT/
exec 9>data/cameras/.record.lock
flock -w 5 9 || { echo 'Another recording is active' >&2; exit 1; }
sudo -n docker compose up -d --no-build --pull never extractor uploader telemetry
bash cameras/control/capture_with_retry.sh sudo -n docker compose run --rm -e HALO_STOP_FILE=/data/.ui_stop capture once 1800
