# AMBIT — Ambient Measurement & Binocular Imaging Toolkit

AMBIT is PACE's sensor platform: one Raspberry Pi 5 with an NVMe SSD that
carries the environmental sensors, the stereo cameras with IMU, light and
thermal sensors, and the PACE web app. It replaces the former two-Pi setup
(SENSE for sensors and web, HALO for cameras); the names SENSE and HALO
survive only in a few internal identifiers (`SENSE_HARDWARE_AVAILABLE`,
`HALO_ENABLED`, Redis keys `halo:frames:*`, `/ambit/halo/...` URLs).

Everything here is one Docker Compose project, `ambit`. Run every
`docker compose` command from this `AMBIT/` directory.

## Layout

```text
AMBIT/
├── compose.yaml          # Compose project "ambit" (all services below)
├── .env.example          # Ports, user and group IDs, data directory
├── migrate_from_sense_halo.sh  # One-time move from the old SENSE/ + HALO/ layout
├── config/
│   ├── nginx.conf                 # HTTPS entry point (template)
│   ├── generate_certs.sh          # Self-signed certificate in config/certs/
│   ├── pace.env.example           # Django and PostgreSQL settings
│   ├── capture.env.example        # Camera, IMU, light and thermal settings
│   ├── ambit-control.socket       # systemd socket for the camera controller
│   ├── ambit-control@.service
│   └── 99-redis-overcommit.conf   # sysctl for Redis persistence
├── docker/               # web, dashboard, sensor_worker, capture Dockerfiles
├── sensors/              # sensor_manager.py (environmental sensors) + requirements
├── cameras/
│   ├── bin/              # capture, extraction, sync, telemetry, handoff (in the camera containers)
│   ├── control/          # controller.py and the control socket (on the host)
│   └── record.sh         # Timed recording from the shell
├── dashboard/            # Internal service: camera control for the web app, handoff check
├── hardware/             # 3D print files (archive/ holds the SENSE Gen 1 and HALO V6 parts)
├── tests/                # Unit tests (python3 -m unittest discover -s tests)
└── data/                 # Runtime data, not in Git (see Data)
```

The Django app (`pace/`, `data_cube/`, `templates/`, `static/`) is in the
repository root; `docker/web.Dockerfile` builds it with the root as context.

### Services

| Service | Role |
|---|---|
| `nginx` | HTTPS on the PACE hotspot address, proxy to `pace-web` |
| `pace-web` | Django app (Gunicorn): login, survey, map, AMBIT Controller, Live Dashboard, Data & Export |
| `pace-db` | PostgreSQL: surveys, users, sensor readings |
| `pace-redis` | Sensor snapshot and write queue; frame-extraction queue of the cameras (`halo:frames:*`) |
| `sensor-worker` | `sensors/sensor_manager.py`: I²C sensors and USB microphone → Redis |
| `sensor-db-writer` | Stores queued sensor snapshots in PostgreSQL while recording is on |
| `dashboard` | Internal: forwards camera commands from `pace-web` to the control socket; verifies handed-off sessions and asks the controller to clean up |
| `capture` | Stereo, IMU, light and thermal recording; started only by the controller or `cameras/record.sh` |
| `extractor` | Extracts stereo pairs and thermal frames after a capture |
| `uploader` | Hands extracted sessions over into `data/incoming/` |
| `telemetry` | Live IMU and light readings while no recording runs |

The camera controller (`cameras/control/controller.py`) runs on the host, not
in a container: systemd starts it for each connection on
`/run/ambit-control/control.sock`, and it starts recordings as transient
systemd units with `docker compose run capture`.

## Data

```text
data/                       # PACE_DATA_DIR (default ./data)
├── pace-postgres/          # PostgreSQL
├── pace-redis/             # Redis append-only file
├── maps/offline.mbtiles    # Offline map (scripts/build_mbtiles.py)
├── staging/                # Handoff in progress
├── incoming/<SESSION_ID>/  # Handed-off camera sessions (frames, CSVs, SHA256SUMS)
├── metrics/<SESSION_ID>.json  # Handoff progress
└── cameras/                # Camera data (container path /data)
    ├── mode.json, ui-state.json, live-telemetry.json, ui-record.log
    └── sessions/<SESSION_ID>/
        ├── video/left.mkv, right.mkv
        ├── frames/left/, frames/right/, frames/thermal/
        ├── logs/
        ├── capture.json, frames.csv, pairs.csv, sync_report.json
        ├── imu.csv, light.csv, thermal.csv, thermal.json
        └── SHA256SUMS
```

`data/`, `.env` and the local files in `config/` (`pace.env`, `capture.env`,
`certs/`, `dashboard-internal.token`) stay on the Pi and are ignored by Git.

## Setup

Raspberry Pi OS (64-bit) with Docker and the Compose plugin; the Pi user
needs passwordless `sudo` (the controller uses `systemd-run`, `systemctl` and
Docker). On PACE Wi-Fi the unit is `10.42.10.1`.

**Moving an existing Pi from `SENSE/` + `HALO/`:** pull, then run
`bash AMBIT/migrate_from_sense_halo.sh` once. It stops the old Compose
projects, moves `SENSE/data` to `AMBIT/data` and `HALO/data` to
`AMBIT/data/cameras`, copies `pace.env`, the certificates, the internal token
and `capture.env`, writes `AMBIT/.env`, tags the camera image as
`ambit-cameras:local` (no rebuild), installs the control socket and starts
everything. It deletes nothing; remove the old `SENSE/` and `HALO/` folders
yourself once AMBIT works.

**Fresh installation**, from `AMBIT/`:

```bash
cp .env.example .env                              # check the group IDs: getent group video render i2c audio
cp config/pace.env.example config/pace.env        # set the DB password twice and PACE_DJANGO_SECRET_KEY (openssl rand -hex 50)
cp config/capture.env.example config/capture.env
bash config/generate_certs.sh
openssl rand -hex 32 > config/dashboard-internal.token && chmod 600 config/dashboard-internal.token
sudo install -m 644 config/99-redis-overcommit.conf /etc/sysctl.d/ && sudo sysctl -p /etc/sysctl.d/99-redis-overcommit.conf

# Camera control socket: systemd runs cameras/control/socket_command.py as you.
repo="$(cd .. && pwd)"
for unit in ambit-control.socket ambit-control@.service; do
  sed -e "s|@REPO@|$repo|g" -e "s|@USER@|$USER|g" "config/$unit" \
    | sudo tee "/etc/systemd/system/$unit" >/dev/null
done
sudo systemctl daemon-reload && sudo systemctl enable --now ambit-control.socket

docker compose build             # includes the camera image ambit-cameras:local
docker compose up -d --wait
docker compose exec pace-web python manage.py createsuperuser
```

Open `https://10.42.10.1/login/` (or `https://pace-routing.local/login/`).
The browser warns about the self-signed certificate once per device.

### Updating

After `git pull`, rebuild what changed:

| Changed | Command (from `AMBIT/`) |
|---|---|
| Django app (`pace/`, `data_cube/`, `templates/`, `static/`, `scripts/`), `docker/web.Dockerfile` | `docker compose up -d --build --no-deps --wait pace-web && docker compose up -d --no-deps sensor-db-writer` |
| `dashboard/` | `docker compose up -d --build --no-deps --wait dashboard` |
| `sensors/`, `docker/sensor_worker.Dockerfile` | `docker compose up -d --build --no-deps sensor-worker` |
| `config/nginx.conf` | `docker compose up -d --force-recreate --no-deps nginx` |
| `compose.yaml` | `docker compose up -d --no-build --pull never --remove-orphans` |
| `cameras/` | nothing: mounted into the containers and run from the repository |
| `config/ambit-control*` | reinstall the units (Setup) and `sudo systemctl daemon-reload` |

Rebuild the camera image (`docker compose build extractor`) only on purpose:
it installs rpicam-apps from the Raspberry Pi repository.

### Recover after moving the checkout

Docker remembers absolute bind-mount paths. After moving the repository,
recreate the database container from `AMBIT/` and check its mount before
starting the rest, so PostgreSQL never initializes an empty database in a
new place:

```bash
docker compose up -d --no-build --no-deps --force-recreate --wait pace-db &&
docker inspect --format '{{range .Mounts}}{{println .Source}}{{end}}' ambit-pace-db &&
docker compose exec -T -u postgres pace-db sh -ec \
  'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atc "SELECT count(*) FROM django_migrations;"'
```

## Operation

Staff use the **AMBIT** tab of the web app:

- **Controller** `/ambit/`: Pi state (CPU, RAM, storage, time sync, 5 V
  power), one status tile per sensor, one recording for cameras and sensors
  (or sensors only with **Include cameras** off), **Keep raw videos**,
  session handoff progress, camera sessions, restart (refused while
  recording) and graceful poweroff.
- **Live Dashboard** `/ambit/dashboard/`: sensors, GNSS, light, camera
  preview, BNO085 motion.
- **Data & Export** `/ambit/data/`: sensor, survey, weather and amenity
  exports, camera session exports and permanent delete.

A combined recording starts the cameras first and switches on sensor logging
only if they started. Camera preflight needs two cameras, the BNO085, the
BH1750, synchronized time, 5 V power and 5 GiB free; the thermal camera is
optional. A camera recording ends after at most 30 minutes, or when free
space reaches 4 GiB.

**Keep raw videos** sets the camera mode just before the cameras start:
off (`standard`) hands the session off and deletes its raw videos and frames
from `data/cameras/` once the copy is verified; on (`sfm_local`) keeps raw
stereo videos, frames, IMU, light and thermal data in `data/cameras/` without
handoff or cleanup, for 3D reconstruction (COLMAP / SfM). Such sessions need
much more storage.

A timed recording without the web app (cameras only):

```bash
bash cameras/record.sh 120     # any duration of at least 1 s
sudo docker compose logs -f extractor
```

## Environmental sensors

`sensor-worker` reads the I²C sensors on bus 1 and the USB microphone once per
loop and publishes the latest snapshot to Redis (`sensor_measurements`, with
`updated_at` and a `sensor_ok` flag per sensor; the Controller shows one tile
per sensor). `sensor-db-writer` stores the 5-second snapshots while recording
is switched on. Enable I²C in `/boot/firmware/config.txt` and reboot:

```ini
[all]
dtparam=i2c_arm=on
dtoverlay=i2c3-pi5,pins_22_23
usb_max_current_enable=1
```

| Pi pin | Use | Devices |
|---|---|---|
| 1 / 3 / 5 / 9 | 3.3 V, SDA1, SCL1, GND | Qwiic chain: SHT45 `0x44`, BNO085 `0x4A`, BME280 `0x77`, ENS160 `0x53`, PMSA003I `0x12`, SAM-M10Q `0x42` |
| 17 / 15 / 16 / 20 / 25 | 3.3 V, SDA3, SCL3, GND, ADDR→GND | BH1750 light dome `0x23` (bus 3) |

Power the PMSA003I with 3.3 V through the Qwiic chain. Its Adafruit breakout
pulls SDA/SCL up to VIN, so 5 V on VIN would put 5 V on the Pi's GPIO; the
on-board boost converter still supplies the fan with 5 V. Check the buses
with `sudo i2cdetect -y 1` and `sudo i2cdetect -y 3`. A device that holds SDA
or SCL low hides every sensor on its bus (the kernel logs `lost arbitration`).

The SHT45 measures temperature and humidity; the BME280 only supplies
pressure. The worker reads the SHT45 as the Sensirion SHT4x datasheet
specifies (command `0xFD`, CRC-checked answer). While the SHT45 fails, it
falls back to the BME280 for temperature and humidity; each saved
`AtmosphericMeasurement` records the source in `temp_humidity_sensor`. On
`docker stop` the worker finishes its current reading before it exits. It
exits on start if the BME280 or ENS160 cannot be reached, and Docker restarts
it. The LIS3DH accelerometer of earlier campaigns was removed; the BNO085
records motion in each camera session's `imu.csv`.

The microphone is the first ALSA input whose name contains
`SENSE_MIC_DEVICE` (default `USB`). Set `SENSE_HARDWARE_AVAILABLE=true` in
`config/pace.env`; with `false`, the Controller shows sensor recording as
unavailable, while saved readings, surveys and exports stay available.

The offline map reads `data/maps/offline.mbtiles`. Build a replacement in the
same directory under another name, close SQLite with no pending WAL, then
rename it over the live file.

## Cameras

Camera 0 is left and camera 1 is right (2× IMX477, M12 lenses). Settings are
in `config/capture.env`.

### Capture and synchronization

Recordings use Raspberry Pi software camera sync: camera 1/right starts as
the client, then camera 0/left as the server, but only after the client
logged `Camera started!` (`CLIENT_START_TIMEOUT_SECONDS`, default 15).
`capture.json` (schema v2) has the encoder's first-frame UTC time for each
camera. Every libcamera camera manager resets the media links of all
cameras, so readiness counts the image sensors from sysfs
(`/sys/class/video4linux/v4l-subdev*/name`) instead of running
`rpicam-hello`; do not run `rpicam-*` commands while a capture is starting.
`cameras/control/capture_with_retry.sh` retries a capture up to twice,
3 s apart, when the cameras fail to start within 30 s and no stop was
requested; it logs the failed attempt's camera errors to
`data/cameras/ui-record.log` and removes that attempt's `.partial` folder. If
either camera fails during a recording, the other one stops at once instead
of recording mono. A capture without confirmed software sync or a plausible
UTC clock stays in a hidden `.partial` folder for diagnosis.

The extractor probes the videos' presentation timestamps, chooses a nearby
stereo exposure in each `FRAME_INTERVAL_SECONDS` bucket (default 1 s) and
checks that the JPEGs match those timestamps (rotated by `IMAGE_ROTATION`,
default 180°). `frames.csv` maps every JPEG to its source PTS and capture UTC
time; `pairs.csv` adds left/right capture times, stereo skew, pair midpoint
and the surrounding `imu.csv` rows; `sync_report.json` counts unpaired images
and pairs outside the timing limits. Large skew or missing IMU brackets are
flagged, never corrected. The IMU `utc_ns` is the midpoint of the host read
window, not a sensor-sample timestamp. A session gets `.extraction_complete`
only after image counts and timestamps agree; deterministic timing failures
get `.extraction_failed` and keep their videos and logs.

### Ambient light (BH1750)

The BH1750 has its own I²C bus 3 (`LIGHT_I2C_BUS=3`,
`PACE_LIGHT_I2C_DEVICE=/dev/i2c-3`), address `0x23` (`0x5c` if the address
pin is high). It records at 5 Hz (`LIGHT_INTERVAL_SECONDS=0.2`) in continuous
high-resolution mode. `light.csv` has lux with UTC and monotonic read-window
midpoints; these are not exact integration times. The extractor adds
`light_sample_index`, `light_lux`, `light_gap_ns` and `light_status` to
`pairs.csv`; a reading more than 250 ms from the pair midpoint is marked
missing. A missing BH1750 does not stop camera capture. Test it without the
cameras:

```bash
i2cdetect -y 3 0x23 0x23
light_test_id="$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "data/cameras/light-test/$light_test_id"
sudo docker compose run --rm --no-deps --entrypoint python3 capture \
  /app/capture/bin/light_logger.py \
  --output "/data/light-test/$light_test_id/light.csv" \
  --bus 3 --address 0x23 --interval 0.2 --duration 5
head "data/cameras/light-test/$light_test_id/light.csv"
```

### Thermal camera (Thermal Master P2 Pro)

The P2 Pro (`0bda:5830`) is used through the stable
`/dev/v4l/by-id/...video-index0` node (index1 is a metadata node). Its
256×384 YUYV stream is recorded at 25 Hz to a lossless temporary file while
stereo capture runs. For each stereo pair the extractor saves the nearest
frame's 256×192 apparent-temperature grid as little-endian `uint16` raw
counts, a grayscale PNG and a color PNG, all rotated to match the stereo
images. The color PNG maps a fixed range (`THERMAL_COLOR_MIN_C` to
`THERMAL_COLOR_MAX_C`, default 0–60 °C) to a black-purple-red-orange-yellow
palette; values outside are clamped, and the range is written to
`thermal.json`. For the raw grid, `°C = count / 64 - 273.15`; these are
camera-provided apparent temperatures, not independently calibrated surface
temperatures. `thermal.csv` maps each pair to its files, UTC time, skew and
status: over 50 ms is flagged, over 250 ms, a bad frame or a disconnected
camera is marked missing. The thermal camera is optional: without it (or with
`THERMAL_ENABLED=false`) the Controller shows it as **Optional** and recording
still starts.

### Focus

```bash
rpicam-hello --list-cameras
mkdir -p data/cameras/focus && set -e
rpicam-still --camera 0 --rotation 180 --nopreview --timeout 2000 --width 1920 --height 1080 --output data/cameras/focus/left.jpg
rpicam-still --camera 1 --rotation 180 --nopreview --timeout 2000 --width 1920 --height 1080 --output data/cameras/focus/right.jpg
```

Loosen the M12 locking ring, turn the lens in small steps while checking
details at full size, then retighten it. Focus both cameras on a detailed
target at the expected recording distance.

### Queue

Capture and extractor exchange session IDs through Redis (`pace-redis`, keys
`halo:frames:*`); no image bytes go through Redis. The extractor finds every
session without `.extraction_complete` on disk and queues it again after a
restart. It has a one-core CPU limit so recording gets resources first.

```bash
docker exec ambit-pace-redis redis-cli LLEN halo:frames:pending
docker exec ambit-pace-redis redis-cli LLEN halo:frames:processing
```

## Handoff and cleanup

After extraction, a session is marked `.transfer_pending`. The uploader
copies its processed files (JPEGs, selected thermal frames, CSV and JSON
manifests; no videos) into `data/staging/.<SESSION_ID>.handoff/`, writes
`SHA256SUMS`, checks every copied file against it, writes the
`.transfer_complete` receipt and renames the folder into
`data/incoming/<SESSION_ID>/`. A failed check leaves nothing in `incoming/`
and the session retries. The handoff is refused when less than 2 GiB would
stay free. Progress is in `data/metrics/<SESSION_ID>.json` and on the
Controller as **Session handoff**.

Every 60 s the `dashboard` service verifies committed sessions in
`incoming/` (`dashboard/verify.py`) and asks the controller to clean up. The
controller compares the verified manifest with its own processed copy and
checks local checksums before it removes `video/left.mkv`, `video/right.mkv`
and `frames/` from `data/cameras/sessions/<SESSION_ID>/`; metadata and
receipts stay. Sessions recorded with **Keep raw videos** are never handed off
or cleaned up.

On **Data & Export**, the trash button deletes a session permanently: its
folder in `data/cameras/sessions/` and the handed-off copy in
`data/incoming/` with its `metrics/` file. Sessions that are still
recording, extracting or being handed off are refused.

## Time

The camera preflight requires a synchronized system clock
(`timedatectl show -p NTPSynchronized`). Without an uplink, the admin phone's
GPS time sets the clock when phone clock sync is enabled
(`PACE_PHONE_CLOCK_SYNC`, see `config/pace.env.example`).

## Tests

```bash
python3 -m unittest discover -s tests -v                     # from AMBIT/
docker compose exec -T pace-web python manage.py test data_cube
curl --cacert config/certs/server.crt https://10.42.10.1/healthz   # {"status":"ok","node":"ambit"}
```

Without the Pi, the [local test environment](../dev/README.md) runs the web
app, the dashboard service and simulated sensors and cameras on a laptop.
