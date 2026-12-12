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

AMBIT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AMBIT_ROOT / "cameras/bin"))
import live_telemetry as lt


def _load_controller():
    spec = importlib.util.spec_from_file_location("halo_controller", AMBIT_ROOT / "cameras/control/controller.py")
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

    def test_probe_i2c_and_readiness_use_configured_light_bus(self):
        controller = _load_controller()
        opened_paths = []

        class _FakeBus:
            def fileno(self):
                return 0

            def read(self, _n):
                return b"\x01"

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_open(path, *args, **kwargs):
            opened_paths.append(path)
            return _FakeBus()

        with patch("builtins.open", side_effect=fake_open), \
             patch.object(controller.fcntl, "ioctl", return_value=0):
            self.assertTrue(controller.probe_i2c(0x23, bus_num=3))
        self.assertEqual(opened_paths, ["/dev/i2c-3"])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config").mkdir()
            (root / "data").mkdir()
            (root / "config/capture.env").write_text(
                "IMU_ENABLED=true\nIMU_I2C_BUS=1\nIMU_ADDRESS=0x4a\n"
                "LIGHT_ENABLED=true\nLIGHT_I2C_BUS=3\nLIGHT_ADDRESS=0x23\n"
                "THERMAL_ENABLED=false\n",
                encoding="utf-8",
            )
            fake_ntp = type("Ntp", (), {"stdout": "yes\n", "stderr": ""})()
            fake_ts = type("Ts", (), {"stdout": "       Server: 10.42.10.1\n       Offset: +0.312ms\n        Delay: 4.689ms\n", "stderr": ""})()
            fake_adc = type("Adc", (), {"stdout": "     EXT5V_V volt(24)=5.14560000V\n", "stderr": ""})()
            fake_thr = type("Thr", (), {"stdout": "throttled=0x0\n", "stderr": ""})()
            probed = []

            def fake_probe(address, bus_num=1):
                probed.append((address, bus_num))
                return True

            with patch.object(controller, "ROOT", root), \
                 patch.object(controller, "DATA", root / "data"), \
                 patch.object(controller, "read_live_telemetry", return_value={}), \
                 patch.object(controller.shutil, "disk_usage", return_value=type("Du", (), {"free": 100 * 1024**3})()), \
                 patch.object(controller, "camera_sensors", return_value=["imx477 10-001a", "imx477 11-001a"]), \
                 patch.object(controller, "run", side_effect=[fake_ntp, fake_ts, fake_adc, fake_thr]) as fake_run, \
                 patch.object(controller, "probe_i2c", side_effect=fake_probe):
                ready = controller.readiness()

            # readiness must never start libcamera (see camera_sensors).
            self.assertFalse(any("rpicam" in str(c) for c in fake_run.call_args_list))
            self.assertEqual(ready["checks"]["stereo_cameras"]["detail"], "2 of 2 detected")
            self.assertIn((0x4A, 1), probed)
            self.assertIn((0x23, 3), probed)
            self.assertEqual(ready["checks"]["light"]["detail"], "BH1750 I²C bus 3")
            self.assertEqual(ready["checks"]["time_sync"]["delay"], "4.689ms")
            self.assertIn("Delay 4.689ms", ready["checks"]["time_sync"]["detail"])
            self.assertTrue(ready["checks"]["power"]["ok"])
            self.assertIn("5.15 V", ready["checks"]["power"]["detail"])
            # Disabled thermal is advisory and must not block recording.
            self.assertFalse(ready["checks"]["thermal"]["ok"])
            self.assertIs(ready["checks"]["thermal"]["required"], False)
            self.assertTrue(ready["ready"], {k: v for k, v in ready["checks"].items() if not v["ok"]})

    def test_camera_sensors_reads_sensor_subdevs_from_sysfs(self):
        controller = _load_controller()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for i, name in enumerate(["csi2", "pisp-fe", "imx477 11-001a",
                                      "csi2", "pisp-fe", "imx477 10-001a"]):
                (root / f"v4l-subdev{i}").mkdir()
                (root / f"v4l-subdev{i}/name").write_text(name + "\n")
            (root / "video0").mkdir()
            with patch.object(controller, "V4L_CLASS", root):
                self.assertEqual(controller.camera_sensors(), ["imx477 11-001a", "imx477 10-001a"])
            with patch.object(controller, "V4L_CLASS", root / "missing"):
                self.assertEqual(controller.camera_sensors(), [])

    def test_export_errors_go_to_stderr_not_the_file_stream(self):
        import io
        controller = _load_controller()
        with tempfile.TemporaryDirectory() as tmp:
            stdout = type("Out", (), {"buffer": io.BytesIO()})()
            stderr = io.StringIO()
            with patch.object(controller, "SESSIONS", Path(tmp)), \
                 patch.object(controller.sys, "argv", ["controller.py", "export", "missing-session", "pairs.csv"]), \
                 patch.object(controller.sys, "stdout", stdout), \
                 patch.object(controller.sys, "stderr", stderr):
                with self.assertRaises(SystemExit) as exit_info:
                    controller.main()
            self.assertEqual(exit_info.exception.code, 1)
            self.assertEqual(stdout.buffer.getvalue(), b"")
            self.assertIn("session not found", stderr.getvalue())

    def test_thermal_check_is_optional_in_every_state(self):
        controller = _load_controller()
        with tempfile.TemporaryDirectory() as tmp:
            device = Path(tmp) / "thermal0"
            missing = controller._thermal_check({"THERMAL_ENABLED": "true", "THERMAL_DEVICE": str(device)})
            self.assertFalse(missing["ok"])
            self.assertIs(missing["required"], False)
            self.assertIn("not detected", missing["detail"])
            self.assertNotIn(str(device), missing["detail"])

            device.touch()
            present = controller._thermal_check({"THERMAL_ENABLED": "true", "THERMAL_DEVICE": str(device)})
            self.assertTrue(present["ok"])

        disabled = controller._thermal_check({"THERMAL_ENABLED": "false"})
        self.assertFalse(disabled["ok"])
        self.assertIn("Disabled", disabled["detail"])
        unconfigured = controller._thermal_check({"THERMAL_ENABLED": "true"})
        self.assertIs(unconfigured["required"], False)

    def test_status_returns_idle_after_transfer_complete(self):
        controller = _load_controller()
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            data.mkdir()
            state_file = data / "ui-state.json"
            state_file.write_text(
                json.dumps({"stage": "processing", "session_id": "S1"}),
                encoding="utf-8",
            )
            with patch.object(controller, "STATE", state_file), \
                 patch.object(controller, "active", return_value=False), \
                 patch.object(controller, "sessions", return_value=[{"id": "S1", "stage": "transferred"}]), \
                 patch.object(controller, "readiness", return_value={}), \
                 patch.object(controller, "telemetry", return_value={}), \
                 patch.object(controller, "system_metrics", return_value={}):
                res = controller.status()
            self.assertEqual(res["stage"], "idle")
            self.assertEqual(json.loads(state_file.read_text(encoding="utf-8"))["stage"], "idle")

            state_file.write_text(
                json.dumps({"stage": "processing", "session_id": "S1"}),
                encoding="utf-8",
            )
            with patch.object(controller, "STATE", state_file), \
                 patch.object(controller, "active", return_value=False), \
                 patch.object(controller, "sessions", return_value=[{"id": "S1", "stage": "uploading"}]), \
                 patch.object(controller, "readiness", return_value={}), \
                 patch.object(controller, "telemetry", return_value={}), \
                 patch.object(controller, "system_metrics", return_value={}):
                res2 = controller.status()
            self.assertEqual(res2["stage"], "uploading")

    def test_yyyymmdd_time_halo_session_id_is_valid(self):
        import types
        import upload_sessions
        controller = _load_controller()
        dummy_redis = types.ModuleType("redis")
        dummy_redis.Redis = object
        dummy_exc = types.ModuleType("redis.exceptions")
        dummy_exc.RedisError = Exception
        with patch.dict(sys.modules, {"redis": dummy_redis, "redis.exceptions": dummy_exc}):
            import session_queue
            for candidate in ("20261203_093512_halo", "20261203_093512_halo_1"):
                self.assertRegex(candidate, controller.SESSION_RE)
                self.assertRegex(candidate, session_queue.SESSION_NAME)
                self.assertRegex(candidate, upload_sessions.SESSION_RE)

    def test_preview_blocks_during_recording_and_encodes_jpegs_when_idle(self):
        controller = _load_controller()
        with patch.object(controller, "active", return_value=True):
            busy_res = controller.preview()
        self.assertTrue(busy_res["recording_active"])
        self.assertEqual(busy_res["images"], {})

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config").mkdir()
            (root / "data").mkdir()
            (root / "config/capture.env").write_text(
                "LEFT_CAMERA_INDEX=0\nRIGHT_CAMERA_INDEX=1\nIMAGE_ROTATION=180\nTHERMAL_ENABLED=false\n",
                encoding="utf-8",
            )

            def fake_subproc(cmd, **_kwargs):
                out = Path(cmd[-1])
                out.write_bytes(b"\xff\xd8\xff\xe0" + out.name.encode("ascii"))
                return type("Proc", (), {"returncode": 0, "stdout": "", "stderr": ""})()

            with patch.object(controller, "ROOT", root), \
                 patch.object(controller, "DATA", root / "data"), \
                 patch.object(controller, "active", return_value=False), \
                 patch.object(controller.subprocess, "run", side_effect=fake_subproc):
                idle_res = controller.preview()

            self.assertFalse(idle_res["recording_active"])
            self.assertTrue(idle_res["images"]["left"].startswith("data:image/jpeg;base64,"))
            self.assertTrue(idle_res["images"]["right"].startswith("data:image/jpeg;base64,"))
            self.assertIn("thermal", idle_res["errors"])

    def test_mode_switch_and_local_only_session_protection(self):
        controller = _load_controller()
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            sessions = data / "sessions"
            sess = sessions / "20261203_110000_halo"
            sess.mkdir(parents=True)
            (sess / ".extraction_complete").touch()
            (sess / ".mode_local").touch()
            mode_file = data / "mode.json"
            state_file = data / "ui-state.json"
            state_file.write_text(json.dumps({"stage": "processing", "session_id": sess.name}), encoding="utf-8")

            with patch.object(controller, "DATA", data), \
                 patch.object(controller, "SESSIONS", sessions), \
                 patch.object(controller, "MODE_FILE", mode_file), \
                 patch.object(controller, "STATE", state_file), \
                 patch.object(controller, "active", return_value=False), \
                 patch.object(controller, "readiness", return_value={}), \
                 patch.object(controller, "telemetry", return_value={}), \
                 patch.object(controller, "system_metrics", return_value={}):
                self.assertEqual(controller.current_mode(), "standard")
                res = controller.set_mode("sfm_local")
                self.assertEqual(res["mode"], "sfm_local")
                self.assertEqual(controller.current_mode(), "sfm_local")
                self.assertEqual(controller.session_info(sess)["stage"], "local_only")
                st = controller.status()
                self.assertEqual(st["mode"], "sfm_local")
                self.assertEqual(st["stage"], "idle")
                with self.assertRaises(ValueError):
                    controller.cleanup(sess.name, "a" * 64, "b" * 64)

    def test_export_stream_supports_artifact_and_raw_tar(self):
        import io
        import tarfile
        controller = _load_controller()
        with tempfile.TemporaryDirectory() as tmp:
            sessions = Path(tmp) / "sessions"
            sess = sessions / "20261203_113000_halo"
            (sess / "frames" / "left").mkdir(parents=True)
            (sess / "video").mkdir(parents=True)
            (sess / "capture.json").write_text('{"session_id":"20261203_113000_halo"}\n', encoding="utf-8")
            (sess / "imu.csv").write_text("utc_ns,accel_x_m_s2\n1,0.1\n", encoding="utf-8")
            (sess / "frames" / "left" / "frame_000000.jpg").write_bytes(b"\xff\xd8jpg\xff\xd9")
            (sess / "video" / "left.mkv").write_bytes(b"mkvdata")

            with patch.object(controller, "SESSIONS", sessions):
                csv_buf = io.BytesIO()
                controller.export_stream(sess.name, "imu.csv", out_stream=csv_buf)
                self.assertIn(b"utc_ns,accel_x_m_s2", csv_buf.getvalue())

                meta_buf = io.BytesIO()
                controller.export_stream(sess.name, "metadata", out_stream=meta_buf)
                meta_buf.seek(0)
                with tarfile.open(fileobj=meta_buf, mode="r:*") as tf:
                    names = set(tf.getnames())
                self.assertIn(f"{sess.name}/capture.json", names)
                self.assertNotIn(f"{sess.name}/video/left.mkv", names)
                self.assertNotIn(f"{sess.name}/frames/left/frame_000000.jpg", names)

                raw_buf = io.BytesIO()
                controller.export_stream(sess.name, "raw", out_stream=raw_buf)
                raw_buf.seek(0)
                with tarfile.open(fileobj=raw_buf, mode="r:*") as tf:
                    raw_names = set(tf.getnames())
                self.assertIn(f"{sess.name}/capture.json", raw_names)
                self.assertIn(f"{sess.name}/frames/left/frame_000000.jpg", raw_names)
                self.assertIn(f"{sess.name}/video/left.mkv", raw_names)

    def test_power_info_flags_undervoltage_and_passes_healthy_5v(self):
        controller = _load_controller()
        ok_adc = type("Adc", (), {"stdout": "     EXT5V_V volt(24)=5.14560000V\n", "stderr": ""})()
        ok_thr = type("Thr", (), {"stdout": "throttled=0x0\n", "stderr": ""})()
        with patch.object(controller, "run", side_effect=[ok_adc, ok_thr]):
            res = controller._power_info()
        self.assertTrue(res["ok"])
        self.assertEqual(res["ext5v_v"], 5.15)
        self.assertEqual(res["detail"], "5.15 V · OK")

        low_adc = type("Adc", (), {"stdout": "     EXT5V_V volt(24)=4.67660000V\n", "stderr": ""})()
        low_thr = type("Thr", (), {"stdout": "throttled=0x50000\n", "stderr": ""})()
        with patch.object(controller, "run", side_effect=[low_adc, low_thr]):
            bad = controller._power_info()
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["ext5v_v"], 4.68)
        self.assertIn("Undervoltage", bad["detail"])


if __name__ == "__main__":
    unittest.main()
