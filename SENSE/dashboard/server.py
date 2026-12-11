#!/usr/bin/env python3
"""Internal SENSE service for HALO control and transfer reconciliation."""
from datetime import datetime, timezone
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import threading
import time

from verify import verify_session_structure

DATA = Path(os.environ.get('SENSE_DATA_ROOT', '/data'))
SSH_KEY = '/config/halo-dashboard-key'
KNOWN_HOSTS = '/config/known_hosts'
INTERNAL_TOKEN_FILE = Path(os.environ.get('DASHBOARD_INTERNAL_TOKEN_FILE', '/config/dashboard-internal.token'))
# HALO controller transport. On the merged SENSE-HALO unit the controller
# listens on a local socket (HALO/config/halo-control.socket); a separate HALO
# Pi is reached over SSH with a forced command when HALO_SSH_TARGET is set.
HALO = os.environ.get('HALO_SSH_TARGET', '').strip()
CONTROL_SOCKET = os.environ.get('HALO_CONTROL_SOCKET', '/run/halo-control/control.sock')
SESSION_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]*\Z')
RECONCILED = set()


def ssh_command(*args):
    return ['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=5',
            '-o', 'StrictHostKeyChecking=yes', '-o', 'UserKnownHostsFile=' + KNOWN_HOSTS,
            '-i', SSH_KEY, HALO, *args]


def read_header(reader):
    """Parse the control socket's ``<exit code> <message>`` header line."""
    line = reader.readline(1024)
    if not line.endswith(b'\n'):
        raise RuntimeError('HALO control closed the connection')
    code, _, message = line.decode('utf-8', 'replace').strip().partition(' ')
    try:
        return int(code), message
    except ValueError:
        raise RuntimeError('HALO control sent an invalid response') from None


def open_control(*args, timeout=25):
    """Send one command to the control socket; return (socket, reader, code, message)."""
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout)
        sock.connect(CONTROL_SOCKET)
        sock.sendall((' '.join(args) + '\n').encode('ascii'))
        reader = sock.makefile('rb')
        code, message = read_header(reader)
    except OSError as exc:
        sock.close()
        raise RuntimeError(f'HALO control is unavailable: {exc}') from exc
    except RuntimeError:
        sock.close()
        raise
    return sock, reader, code, message


def halo_command(*args):
    if HALO:
        result = subprocess.run(ssh_command(*args), capture_output=True, text=True, timeout=25)
        if result.returncode:
            raise RuntimeError((result.stdout or result.stderr).strip()[:250])
        return json.loads(result.stdout)
    sock, reader, code, message = open_control(*args)
    try:
        body = reader.read().decode('utf-8', 'replace')
    except OSError as exc:
        raise RuntimeError(f'HALO control is unavailable: {exc}') from exc
    finally:
        reader.close()
        sock.close()
    if code:
        raise RuntimeError((body or message).strip()[:250] or f'HALO control exited with {code}')
    return json.loads(body)


def read_json(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def transfers():
    folder = DATA / 'metrics'
    if not folder.exists():
        return []
    return sorted((read_json(p) for p in folder.glob('*.json') if SESSION_RE.fullmatch(p.stem)),
                  key=lambda x: x.get('updated_at', 0), reverse=True)[:30]


def sense_sessions():
    incoming = DATA / 'incoming'
    results = []
    if incoming.exists():
        for path in sorted(incoming.iterdir(), reverse=True):
            if not path.is_dir() or not SESSION_RE.fullmatch(path.name):
                continue
            receipt = read_json(path / '.transfer_complete')
            if receipt.get('state') != 'committed':
                continue
            results.append({'id': path.name, 'stage': 'received', 'sync': read_json(path / 'sync_report.json'),
                            'capture': read_json(path / 'capture.json'), 'receipt': receipt})
    return results[:50]


def merged_sessions(halo_items):
    merged = {item['id']: item for item in halo_items}
    for item in sense_sessions():
        current = merged.get(item['id'], {})
        merged[item['id']] = {**current, **item, 'raw_video_present': current.get('raw_video_present')}
    progress = {item.get('session_id'): item for item in transfers()}
    for item in merged.values():
        item['transfer'] = progress.get(item['id'])
    return sorted(merged.values(), key=lambda item: item['id'], reverse=True)[:50]


def status_payload():
    try:
        halo = halo_command('status')
    except (RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        halo = {'online': False, 'stage': 'offline', 'error': str(exc)[:200],
                'readiness': {}, 'sessions': []}
    return {'halo': halo, 'transfers': transfers(),
            'sense_time_utc': datetime.now(timezone.utc).isoformat()}


def telemetry_payload():
    try:
        return halo_command('telemetry')
    except (RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        return {'online': False, 'error': str(exc)[:200], 'telemetry': {}}


def preview_payload():
    try:
        return halo_command('preview')
    except (RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        return {'online': False, 'error': str(exc)[:200], 'images': {}, 'errors': {}}


def sessions_payload():
    try:
        halo = halo_command('sessions').get('sessions', [])
    except (RuntimeError, ValueError, subprocess.TimeoutExpired):
        halo = []
    return {'sessions': merged_sessions(halo)}


def reconcile_once():
    for item in sense_sessions():
        session_id = item['id']
        digest = item['receipt'].get('archive_sha256', '')
        if (session_id, digest) in RECONCILED:
            continue
        path = DATA / 'incoming' / session_id
        valid, _ = verify_session_structure(path)
        if not valid:
            continue
        if not re.fullmatch(r'[a-f0-9]{64}', digest):
            continue
        try:
            manifest_hash = hashlib.sha256((path / 'SHA256SUMS').read_bytes()).hexdigest()
            halo_command('cleanup', session_id, digest, manifest_hash)
            RECONCILED.add((session_id, digest))
        except (RuntimeError, ValueError, subprocess.TimeoutExpired):
            pass


def reconcile_loop():
    while True:
        try:
            reconcile_once()
        except Exception:
            pass
        time.sleep(60)


class Handler(BaseHTTPRequestHandler):
    def internal_authorized(self):
        try:
            expected = INTERNAL_TOKEN_FILE.read_text().strip()
        except OSError:
            expected = ''
        provided = self.headers.get('X-SENSE-Internal-Token', '')
        if not expected or not hmac.compare_digest(expected.encode('utf-8'), provided.encode('utf-8')):
            self.respond(403, {'error': 'Internal access denied'})
            return False
        return True

    def respond(self, status, data):
        payload = json.dumps(data).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(payload)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.end_headers()
        self.wfile.write(payload)

    def stream_halo_export(self, session_id, kind):
        allowed_kinds = {
            'metadata', 'full', 'raw',
            'pairs.csv', 'frames.csv', 'imu.csv', 'light.csv',
            'thermal.csv', 'sync_report.json', 'capture.json',
        }
        if not SESSION_RE.fullmatch(session_id) or kind not in allowed_kinds:
            self.respond(400, {'error': 'Invalid export parameters'})
            return
        if not HALO:
            self.stream_socket_export(session_id, kind)
            return
        proc = subprocess.Popen(ssh_command('export', session_id, kind),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            first_chunk = proc.stdout.read(65536)
            if not first_chunk:
                err = proc.stderr.read(512).decode('utf-8', 'replace').strip()
                proc.wait(timeout=5)
                self.respond_export_error(err)
                return
            self.send_export(kind, first_chunk, proc.stdout)
        except (BrokenPipeError, ConnectionResetError, OSError):
            proc.kill()
        finally:
            try:
                proc.stdout.close()
                proc.stderr.close()
            except Exception:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    def stream_socket_export(self, session_id, kind):
        try:
            sock, reader, code, message = open_control('export', session_id, kind, timeout=600)
        except RuntimeError as exc:
            self.respond(503, {'error': str(exc)[:200]})
            return
        try:
            if code:
                self.respond_export_error(message)
                return
            first_chunk = reader.read1(65536) if hasattr(reader, 'read1') else reader.read(65536)
            if not first_chunk:
                self.respond_export_error('')
                return
            self.send_export(kind, first_chunk, reader)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            reader.close()
            sock.close()

    def respond_export_error(self, err):
        self.respond(404 if 'not found' in err.lower() else 503,
                     {'error': err or 'HALO export returned no data'})

    def send_export(self, kind, first_chunk, stream):
        if kind.endswith('.json'):
            ctype = 'application/json'
        elif kind.endswith('.csv'):
            ctype = 'text/csv'
        else:
            ctype = 'application/x-tar'
        self.send_response(200)
        self.send_header('Content-Type', ctype)
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Connection', 'close')
        self.end_headers()
        self.wfile.write(first_chunk)
        while True:
            chunk = stream.read(262144)
            if not chunk:
                break
            self.wfile.write(chunk)
        self.wfile.flush()
        self.close_connection = True

    def do_GET(self):
        path = self.path.split('?', 1)[0]
        if path in ('/internal/status', '/internal/sessions', '/internal/telemetry', '/internal/preview'):
            if not self.internal_authorized():
                return
            if path.endswith('status'):
                payload = status_payload()
            elif path.endswith('telemetry'):
                payload = telemetry_payload()
            elif path.endswith('preview'):
                payload = preview_payload()
            else:
                payload = sessions_payload()
            self.respond(200, payload)
            return
        if path.startswith('/internal/export/'):
            if not self.internal_authorized():
                return
            parts = path[len('/internal/export/'):].split('/')
            if len(parts) != 2:
                self.respond(400, {'error': 'Invalid export path'})
                return
            self.stream_halo_export(parts[0], parts[1])
            return
        self.respond(404, {'error': 'Not found'})

    def do_POST(self):
        path = self.path.split('?', 1)[0]
        if path in ('/internal/recordings/start', '/internal/recordings/stop', '/internal/poweroff'):
            if not self.internal_authorized():
                return
            verb = path.rsplit('/', 1)[-1]
            try:
                result = halo_command(verb)
                self.respond(409 if result.get('error') else 200, result)
            except (RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
                self.respond(503, {'error': str(exc)[:200]})
            return
        if path.startswith('/internal/mode/'):
            if not self.internal_authorized():
                return
            mode = path[len('/internal/mode/'):]
            if mode not in ('standard', 'sfm_local'):
                self.respond(400, {'error': 'Invalid mode'})
                return
            try:
                result = halo_command('mode', mode)
                self.respond(409 if result.get('error') else 200, result)
            except (RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
                self.respond(503, {'error': str(exc)[:200]})
            return
        if path.startswith('/internal/sessions/') and path.endswith('/delete'):
            if not self.internal_authorized():
                return
            session_id = path[len('/internal/sessions/'):-len('/delete')]
            if not SESSION_RE.fullmatch(session_id):
                self.respond(400, {'error': 'Invalid session ID'})
                return
            try:
                result = halo_command('delete', session_id)
                self.respond(409 if result.get('error') else 200, result)
            except (RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
                self.respond(503, {'error': str(exc)[:200]})
            return
        self.respond(404, {'error': 'Not found'})


def main():
    threading.Thread(target=reconcile_loop, daemon=True).start()
    ThreadingHTTPServer(('0.0.0.0', 8080), Handler).serve_forever()


if __name__ == '__main__':
    main()
