"""Unit tests for HALO session deletion and recording-runner failure reporting."""

import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

AMBIT_ROOT = Path(__file__).resolve().parents[1]


def _load(name, relative):
    spec = importlib.util.spec_from_file_location(name, AMBIT_ROOT / relative)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class DeleteSessionTests(unittest.TestCase):
    def setUp(self):
        self.controller = _load("halo_controller_delete", "cameras/control/controller.py")
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)
        self.sessions = self.data / "sessions"
        self.sessions.mkdir()
        self.patches = [
            patch.object(self.controller, "DATA", self.data),
            patch.object(self.controller, "SESSIONS", self.sessions),
            patch.object(self.controller, "STATE", self.data / "ui-state.json"),
            patch.object(self.controller, "active", return_value=False),
        ]
        for item in self.patches:
            item.start()

    def tearDown(self):
        for item in self.patches:
            item.stop()
        self.tmp.cleanup()

    def _session(self, sid, *markers):
        folder = self.sessions / sid
        (folder / "video").mkdir(parents=True)
        (folder / "video/left.mkv").write_bytes(b"x")
        for marker in markers:
            (folder / marker).touch()
        return folder

    def test_deletes_finished_local_session(self):
        folder = self._session("S1", ".capture_complete", ".extraction_complete", ".mode_local")
        result = self.controller.delete_session("S1")
        self.assertTrue(result["deleted"])
        self.assertEqual(result["stage"], "local_only")
        self.assertFalse(folder.exists())

    def test_deletes_transferred_session(self):
        folder = self._session("S2", ".capture_complete", ".extraction_complete", ".transfer_complete")
        self.assertTrue(self.controller.delete_session("S2")["deleted"])
        self.assertFalse(folder.exists())

    def test_missing_session_is_not_an_error(self):
        result = self.controller.delete_session("nope")
        self.assertEqual(result, {"deleted": False, "not_found": True, "id": "nope"})

    def test_refuses_sessions_in_progress(self):
        for sid, markers in (("E", (".capture_complete",)),
                             ("U", (".capture_complete", ".extraction_complete", ".transfer_pending")),
                             ("R", ())):
            folder = self._session(sid, *markers)
            result = self.controller.delete_session(sid)
            self.assertIn("error", result, sid)
            self.assertTrue(folder.exists(), sid)

    def test_rejects_invalid_ids_and_symlinks(self):
        for bad in ("../x", ".hidden", "a/b", ""):
            with self.assertRaises(ValueError):
                self.controller.delete_session(bad)
        outside = self.data / "outside"
        outside.mkdir()
        (self.sessions / "link").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.controller.delete_session("link")
        self.assertTrue(outside.exists())


class RunnerFailureDetailTests(unittest.TestCase):
    def test_reports_last_capture_error_written_during_this_run(self):
        runner = _load("halo_runner", "cameras/control/runner.py")
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "ui-record.log"
            log.write_text("2026 [capture_stereo.sh] FEHLER: old failure\n")
            offset = log.stat().st_size
            with log.open("a") as stream:
                stream.write("2026-12-03T12:56:25Z [capture_stereo.sh] Starte Stereo-Session S für 1800s.\n")
                stream.write("2026-12-03T12:56:27Z [capture_stereo.sh] FEHLER: Linke Aufnahme fehlgeschlagen (Status 255); siehe logs/left.log.\n")
                stream.write("2026-12-03T12:56:27Z [capture_stereo.sh] Unvollständige Aufnahme bleibt zur Diagnose erhalten\n")
            detail = runner.failure_detail(log, offset, 1)
            self.assertEqual(detail, "capture exited 1: FEHLER: Linke Aufnahme fehlgeschlagen (Status 255); siehe logs/left.log.")
            self.assertEqual(runner.failure_detail(log, log.stat().st_size, 2), "capture exited 2")


if __name__ == "__main__":
    unittest.main()
