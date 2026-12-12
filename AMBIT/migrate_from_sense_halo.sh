#!/usr/bin/env bash
# One-time move of a Pi from the former SENSE/ + HALO/ layout to AMBIT/.
#
# Run once on the AMBIT Pi after `git pull`, as the Pi user (passwordless sudo):
#   bash AMBIT/migrate_from_sense_halo.sh
#
# It stops the old Compose projects "sense" and "halo" (containers only;
# images stay), moves SENSE/data to AMBIT/data and HALO/data to
# AMBIT/data/cameras, copies the local secrets and settings into AMBIT/,
# installs the camera control socket, builds the web, dashboard and sensor
# images and starts the Compose project "ambit". It deletes nothing: the old
# SENSE/ and HALO/ folders keep their remaining local files (.env, keys,
# tokens) until you remove them yourself after checking AMBIT.
set -Eeuo pipefail

repo="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
ambit="$repo/AMBIT"
sense="$repo/SENSE"
halo="$repo/HALO"
cd -- "$repo"

say() { printf '\n== %s\n' "$*"; }
fail() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

env_value() {  # env_value FILE KEY -> value of the last KEY=... line, or nothing
  [[ -f "$1" ]] || return 0
  sed -n "s/^$2=//p" "$1" | tail -n 1
}

say "Checks"
[[ -f "$ambit/compose.yaml" ]] || fail "AMBIT/compose.yaml missing: pull the AMBIT commit first."
if systemctl is-active --quiet halo-ui-record 2>/dev/null; then
  fail "A camera recording is running. Stop it on the Controller first."
fi
for envfile in "$sense/.env" "$halo/.env"; do
  dir="$(env_value "$envfile" PACE_DATA_DIR)"
  if [[ -n "$dir" && "$dir" != "./data" ]]; then
    fail "$envfile sets PACE_DATA_DIR=$dir. Move that data by hand; this script expects ./data."
  fi
done
if [[ -e "$ambit/data" ]] && [[ -n "$(ls -A "$ambit/data" 2>/dev/null)" ]]; then
  if [[ -d "$sense/data" || -d "$halo/data" ]]; then
    fail "AMBIT/data already has content and SENSE/data or HALO/data still exist; resolve by hand."
  fi
fi

say "Stop the old Compose projects (containers only)"
for project in sense halo; do
  ids="$(sudo docker ps -aq --filter "label=com.docker.compose.project=$project")"
  if [[ -n "$ids" ]]; then
    # shellcheck disable=SC2086
    sudo docker stop -t 30 $ids >/dev/null
    # shellcheck disable=SC2086
    sudo docker rm $ids >/dev/null
    echo "stopped and removed the $project containers"
  fi
done

say "Move the runtime data"
if [[ -d "$sense/data" ]]; then
  sudo mv -- "$sense/data" "$ambit/data"
  echo "SENSE/data -> AMBIT/data"
fi
mkdir -p -- "$ambit/data"
if [[ -d "$halo/data" ]]; then
  [[ ! -e "$ambit/data/cameras" ]] || fail "AMBIT/data/cameras exists already; HALO/data left in place."
  sudo mv -- "$halo/data" "$ambit/data/cameras"
  echo "HALO/data -> AMBIT/data/cameras"
fi
mkdir -p -- "$ambit/data/cameras" "$ambit/data/incoming" "$ambit/data/metrics" "$ambit/data/staging"

say "Copy local settings and secrets (existing AMBIT files are kept)"
copy() {  # copy SOURCE TARGET
  if [[ -e "$1" && ! -e "$2" ]]; then
    sudo cp -a -- "$1" "$2"
    echo "${1#"$repo/"} -> ${2#"$repo/"}"
  fi
}
copy "$sense/config/pace.env" "$ambit/config/pace.env"
copy "$sense/config/certs" "$ambit/config/certs"
copy "$sense/config/dashboard-internal.token" "$ambit/config/dashboard-internal.token"
copy "$halo/config/capture.env" "$ambit/config/capture.env"
for needed in config/pace.env config/certs/server.crt config/dashboard-internal.token config/capture.env; do
  [[ -e "$ambit/$needed" ]] || fail "AMBIT/$needed is missing; create it (see AMBIT/README.md, Setup)."
done

if [[ ! -e "$ambit/.env" ]]; then
  {
    echo "# Written by migrate_from_sense_halo.sh from SENSE/.env and HALO/.env."
    for pair in HTTPS_PORT:SENSE_HTTPS_PORT HTTP_PORT:SENSE_HTTP_PORT; do
      value="$(env_value "$sense/.env" "${pair#*:}")"
      [[ -z "$value" ]] || echo "${pair%%:*}=$value"
    done
    for key in PACE_UID PACE_GID PACE_I2C_GID PACE_AUDIO_GID SENSE_MIC_DEVICE; do
      value="$(env_value "$sense/.env" "$key")"
      [[ -z "$value" ]] || echo "$key=$value"
    done
    for key in PACE_VIDEO_GID PACE_RENDER_GID PACE_LIGHT_I2C_DEVICE; do
      value="$(env_value "$halo/.env" "$key")"
      [[ -z "$value" ]] || echo "$key=$value"
    done
    echo "PACE_DATA_DIR=./data"
  } > "$ambit/.env"
  echo "wrote AMBIT/.env:"
  sed 's/^/  /' "$ambit/.env"
fi

say "Camera image and control socket"
if ! sudo docker image inspect ambit-cameras:local >/dev/null 2>&1; then
  sudo docker image inspect halo-camera-capture:local >/dev/null 2>&1 \
    || fail "Camera image halo-camera-capture:local not found; build it on purpose (docker compose build extractor)."
  sudo docker tag halo-camera-capture:local ambit-cameras:local
  echo "tagged halo-camera-capture:local as ambit-cameras:local (no rebuild)"
fi
for unit in ambit-control.socket ambit-control@.service; do
  sed -e "s|@REPO@|$repo|g" -e "s|@USER@|$USER|g" "$ambit/config/$unit" \
    | sudo tee "/etc/systemd/system/$unit" >/dev/null
done
if systemctl list-unit-files halo-control.socket >/dev/null 2>&1 \
    && systemctl list-unit-files halo-control.socket | grep -q halo-control; then
  sudo systemctl disable --now halo-control.socket || true
fi
sudo systemctl daemon-reload
sudo systemctl enable --now ambit-control.socket
sudo install -m 644 "$ambit/config/99-redis-overcommit.conf" /etc/sysctl.d/
sudo sysctl -q -p /etc/sysctl.d/99-redis-overcommit.conf

say "Build and start AMBIT"
cd -- "$ambit"
sudo docker compose build pace-web dashboard sensor-worker
sudo docker compose up -d --no-build --pull never --remove-orphans --wait \
  nginx dashboard pace-db pace-redis pace-web sensor-worker sensor-db-writer extractor uploader telemetry
sudo docker compose ps

say "Done"
cat <<EOF
Check https://10.42.10.1/ambit/, make a short test recording, and run the
tests (AMBIT/README.md, Tests). Then remove the old folders' leftovers
(SSH key, upload token, old .env files) when you no longer need them:
  ls -la "$sense" "$halo"
AMBIT/data/cameras/redis/ is the former HALO Redis queue; it is no longer read.
EOF
