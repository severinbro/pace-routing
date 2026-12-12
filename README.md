# Personalized Assessment of Urban Comfort for Explainable Routing (PACE)

This repository holds the PACE web app and **AMBIT** (*Ambient Measurement &
Binocular Imaging Toolkit*), the sensor platform it runs on: one Raspberry
Pi 5 with an NVMe SSD carrying the environmental sensors, the stereo cameras
with IMU, light and thermal sensors, and the web app. AMBIT replaces the
former two-Pi setup of SENSE (sensors, web) and HALO (cameras).

```text
pace-routing/
├── pace/ data_cube/ templates/ static/   # Django web app (login, survey, map, AMBIT pages)
├── manage.py, requirements-web.txt
├── scripts/                              # Offline map, weather and amenity enrichment
├── AMBIT/                                # The unit: Compose project, sensors, cameras, config, hardware
│   └── README.md                         # Setup, operation, sensors, cameras, handoff, tests
└── dev/                                  # Local test environment with simulated hardware
```

Set up and run the unit as described in [AMBIT/README.md](AMBIT/README.md);
all services run in one Docker Compose project from `AMBIT/`. Sign in at
`https://10.42.10.1/login/` (or `https://pace-routing.local/login/`) on PACE
Wi-Fi. Participants open the survey and the map; staff also get
**Campaigns & Participants** (`/campaign/`), route-stop editing on the map,
and the **AMBIT** section: the Controller `/ambit/`, the Live Dashboard
`/ambit/dashboard/` and Data & Export `/ambit/data/`. The former addresses
(`/sense/`, `/dashboard/`, `/data-browser/`, `/halo/`, `/halo/dashboard/`,
`/halo/data/`) redirect there. The map uses an offline MBTiles archive at
`AMBIT/data/maps/offline.mbtiles`, served at `/tiles/{z}/{x}/{y}.png`
(build it with `python3 scripts/build_mbtiles.py`).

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
| `/ambit/api/recording/{start,stop}/` | Staff POST | Start cameras and sensor logging together (`cameras=0`: sensors only; `keep_raw=1`: keep raw videos); stop both |
| `/ambit/api/{reboot,poweroff}/` | Staff POST | Restart (refused while recording) or power off the AMBIT unit |
| `/ambit/halo/api/{status,sessions,telemetry,preview,recordings/start,recordings/stop,poweroff}/` | Staff | Camera status, live IMU and light telemetry, snapshot preview, and camera recording control |
| `/ambit/halo/data/export-summary-csv/`, `/ambit/halo/data/<session_id>/export/{zip,<artifact>}/` | Staff | Camera session exports |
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

### GNSS and time

When an admin signs in on their smartphone, the browser continuously pushes the phone's GPS coordinates to the Pi via the Geolocation API (`/api/update-gnss/`). These coordinates are used for:

- Live position on the map
- GNSS snapshots attached to survey responses
- Setting the Pi's system clock when it has no other time source (`PACE_PHONE_CLOCK_SYNC`, default on)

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

## Local test environment

To work on the dashboard without the Pi, run the Docker test environment in
[dev/](dev/README.md): real Django, database, Redis and AMBIT dashboard service,
with simulated sensors, Pi host tools and camera controller.

```bash
docker compose -f dev/compose.yaml up -d --build   # then http://localhost:8000/login/
```

## License

See [LICENSE](LICENSE).
