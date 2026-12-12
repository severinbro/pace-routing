# Camera controller

`controller.py` runs on the AMBIT host as the Pi user. The `dashboard`
service reaches it only through the systemd socket
`/run/ambit-control/control.sock` (`config/ambit-control.socket`, installed as
described in [AMBIT/README.md](../../README.md#setup)): for each connection
`socket_command.py` reads one command line, `check_command.sh` accepts only
the fixed verbs (`status`, `sessions`, `telemetry`, `preview`, `start`,
`stop`, `poweroff`, `mode`, `export`, `delete`, `cleanup`) with validated
arguments, and the answer is a header line `<exit code> <message>` followed
by the controller's output.

A recording runs as the transient systemd unit `halo-ui-record`
(`runner.py` → `record_ui.sh` → `capture_with_retry.sh` →
`docker compose run capture`), so it survives browser disconnects. The runner
stops the capture when free space reaches 4 GiB. A requested stop asks both
camera processes to finalize and validates the MKVs; if finalization fails,
the session stays incomplete. After the dashboard verified a handed-off copy,
`cleanup` removes the session's `frames/` and source MKVs and keeps its
metadata and a checksum manifest of the retained files.
