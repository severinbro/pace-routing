"""Unit tests for the HALO control socket wrapper."""

import importlib.util
import io
from pathlib import Path
import sys
import unittest

AMBIT_ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("socket_command", AMBIT_ROOT / "cameras/control/socket_command.py")
socket_command = importlib.util.module_from_spec(spec)
spec.loader.exec_module(socket_command)


def stub(code):
    """A stand-in for check_command.sh that sees the request in AMBIT_CONTROL_REQUEST."""
    return [sys.executable, "-c", "import os, sys\nrequest = os.environ['AMBIT_CONTROL_REQUEST']\n" + code]


class SocketCommandTests(unittest.TestCase):
    def serve(self, request, code):
        out = io.BytesIO()
        status = socket_command.serve(io.BytesIO(request), out, command=stub(code))
        return status, out.getvalue()

    def test_json_command_gets_header_and_body(self):
        status, response = self.serve(b"status\n", "print('{\"stage\": \"' + request + '\"}')")
        self.assertEqual(status, 0)
        self.assertEqual(response.replace(b"\r\n", b"\n"), b'0 \n{"stage": "status"}\n')

    def test_failure_reports_exit_code_and_stderr(self):
        status, response = self.serve(b"cleanup x\n", "sys.stderr.write('bad\\nreceipt'); sys.exit(1)")
        self.assertEqual(status, 1)
        self.assertEqual(response, b"1 bad receipt\n")

    def test_export_streams_after_first_bytes(self):
        code = "sys.stdout.buffer.write(b'\\x00tar' * 30000)"
        status, response = self.serve(b"export s1 full\n", code)
        self.assertEqual(status, 0)
        self.assertTrue(response.startswith(b"0 \n\x00tar"))
        self.assertEqual(len(response), 3 + 4 * 30000)

    def test_export_without_output_reports_error(self):
        status, response = self.serve(b"export s1 full\n", "sys.stderr.write('session not found'); sys.exit(1)")
        self.assertEqual((status, response), (1, b"1 session not found\n"))

    def test_rejects_unterminated_or_oversized_requests(self):
        for request in (b"status", b"x" * 600 + b"\n", b"\xff\n", b"\n"):
            out = io.BytesIO()
            self.assertEqual(socket_command.serve(io.BytesIO(request), out, command=stub("pass")), 2)
            self.assertEqual(out.getvalue(), b"2 invalid request\n")


if __name__ == "__main__":
    unittest.main()
