"""Unit tests for always-on HALO idle telemetry and controller telemetry fallback."""

import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

HALO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HALO_ROOT / "capture/bin"))
import live_telemetry as lt


def _load_controller():
    spec = importlib.util.spec_from_file_location("halo_controller", HALO_ROOT / "control/controller.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class LiveTelemetryTests(unittest.TestCase):
    def test_quat_to_euler_deg_identity(self):
        self.assertEqual(lt.quat_to_euler_deg(0.0, 0.0, 0.0, 1.0), (0.0, 0.0, 0.0))
        self.assertEqual(lt.quat_to_euler_deg(None, 0.0, 0.0, 1.0), (None, None, None))
        self.assertEqual(lt.quat_to_euler_deg(0.0, 0.0, 0.0, 0.0), (None, None, None))

    def test_is_recording_state_checks_ui_state_and_partial_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sessions = root / "sessions"
            sessions.mkdir(parents=True)
            self.assertFalse(lt.is_recording_state(root))

            # ui-state.json stage recording / starting -> True
            (root / "ui-state.json").write_text(json.dumps({"stage": "starting"}), encoding="utf-8")
            self.assertTrue(lt.is_recording_state(root))
            (root / "ui-state.json").write_text(json.dumps({"stage": "recording"}), encoding="utf-8")
            self.assertTrue(lt.is_recording_state(root))
            (root / "ui-state.json").write_text(json.dumps({"stage": "idle"}), encoding="utf-8")
            self.assertFalse(lt.is_recording_state(root))

            # Fresh partial dir -> True
            partial = sessions / ".20261202T150000.000Z-halo-1.partial"
            partial.mkdir(parents=True)
            (partial / "imu.csv").write_text("utc_ns\n", encoding="utf-8")
            self.assertTrue(lt.is_recording_state(root, max_age_seconds=30.0))

            # Stale partial dir -> False
            old_ts = time.time() - 120.0
            for target in (partial / "imu.csv", partial):
                os.utime(target, (old_ts, old_ts))
            self.assertFalse(lt.is_recording_state(root, max_age_seconds=30.0))

            # Fresh partial dir marked aborted -> False
            aborted = sessions / ".20261202T150500.000Z-halo-2.partial"
            aborted.mkdir(parents=True)
            (aborted / ".capture_aborted").touch()
            self.assertFalse(lt.is_recording_state(root, max_age_seconds=30.0))

    def test_controller_telemetry_prefers_fresh_live_idle_and_falls_back_when_stale(self):
        controller = _load_controller()
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            sessions = data / "sessions"
            sess = sessions / "20261202T140000.000Z-halo-1"
            sess.mkdir(parents=True)
            (sess / "imu.csv").write_text(
                "utc_ns,accel_x_m_s2,accel_y_m_s2,accel_z_m_s2,gyro_x_rad_s,gyro_y_rad_s,gyro_z_rad_s,quat_i,quat_j,quat_k,quat_real\n"
                "1000,0.1,0.2,9.8,0.0,0.0,0.0,0.0,0.0,0.0,1.0\n",
                encoding="utf-8",
            )
            (sess / "light.csv").write_text("utc_ns,lux\n1000,12.5\n", encoding="utf-8")

            live_file = data / "live-telemetry.json"
            live_file.write_text(json.dumps({
                "updated_at": time.time(),
                "imu": {"source": "live_idle", "utc_ns": 2000, "accel_x": 0.5, "accel_y": 0.0, "accel_z": 9.81, "pitch_deg": 1.0, "roll_deg": 2.0, "yaw_deg": 3.0},
                "light": {"source": "live_idle", "utc_ns": 2000, "lux": 145.0},
            }), encoding="utf-8")

            with patch.object(controller, "DATA", data), \
                 patch.object(controller, "SESSIONS", sessions), \
                 patch.object(controller, "LIVE_TELEMETRY", live_file), \
                 patch.object(controller, "active", return_value=False):
                fresh = controller.telemetry()
                self.assertEqual(fresh["imu"]["source"], "live_idle")
                self.assertEqual(fresh["light"]["source"], "live_idle")
                self.assertEqual(fresh["light"]["lux"], 145.0)

                # Expire live-telemetry.json -> fallback to latest_session CSV
                live_file.write_text(json.dumps({
                    "updated_at": time.time() - 30.0,
                    "imu": {"source": "live_idle", "utc_ns": 2000},
                    "light": {"source": "live_idle", "utc_ns": 2000, "lux": 145.0},
                }), encoding="utf-8")
                stale = controller.telemetry()
                self.assertEqual(stale["imu"]["source"], "latest_session")
                self.assertEqual(stale["light"]["source"], "latest_session")
                self.assertAlmostEqual(stale["light"]["lux"], 12.5)


if __name__ == "__main__":
    unittest.main()
