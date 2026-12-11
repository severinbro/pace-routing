"""Software checks for dashboard authentication and HALO controller states."""
import importlib.util
import json
from pathlib import Path
import socket
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'receiver'))


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


dashboard = load('dashboard_server', ROOT / 'dashboard/server.py')
controller = load('halo_controller', ROOT.parent / 'HALO/control/controller.py')
socket_command = load('halo_socket_command', ROOT.parent / 'HALO/control/socket_command.py')


@unittest.skipUnless(hasattr(socket, 'AF_UNIX'), 'needs Unix sockets')
class ControlSocketTests(unittest.TestCase):
    """The dashboard talks to socket_command.py as systemd would run it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / 'control.sock')
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(self.path)
        self.server.listen(4)
        self.script = 'print("{}")'

        def accept():
            while True:
                try:
                    conn, _ = self.server.accept()
                except OSError:
                    return
                with conn, conn.makefile('rb') as rfile, conn.makefile('wb') as wfile:
                    command = [sys.executable, '-c', 'import os, sys\n' + self.script]
                    socket_command.serve(rfile, wfile, command=command)

        threading.Thread(target=accept, daemon=True).start()

    def tearDown(self):
        self.server.close()
        self.tmp.cleanup()

    def test_command_returns_json_and_failures_raise(self):
        self.script = 'print(\'{"request": "\' + os.environ["SSH_ORIGINAL_COMMAND"] + \'"}\')'
        with patch.object(dashboard, 'HALO', ''), patch.object(dashboard, 'CONTROL_SOCKET', self.path):
            self.assertEqual(dashboard.halo_command('mode', 'standard'), {'request': 'mode standard'})
            self.script = 'print(\'{"error": "local receipt does not match"}\'); sys.exit(1)'
            with self.assertRaisesRegex(RuntimeError, 'local receipt does not match'):
                dashboard.halo_command('cleanup', 'a', 'b', 'c')

    def test_missing_socket_is_reported_as_unavailable(self):
        with patch.object(dashboard, 'HALO', ''), \
                patch.object(dashboard, 'CONTROL_SOCKET', self.path + '.missing'):
            with self.assertRaisesRegex(RuntimeError, 'HALO control is unavailable'):
                dashboard.halo_command('status')


class DashboardControlTests(unittest.TestCase):
    def test_internal_status_requires_token_and_old_ui_is_gone(self):
        with tempfile.TemporaryDirectory() as tmp:
            token_file = Path(tmp) / 'internal.token'
            token_file.write_text('test-token')
            handler = object.__new__(dashboard.Handler)
            handler.headers = {}
            handler.respond = Mock()
            handler.path = '/internal/status'
            with patch.object(dashboard, 'INTERNAL_TOKEN_FILE', token_file), \
                    patch.object(dashboard, 'status_payload', return_value={'halo': {}}) as status:
                handler.do_GET()
                handler.respond.assert_called_once_with(403, {'error': 'Internal access denied'})
                status.assert_not_called()
                handler.respond.reset_mock()

                handler.headers['X-SENSE-Internal-Token'] = 'test-token'
                handler.do_GET()
                handler.respond.assert_called_once_with(200, {'halo': {}})
                handler.respond.reset_mock()

                handler.path = '/ui/'
                handler.do_GET()
                handler.respond.assert_called_once_with(404, {'error': 'Not found'})

    def test_stale_recording_reports_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / 'state.json'
            state.write_text('{"stage":"recording","session_id":"old"}')
            with patch.object(controller, 'STATE', state), patch.object(controller, 'active', return_value=False), patch.object(controller, 'sessions', return_value=[]), patch.object(controller, 'readiness', return_value={'ready': False, 'checks': {}}):
                result = controller.status()
            self.assertFalse(result['recording_active'])
            self.assertEqual(result['stage'], 'failed')

    def test_start_rejects_missing_sensors(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(controller, 'DATA', Path(tmp)), patch.object(controller, 'active', return_value=False), patch.object(controller, 'readiness', return_value={'ready': False, 'checks': {'stereo_cameras': {'ok': False}}}), patch.object(controller, 'status', return_value={'stage': 'idle'}):
                result = controller.start()
            self.assertEqual(result['error'], 'HALO is not ready')
            self.assertFalse((Path(tmp) / '.ui_stop').exists())

    def test_poweroff_rejects_active_recording_and_schedules_when_idle(self):
        with patch.object(controller, 'active', return_value=True):
            result = controller.poweroff()
        self.assertIn('error', result)
        fake_proc = type('Proc', (), {'returncode': 0, 'stdout': '', 'stderr': ''})()
        with patch.object(controller, 'active', return_value=False), patch.object(controller, 'run', return_value=fake_proc) as mock_run:
            result = controller.poweroff()
        self.assertEqual(result, {'shutting_down': True, 'delay_seconds': 2})
        mock_run.assert_called_once_with(
            'sudo', '-n', '/usr/bin/systemd-run', '--unit=halo-ui-poweroff',
            '--on-active=2s', '/usr/bin/systemctl', 'poweroff'
        )

    def test_telemetry_reads_latest_imu_and_light(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            sdir = data / 'sessions' / '20261126T120000.000Z-halo-1'
            sdir.mkdir(parents=True)
            (sdir / 'imu.csv').write_text(
                'utc_ns,accel_x_m_s2,accel_y_m_s2,accel_z_m_s2,gyro_x_rad_s,gyro_y_rad_s,gyro_z_rad_s,quat_i,quat_j,quat_k,quat_real\n'
                '1000,0.1,0.2,9.8,0.0,0.0,0.0,0.0,0.0,0.0,1.0\n'
            )
            (sdir / 'light.csv').write_text('utc_ns,lux\n1000,123.5\n')
            with patch.object(controller, 'DATA', data), patch.object(controller, 'SESSIONS', data / 'sessions'), patch.object(controller, 'active', return_value=False):
                tel = controller.telemetry()
            self.assertEqual(tel['light']['lux'], 123.5)
            self.assertAlmostEqual(tel['imu']['accel_z'], 9.8, places=2)
            self.assertAlmostEqual(tel['imu']['pitch_deg'], 0.0, places=2)
