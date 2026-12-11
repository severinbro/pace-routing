"""Unit tests for the HALO session uploader."""

import os
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "capture/bin"))
import upload_sessions as uploader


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


if __name__ == "__main__":
    unittest.main()
