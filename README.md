# Personalized Assessment of Urban Comfort for Explainable Routing (PACE)

## AMBIT layout

**AMBIT** (*Ambient Measurement & Binocular Imaging Toolkit*) is the combined
sensor platform: SENSE (environmental sensors, web app, storage) and HALO
(stereo cameras, IMU, light, thermal) run on one Raspberry Pi 5 with an NVMe SSD, the former SENSE
Pi. The separate HALO Pi is no longer used. The shared Django login and PACE
interface stay at the repository root; the Pi runs both Compose stacks:

```text
pace-routing/
├── data_cube/ pace/ static/ templates/   # Shared Django app (logos in static/img/)
├── scripts/                            # Post-processing & enrichment scripts
├── SENSE/                              # HTTPS, receiver, dashboard, DB, Redis, NTP
│   ├── compose.yaml
│   ├── 3d_print_files/                 # SENSE enclosure CAD/STL files
│   ├── config/ dashboard/ receiver/ tests/
│   └── data/                           # Live SENSE data (web, DB, received sessions)
└── HALO/                               # Capture, extraction, upload, control
    ├── compose.yaml
    ├── 3d_print_files/                 # HALO V6 STL print files
    ├── capture/ control/ config/ tests/
    └── data/                           # Live camera sessions before handoff
```

Run `docker compose` from `SENSE/` for the web, sensor and database services
and from `HALO/` for the camera services (see
[HALO/README.md](HALO/README.md#ambit-unit)).

| Device | Linux account | Compose directories | PACE Wi-Fi address |
|---|---|---|---|
| AMBIT | `<sense-user>` | `/path/to/pace-routing/SENSE/`, `/path/to/pace-routing/HALO/` | `10.42.10.1` |

Runtime data, `.env` files, certificates, SSH keys and tokens stay on the Pi
and are excluded from Git. Sign in at `https://pace-routing.local/login/` (or `https://10.42.10.1/login/`) with a Django account (redirects
to the project Info page at `/about/`). Staff navigation provides one
**AMBIT** section: the Controller `/ambit/` (one recording for cameras and
sensors, or sensors only; Sensor control with one status tile per sensor;
an optional "Keep raw videos" switch for camera recordings; session handoff; camera sessions; saved sensor and survey
tables; CPU, RAM, storage, time sync and 5 V power at the top;
restart, refused while recording, and graceful poweroff), the Live Dashboard `/ambit/dashboard/` (environmental sensors,
GNSS, light, camera preview, BNO085 motion) and Data & Export `/ambit/data/`
(sensor, survey, weather and amenity exports, camera session exports and
per-session delete). It also provides
**Campaigns & Participants** (`/campaign/`, including SENSE host poweroff), and **Map** (`/map/`,
accessible to both staff and participants — showing campaign stops, status, and live position,
with admin route-stop placement, backed by a lightweight offline MBTiles SQLite archive at
`SENSE/data/maps/offline.mbtiles` served directly via `/tiles/{z}/{x}/{y}.png` — generate with
`python3 scripts/build_mbtiles.py`), along with a top-right light/dark theme toggle.
The former addresses (`/sense/`, `/dashboard/`, `/data-browser/` and the old
HALO pages `/halo/`, `/halo/dashboard/`, `/halo/data/`) redirect to the AMBIT
pages under `/ambit/`.

The architecture and installation notes below describe the original standalone
PACE deployment. See [SENSE](SENSE/README.md) and [HALO](HALO/README.md)
for the current two-Pi deployment.

> **Project Status: Under Construction**
> The PACE software ecosystem, including the containerized edge-processing environment and the GraphSAGE data fusion scripts, is currently undergoing final refinement. This repository is being prepared for upcoming empirical field trials.

---

## Project Overview

Visit our website to learn more about the project and participate in our pilot surveys:
**[pace-routing.com](https://www.pace-routing.com)**

---

## Current Status

* ✅ The source code for the localized Django web application and survey interface.
* ✅ The Raspberry Pi 5 edge-processing and sensor polling scripts (Docker/Gunicorn environment).
* ✅ Documentation and installation outline (this file).
* ❌ The Python-based GraphSAGE and GraphLIME data fusion pipeline for network spatial interpolation.

---

## System Architecture

The standalone stack has seven default services on a bridged network (`pace_net`):

| # | Container | Image | Role |
|---|-----------|-------|------|
| 1 | `pace_db` | `postgres:15-alpine` | Permanent PostgreSQL database |
| 2 | `pace_redis` | `redis:7-alpine` | Real-time message broker (sensor snapshots + DB queue) |
| 3 | `pace_tiles` | `overv/openstreetmap-tile-server` | Legacy OSM tile server (optional legacy-tiles profile) |
| 4 | `pace_web` | (built from `Dockerfile`) | Django app served by Gunicorn (4 workers × 2 threads) |
| 5 | `pace_worker` | (built from `Dockerfile`) | `sensor_manager.py` — polls I2C/USB sensors every second |
| 6 | `pace_pgadmin` | `dpage/pgadmin4` | Optional database management UI |
| 7 | `pace_db_writer` | (built from `Dockerfile`) | `manage.py save_sensor_data` — drains Redis queue into PostgreSQL |
| 8 | `pace_nginx` | `nginx:alpine` | TLS termination — the only public-facing HTTPS endpoint |

### Request & data flow

```
Smartphone (https://10.42.0.1:8000)
        │  TLS handshake (self-signed cert)
        ▼
NGINX (host:8000 → container:443)  ── terminates TLS, sets X-Forwarded-Proto
        │  plain HTTP
        ▼
Gunicorn (web:8000, 4 workers × 2 threads)  ── Django app
        │
        ├── PostgreSQL (db:5432)  ── surveys, users, persisted sensor rows
        └── Redis (redis:6379)    ── live sensor snapshot + write queue

sensor_manager.py (pace_worker)
        │  polls I2C bus 1 (SHT45, BME280, ENS160, PMSA003I, SAM-M10Q GNSS)
        │  polls the PMSA003I particulate sensor on bus 1 (3.3 V)
        │  samples USB microphone (noise dB)
        │  reads phone GNSS from Redis ('gnss_phone')
        ▼
Redis:  'sensor_measurements'  (overwritten every 1s — feeds the dashboard)
        'sensor_db_queue'      (pushed every 5s — drained by db_writer)
                ▼
save_sensor_data command (pace_db_writer)  →  PostgreSQL sensor tables
```

### Port mapping (host → container)

| Host port | Container port | Service | Purpose |
|-----------|----------------|---------|---------|
| `8000` | `443` | nginx | **HTTPS — main entry point for participants & admin** |
| `8081` | `80` | nginx | HTTP → 301 redirect to HTTPS |
| `8080` | `80` | tileserver | Optional legacy tile server |
| `5050` | `80` | pgadmin | Database management UI |
| `5432` | `5432` | db | PostgreSQL (only needed for local debugging) |

> **Why HTTPS on port 8000?** The browser Geolocation API (used to push the admin phone's GPS to the Pi) only works in a [secure context](https://developer.mozilla.org/en-US/docs/Web/Security/Secure_Contexts). NGINX terminates TLS with the self-signed certificate generated by `generate_cert.sh` and proxies plain HTTP to Gunicorn. Django trusts the `X-Forwarded-Proto: https` header (see `SECURE_PROXY_SSL_HEADER` in `pace/settings.py`) so secure cookies and CSRF work correctly. The HTTPS origin `https://10.42.0.1:8000` is also listed in `CSRF_TRUSTED_ORIGINS` — without this, logout and any POST form submissions would fail with a *"CSRF token failed — does not match any trusted origins"* error.

---

## Sensor hardware

The `sensor_worker` container polls the following sensors. The Pi 5's I2C bus 1 and the USB microphone are passed into the container via device mappings. The PMSA003I runs on 3.3 V in the Qwiic chain on bus 1; see [SENSE/README.md](SENSE/README.md#environmental-sensors) for the wiring.

| Sensor | Bus | Measures | Django model |
|--------|-----|----------|--------------|
| SHT45 | I2C bus 1 (`0x44`) | Temperature, humidity | `AtmosphericMeasurement` |
| PiicoDev BME280 | I2C bus 1 (`0x77`) | Pressure (temperature and humidity only while the SHT45 fails) | `AtmosphericMeasurement` |
| PiicoDev ENS160 | I2C bus 1 | AQI, TVOC, eCO2 | `AirQualityMeasurement` |
| PMSA003I | I2C bus 1 (3.3 V) | PM1.0, PM2.5, PM10 | `ParticulateMeasurement` |
| SAM-M10Q GNSS | I2C bus 1 | Latitude, longitude, altitude, satellites | `GNSSSensorMeasurement` |
| USB microphone | `/dev/snd` | Noise level (dB) | `NoiseMeasurement` |
| Admin smartphone | Browser API | Latitude, longitude, altitude, accuracy | `GNSSPhoneMeasurement` |

Two GNSS sources are merged into every sensor snapshot:
1. **Phone GNSS** — pushed by the admin smartphone's browser via the Geolocation API to `/api/update-gnss/`, stored in Redis under `gnss_phone`.
2. **Sensor GNSS** — read directly from the SAM-M10Q over I2C.

Only admin (`is_staff`) accounts may push GNSS fixes, so participant phones never interfere.

---

## Django application

### URL routes (`data_cube/urls.py`)

| Path | Access | Description |
|------|--------|-------------|
| `/about/`, `/login/`, `/sign-up/` | Public | Project info, Django login, and participant registration |
| `/` and `/survey/done/` | Signed in | Campaign survey and submission confirmation |
| `/map/`, `/api/map-data/`, `/tiles/<z>/<x>/<y>.png` | Signed in | Leaflet map, live campaign context, and offline MBTiles |
| `/admin-home/`, `/create-user/` | Staff | Compatibility redirect to `/about/` and participant account creation |
| `/campaign/` and `/campaign/{start,abort,unlock-stop,toggle-collect,status,stops}/` | Staff | Manage campaigns and route stops |
| `/ambit/`, `/ambit/dashboard/`, `/ambit/data/` | Staff | AMBIT Controller, Live Dashboard, and Data & Export |
| `/ambit/api/{system,sensors}/` | Staff | Pi state (CPU, RAM, storage, time sync, power) and the live sensor snapshot |
| `/ambit/api/recording/{start,stop}/` | Staff POST | Start cameras and sensor logging together (`cameras=0`: sensors only); stop both |
| `/ambit/api/{reboot,poweroff}/` | Staff POST | Restart (refused while recording) or power off the AMBIT unit |
| `/ambit/halo/api/{status,sessions,telemetry,preview,mode,recordings/start,recordings/stop,poweroff}/` | Staff | HALO status, live sensor telemetry, snapshot preview, mode switch, and recording control |
| `/ambit/halo/data/export-summary-csv/`, `/ambit/halo/data/<session_id>/export/{zip,<artifact>}/` | Staff | HALO session exports |
| `/ambit/halo/data/<session_id>/delete/` (POST) | Staff | Permanently delete a camera session and its handed-off copy |
| `/export-{csv,survey-json,weather-csv,amenities-csv}/` | Staff | Export sensor, survey, weather, and amenity data |
| `/api/update-gnss/`, `/api/toggle-collect-mode/` | Staff POST | Receive phone GNSS fixes and manage sensor collection |
| `/sense/`, `/dashboard/`, `/data-browser/`, `/halo/`, `/halo/dashboard/`, `/halo/data/` | Staff | Redirect to the AMBIT pages |
| `/logout/`, `/admin/` | Signed in / staff | Sign out via POST / built-in Django admin |

### Survey

The environmental survey (`EnvironmentSurvey` model) is served at the root URL `/`. It has 11 questions on a 7-point Likert scale, split into 3 phases:

- **Phase 1 — Environmental features (q1–q7):** Noise, Air Quality, Air Temperature, Aesthetics, Diversity, Urban Design, Accessibility.
- **Phase 2 — Personal perception (q8–q10):** Safety, Enjoyment, Stress.
- **Phase 3 — Overall comfort (q11):** A single comfort rating.

On submission, the current phone GNSS fix is read from Redis and saved as a `GNSSPhoneMeasurement`, which is linked to the survey via a `OneToOneField` (`gnss_snapshot`). This lets you later join each survey response to the exact sensor state at that moment.

### Sensor CSV export

`/export-csv/` joins all 7 sensor tables on their shared `id` primary key (they are written together per reading by `save_sensor_data.py`) and streams a `.csv` file. The sensor GNSS table (`GNSSSensorMeasurement`) is included as additional columns alongside the phone GNSS fields.

### Survey JSON export

`/export-survey-json/` streams all `EnvironmentSurvey` responses as a `.json` file. Each submitted survey is its own entry, containing the survey id, timestamp (ISO-8601, set at transmission time via `auto_now_add`), username, all 11 Likert responses (`q1`–`q11`), and the id of the linked GNSS phone snapshot.

---

## Local test environment

To work on the dashboard without the Pi, run the Docker test environment in
[dev/](dev/README.md): real Django, database, Redis and SENSE dashboard service,
with simulated sensors, Pi host tools and HALO controller.

```bash
docker compose -f dev/compose.yaml up -d --build   # then http://localhost:8000/login/
```

## How to run

### 1. Hardware & OS configuration

The Pi 5 needs I2C bus 1 enabled and the USB power limit unlocked (for the BrosTrend Wi-Fi adapter and USB microphone).

1. Open the boot configuration file:
```bash
sudo nano /boot/firmware/config.txt
```

2. Find the optional hardware interfaces section and enable I2C bus 1:
```ini
# Uncomment some or all of these to enable the optional hardware interfaces
dtparam=i2c_arm=on
```

3. Scroll to the very bottom and add the USB power override under the `[all]` tag:
```ini
[all]
usb_max_current_enable=1
```

4. Save, exit (`CTRL+O`, `Enter`, `CTRL+X`), and **reboot the Pi** entirely.

### 2. Wi-Fi hotspot & driver setup

The Pi broadcasts its own offline network so participants can connect in the field without internet.

1. Create the hotspot (a USB Wi-Fi dongle is recommended for range and stability):
```bash
sudo nmcli device wifi hotspot ifname wlan1 ssid "pace" password "<wifi-password>"
sudo nmcli connection modify Hotspot connection.autoconnect yes connection.autoconnect-retries 0
```

> **Note:** It is recommended to add a USB-WiFi dongle (e.g. [BrosTrend AX900 Mini](https://www.brostrend.com/products/ax7l)) to emphasize the WiFi signal for more reach and stability. The hotspot's gateway IP is `10.42.0.1` — this is the address participants enter in their browser.

2. **Install Docker:** Make sure [Docker](https://docs.docker.com/engine/install/) and the `docker compose` plugin are installed.

### 3. Download the project & map tiles

1. Clone this repository to your Raspberry Pi:
```bash
git clone https://github.com/sebroccoli/pace-routing.git
cd pace-routing
```

2. Prepare the offline archive from the repository root while internet access is available:

```bash
mkdir -p data/maps
python3 scripts/build_mbtiles.py --output data/maps/offline.next.mbtiles
mv data/maps/offline.next.mbtiles data/maps/offline.mbtiles
```

The web container mounts `data/maps/` read-only and serves the archive at
`/tiles/`. Build replacements under a new filename in the same directory.
Finish the build and close SQLite, with no pending WAL, before renaming the
replacement over the live file. For SENSE, use `SENSE/data/maps/` or the
`maps/` directory inside the configured `PACE_DATA_DIR`.

### 4. Generate the TLS certificate

The browser's Geolocation API requires HTTPS. A self-signed certificate is generated for the Pi's hotspot IP:

```bash
bash generate_cert.sh
```

This creates `nginx/certs/pace.crt` and `nginx/certs/pace.key`, valid for 10 years and covering the IP `10.42.0.1`.

> **Note:** On first visit, the phone's browser will show a "Your connection is not private" warning. Tap **Advanced → Proceed to 10.42.0.1 (unsafe)**. This is normal for self-signed certs on a private network — you only need to do this once per browser.

### 5. Launch the system

Create a persistent Django key in the root `.env` before the first start.
Keep this file private and reuse the same key across restarts.

```bash
umask 077
# For an existing .env, add PACE_DJANGO_SECRET_KEY there only if it is missing.
printf 'PACE_DJANGO_SECRET_KEY=%s\n' "$(openssl rand -hex 50)" >> .env
```

Build and start the containers. The `privileged: true` flag and device mappings in `docker-compose.yml` automatically pass the I2C buses and USB microphone into the `sensor_worker` container.

```bash
docker compose up --build -d
```

The `web` container waits for PostgreSQL to be ready, runs migrations automatically, then collects static files, and starts Gunicorn. Follow the logs to confirm everything came up cleanly:

```bash
docker compose logs -f web sensor_worker db_writer
```

### 6. Create an admin account

The `web` container runs migrations but does **not** create a user. You need one admin (`is_staff`) account to access the dashboard, edit route stops, and use the data browser, and to act as the GNSS source:

```bash
docker compose exec web python manage.py createsuperuser
```

Participants can either self-register via `/sign-up/` or be created by the admin via `/create-user/`. Participant accounts are non-admin (`is_staff=False`) and can open the survey and map.

### 7. Access the platform

On any smartphone connected to the Pi's `pace` Wi-Fi, open:

**`https://10.42.0.1:8000`**

Sign-in opens the project info page at `/about/`. Participants can open the survey and map. Staff also have access to route editing, dashboards, and exports.

Other endpoints (only reachable from the hotspot network):

| URL | Purpose |
|-----|---------|
| `http://10.42.0.1:8080` | Optional legacy tile server |
| `http://10.42.0.1:5050` | pgAdmin (credentials configured in `docker-compose.yml`) |
| `http://10.42.0.1:8081` | HTTP redirect to HTTPS |

### 8. GNSS & system time

When an admin signs in on their smartphone, the browser continuously pushes the phone's GPS coordinates to the Pi via the Geolocation API (`/api/update-gnss/`). These coordinates are used for:

- Live position on the map
- GNSS snapshots attached to survey responses
- Synchronizing the Pi's system clock (the admin phone's GPS time is authoritative — the Pi has no RTC and no internet for NTP)

Only the admin phone provides GNSS data — participant phones do not interfere.

---

## Data model

All sensor and survey data lives in PostgreSQL. Tables are written together per reading (sharing an `id`), which makes the CSV export a simple join.

| Model | Source | Key fields |
|-------|--------|------------|
| `GNSSPhoneMeasurement` | Admin smartphone browser | lat, lon, alt, satellites, accuracy |
| `GNSSSensorMeasurement` | SAM-M10Q over I2C | lat, lon, alt, satellites |
| `AtmosphericMeasurement` | SHT45 (T/RH), BME280 (pressure) | temperature, humidity, temp_humidity_sensor, pressure |
| `AccelerometerMeasurement` | LIS3DH (removed; earlier campaigns only) | accX/Y/Z, angleX/Y/Z |
| `AirQualityMeasurement` | ENS160 | aqi, tvoc, eco2 |
| `ParticulateMeasurement` | PMSA003I | pm1, pm25, pm10 |
| `NoiseMeasurement` | USB microphone | noise_db |
| `EnvironmentSurvey` | Participant input | q1–q11 (7-point Likert), `user`, `gnss_snapshot` |

---

## Stopping & maintenance

```bash
# Stop all containers (data persists in volumes)
docker compose down

# Stop and delete data volumes (PostgreSQL, tile server cache, pgAdmin)
docker compose down -v

# Rebuild after changing requirements.txt or Dockerfile
docker compose up --build -d

# View live logs
docker compose logs -f

# Tail a single service
docker compose logs -f sensor_worker
```

---

## License

See [LICENSE](LICENSE).
## SENSE and HALO in one PACE interface

The SENSE deployment runs this Django app as `pace-web` behind its local HTTPS
Nginx endpoint. The existing `/login/` view remains the only browser login.
After signing in, staff open **AMBIT** from the navigation. Its pages use
Django sessions and CSRF and proxy fixed camera status, session, start, and
stop operations to SENSE's internal control service. Normal participant
accounts cannot open these controls.

`Dockerfile.sense` builds the web app for the SENSE Compose stack. Configure
`PACE_DB_*`, `PACE_DJANGO_SECRET_KEY`, `PACE_DEBUG=false`,
`PACE_ALLOWED_HOSTS`, `PACE_SECURE_COOKIES=true`, `HALO_DASHBOARD_URL`, and
`HALO_INTERNAL_TOKEN_FILE` there. The token file must be mounted read-only in
the web container and kept outside Git. Both deployments use the same pinned
web dependencies in `requirements-web.txt`. Standalone sensor dependencies
are listed in `requirements.txt`.

The AMBIT pages remain available without the sensor worker. Sensor
logging requires both the sensor worker and database writer; without them,
staff can still view and export saved readings and surveys. Camera recording
is gated by its camera, IMU, light, time synchronization, and storage
preflight. A combined recording starts the cameras first and switches on
sensor logging only if they started.

Run the integration tests with:

```bash
python manage.py test data_cube.tests
```
