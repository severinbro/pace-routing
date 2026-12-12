#!/usr/bin/env bash
set -Eeuo pipefail
source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/common.sh"

ensure_data_dirs
HANDOFF_ROOT="${HANDOFF_ROOT:-/handoff}"
UPLOAD_SCAN_SECONDS="${UPLOAD_SCAN_SECONDS:-10}"
UPLOAD_INCLUDE_VIDEO="${UPLOAD_INCLUDE_VIDEO:-false}"
export DATA_ROOT HANDOFF_ROOT UPLOAD_SCAN_SECONDS UPLOAD_INCLUDE_VIDEO
exec python3 "$SCRIPT_DIR/upload_sessions.py" "$@"
