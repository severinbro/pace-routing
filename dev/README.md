# Local test environment for the AMBIT dashboard

Use this environment to work on the dashboard pages without the AMBIT Pi.
It needs only Docker (on Windows, Docker Desktop).

Most of the stack is the real code. Only the hardware is simulated: the
sensors, the Pi host tools, and the camera hardware.

| Part | Real or simulated |
|---|---|
| Django (`data_cube`, templates, static files), PostgreSQL, Redis, `save_sensor_data` | Real; Django runs as the auto-reloading development server |
| AMBIT dashboard service (`AMBIT/dashboard/server.py`), control socket protocol (`AMBIT/cameras/control/socket_command.py`) | Real |
| Camera controller (`AMBIT/cameras/control/controller.py`): status, sessions, telemetry, export, delete, cleanup | Real code; its hardware calls are simulated (`dev/mock/camera_controller.py`) |
| Session handoff (`AMBIT/cameras/bin/upload_sessions.py`) | Real |
| Environmental sensors (`AMBIT/sensors/sensor_manager.py`) | Simulated: `dev/mock/sensors.py` |
| Cameras, BNO085, BH1750, P2 Pro, `vcgencmd`, NTP, power off, reboot | Simulated: `dev/mock/` |

## Start

From the repository root:

```bash
docker compose -f dev/compose.yaml up -d --build
```

Open <http://localhost:8000/login/> and sign in as `dev` with password `dev`.
This account exists only in this local database. The server listens on
`127.0.0.1` only. Open the **AMBIT** tab.

The first start builds the images. This takes a few minutes. Later starts
take a few seconds.

## Editing

- **Templates and static files:** changes appear on the next page load.
- **Django Python code:** the development server restarts automatically.
- **AMBIT dashboard service** (`AMBIT/dashboard/server.py`): restart it with
  `docker compose -f dev/compose.yaml restart dashboard`.
- **Camera controller** (real and simulated part): runs once per request, so changes apply
  immediately.

## What happens during a recording

**Start recording** starts the simulated cameras and switches sensor logging
on. While it runs:

- the sensor rows are saved to PostgreSQL every 5 seconds;
- the IMU and light values come from the growing session files, as on the Pi.

After **Stop and finalize**, the session goes through the same stages as on
the Pi:

1. **extracting**, for about 6 seconds;
2. **uploading**, about 4 seconds later: the real local handoff copies the
   session from `data/cameras/` into `data/incoming/`, as on the Pi;
3. **transferred**;
4. within 60 seconds, the dashboard service verifies the copy and runs the
   real cleanup, which deletes the camera session's video and frames.

With **Keep raw videos** switched on, the session stays **local_only**.

Two example sessions are created on the first start: one already handed off
and one local-only.

Images and videos are placeholders:

- the preview shows generated pictures;
- the exported frames are not real JPEGs.

**Power off** and **Restart** only report success; nothing shuts down.

## Simulating hardware states

Edit [mock/scenario.json](mock/scenario.json) and save. The next poll of the
page shows the change. No restart is needed.

| Key | Effect |
|---|---|
| `ext5v_volts`, `throttled` | 5 V input and throttling flags for the power checks (for example `4.7` or `"0x50005"`) |
| `ntp_synced` | Time sync check |
| `sensors_online` | `false` stops the simulated sensor worker |
| `failed_sensors` | Sensors that do not answer, from `sht45` (BME280 then measures T/RH), `bme280`, `ens160`, `pmsa003i`, `gnss`, `mic`. A failed `bme280` or `ens160` stops the whole snapshot, as on the Pi |
| `gnss_fix` | `false` removes the GNSS fix |
| `halo_online` | `false`: the camera controller does not answer |
| `cameras` | Number of detected stereo cameras (0–2) |
| `imu`, `light`, `thermal` | BNO085, BH1750, P2 Pro detected or not |

## Stop and reset

```bash
docker compose -f dev/compose.yaml down      # stop, keep the data
docker compose -f dev/compose.yaml down -v   # stop and delete all test data
```

## Not covered

- Map tiles: the offline MBTiles archive is not part of the repository.
- Phone GNSS and the phone clock sync: the container may not set its clock.
- Nginx and HTTPS: Django is served directly over HTTP.
- Real camera, sensor and timing behaviour: test that on the AMBIT Pi.
