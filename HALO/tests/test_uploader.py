"""Unit tests for the HALO session uploader."""

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "capture/bin"))
import upload_sessions as uploader

REPO = Path(__file__).resolve().parents[2]


def _sense_verify():
    """SENSE's receiver verification, which its reconcile runs on incoming/."""
    spec = importlib.util.spec_from_file_location("sense_verify", REPO / "SENSE/receiver/verify.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _make_session(root: Path, session_id: str = "20261211T120000.000Z-halo-1") -> Path:
    session = root / "sessions" / session_id
    for side in ("left", "right"):
        (session / "frames" / side).mkdir(parents=True)
        (session / "frames" / side / "frame_000000.jpg").write_bytes(b"\xff\xd8" + side.encode() + b"\xff\xd9")
    (session / "video").mkdir()
    (session / "video" / "left.mkv").write_bytes(b"left video")
    (session / "capture.json").write_text(json.dumps({"schema_version": 2, "thermal_enabled": False}))
    (session / "frames.csv").write_text("frame_file,pts\n")
    (session / "pairs.csv").write_text("pair_index,left_frame\n0,frame_000000.jpg\n")
    (session / "sync_report.json").write_text(json.dumps({"pairs": 1}))
    (session / "imu.csv").write_text("utc_ns,ax\n1,0.1\n")
    (session / ".capture_complete").touch()
    (session / ".extraction_complete").touch()
    (session / ".transfer_pending").touch()
    return session


class UploaderTests(unittest.TestCase):
    def test_has_active_partial_session_ignores_stale_and_aborted_partials(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sessions = root / "sessions"
            sessions.mkdir(parents=True)
            self.assertFalse(uploader.has_active_partial_session(root))

            partial = sessions / ".20261202T140724.006Z-halo-14.partial"
            (partial / "video").mkdir(parents=True)
            clip = partial / "video" / "left.mkv"
            clip.write_bytes(b"video")
            self.assertTrue(uploader.has_active_partial_session(root, max_age_seconds=30.0))

            # Abandoned .partial older than max_age_seconds must not block uploads
            old_ts = clip.stat().st_mtime - 120.0
            for path in (clip, partial / "video", partial):
                os.utime(path, (old_ts, old_ts))
            self.assertFalse(uploader.has_active_partial_session(root, max_age_seconds=30.0))

            # Fresh .partial explicitly marked aborted must not block uploads
            aborted = sessions / ".20261202T141000.000Z-halo-15.partial"
            aborted.mkdir(parents=True)
            (aborted / ".capture_aborted").touch()
            self.assertFalse(uploader.has_active_partial_session(root, max_age_seconds=30.0))


class LocalHandoffTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.halo = self.root / "halo"
        self.sense = self.root / "sense"
        self.session = _make_session(self.halo)
        self.sid = self.session.name

    def tearDown(self):
        self.tmp.cleanup()

    def test_commits_verified_copy_that_sense_accepts(self):
        with patch.dict(os.environ, {"SENSE_HANDOFF": "local", "SENSE_DATA_ROOT": str(self.sense)}):
            uploader.process_session(self.session, self.halo)
        final = self.sense / "incoming" / self.sid
        manifest = (final / "SHA256SUMS").read_bytes()
        digest = hashlib.sha256(manifest).hexdigest()
        receipt = json.loads((final / ".transfer_complete").read_text())
        self.assertEqual((receipt["state"], receipt["session_id"], receipt["archive_sha256"]),
                         ("committed", self.sid, digest))
        self.assertFalse((final / "video").exists())
        self.assertEqual(manifest, uploader.build_transfer_manifest(
            self.session, uploader.transfer_files(self.session)))
        ok, reason = _sense_verify().verify_session_structure(final)
        self.assertTrue(ok, reason)
        local = json.loads((self.session / ".transfer_complete").read_text())
        self.assertEqual(local["archive_sha256"], digest)
        self.assertFalse((self.session / ".transfer_pending").exists())
        progress = json.loads((self.sense / "metrics" / f"{self.sid}.json").read_text())
        self.assertEqual(progress["state"], "committed")
        self.assertEqual(list((self.sense / "staging").iterdir()), [])

    def test_repeat_is_idempotent_and_conflict_is_refused(self):
        first = uploader.handoff_local(self.session, self.sense)
        self.assertEqual(uploader.handoff_local(self.session, self.sense), first)
        (self.session / "pairs.csv").write_text("pair_index,left_frame\n0,changed.jpg\n")
        with self.assertRaises(uploader.HandoffError):
            uploader.handoff_local(self.session, self.sense)

    def test_bad_copy_is_not_committed(self):
        def corrupt(source, target):
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"corrupted")
        with patch.object(uploader, "_place_file", corrupt):
            with self.assertRaises(uploader.HandoffError):
                uploader.handoff_local(self.session, self.sense)
        self.assertFalse((self.sense / "incoming" / self.sid).exists())
        self.assertEqual(list((self.sense / "staging").iterdir()), [])
        progress = json.loads((self.sense / "metrics" / f"{self.sid}.json").read_text())
        self.assertEqual(progress["state"], "failed")

    def test_rejects_unknown_handoff_mode(self):
        with patch.dict(os.environ, {"SENSE_HANDOFF": "ftp"}):
            with self.assertRaises(ValueError):
                uploader.process_session(self.session, self.halo)


if __name__ == "__main__":
    unittest.main()
