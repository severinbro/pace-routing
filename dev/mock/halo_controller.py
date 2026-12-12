#!/usr/bin/env python3
"""Simulated HALO controller for the local test environment (dev/).

Runs the real HALO/control/controller.py with its hardware access replaced:
cameras, I2C, vcgencmd, timedatectl and systemd-run are simulated. Sessions,
status, telemetry, exports, delete and cleanup use the real code on a data
directory in a Docker volume. Finished sessions go through the real local
handoff (upload_sessions.process_session) into SENSE's data directory.

The simulated hardware state is read from dev/mock/scenario.json on every
call, so editing that file changes what the dashboard shows.
"""
import base64
import csv
from datetime import datetime, timezone
import fcntl
import json
import math
import os
from pathlib import Path
import random
import sys
import time
from types import SimpleNamespace

REPO = Path(os.environ.get('PACE_REPO', Path(__file__).resolve().parents[2]))
sys.path[:0] = [str(REPO / 'HALO/control'), str(REPO / 'HALO/capture/bin')]
os.environ.setdefault('SENSE_HANDOFF', 'local')

import controller as c  # noqa: E402
import upload_sessions  # noqa: E402

DATA = Path(os.environ.get('MOCK_HALO_DATA', '/halo-data'))
SCENARIO_FILE = Path(os.environ.get('MOCK_SCENARIO', REPO / 'dev/mock/scenario.json'))
RECORDING = DATA / '.mock_recording.json'
LOCK = DATA / '.mock.lock'
THERMAL_DEVICE = DATA / 'mock-thermal-device'
EXTRACT_SECONDS = 6
HANDOFF_SECONDS = 4
MAX_PAIRS = 600

c.DATA = DATA
c.SESSIONS = DATA / 'sessions'
c.STATE = DATA / 'ui-state.json'
c.STOP = DATA / '.ui_stop'
c.LIVE_TELEMETRY = DATA / 'live-telemetry.json'
c.MODE_FILE = DATA / 'mode.json'

DEFAULTS = {
    'ext5v_volts': 5.12, 'throttled': '0x0', 'ntp_synced': True,
    'halo_online': True, 'cameras': 2, 'imu': True, 'light': True, 'thermal': True,
}


def scenario():
    try:
        data = json.loads(SCENARIO_FILE.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        data = {}
    return {**DEFAULTS, **{k: v for k, v in data.items() if not k.startswith('_')}}


class Lock:
    def __enter__(self):
        DATA.mkdir(parents=True, exist_ok=True)
        self.stream = LOCK.open('a+')
        fcntl.flock(self.stream, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        fcntl.flock(self.stream, fcntl.LOCK_UN)
        self.stream.close()


# --- Simulated hardware -----------------------------------------------------

def fake_run(*args, timeout=12):
    s = scenario()
    out = ''
    if args[:2] == ('vcgencmd', 'pmic_read_adc'):
        out = f"     EXT5V_V volt(24)={float(s['ext5v_volts']):.8f}V\n"
    elif args[:2] == ('vcgencmd', 'get_throttled'):
        out = f"throttled={s['throttled']}\n"
    elif args[:2] == ('timedatectl', 'show'):
        out = 'yes\n' if s['ntp_synced'] else 'no\n'
    elif args[:2] == ('timedatectl', 'timesync-status') and s['ntp_synced']:
        out = '       Server: 10.42.10.1 (10.42.10.1)\n        Delay: 1.184ms\n       Offset: +86us\n'
    return SimpleNamespace(returncode=0, stdout=out, stderr='')


def fake_capture_env():
    s = scenario()
    if s['thermal']:
        THERMAL_DEVICE.touch()
    else:
        THERMAL_DEVICE.unlink(missing_ok=True)
    return {'IMU_ENABLED': 'true', 'LIGHT_ENABLED': 'true', 'IMU_I2C_BUS': '1',
            'LIGHT_I2C_BUS': '3', 'THERMAL_ENABLED': 'true', 'THERMAL_DEVICE': str(THERMAL_DEVICE)}


def fake_probe_i2c(address, bus_num=1):
    s = scenario()
    return bool(s['imu'] if address == 0x4a else s['light'])


c.run = fake_run
c._load_capture_env = fake_capture_env
c.probe_i2c = fake_probe_i2c
c.camera_sensors = lambda: ['imx477 10-001a', 'imx477 11-001a'][:max(0, int(scenario()['cameras']))]
c.active = RECORDING.exists


def orientation(now):
    return 4 * math.sin(now / 7), 3 * math.cos(now / 9), (now * 6) % 360 - 180


def imu_sample(now):
    pitch, roll, yaw = orientation(now)
    return {'source': 'live_idle', 'utc_ns': int(now * 1e9),
            'accel_x': round(0.3 * math.sin(now / 3), 3), 'accel_y': round(0.2 * math.cos(now / 4), 3),
            'accel_z': round(9.81 + 0.05 * math.sin(now), 3),
            'gyro_x': round(0.02 * math.sin(now / 2), 4), 'gyro_y': round(0.02 * math.cos(now / 2), 4),
            'gyro_z': round(0.1, 4), 'pitch_deg': round(pitch, 2), 'roll_deg': round(roll, 2),
            'yaw_deg': round(yaw, 2)}


def lux_at(now):
    return round(max(0.0, 800 + 400 * math.sin(now / 30) + random.uniform(-20, 20)), 1)


def quaternion(pitch, roll, yaw):
    p, r, y = (math.radians(v) / 2 for v in (pitch, roll, yaw))
    cr, sr, cp, sp, cy, sy = math.cos(r), math.sin(r), math.cos(p), math.sin(p), math.cos(y), math.sin(y)
    return (sr * cp * cy - cr * sp * sy, cr * sp * cy + sr * cp * sy,
            cr * cp * sy - sr * sp * cy, cr * cp * cy + sr * sp * sy)


def write_live_telemetry():
    s = scenario()
    now = time.time()
    payload = {'updated_at': now}
    if s['imu']:
        payload['imu'] = imu_sample(now)
    if s['light']:
        payload['light'] = {'source': 'live_idle', 'utc_ns': int(now * 1e9), 'lux': lux_at(now)}
    c.atomic_json(c.LIVE_TELEMETRY, payload)


# --- Simulated recording ----------------------------------------------------

IMU_FIELDS = ('utc_ns', 'monotonic_ns', 'accel_x_m_s2', 'accel_y_m_s2', 'accel_z_m_s2',
              'gyro_x_rad_s', 'gyro_y_rad_s', 'gyro_z_rad_s', 'quat_i', 'quat_j', 'quat_k',
              'quat_real', 'read_start_utc_ns', 'read_end_utc_ns', 'read_duration_ns')
LIGHT_FIELDS = ('utc_ns', 'monotonic_ns', 'lux', 'read_start_utc_ns', 'read_end_utc_ns',
                'read_duration_ns')


def append_rows(folder, since, until):
    """Append simulated IMU and light rows at 2 Hz between two timestamps."""
    s = scenario()
    with (folder / 'imu.csv').open('a', newline='') as imu, (folder / 'light.csv').open('a', newline='') as light:
        imu_writer, light_writer = csv.writer(imu), csv.writer(light)
        t = since + 0.5
        while t <= until:
            ns = int(t * 1e9)
            if s['imu']:
                sample = imu_sample(t)
                quat = quaternion(sample['pitch_deg'], sample['roll_deg'], sample['yaw_deg'])
                imu_writer.writerow([ns, ns, sample['accel_x'], sample['accel_y'], sample['accel_z'],
                                     sample['gyro_x'], sample['gyro_y'], sample['gyro_z'],
                                     *(round(q, 6) for q in quat), ns, ns + 400000, 400000])
            if s['light']:
                light_writer.writerow([ns, ns, lux_at(t), ns, ns + 180000000, 180000000])
            t += 0.5
    return t - 0.5


def mock_start():
    with Lock():
        if c.active():
            return {'error': 'Recording already active', 'status': c.status()}
        if not c.readiness()['ready']:
            return {'error': 'HALO is not ready', 'status': c.status()}
        c.STOP.unlink(missing_ok=True)
        now = time.time()
        session_id = time.strftime('%Y%m%d_%H%M%S_halo', time.localtime(now))
        partial = c.SESSIONS / f'.{session_id}.partial'
        (partial / 'video').mkdir(parents=True)
        (partial / 'imu.csv').write_text(','.join(IMU_FIELDS) + '\n')
        (partial / 'light.csv').write_text(','.join(LIGHT_FIELDS) + '\n')
        c.atomic_json(RECORDING, {'session_id': session_id, 'started_at': now, 'last_row': now,
                                  'mode': c.current_mode(), 'thermal': bool(scenario()['thermal'])})
        c.atomic_json(c.STATE, {'stage': 'recording', 'session_id': session_id, 'started_at': now})
    return {'status': c.status()}


def mock_stop():
    with Lock():
        recording = c.load_json(RECORDING)
        if recording:
            finalize(recording)
    return {'status': c.status()}


def finalize(recording):
    session_id = recording['session_id']
    now = time.time()
    partial = c.SESSIONS / f'.{session_id}.partial'
    append_rows(partial, recording['last_row'], now)
    folder = c.SESSIONS / session_id
    partial.rename(folder)
    duration = max(1.0, now - recording['started_at'])
    for side in ('left', 'right'):
        (folder / 'video' / f'{side}.mkv').write_bytes(os.urandom(256 * 1024))
    started = datetime.fromtimestamp(recording['started_at'], timezone.utc).isoformat()
    c.atomic_json(folder / 'capture.json', {
        'schema_version': 2, 'session_id': session_id, 'started_at_utc': started,
        'clip_duration_seconds': round(duration, 1), 'thermal_enabled': recording['thermal'],
        'simulated': True})
    if recording['mode'] == 'sfm_local':
        (folder / '.mode_local').touch()
    (folder / '.capture_complete').touch()
    c.atomic_json(folder / '.mock_timeline.json', {'captured_at': now})
    RECORDING.unlink()
    c.atomic_json(c.STATE, {'stage': 'processing', 'session_id': session_id})


def extract(folder):
    """Write the files frame extraction and sync produce (placeholder images)."""
    capture = c.load_json(folder / 'capture.json')
    started_ns = int(datetime.fromisoformat(capture['started_at_utc']).timestamp() * 1e9)
    pairs = max(2, min(MAX_PAIRS, int(capture['clip_duration_seconds'])))
    thermal = capture.get('thermal_enabled')
    pair_rows, frame_rows, thermal_rows = [], [], []
    for side in ('left', 'right'):
        (folder / 'frames' / side).mkdir(parents=True, exist_ok=True)
    if thermal:
        (folder / 'frames' / 'thermal').mkdir(parents=True, exist_ok=True)
    for index in range(pairs):
        ns = started_ns + index * 1_000_000_000
        name = f'frame_{index:06d}.jpg'
        for side in ('left', 'right'):
            (folder / 'frames' / side / name).write_bytes(b'\xff\xd8simulated\xff\xd9')
            frame_rows.append({'side': side, 'file': f'frames/{side}/{name}', 'source_pts_ns': index * 10**9,
                               'capture_utc_ns': ns, 'time_bucket': index, 'paired': True})
        pair_rows.append({'pair_index': index, 'nominal_time_seconds': index, 'left_file': f'frames/left/{name}',
                          'right_file': f'frames/right/{name}', 'left_capture_utc_ns': ns,
                          'right_capture_utc_ns': ns + 2000, 'stereo_skew_ns': 2000, 'pair_capture_utc_ns': ns,
                          'imu_before_index': index * 2, 'imu_after_index': index * 2 + 1,
                          'imu_gap_ns': 5_000_000, 'stereo_synced': True, 'imu_bracketed': True})
        if thermal:
            raw, preview, color = (f'frames/thermal/frame_{index:06d}{suffix}'
                                   for suffix in ('.raw', '.png', '_color.png'))
            (folder / raw).write_bytes(b'\x00' * (256 * 192 * 2))  # 16-bit grid
            (folder / preview).write_bytes(b'\x89PNG simulated')
            (folder / color).write_bytes(b'\x89PNG simulated color')
            thermal_rows.append({'pair_index': index, 'raw_file': raw, 'preview_file': preview, 'color_file': color,
                                 'thermal_capture_utc_ns': ns, 'thermal_skew_ns': 20_000_000,
                                 'thermal_synced': True, 'thermal_status': 'ok'})
    write_csv(folder / 'pairs.csv', pair_rows)
    write_csv(folder / 'frames.csv', frame_rows)
    report = {'schema_version': 1, 'left_images': pairs, 'right_images': pairs, 'pairs': pairs,
              'unpaired_left_images': 0, 'unpaired_right_images': 0,
              'pairs_exceeding_stereo_skew_limit': 0, 'pairs_without_close_imu_bracket': 0,
              'stereo_skew_limit_ns': 5_000_000, 'max_imu_gap_ns': 20_000_000,
              'light_samples': pairs * 2, 'pairs_with_light': pairs}
    if thermal:
        write_csv(folder / 'thermal.csv', thermal_rows)
        c.atomic_json(folder / 'thermal.json', {'device': str(THERMAL_DEVICE), 'simulated': True})
        report['pairs_without_thermal'] = 0
    c.atomic_json(folder / 'sync_report.json', report)
    names = ['capture.json', 'pairs.csv', 'frames.csv', 'sync_report.json', 'imu.csv', 'light.csv']
    if thermal:
        names += ['thermal.csv', 'thermal.json']
    files = [folder / n for n in names] + sorted((folder / 'frames').rglob('*')) + sorted((folder / 'video').rglob('*'))
    lines = sorted(f'{c.sha256(p)}  {p.relative_to(folder).as_posix()}' for p in files if p.is_file())
    (folder / 'SHA256SUMS').write_text('\n'.join(lines) + '\n')
    (folder / '.extraction_complete').touch()
    if not (folder / '.mode_local').exists():
        (folder / '.transfer_pending').touch()


def write_csv(path, rows):
    with path.open('w', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def tick():
    """Advance the simulation: recording rows, extraction and handoff."""
    with Lock():
        c.SESSIONS.mkdir(parents=True, exist_ok=True)
        now = time.time()
        recording = c.load_json(RECORDING)
        if recording:
            partial = c.SESSIONS / f".{recording['session_id']}.partial"
            recording['last_row'] = append_rows(partial, recording['last_row'], now)
            c.atomic_json(RECORDING, recording)
        else:
            write_live_telemetry()
        for folder in c.SESSIONS.iterdir():
            timeline = c.load_json(folder / '.mock_timeline.json')
            if not timeline:
                continue
            if not (folder / '.extraction_complete').exists():
                if now - timeline['captured_at'] >= EXTRACT_SECONDS:
                    extract(folder)
                    timeline['extracted_at'] = now
                    c.atomic_json(folder / '.mock_timeline.json', timeline)
            elif ((folder / '.transfer_pending').exists()
                  and now - timeline.get('extracted_at', 0) >= HANDOFF_SECONDS):
                upload_sessions.process_session(folder, DATA)


# --- Previews ---------------------------------------------------------------

def svg_image(label, colors, width=640, height=360):
    stamp = time.strftime('%H:%M:%S')
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}">'
           f'<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
           f'<stop offset="0" stop-color="{colors[0]}"/><stop offset="1" stop-color="{colors[1]}"/>'
           f'</linearGradient></defs><rect width="100%" height="100%" fill="url(#g)"/>'
           f'<text x="50%" y="46%" fill="#fff" font-family="sans-serif" font-size="{height // 9}" '
           f'text-anchor="middle">{label}</text><text x="50%" y="62%" fill="#fff" font-family="monospace" '
           f'font-size="{height // 14}" text-anchor="middle">simulated · {stamp}</text></svg>')
    return 'data:image/svg+xml;base64,' + base64.b64encode(svg.encode()).decode('ascii')


def mock_preview():
    if c.active():
        return {'online': True, 'recording_active': True,
                'error': 'Preview paused while recording is active', 'images': {}, 'errors': {}}
    s = scenario()
    images, errors = {}, {}
    cameras = int(s['cameras'])
    for index, (name, colors) in enumerate((('left', ('#1f6f8b', '#99c24d')), ('right', ('#2c3e50', '#4ca1af')))):
        if index < cameras:
            images[name] = svg_image(name.capitalize() + ' camera', colors)
        else:
            errors[name] = f'{name.capitalize()} camera timed out (no frames received)'
    if s['thermal']:
        images['thermal'] = svg_image('Thermal', ('#28004f', '#fb8c1c'), 256, 192)
    else:
        errors['thermal'] = 'Thermal disabled or device missing'
    return {'online': True, 'recording_active': False, 'captured_at': time.time(),
            'images': images, 'errors': errors}


c.start = mock_start
c.stop = mock_stop
c.preview = mock_preview
c.poweroff = lambda: ({'error': 'Stop the active recording before shutting down HALO'} if c.active()
                      else {'shutting_down': True, 'delay_seconds': 2, 'simulated': True})


# --- Seed data ----------------------------------------------------------------

def seed():
    """Create two finished sessions once: one handed over to SENSE, one local-only."""
    marker = DATA / '.mock_seeded'
    if marker.exists():
        return
    c.SESSIONS.mkdir(parents=True, exist_ok=True)
    base = time.time() - 3 * 3600
    for offset, duration, mode in ((0, 42, 'standard'), (1800, 25, 'sfm_local')):
        started = base + offset
        session_id = time.strftime('%Y%m%d_%H%M%S_halo', time.localtime(started))
        partial = c.SESSIONS / f'.{session_id}.partial'
        (partial / 'video').mkdir(parents=True, exist_ok=True)
        (partial / 'imu.csv').write_text(','.join(IMU_FIELDS) + '\n')
        (partial / 'light.csv').write_text(','.join(LIGHT_FIELDS) + '\n')
        append_rows(partial, started, started + duration)
        recording = {'session_id': session_id, 'started_at': started, 'last_row': started + duration,
                     'mode': mode, 'thermal': True}
        c.atomic_json(RECORDING, recording)
        real_time = time.time
        time.time = lambda: started + duration
        try:
            finalize(recording)
        finally:
            time.time = real_time
        folder = c.SESSIONS / session_id
        extract(folder)
        if mode == 'standard':
            upload_sessions.process_session(folder, DATA)
        (folder / '.mock_timeline.json').unlink()
    c.atomic_json(c.STATE, {'stage': 'idle'})
    marker.touch()


def main():
    request = os.environ.get('SSH_ORIGINAL_COMMAND', '').split()
    if not scenario()['halo_online']:
        sys.stderr.write('simulated: HALO is offline (scenario.json halo_online=false)\n')
        raise SystemExit(1)
    try:
        tick()
    except Exception as exc:  # the simulation must never break a status call
        sys.stderr.write(f'simulation tick failed: {exc}\n')
    sys.argv = ['controller.py', *request]
    c.main()


if __name__ == '__main__':
    if sys.argv[1:] == ['seed']:
        seed()
    else:
        try:
            main()
        except SystemExit:
            raise
        except Exception as exc:
            print(json.dumps({'error': str(exc)}))
            raise SystemExit(1)
