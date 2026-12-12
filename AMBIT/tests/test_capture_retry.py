"""Tests for cameras/control/capture_with_retry.sh with a fake capture command."""

from pathlib import Path
import subprocess
import tempfile
import textwrap
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "cameras/control/capture_with_retry.sh"

# Fake capture: each call creates a new partial session. Calls listed in
# FAIL_CALLS write the camera-start failure and exit 1; others succeed.
FAKE = textwrap.dedent("""\
    #!/usr/bin/env bash
    n=$(( $(cat calls 2>/dev/null || echo 0) + 1 )); echo "$n" > calls
    dir="data/cameras/sessions/.2026120${n}_halo.partial"; mkdir -p "$dir/logs"
    if [[ " $FAIL_CALLS " == *" $n "* ]]; then
      echo "${FAIL_TEXT:-ERROR: *** failed to start camera ***}" > "$dir/logs/left.log"
      exit 1
    fi
    mv "$dir" "data/cameras/sessions/2026120${n}_halo"
""")


class CaptureRetryTests(unittest.TestCase):
    def run_wrapper(self, fail_calls, fail_text=None, stop=False):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "data/cameras/sessions").mkdir(parents=True)
        (root / "fake.sh").write_text(FAKE)
        if stop:
            (root / "data/cameras/.ui_stop").touch()
        env = {"PATH": "/usr/bin:/bin", "FAIL_CALLS": fail_calls, "HALO_CAMERA_RETRY_DELAY": "0"}
        if fail_text:
            env["FAIL_TEXT"] = fail_text
        result = subprocess.run(["bash", str(SCRIPT), "bash", "fake.sh"], cwd=root, env=env,
                                capture_output=True, text=True, timeout=30)
        calls = int((root / "calls").read_text())
        names = sorted(p.name for p in (root / "data/cameras/sessions").iterdir())
        return result, calls, names

    def test_retries_once_after_camera_start_failure(self):
        result, calls, names = self.run_wrapper("1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, 2)
        self.assertEqual(names, ["20261202_halo"])  # failed partial removed
        self.assertIn("retry 1/2", result.stdout)
        self.assertIn("failed to start camera", result.stdout)

    def test_second_retry_recovers(self):
        result, calls, names = self.run_wrapper("1 2")
        self.assertEqual((result.returncode, calls), (0, 3))
        self.assertEqual(names, ["20261203_halo"])
        self.assertIn("retry 2/2", result.stdout)

    def test_gives_up_after_two_retries(self):
        result, calls, names = self.run_wrapper("1 2 3")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(calls, 3)
        self.assertEqual(names, [".20261203_halo.partial"])  # last attempt kept for diagnosis

    def test_no_retry_for_other_failures_or_stop(self):
        for kwargs in ({"fail_text": "FEHLER: IMU-Start hat zu lange gedauert"}, {"stop": True}):
            result, calls, names = self.run_wrapper("1", **kwargs)
            self.assertEqual(result.returncode, 1, kwargs)
            self.assertEqual(calls, 1, kwargs)
            self.assertEqual(names, [".20261201_halo.partial"], kwargs)

    def test_success_runs_once(self):
        result, calls, _ = self.run_wrapper("")
        self.assertEqual((result.returncode, calls), (0, 1))


if __name__ == "__main__":
    unittest.main()
