#!/usr/bin/env python3
"""Publish live idle BNO085 IMU and BH1750 illuminance readings without blocking recordings."""

from __future__ import annotations

import json
import logging
import math
import os
from pathlib import Path
import signal
import sys
import time

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows local test fallback
    fcntl = None

LOG = logging.getLogger("halo-telemetry")
ACTIVE_PARTIAL_MAX_AGE_SECONDS = 30.0
_RUNNING = True


def _stop(_signum, _frame):
    global _RUNNING
    _RUNNING = False


def quat_to_euler_deg(
    qi: float | None, qj: float | None, qk: float | None, qr: float | None
) -> tuple[float | None, float | None, float | None]:
    """Convert quaternion (i, j, k, real) to (pitch, roll, yaw) in degrees."""
    if None in (qi, qj, qk, qr):
        return None, None, None
    norm = math.sqrt(qi * qi + qj * qj + qk * qk + qr * qr)
    if norm == 0.0:
        return None, None, None
    x, y, z, w = qi / norm, qj / norm, qk / norm, qr / norm
    r20 = 2.0 * (x * z - y * w)
    r21 = 2.0 * (y * z + x * w)
    r22 = 1.0 - 2.0 * (x * x + y * y)
    r10 = 2.0 * (x * y + z * w)
    r00 = 1.0 - 2.0 * (y * y + z * z)
    sy = max(-1.0, min(1.0, -r20))
    return (
        round(math.degrees(math.asin(sy)), 2),
        round(math.degrees(math.atan2(r21, r22)), 2),
        round(math.degrees(math.atan2(r10, r00)), 2),
    )


def _partial_dir_latest_mtime(partial_dir: Path) -> float:
    latest = 0.0
    try:
        latest = max(latest, partial_dir.stat().st_mtime)
    except OSError:
        return 0.0
    for sub in (partial_dir, partial_dir / "video", partial_dir / "logs"):
        if not sub.is_dir():
            continue
        try:
            for item in sub.iterdir():
                try:
                    latest = max(latest, item.stat().st_mtime)
                except OSError:
                    continue
        except OSError:
            continue
    return latest


def is_recording_state(
    data_root: Path, max_age_seconds: float = ACTIVE_PARTIAL_MAX_AGE_SECONDS
) -> bool:
    """Return True when ui-state.json or a fresh .partial dir indicates an active capture."""
    state_file = data_root / "ui-state.json"
    if state_file.is_file():
        try:
            state = json.loads(state_file.read_text(encoding="utf-8"))
            if isinstance(state, dict) and state.get("stage") in ("starting", "recording"):
                return True
        except (OSError, ValueError):
            pass

    sessions_dir = data_root / "sessions"
    if not sessions_dir.is_dir():
        return False
    now = time.time()
    for entry in sessions_dir.iterdir():
        if not (entry.is_dir() and entry.name.startswith(".") and entry.name.endswith(".partial")):
            continue
        if (entry / ".capture_aborted").exists():
            continue
        if now - _partial_dir_latest_mtime(entry) <= max_age_seconds:
            return True
    return False


def atomic_write_json(path: Path, payload: dict) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    os.replace(tmp, path)


class SensorReader:
    """Manage lazy I2C connections to BNO085 IMU and BH1750 illuminance sensor."""

    def __init__(
        self,
        imu_enabled: bool,
        imu_bus: int,
        imu_address: int,
        light_enabled: bool,
        light_bus: int,
        light_address: int,
    ) -> None:
        self.imu_enabled = imu_enabled
        self.imu_bus = imu_bus
        self.imu_address = imu_address
        self.light_enabled = light_enabled
        self.light_address = light_address
        self.light_bus = light_bus
        self._i2c_buses: dict[int, object] = {}
        self._imu = None
        self._light = None

    def close(self) -> None:
        self._imu = None
        self._light = None
        for bus in self._i2c_buses.values():
            try:
                deinit = getattr(bus, "deinit", None)
                if callable(deinit):
                    deinit()
            except Exception:
                pass
        self._i2c_buses.clear()

    def _get_bus(self, bus_num: int):
        if bus_num not in self._i2c_buses:
            from adafruit_extended_bus import ExtendedI2C

            self._i2c_buses[bus_num] = ExtendedI2C(bus_num)
        return self._i2c_buses[bus_num]

    def _ensure_imu(self):
        if not self.imu_enabled or self._imu is not None:
            return self._imu
        from adafruit_bno08x import (
            BNO_REPORT_ACCELEROMETER,
            BNO_REPORT_GYROSCOPE,
            BNO_REPORT_ROTATION_VECTOR,
        )
        from adafruit_bno08x.i2c import BNO08X_I2C

        sensor = BNO08X_I2C(self._get_bus(self.imu_bus), address=self.imu_address)
        for feature in (
            BNO_REPORT_ACCELEROMETER,
            BNO_REPORT_GYROSCOPE,
            BNO_REPORT_ROTATION_VECTOR,
        ):
            sensor.enable_feature(feature, 200_000)
        self._imu = sensor
        return self._imu

    def _ensure_light(self):
        if not self.light_enabled or self._light is not None:
            return self._light
        from adafruit_bh1750 import BH1750, Mode, Resolution

        sensor = BH1750(self._get_bus(self.light_bus), address=self.light_address)
        sensor.mode = Mode.CONTINUOUS
        sensor.resolution = Resolution.HIGH
        self._light = sensor
        return self._light

    def sample(self) -> tuple[dict | None, dict | None]:
        imu_payload = None
        light_payload = None

        if self.imu_enabled:
            imu = self._ensure_imu()
            if imu is not None:
                read_start_ns = time.time_ns()
                accel = imu.acceleration
                gyro = imu.gyro
                quat = imu.quaternion
                read_end_ns = time.time_ns()
                if (
                    accel is not None
                    and gyro is not None
                    and quat is not None
                    and sum(c * c for c in quat) >= 0.25
                ):
                    pitch, roll, yaw = quat_to_euler_deg(*quat)
                    imu_payload = {
                        "source": "live_idle",
                        "utc_ns": (read_start_ns + read_end_ns) // 2,
                        "accel_x": float(accel[0]),
                        "accel_y": float(accel[1]),
                        "accel_z": float(accel[2]),
                        "gyro_x": float(gyro[0]),
                        "gyro_y": float(gyro[1]),
                        "gyro_z": float(gyro[2]),
                        "pitch_deg": pitch,
                        "roll_deg": roll,
                        "yaw_deg": yaw,
                    }

        if self.light_enabled:
            light = self._ensure_light()
            if light is not None:
                read_start_ns = time.time_ns()
                lux = float(light.lux)
                read_end_ns = time.time_ns()
                if math.isfinite(lux) and lux >= 0:
                    light_payload = {
                        "source": "live_idle",
                        "utc_ns": (read_start_ns + read_end_ns) // 2,
                        "lux": lux,
                    }

        return imu_payload, light_payload


def run_loop() -> int:
    data_root = Path(os.environ.get("DATA_ROOT", "/data")).resolve()
    data_root.mkdir(parents=True, exist_ok=True)
    telemetry_path = data_root / "live-telemetry.json"
    lock_path = data_root / ".record.lock"

    imu_enabled = os.environ.get("IMU_ENABLED", "true").lower() == "true"
    imu_bus = int(os.environ.get("IMU_I2C_BUS", "1"))
    imu_address = int(os.environ.get("IMU_ADDRESS", "0x4a"), 0)
    light_enabled = os.environ.get("LIGHT_ENABLED", "true").lower() == "true"
    light_bus = int(os.environ.get("LIGHT_I2C_BUS", "1"))
    light_address = int(os.environ.get("LIGHT_ADDRESS", "0x23"), 0)
    interval = max(0.2, float(os.environ.get("TELEMETRY_INTERVAL_SECONDS", "0.25")))

    reader = SensorReader(
        imu_enabled=imu_enabled,
        imu_bus=imu_bus,
        imu_address=imu_address,
        light_enabled=light_enabled,
        light_bus=light_bus,
        light_address=light_address,
    )
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    LOG.info(
        "Live idle telemetry started (imu=%s@0x%x, light=%s@0x%x, interval=%.2fs)",
        imu_enabled, imu_address, light_enabled, light_address, interval,
    )

    last_imu = None
    last_light = None
    try:
        while _RUNNING:
            if is_recording_state(data_root):
                reader.close()
                time.sleep(0.5)
                continue

            started = time.monotonic()
            lock_stream = None
            try:
                lock_stream = lock_path.open("a+", encoding="utf-8")
                if fcntl is not None:
                    try:
                        fcntl.flock(lock_stream.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
                    except BlockingIOError:
                        reader.close()
                        lock_stream.close()
                        lock_stream = None
                        time.sleep(0.5)
                        continue
                # Re-check after acquiring shared lock to yield immediately if capture started.
                if is_recording_state(data_root):
                    reader.close()
                    time.sleep(0.5)
                    continue
                imu_sample, light_sample = reader.sample()
                if imu_sample is not None:
                    last_imu = imu_sample
                if light_sample is not None:
                    last_light = light_sample
                if imu_sample is not None or light_sample is not None:
                    atomic_write_json(
                        telemetry_path,
                        {
                            "updated_at": time.time(),
                            "imu": imu_sample if imu_sample is not None else last_imu,
                            "light": light_sample if light_sample is not None else last_light,
                        },
                    )
            except (OSError, RuntimeError, ValueError) as exc:
                LOG.warning("Telemetry I2C read failed (%s); retrying in 1.0s", exc)
                reader.close()
                time.sleep(1.0)
                continue
            finally:
                if lock_stream is not None:
                    if fcntl is not None:
                        try:
                            fcntl.flock(lock_stream.fileno(), fcntl.LOCK_UN)
                        except OSError:
                            pass
                    try:
                        lock_stream.close()
                    except OSError:
                        pass

            elapsed = time.monotonic() - started
            time.sleep(max(0.05, interval - elapsed))
    finally:
        reader.close()
    return 0


def main() -> int:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(asctime)s [%(name)s] %(levelname)s %(message)s",
    )
    return run_loop()


if __name__ == "__main__":
    sys.exit(main())
