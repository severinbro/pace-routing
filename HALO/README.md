# HALO — Head-mounted Ambiance and Localization Optics

HALO runs an on-demand `capture` service, a background `extractor`,
a background `uploader`, and an idle-time `telemetry` service. Camera 0 is left and camera 1 is right. The SENSE Pi runs
the HTTPS receiver and stores accepted sessions under `data/incoming/`.
On the AMBIT Controller (`/ambit/`), a recording with cameras normally extracts
stereo pairs and hands the finished session to SENSE, which deletes the raw
videos once the copy is verified. With the **Keep raw videos** switch, the
session keeps its raw stereo videos, extracted frames, IMU, light, and thermal
data in `HALO/data/` without handoff or cleanup, for 3D reconstruction
(COLMAP / SfM). The switch sets the HALO mode (`standard` or `sfm_local`) just
before the cameras start.

## AMBIT unit

AMBIT (*Ambient Measurement & Binocular Imaging Toolkit*) is the combined
platform: SENSE and HALO now run on one Raspberry Pi 5, the SENSE Pi with its NVMe SSD.
This `HALO/` stack runs there next to the SENSE stack; the separate HALO Pi is
no longer used. The cameras, the BNO085 (bus 1) and the BH1750 (bus 3) are
connected to the SENSE Pi. The uploader hands finished sessions over locally
(`SENSE_HANDOFF=local`, see [Transfer to SENSE](#transfer-to-sense)), and
the SENSE dashboard reaches the controller through a local socket instead of
SSH. HALO has no Redis of its own: its frame-extraction queue
(`halo:frames:*`) is in SENSE's `pace-redis`, which `capture` and `extractor`
reach over SENSE's Compose network (`sense_sense-net`). Start the SENSE stack
before this one; the extractor reconnects every 5 seconds while Redis is down.

One-time setup on SENSE, from this `HALO/` directory (local files only;
none of them belongs in Git):

```bash
cp .env.example .env                       # check the group IDs
cp config/capture.env.example config/capture.env
# Only for SENSE_HANDOFF=https:
install -m 600 ../SENSE/config/upload.token config/halo-upload.token
install -m 644 ../SENSE/config/certs/server.crt config/sense-server.crt
sudo install -m 644 config/99-halo-redis.conf /etc/sysctl.d/
sudo sysctl -p /etc/sysctl.d/99-halo-redis.conf
docker compose build extractor             # halo-camera-capture:local
sudo docker compose up -d --no-build --pull never --remove-orphans extractor uploader telemetry
```

`--remove-orphans` also removes the former `halo-redis-1` container. Its
old queue under `data/redis/` is no longer read; the extractor finds every
session without `.extraction_complete` on disk and queues it again.

For the dashboard, install the controller socket. systemd listens on
`/run/halo-control/control.sock` and starts `control/socket_command.py` as
`<sense-user>` for each connection; it checks the command with
`forced_command.sh` exactly as for SSH:

```bash
repo="$(cd .. && pwd)"
for unit in halo-control.socket halo-control@.service; do
  sed -e "s|@REPO@|$repo|g" -e "s|@USER@|$USER|g" "config/$unit" \
    | sudo tee "/etc/systemd/system/$unit" >/dev/null
done
sudo systemctl daemon-reload
sudo systemctl enable --now halo-control.socket
```

Leave `HALO_SSH_TARGET` empty in `../SENSE/.env` and recreate the `dashboard`
service; it mounts `/run/halo-control`. The controller still uses
passwordless `sudo` for `systemd-run`, `systemctl` and Docker. No SSH key
or `known_hosts` entry is needed. Your own SSH access to the Pi is not
affected. The HALO time-sync dispatcher (`90-halo-timesync`) is not needed:
the merged unit uses SENSE's own clock.

## Setup and timed recording

Sign in to the HALO Pi as `<halo-user>` and run these commands from
`/path/to/pace-routing/HALO/`. On PACE Wi-Fi, HALO's SSH address
is `<halo-user>@10.42.10.2`.

```bash
sudo install -m 644 config/99-halo-redis.conf /etc/sysctl.d/99-halo-redis.conf
sudo sysctl -p /etc/sysctl.d/99-halo-redis.conf
sudo install -m 755 config/90-halo-timesync /etc/NetworkManager/dispatcher.d/
sudo docker compose up -d --no-build extractor uploader
bash ./record.sh 120
sudo docker compose logs -f extractor
```

HALO reaches the Internet through SENSE: the PACE hotspot runs in
NetworkManager "shared" mode (NAT), and HALO's static `PACE` profile uses
SENSE's DNS forwarder (`nmcli con mod PACE ipv4.dns 10.42.10.1`). This only
works while SENSE itself has an uplink. HALO then pulls the public repository
directly (`git pull --ff-only origin <branch>`); without an uplink, sync it
with a `git bundle` from the laptop. `--no-build` uses its
installed `halo-camera-capture:local` image; rebuild only on purpose. Capture code, configuration and recordings are now under
this `HALO/` directory. SENSE's mirrored source is in the sibling `SENSE/`
directory, without SENSE's live database, keys or received image data.

`record.sh 120` records for 120 seconds. You can pass any duration of at least
1 second, such as `bash ./record.sh 15.5`. The script starts the
extractor and the uploader before starting one capture. A lock prevents
overlapping timed recordings. Capture returns after saving the videos and IMU
log. Frame extraction runs in the background and writes `.extraction_complete`
when it finishes. The extractor scans for missing or interrupted jobs and
retries them. The queue is in SENSE's Redis (`pace-redis`, append-only
persistence under `SENSE/data/pace-redis/`).

Docker is enabled at boot on this Pi. `pace-redis` and the extractor use
`restart: unless-stopped`, so once started they come back after a reboot.
Capture has no automatic restart and is excluded from a plain
`sudo docker compose up -d`; it runs only when explicitly requested.
If the extractor is manually stopped, `bash ./record.sh DURATION_SECONDS`
starts it again.

The host's Redis memory-overcommit setting is installed from
`config/99-halo-redis.conf` into `/etc/sysctl.d/` during setup. Check it with
`sysctl vm.overcommit_memory`; it should report `1` after a reboot too.

All recordings and images are saved under `data/sessions/<session-id>/`:

```text
data/
├── focus/
│   ├── left.jpg
│   └── right.jpg
├── redis/                # local queue persistence
└── sessions/
    └── <session-id>/
        ├── video/left.mkv, right.mkv
        ├── frames/left/frame_000000.jpg, ...
        ├── frames/right/frame_000000.jpg, ...
        ├── frames/thermal/frame_000000.raw, frame_000000.png, frame_000000_color.png, ...
        ├── logs/
        ├── imu.csv
        ├── light.csv (when BH1750 readings are available)
        ├── capture.json
        ├── frames.csv
        ├── pairs.csv
        ├── sync_report.json
        ├── thermal.csv, thermal.json
        └── SHA256SUMS
```

`data/` is local runtime data and is ignored by Git and Docker builds. Capture
settings are in `config/capture.env`; `DATA_ROOT` is the container path and
normally should not be changed. `CLIP_DURATION_SECONDS` is the fallback for a
direct `sudo docker compose run --rm capture once`; `record.sh` supplies its own
duration. Extracted JPEGs rotate 180° by default (`IMAGE_ROTATION=180`).
The current `FRAME_INTERVAL_SECONDS=1` setting extracts roughly one stereo
pair per second, not every encoded video frame. HALO keeps source videos locally until SENSE verifies the transferred processed copy and requests cleanup.

New recordings use Raspberry Pi software camera sync: camera 1/right starts as
the client, then camera 0/left starts as the server. `capture.json` schema v2
contains the encoder's first-frame UTC time for each camera.
The first capture after a cold boot used to fail on one or both CSI ports
(`Failed to start media pipeline: -32`, rpicam `failed to start camera`,
`Failed to start streaming: Broken pipe`). Every libcamera camera manager
resets the media links of all cameras, so a camera fails if another process
opens libcamera between its configure and stream start. Two processes did
that: the readiness check (`rpicam-hello --list-cameras` on every status poll
and right after **Start**), and the left sync-server `rpicam-vid`, which was
started a fixed 0.5 s after the right client although the client needed
longer on the slow first start after a boot. Readiness now counts the image
sensors from sysfs (`/sys/class/video4linux/v4l-subdev*/name`), and
`capture_stereo.sh` starts the server only after the client logged
`Camera started!` (`CLIENT_START_TIMEOUT_SECONDS`, default 15). Do not run
`rpicam-*` commands on HALO while a capture is starting.
`control/capture_with_retry.sh` stays as a safety net: it retries a capture up to twice,
3 s apart, when the cameras fail to start within 30 s and no stop was
requested. It writes the failed attempt's camera errors to
`data/ui-record.log` (or the terminal for `record.sh`) and removes that
attempt's `.partial` folder. If either camera fails during a recording,
`capture_stereo.sh` stops the other one at once instead of recording mono. A capture that
does not confirm software sync or a plausible UTC clock remains in a hidden
`.partial` session folder for diagnosis; it is not queued as synchronized.

The extractor probes source-video presentation timestamps, chooses a nearby
stereo exposure in each roughly one-second time bucket, and validates that
the resulting JPEGs match those timestamps. `frames.csv` maps **every** JPEG
to its source PTS and capture UTC nanoseconds, including any unpaired image.
`pairs.csv` keeps its original first four columns, then records left/right
capture times, absolute stereo skew, pair midpoint, and zero-based indices
of the surrounding `imu.csv` rows. `sync_report.json` counts unpaired images
and pairs outside the timing-quality limits. Large skew or absent/slow IMU
brackets are flagged, never silently corrected; the images remain available.
The IMU `utc_ns` is the midpoint of the host read window, not a guaranteed
sensor-sample timestamp. Raw acceleration, gyro, and quaternion values remain
in `imu.csv` along with read-window start, end, and duration.

## Test a capture from the PACE GUI

On PACE Wi-Fi, sign in with a staff account and open the
[AMBIT Controller](https://10.42.10.1/ambit/). Wait for the camera
readiness checks to pass (thermal is optional; see below). Leave **Include
cameras** on, select **Start recording**, then **Stop and finalize** after a
short capture. The recording also logs the environmental sensors. Look for
the new session under **Camera sessions and synchronization**.

The GUI starts the uploader with each recording. For a test that only writes
data to HALO, pause the SENSE receiver before recording. Run
`docker compose stop receiver` from the [SENSE Compose directory](../SENSE/README.md).
This pauses all incoming transfers. The GUI still needs the SENSE dashboard
and working HALO connectivity. To keep the test session local after the
receiver resumes, stop the HALO uploader after finalizing and remove the test
session's `.transfer_pending` marker as described below. Run
`docker compose start receiver` on SENSE to resume receiving uploads.

## Test a capture without SENSE

HALO can record and extract frames while SENSE is offline. Use the locally
installed capture image. On HALO, check `date -u` against the current UTC time
before recording. The local capture validates the camera timestamps against a
plausible clock, and a failed validation leaves a hidden `.partial` session.

```bash
cd /path/to/pace-routing/HALO &&
mkdir -p data &&
sudo docker compose stop uploader &&
sudo docker compose up -d --no-build redis extractor &&
flock -n data/.record.lock sudo docker compose run --rm --no-deps capture once 15
```

In the new `data/sessions/<SESSION_ID>/` directory, check `video/left.mkv`,
`video/right.mkv`, and `imu.csv`. The `.extraction_complete` marker confirms
that extraction finished. Check progress with
`sudo docker compose logs --tail 40 extractor`.

The uploader will send queued sessions when it runs again. To keep this test
session local, wait for its `.transfer_pending` marker and remove only that
marker while the uploader is stopped. Replace `SESSION_ID` with the directory
name printed by the capture command.

```bash
rm -- data/sessions/SESSION_ID/.transfer_pending
```

## Ambient light sensor

On the AMBIT unit the BH1750 has its own I²C bus 3 (Pi pins 15/16,
`LIGHT_I2C_BUS=3`, `PACE_LIGHT_I2C_DEVICE=/dev/i2c-3`); see the wiring in
[SENSE/README.md](../SENSE/README.md#environmental-sensors). HALO
uses `LIGHT_ADDRESS=0x23` by default; set it to `0x5c` if the module's address
pin is high. Verify the breakout's pin labels before connecting it to the
Pi's 3.3 V I²C bus. `LIGHT_ENABLED=true` records during each timed session at
`LIGHT_INTERVAL_SECONDS=0.2` (5 Hz) in continuous high-resolution mode.

`light.csv` contains lux and both UTC and monotonic host-read midpoint times,
plus read-window start/end UTC and duration. These are **not** exact sensor
integration timestamps. The extractor adds `light_sample_index`, `light_lux`,
`light_gap_ns`, and `light_status` to `pairs.csv`. A nearest reading more than
250 ms from the stereo-pair midpoint is marked missing rather than assigned.
`capture.json` records BH1750 mode, address, interval, and capture status;
`sync_report.json` counts light samples and pair gaps. A missing or disconnected
BH1750 does not stop camera capture. Existing sessions remain unchanged. When
present, `light.csv` is checksummed and included in the SENSE upload archive.

To test the light sensor without CSI cameras, run from the HALO project folder:

```bash
i2cdetect -y 3 0x23 0x23
light_test_id="$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "data/light-test/$light_test_id"
sudo docker compose run --rm --no-deps --entrypoint python3 capture \
  /app/capture/bin/light_logger.py \
  --output "/data/light-test/$light_test_id/light.csv" \
  --bus 3 --address 0x23 --interval 0.2 --duration 5
head "data/light-test/$light_test_id/light.csv"
```

If the address jumper is high, scan `0x5c` and use `--address 0x5c` instead.

A session gets `.extraction_complete` only after image counts and timestamp
mappings agree. Deterministic timing failures get `.extraction_failed` and are
not retried forever; their source videos and diagnostic logs remain in place.
Prior session files are not migrated or rewritten. For any model-building
workflow, inspect `sync_report.json` and `pairs.csv` timing flags first.

## Thermal camera

New sessions also use the Thermal Master P2 Pro (`0bda:5830`) connected to
HALO over USB. `config/capture.env` enables it and selects the stable
`/dev/v4l/by-id/...video-index0` capture node; index1 is a metadata node.
The capture container already has `/dev` mounted. It records the 256×384
YUYV stream at 25 Hz to a lossless temporary file while stereo capture runs.
The extractor chooses the frame nearest each stereo pair time, saves its
256×192 apparent-temperature grid as little-endian `uint16` raw counts, a
grayscale PNG, and an absolute-color PNG. All three are rotated 180° to match
the stereo images. The color PNG maps a fixed 0–60 °C range to a black-purple-
red-orange-yellow palette by default; values outside the range are clamped.
Change `THERMAL_COLOR_MIN_C` and `THERMAL_COLOR_MAX_C` in `config/capture.env`
to set a different fixed range before recording. The range and palette are
written to `thermal.json` so colors can be interpreted consistently across
sessions. Color is derived from the temperature grid, not per-image brightness.
For the raw grid, `°C = count / 64 - 273.15`; these are camera-provided apparent
temperatures, not independently calibrated surface temperatures.

`thermal.csv` maps each stereo pair to the raw, grayscale, and color files, UTC time, skew, and
quality status. The added columns at the end of `pairs.csv` repeat this
mapping. A difference over 50 ms is flagged; a gap over 250 ms, a bad frame,
or a disconnected camera is marked missing. Stereo and IMU data still finish
and transfer in those cases.
The thermal camera is therefore an optional readiness check: if it is
missing or `THERMAL_ENABLED=false`, the AMBIT Controller shows it as
**Optional** (amber) and **Start recording** stays available. `thermal.json` records the pixel format and any
source error. The temporary 25 Hz stream is removed once extraction succeeds;
it remains for diagnosis if its source could not be decoded.

## Focus the cameras

Stop continuous recording, list available camera indices, then capture a focus
image from each camera. Run this from the project folder:

```bash
sudo docker compose stop capture
rpicam-hello --list-cameras
mkdir -p data/focus
set -e
rpicam-still --camera 0 --rotation 180 --nopreview --timeout 2000 --width 1920 --height 1080 --output data/focus/left.jpg
test -s data/focus/left.jpg
rpicam-still --camera 1 --rotation 180 --nopreview --timeout 2000 --width 1920 --height 1080 --output data/focus/right.jpg
test -s data/focus/right.jpg
```

`set -e` stops at the first failed capture and displays its error. If the camera
list has different indices, use the listed values. For M12 lenses, loosen the
small locking ring, turn the lens barrel in small steps while checking details
at full size, then gently retighten it. Focus both on a detailed target at the
expected recording distance.

## Queue and storage

Capture and extractor communicate through SENSE's Redis (`pace-redis`) on
SENSE's Compose network, using the session ID; Redis does not carry image or
video bytes. HALO's keys all start with `halo:frames:`, so they cannot clash
with SENSE's keys. Both containers mount the same host `data/` directory,
which is where the session files are written and read.

Check queue depth with:

```bash
docker exec sense-pace-redis redis-cli LLEN halo:frames:pending
docker exec sense-pace-redis redis-cli LLEN halo:frames:processing
```

The extractor has a one-core CPU limit and lower process priority so recording
gets resources first. `MAX_LOCAL_SESSIONS` (default 10) applies to the optional
continuous `daemon` mode, not to timed `record.sh` calls. A queue protects
captured videos awaiting extraction; it cannot guarantee that a camera or
encoder never drops frames during recording, or store an unlimited backlog.
Timed recordings are not automatically deleted, so monitor available disk space.

The capture container needs camera, DMA, and I²C device access, so run it on
the camera Pi. Redis is reachable only on SENSE's Compose network; no host
port is published. When separating the external BH1750FVI onto software I²C bus 3 on
pins 14–17 (`dtoverlay=i2c-gpio,bus=3,i2c_gpio_sda=22,i2c_gpio_scl=23,i2c_gpio_delay_us=2`
in `/boot/firmware/config.txt`), set `LIGHT_I2C_BUS=3` in `config/capture.env`
and `PACE_LIGHT_I2C_DEVICE=/dev/i2c-3` in `.env` so the `telemetry` container
also mounts `/dev/i2c-3`.

## Delete a session

On **AMBIT › Data & Export** (`/ambit/data/`), the trash button permanently
deletes a session after a confirmation: the session folder on HALO (raw
videos, frames, manifests) and the transferred copy on SENSE
(`data/incoming/<session-id>/` and `data/metrics/<session-id>.json`).
HALO must be online, so a session is never removed from SENSE while a HALO copy could
still be listed or uploaded again. Sessions that are still recording,
extracting, or uploading are refused. The SSH forced command allows the
`delete <session-id>` verb for this; SENSE's `pace-web` mounts only
`data/incoming/` and `data/metrics/` writable for it.

## Transfer to SENSE

On the AMBIT unit, set `SENSE_HANDOFF=local` in
`config/capture.env`. The uploader then copies the same files the HTTPS
transport would send into SENSE's data directory (`SENSE_DATA_DIR`, default
`../SENSE/data`, mounted at `/sense-data`): first into
`staging/.<SESSION_ID>.handoff/`, then it writes `SHA256SUMS`, checks every
copied file against it, writes the `.transfer_complete` receipt and renames
the folder into `incoming/<SESSION_ID>/`. A failed check leaves nothing in
`incoming/`, and the session stays pending for a retry. No TAR, TLS or
upload token is involved, and each session is copied only once. The receipt's
`archive_sha256` is the SHA-256 of `SHA256SUMS`, so SENSE's verification and
HALO's cleanup work as with the HTTPS transport. Progress appears in
`metrics/<SESSION_ID>.json` and on the Controller as **Session handoff**. The
uploader refuses the handoff when SENSE would keep less than 2 GiB free.

With `SENSE_HANDOFF=https` (the default, for separate HALO and SENSE Pis),
the transport works as follows.

After extraction finishes, HALO marks the session `.transfer_pending`. The
uploader scans for those sessions and sends each once over HTTPS to the SENSE
Nginx proxy using `PUT /halo-upload/v1/sessions/<SESSION_ID>`. It authenticates
with the shared Bearer token and sends the protocol version, session ID, and
archive SHA256 headers expected by the receiver. SENSE validates the archive
and its `SHA256SUMS` before committing the session atomically to
`SENSE/data/incoming/<SESSION_ID>/`. A successful response creates a local
`.transfer_complete` receipt. Failed attempts stay pending and retry; they do
not remove the local session.

The transfer archive includes the extracted JPEGs, selected thermal frames,
thermal timing metadata, IMU data, timing manifests,
and completion markers. Raw video is left on HALO by default
(`UPLOAD_INCLUDE_VIDEO=false`); the archive gets a checksum manifest covering
exactly its transmitted files. The `config/capture.env` settings specify
`SENSE_UPLOAD_HOST`, `SENSE_TLS_NAME`, and `SENSE_HTTPS_PORT`. On the PACE
WLAN, use `SENSE_UPLOAD_HOST=10.42.10.1`,
`SENSE_TLS_NAME=pace-sense.local`, and `SENSE_HTTPS_PORT=443`. The TLS name
matches the copied SENSE certificate while the connection uses its WLAN IP.

The uploader mounts `config/halo-upload.token` and `config/sense-server.crt`
read-only; neither credential is copied into the image or project archive.
They are ignored by Git and Docker build context. To manually queue an older
completed session, run `bash ./upload.sh SESSION_ID`. New recordings are
queued automatically after successful extraction. Check transfer status with:

```bash
sudo docker compose logs -f uploader
test -f data/sessions/SESSION_ID/.transfer_complete
```

SENSE periodically rechecks committed sessions and requests cleanup through
its internal HALO control service. HALO compares the verified manifest with
the local processed copy and validates local checksums before removing
`video/left.mkv`, `video/right.mkv`, and `frames/` from
`data/sessions/<SESSION_ID>/`. The session metadata and verification receipts
remain. An unverified transfer does not trigger cleanup.

Redis is not published on any host port. With `SENSE_HANDOFF=https` the
upload is HTTPS to SENSE's own Nginx on `10.42.10.1:443`.

## Time synchronization over PACE

HALO has no direct internet time source. Its `systemd-timesyncd` client uses
SENSE at `10.42.10.1` over NTP (UDP 123). The persistent configuration is
`/etc/systemd/timesyncd.conf.d/pace.conf`:

```ini
[Time]
NTP=10.42.10.1
FallbackNTP=
```

`systemd-timesyncd` tries once at boot, before the PACE Wi-Fi is connected,
and then waits `PollIntervalMaxSec` (64 s) before retrying, so HALO's clock
stayed unsynced (and **Start recording** blocked) for about a minute after every
boot. A NetworkManager dispatcher hook restarts timesyncd as soon as Wi-Fi is
up; HALO then syncs about 10 s after boot:

```bash
sudo install -m 755 config/90-halo-timesync /etc/NetworkManager/dispatcher.d/
```

Check with `timedatectl show -p NTPSynchronized` and
`timedatectl timesync-status`. SENSE must be running and have a synchronized
clock for accurate HALO UTC timestamps.
