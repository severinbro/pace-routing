#!/usr/bin/env bash
# Validate one control-socket request (see socket_command.py) and run it.
set -Eeuo pipefail
read -r -a args <<< "${AMBIT_CONTROL_REQUEST:-}"
case "${args[0]:-}" in
  status|sessions|telemetry|preview|start|stop|poweroff)
    (( ${#args[@]} == 1 )) || exit 2 ;;
  mode)
    (( ${#args[@]} == 2 )) || exit 2
    [[ "${args[1]}" == "standard" || "${args[1]}" == "sfm_local" ]] || exit 2 ;;
  export)
    (( ${#args[@]} == 3 )) || exit 2
    [[ "${args[1]}" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || exit 2
    case "${args[2]}" in
      metadata|full|raw|pairs.csv|frames.csv|imu.csv|light.csv|thermal.csv|sync_report.json|capture.json) ;;
      *) exit 2 ;;
    esac ;;
  delete)
    (( ${#args[@]} == 2 )) || exit 2
    [[ "${args[1]}" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || exit 2 ;;
  cleanup)
    (( ${#args[@]} == 4 )) || exit 2
    [[ "${args[1]}" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ && "${args[2]}" =~ ^[a-f0-9]{64}$ && "${args[3]}" =~ ^[a-f0-9]{64}$ ]] || exit 2 ;;
  *) exit 2 ;;
esac
script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
exec /usr/bin/python3 "${script_dir}/controller.py" "${args[@]}"
