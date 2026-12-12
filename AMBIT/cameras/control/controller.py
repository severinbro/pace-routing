#!/usr/bin/env python3
"""AMBIT camera controller. The dashboard reaches it only through the control
socket (config/ambit-control.socket), which runs check_command.sh."""
import base64
import concurrent.futures
import csv
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import pwd
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time

# ROOT is AMBIT/; camera data lives in AMBIT/data/cameras/.
ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / 'data' / 'cameras'
SESSIONS = DATA / 'sessions'
STATE = DATA / 'ui-state.json'
STOP = DATA / '.ui_stop'
LIVE_TELEMETRY = DATA / 'live-telemetry.json'
MODE_FILE = DATA / 'mode.json'
VALID_MODES = ('standard', 'sfm_local')
EXPORTABLE_ARTIFACTS = (
    'pairs.csv',
    'frames.csv',
    'imu.csv',
    'light.csv',
    'thermal.csv',
    'sync_report.json',
    'capture.json',
)
UNIT = 'halo-ui-record'
MIN_START = 5 * 1024**3
MIN_RUNNING = 4 * 1024**3
SESSION_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]*\Z')


def run(*args, timeout=12):
    return subprocess.run(args, text=True, capture_output=True, timeout=timeout)


def active():
    return run('sudo', '-n', 'systemctl', 'is-active', UNIT).stdout.strip() in ('active', 'activating')


def load_json(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def atomic_json(path, value):
    tmp = path.with_name('.' + path.name + '.tmp')
    tmp.write_text(json.dumps(value) + '\n')
    tmp.replace(path)


def current_mode():
    data = load_json(MODE_FILE)
    mode = data.get('mode')
    # 'live_semseg' predates the removal of live segmentation; it meant 'standard'.
    return mode if mode in VALID_MODES else 'standard'


def set_mode(mode):
    if mode not in VALID_MODES:
        return {'error': f'Unsupported mode: {mode}'}
    if active():
        return {'error': 'Stop the active recording before changing mode', 'mode': current_mode()}
    DATA.mkdir(parents=True, exist_ok=True)
    atomic_json(MODE_FILE, {'mode': mode, 'updated_at': time.time()})
    # Only the mode: the Controller page polls the full status separately.
    return {'mode': mode}


def read_live_telemetry(max_age=5.0):
    payload = load_json(LIVE_TELEMETRY)
    updated_at = payload.get('updated_at')
    if not isinstance(updated_at, (int, float)):
        return {}
    if time.time() - float(updated_at) > max_age:
        return {}
    return payload


def probe_i2c(address, bus_num=1):
    try:
        with open(f'/dev/i2c-{bus_num}', 'rb', buffering=0) as bus:
            fcntl.ioctl(bus.fileno(), 0x0703, address)
            return bool(bus.read(1))
    except OSError:
        return False


def _load_capture_env():
    config = {}
    env_file = ROOT / 'config/capture.env'
    if env_file.is_file():
        for line in env_file.read_text(encoding='utf-8').splitlines():
            if '=' in line and not line.startswith('#'):
                key, value = line.split('=', 1)
                config[key] = value
    return config


def _time_sync_info():
    synced = run('timedatectl', 'show', '-p', 'NTPSynchronized', '--value').stdout.strip() == 'yes'
    delay = offset = server = None
    ts_out = run('timedatectl', 'timesync-status', timeout=5).stdout
    for line in ts_out.splitlines():
        if ':' not in line:
            continue
        key, val = line.split(':', 1)
        key = key.strip()
        val = val.strip()
        if key == 'Delay':
            delay = val
        elif key == 'Offset':
            offset = val
        elif key == 'Server':
            server = val
    parts = ['NTP']
    if synced:
        if delay:
            parts.append(f'Delay {delay}')
        if offset:
            parts.append(f'Offset {offset}')
    else:
        parts.append('unsynced')
    return {
        'ok': synced,
        'detail': ' · '.join(parts),
        'delay': delay,
        'offset': offset,
        'server': server,
    }


def _power_info():
    adc_out = run('vcgencmd', 'pmic_read_adc', timeout=5).stdout
    ext5v = None
    m = re.search(r'EXT5V_V\s+volt\(\d+\)=([0-9.]+)V', adc_out)
    if m:
        try:
            ext5v = round(float(m.group(1)), 2)
        except ValueError:
            ext5v = None

    thr_out = run('vcgencmd', 'get_throttled', timeout=5).stdout.strip()
    thr_val = None
    m_thr = re.search(r'throttled=0x([0-9a-fA-F]+)', thr_out)
    if m_thr:
        try:
            thr_val = int(m_thr.group(1), 16)
        except ValueError:
            thr_val = None

    undervolt_now = bool(thr_val is not None and (thr_val & 0x1))
    undervolt_past = bool(thr_val is not None and (thr_val & 0x10000))
    low_voltage = bool(ext5v is not None and ext5v < 4.75)
    ok = not (undervolt_now or undervolt_past or low_voltage)

    parts = []
    if ext5v is not None:
        parts.append(f'{ext5v:.2f} V')
    if undervolt_now or low_voltage:
        parts.append('Undervoltage (< 4.75 V)')
    elif undervolt_past:
        parts.append('Undervoltage occurred since boot')
    elif thr_val is not None and (thr_val & 0xE):
        parts.append('Thermal/freq throttled')
    elif ext5v is not None or thr_val is not None:
        parts.append('OK')
    else:
        parts.append('PMIC unavailable')

    return {
        'ok': ok,
        'detail': ' · '.join(parts),
        'ext5v_v': ext5v,
        'throttled': f'0x{thr_val:x}' if thr_val is not None else None,
    }


V4L_CLASS = Path('/sys/class/video4linux')


def camera_sensors():
    """Image sensors bound by the kernel (e.g. 'imx477 10-001a'), read from sysfs.

    Never use libcamera (rpicam-hello --list-cameras) here. readiness() runs
    on every status poll and right after Start, and a second libcamera camera
    manager resets the media links of a camera that capture is configuring:
    its stream start then fails with rp1-cfe "Failed to start media pipeline:
    -32" (Broken pipe), most often on the slow first start after a boot.
    """
    sensors = []
    for name_file in sorted(V4L_CLASS.glob('v4l-subdev*/name')):
        try:
            name = name_file.read_text().strip()
        except OSError:
            continue
        # I²C sensor subdevs are named '<driver> <bus>-<addr>'; csi2/pisp-fe are not.
        if re.fullmatch(r'\S+ \d+-[0-9a-f]{4}', name):
            sensors.append(name)
    return sensors


def readiness():
    config = _load_capture_env()
    camera_count = len(camera_sensors())
    thermal = config.get('THERMAL_DEVICE', '')
    free = shutil.disk_usage(DATA).free
    live = read_live_telemetry(max_age=3.0)
    imu_bus = int(config.get('IMU_I2C_BUS', '1'))
    light_bus = int(config.get('LIGHT_I2C_BUS', '1'))
    live_imu_ok = isinstance(live.get('imu'), dict) and live['imu'].get('utc_ns') is not None
    live_light_ok = isinstance(live.get('light'), dict) and live['light'].get('lux') is not None
    checks = {
        'stereo_cameras': {'ok': camera_count >= 2, 'detail': f'{camera_count} of 2 detected'},
        'imu': {'ok': config.get('IMU_ENABLED') == 'true' and (live_imu_ok or probe_i2c(int(config.get('IMU_ADDRESS', '0x4a'), 0), imu_bus)), 'detail': f'BNO085 I²C bus {imu_bus}'},
        'light': {'ok': config.get('LIGHT_ENABLED') == 'true' and (live_light_ok or probe_i2c(int(config.get('LIGHT_ADDRESS', '0x23'), 0), light_bus)), 'detail': f'BH1750 I²C bus {light_bus}'},
        'thermal': _thermal_check(config),
        'time_sync': _time_sync_info(),
        'power': _power_info(),
        'disk': {'ok': free >= MIN_START, 'detail': f'{free / 1024**3:.1f} GiB free; 5 GiB required'},
    }
    # Checks marked required=False are advisory: they are shown, but never block Start.
    return {'ready': all(v['ok'] or v.get('required') is False for v in checks.values()),
            'checks': checks, 'free_bytes': free, 'stop_reserve_bytes': MIN_RUNNING}


def _thermal_check(config):
    """Thermal is optional: capture_stereo.sh records stereo without it."""
    if config.get('THERMAL_ENABLED', 'true').strip().lower() != 'true':
        return {'ok': False, 'required': False, 'detail': 'Disabled (THERMAL_ENABLED=false)'}
    device = config.get('THERMAL_DEVICE', '').strip()
    if not device:
        return {'ok': False, 'required': False, 'detail': 'No THERMAL_DEVICE configured; recording without thermal'}
    if not Path(device).exists():
        return {'ok': False, 'required': False, 'detail': 'USB thermal camera not detected; recording without thermal'}
    return {'ok': True, 'required': False, 'detail': 'USB thermal camera detected'}


def session_info(path):
    report = load_json(path / 'sync_report.json')
    capture = load_json(path / 'capture.json')
    if path.name.startswith('.') and path.name.endswith('.partial'):
        stage = 'incomplete'
    elif (path / '.transfer_complete').exists():
        stage = 'transferred'
    elif (path / '.transfer_pending').exists():
        stage = 'uploading'
    elif (path / '.extraction_complete').exists():
        stage = 'local_only' if (path / '.mode_local').exists() else 'extracted'
    elif (path / '.capture_complete').exists():
        stage = 'extracting'
    else:
        stage = 'recording'
    total_bytes = 0
    try:
        total_bytes = sum(f.stat().st_size for f in path.rglob('*') if f.is_file() and not f.is_symlink())
    except OSError:
        total_bytes = 0
    artifacts = [name for name in EXPORTABLE_ARTIFACTS if (path / name).is_file()]
    return {'id': path.name.lstrip('.').removesuffix('.partial'), 'stage': stage,
            'mode': 'sfm_local' if (path / '.mode_local').exists() else 'standard',
            'size_bytes': total_bytes,
            'artifacts': artifacts,
            'sync': report, 'capture': capture,
            'raw_video_present': any((path / 'video').glob('*.mkv')) if (path / 'video').exists() else False,
            'images_on_halo': any((path / 'frames').rglob('*')) if (path / 'frames').exists() else False,
            'transfer_receipt': load_json(path / '.transfer_complete')}


def sessions():
    return [session_info(p) for p in sorted(SESSIONS.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True) if p.is_dir()][:50]


def _tail_csv_row(path):
    """Read the CSV header and last non-empty row without loading large files."""
    if not path.is_file():
        return None
    try:
        with path.open('rb') as stream:
            header_line = stream.readline().decode('utf-8', 'replace').strip()
            if not header_line:
                return None
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            seek_pos = max(0, size - 4096)
            stream.seek(seek_pos)
            tail_lines = [line.strip() for line in stream.read().decode('utf-8', 'replace').splitlines() if line.strip()]
    except OSError:
        return None
    if not tail_lines:
        return None
    last_line = tail_lines[-1]
    if last_line == header_line:
        return None
    try:
        rows = list(csv.DictReader([header_line, last_line]))
        return rows[0] if rows else None
    except csv.Error:
        return None


def _float_or_none(value):
    try:
        num = float(value)
        return num if math.isfinite(num) else None
    except (TypeError, ValueError):
        return None


def _quat_to_euler_deg(qi, qj, qk, qr):
    if None in (qi, qj, qk, qr):
        return None, None, None
    norm = math.sqrt(qi * qi + qj * qj + qk * qk + qr * qr)
    if norm == 0.0:
        return None, None, None
    x, y, z, w = qi / norm, qj / norm, qk / norm, qr / norm
    r20 = 2.0 * (x * z - y * w)
    r21 = 2.0 * (y * z + x * w)
    r22 = 1.0 - 2.0 * (x * x + y * y)
    r10 = 2.0 * (x * y + z * w)
    r00 = 1.0 - 2.0 * (y * y + z * z)
    sy = max(-1.0, min(1.0, -r20))
    return round(math.degrees(math.asin(sy)), 2), round(math.degrees(math.atan2(r21, r22)), 2), round(math.degrees(math.atan2(r10, r00)), 2)


def telemetry():
    """Return latest BNO085 IMU and BH1750 light readings."""
    is_live = active()
    candidates = []
    if SESSIONS.is_dir():
        dirs = [p for p in SESSIONS.iterdir() if p.is_dir()]
        dirs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        if is_live:
            partials = [p for p in dirs if p.name.startswith('.') and p.name.endswith('.partial')]
            candidates = partials + [p for p in dirs if p not in partials]
        else:
            candidates = dirs

    imu_data = None
    light_data = None
    if not is_live:
        live = read_live_telemetry(max_age=5.0)
        if isinstance(live.get('imu'), dict):
            imu_data = dict(live['imu'])
            imu_data.setdefault('source', 'live_idle')
        if isinstance(live.get('light'), dict):
            light_data = dict(live['light'])
            light_data.setdefault('source', 'live_idle')

    source_mode = 'live_recording' if is_live else 'latest_session'
    if imu_data is None or light_data is None:
        for folder in candidates[:10]:
            sid = folder.name.lstrip('.').removesuffix('.partial')
            if imu_data is None:
                row = _tail_csv_row(folder / 'imu.csv')
                if row:
                    qi = _float_or_none(row.get('quat_i'))
                    qj = _float_or_none(row.get('quat_j'))
                    qk = _float_or_none(row.get('quat_k'))
                    qr = _float_or_none(row.get('quat_real'))
                    pitch, roll, yaw = _quat_to_euler_deg(qi, qj, qk, qr)
                    imu_data = {
                        'session_id': sid,
                        'source': source_mode,
                        'utc_ns': int(row['utc_ns']) if str(row.get('utc_ns', '')).isdigit() else None,
                        'accel_x': _float_or_none(row.get('accel_x_m_s2')),
                        'accel_y': _float_or_none(row.get('accel_y_m_s2')),
                        'accel_z': _float_or_none(row.get('accel_z_m_s2')),
                        'gyro_x': _float_or_none(row.get('gyro_x_rad_s')),
                        'gyro_y': _float_or_none(row.get('gyro_y_rad_s')),
                        'gyro_z': _float_or_none(row.get('gyro_z_rad_s')),
                        'pitch_deg': pitch,
                        'roll_deg': roll,
                        'yaw_deg': yaw,
                    }
            if light_data is None:
                row = _tail_csv_row(folder / 'light.csv')
                if row:
                    light_data = {
                        'session_id': sid,
                        'source': source_mode,
                        'utc_ns': int(row['utc_ns']) if str(row.get('utc_ns', '')).isdigit() else None,
                        'lux': _float_or_none(row.get('lux')),
                    }
            if imu_data is not None and light_data is not None:
                break

    return {
        'imu': imu_data,
        'light': light_data,
    }


def _read_cpu_times():
    try:
        line = Path('/proc/stat').read_text().splitlines()[0]
        parts = [int(v) for v in line.split()[1:9]]
        idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
        return sum(parts), idle
    except (OSError, IndexError, ValueError):
        return None


def system_metrics():
    cpu_pct = None
    t1 = _read_cpu_times()
    if t1 is not None:
        time.sleep(0.12)
        t2 = _read_cpu_times()
        if t2 is not None and t2[0] > t1[0]:
            total_d = t2[0] - t1[0]
            idle_d = t2[1] - t1[1]
            cpu_pct = round(max(0.0, min(100.0, 100.0 * (total_d - idle_d) / total_d)), 1)

    mem_total = mem_avail = None
    try:
        for line in Path('/proc/meminfo').read_text().splitlines():
            if line.startswith('MemTotal:'):
                mem_total = int(line.split()[1]) * 1024
            elif line.startswith('MemAvailable:'):
                mem_avail = int(line.split()[1]) * 1024
    except (OSError, ValueError):
        pass
    mem_used = (mem_total - mem_avail) if (mem_total and mem_avail is not None) else None
    mem_pct = round(100.0 * mem_used / mem_total, 1) if (mem_total and mem_used is not None) else None

    try:
        du = shutil.disk_usage(DATA if DATA.exists() else ROOT)
        disk_total, disk_used, disk_free = du.total, du.used, du.free
        disk_pct = round(100.0 * disk_used / disk_total, 1) if disk_total else None
    except OSError:
        disk_total = disk_used = disk_free = disk_pct = None

    temp_c = None
    try:
        temp_c = round(int(Path('/sys/class/thermal/thermal_zone0/temp').read_text().strip()) / 1000.0, 1)
    except (OSError, ValueError):
        pass

    try:
        load_1m = round(os.getloadavg()[0], 2)
    except OSError:
        load_1m = None

    return {
        'cpu_percent': cpu_pct,
        'cpu_count': os.cpu_count(),
        'load_1m': load_1m,
        'cpu_temp_c': temp_c,
        'mem_total_bytes': mem_total,
        'mem_used_bytes': mem_used,
        'mem_percent': mem_pct,
        'disk_total_bytes': disk_total,
        'disk_used_bytes': disk_used,
        'disk_free_bytes': disk_free,
        'disk_percent': disk_pct,
    }


def status():
    state = load_json(STATE)
    running = active()
    items = sessions()
    if running:
        partials = [x for x in items if x['stage'] == 'incomplete']
        stage = 'finalizing' if STOP.exists() else 'recording'
        if partials:
            state['session_id'] = partials[0]['id']
    else:
        stage = state.get('stage', 'idle')
        if stage in ('recording', 'starting', 'finalizing'):
            stage = 'failed'
        elif stage == 'processing' and items:
            current = next((x for x in items if x['id'] == state.get('session_id')), items[0])
            stage = current['stage']
            if stage in ('transferred', 'local_only'):
                stage = 'idle'
                state['stage'] = 'idle'
                try:
                    atomic_json(STATE, state)
                except OSError:
                    pass
    return {'online': True, 'recording_active': running, 'stage': stage,
            'mode': current_mode(),
            'session_id': state.get('session_id'), 'stop_reason': state.get('stop_reason'),
            'error': state.get('error'), 'readiness': readiness(),
            'telemetry': telemetry(), 'system': system_metrics(), 'sessions': items}


def start():
    with (DATA / '.ui_control.lock').open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if active():
            return {'error': 'Recording already active', 'status': status()}
        ready = readiness()
        if not ready['ready']:
            return {'error': 'Cameras are not ready', 'status': status()}
        STOP.unlink(missing_ok=True)
        atomic_json(STATE, {'stage': 'starting', 'started_at': time.time()})
        run_user = os.environ.get('HALO_USER') or pwd.getpwuid(os.getuid()).pw_name
        command = ['sudo', '-n', 'systemd-run', '--unit=' + UNIT, '--collect',
                   '--property=WorkingDirectory=' + str(ROOT), '--uid=' + run_user,
                   '/usr/bin/python3', str(ROOT / 'cameras/control/runner.py')]
        result = run(*command, timeout=20)
        if result.returncode:
            atomic_json(STATE, {'stage': 'failed', 'error': result.stderr.strip()[:300]})
            return {'error': result.stderr.strip()[:300], 'status': status()}
        return {'status': status()}


def stop():
    if active():
        STOP.touch()
    return {'status': status()}


def sha256(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def cleanup(session_id, digest, manifest_hash):
    if (not SESSION_RE.fullmatch(session_id) or not re.fullmatch(r'[a-f0-9]{64}', digest)
            or not re.fullmatch(r'[a-f0-9]{64}', manifest_hash)):
        raise ValueError('invalid receipt parameters')
    folder = SESSIONS / session_id
    if not folder.is_dir() or folder.is_symlink():
        raise ValueError('session missing')
    if (folder / '.mode_local').exists():
        raise ValueError('session is marked local-only')
    receipt = load_json(folder / '.transfer_complete')
    if receipt and (receipt.get('session_id') != session_id or receipt.get('archive_sha256') != digest):
        raise ValueError('local receipt does not match the handoff receipt')
    if not (folder / '.extraction_complete').exists() or not (folder / 'sync_report.json').is_file():
        raise ValueError('processed session is incomplete')
    verified_marker = folder / '.sense_copy_verified'
    previously_verified = load_json(verified_marker)
    matched_marker = (previously_verified.get('session_id') == session_id
                      and previously_verified.get('archive_sha256') == digest
                      and previously_verified.get('manifest_sha256') == manifest_hash)
    if not matched_marker:
        sys.path.insert(0, str(ROOT / 'cameras/bin'))
        from upload_sessions import build_transfer_manifest, transfer_files
        # Match every processed byte against the handed-off copy's verified manifest.
        expected_manifest = build_transfer_manifest(folder, transfer_files(folder, include_video=False))
        if hashlib.sha256(expected_manifest).hexdigest() != manifest_hash:
            raise ValueError('processed files differ from the handed-off copy')
    manifest = folder / 'SHA256SUMS'
    if not manifest.is_file():
        raise ValueError('checksum manifest missing')
    retained = []
    video_entries = []
    for line in manifest.read_text().splitlines():
        expected, relative = line.split('  ', 1)
        target = folder / relative
        if target.resolve().parent != folder.resolve() and not target.resolve().is_relative_to(folder.resolve()):
            raise ValueError('unsafe manifest path')
        if not target.is_file() or target.is_symlink() or sha256(target) != expected:
            raise ValueError('local checksum verification failed: ' + relative)
        if relative in ('video/left.mkv', 'video/right.mkv'):
            video_entries.append(target)
        elif not relative.startswith('frames/'):
            retained.append(line)
    if video_entries and len(video_entries) != 2:
        raise ValueError('both videos must be present')
    # Replace the manifest first. A retry can then remove leftover video files.
    temporary = folder / '.SHA256SUMS.cleanup'
    temporary.write_text('\n'.join(retained) + '\n')
    temporary.replace(manifest)
    atomic_json(verified_marker, {'session_id': session_id, 'archive_sha256': digest,
                                  'manifest_sha256': manifest_hash})
    video_dir = folder / 'video'
    for side in ('left', 'right'):
        video = video_dir / f'{side}.mkv'
        if video.is_file() and video not in video_entries:
            video_entries.append(video)
    for video in video_entries:
        video.unlink()
    frames = folder / 'frames'
    had_images = frames.exists()
    if frames.exists():
        shutil.rmtree(frames)
    if not receipt:
        atomic_json(folder / '.transfer_complete', {'state': 'committed', 'session_id': session_id,
                    'archive_sha256': digest, 'confirmed_by': 'dashboard manifest comparison'})
    return {'cleaned': bool(video_entries) or had_images, 'session_id': session_id}


def _capture_preview_stream(name, cmd, out_path, timeout):
    try:
        proc = subprocess.run(cmd, text=True, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return name, None, f'{name.capitalize()} camera timed out (no frames received)'
    except OSError as exc:
        return name, None, str(exc)[:160]
    if proc.returncode == 0 and out_path.is_file() and out_path.stat().st_size > 0:
        encoded = base64.b64encode(out_path.read_bytes()).decode('ascii')
        return name, 'data:image/jpeg;base64,' + encoded, None
    err = (proc.stderr or proc.stdout).strip()[:160] or f'exit {proc.returncode}'
    return name, None, err


def preview():
    if active():
        return {'online': True, 'recording_active': True,
                'error': 'Preview paused while recording is active',
                'images': {}, 'errors': {}}

    DATA.mkdir(parents=True, exist_ok=True)
    lock_stream = (DATA / '.record.lock').open('a+')
    try:
        try:
            fcntl.flock(lock_stream.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return {'online': True, 'recording_active': True,
                    'error': 'Preview paused while recording is active',
                    'images': {}, 'errors': {}}
        if active():
            return {'online': True, 'recording_active': True,
                    'error': 'Preview paused while recording is active',
                    'images': {}, 'errors': {}}

        config = _load_capture_env()
        rotation = config.get('IMAGE_ROTATION', '180').strip() or '180'
        left_idx = config.get('LEFT_CAMERA_INDEX', '0').strip() or '0'
        right_idx = config.get('RIGHT_CAMERA_INDEX', '1').strip() or '1'
        thermal_enabled = config.get('THERMAL_ENABLED', 'true').strip().lower() == 'true'
        thermal_dev = config.get('THERMAL_DEVICE', '').strip()

        images = {}
        errors = {}
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            jobs = [
                ('left', [
                    'rpicam-still', '--camera', left_idx, '--rotation', rotation,
                    '--nopreview', '--timeout', '700', '--width', '640', '--height', '360',
                    '--quality', '75', '--output', str(tmp / 'left.jpg'),
                ], tmp / 'left.jpg', 10),
                ('right', [
                    'rpicam-still', '--camera', right_idx, '--rotation', rotation,
                    '--nopreview', '--timeout', '700', '--width', '640', '--height', '360',
                    '--quality', '75', '--output', str(tmp / 'right.jpg'),
                ], tmp / 'right.jpg', 10),
            ]
            if thermal_enabled and thermal_dev and Path(thermal_dev).exists():
                vf = 'crop=256:192:0:0,vflip,hflip' if rotation == '180' else 'crop=256:192:0:0'
                jobs.append((
                    'thermal',
                    [
                        'ffmpeg', '-y', '-loglevel', 'error', '-f', 'v4l2',
                        '-input_format', 'yuyv422', '-video_size', '256x384',
                        '-i', thermal_dev, '-frames:v', '1', '-vf', vf,
                        '-q:v', '4', str(tmp / 'thermal.jpg'),
                    ],
                    tmp / 'thermal.jpg',
                    3,
                ))
            else:
                errors['thermal'] = 'Thermal disabled or device missing'

            with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
                futures = [pool.submit(_capture_preview_stream, *job) for job in jobs]
                for fut in concurrent.futures.as_completed(futures):
                    name, data_uri, err = fut.result()
                    if data_uri is not None:
                        images[name] = data_uri
                    elif err:
                        errors[name] = err

        return {
            'online': True,
            'recording_active': False,
            'captured_at': time.time(),
            'images': images,
            'errors': errors,
        }
    finally:
        try:
            fcntl.flock(lock_stream.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        lock_stream.close()


def export_stream(session_id, kind, out_stream=None):
    if not SESSION_RE.fullmatch(session_id):
        raise ValueError('invalid session ID')
    folder = (SESSIONS / session_id).resolve()
    if folder.parent != SESSIONS.resolve() or not folder.is_dir() or folder.is_symlink():
        raise ValueError('session not found')
    out = out_stream if out_stream is not None else sys.stdout.buffer
    if kind in EXPORTABLE_ARTIFACTS:
        target = (folder / kind).resolve()
        if target.parent != folder or not target.is_file() or target.is_symlink():
            raise ValueError('artifact not found')
        with target.open('rb') as stream:
            shutil.copyfileobj(stream, out, length=1024 * 1024)
        out.flush()
        return
    if kind not in ('metadata', 'full', 'raw'):
        raise ValueError('unsupported export kind')
    with tarfile.open(fileobj=out, mode='w|') as bundle:
        for item in sorted(folder.rglob('*')):
            if not item.is_file() or item.is_symlink():
                continue
            rel = item.relative_to(folder)
            if any(part.startswith('.') for part in rel.parts):
                continue
            top = rel.parts[0]
            if top == 'logs':
                continue
            if kind == 'metadata' and top in ('frames', 'video'):
                continue
            if kind == 'full' and top == 'video':
                continue
            bundle.add(item, arcname=f'{session_id}/{rel.as_posix()}')
    out.flush()


def delete_session(session_id):
    """Permanently delete a finished camera session folder (videos, frames, manifests)."""
    if not SESSION_RE.fullmatch(session_id):
        raise ValueError('invalid session ID')
    folder = SESSIONS / session_id
    if folder.is_symlink() or folder.resolve().parent != SESSIONS.resolve():
        raise ValueError('invalid session path')
    if not folder.is_dir():
        return {'deleted': False, 'not_found': True, 'id': session_id}
    with (DATA / '.ui_control.lock').open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        stage = session_info(folder)['stage']
        if stage in ('recording', 'extracting'):
            return {'error': f'Session is still {stage}; wait until it has finished', 'id': session_id}
        if stage == 'uploading':
            return {'error': 'Session is being handed off; wait for the handoff to finish', 'id': session_id}
        if active() and load_json(STATE).get('session_id') == session_id:
            return {'error': 'Session belongs to the active recording', 'id': session_id}
        shutil.rmtree(folder)
    return {'deleted': True, 'id': session_id, 'stage': stage}


def poweroff():
    if active():
        return {'error': 'Stop the active recording before shutting down'}
    proc = run('sudo', '-n', '/usr/bin/systemd-run', '--unit=halo-ui-poweroff',
               '--on-active=2s', '/usr/bin/systemctl', 'poweroff')
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()[:160]
        return {'error': detail or 'Failed to schedule the poweroff'}
    return {'shutting_down': True, 'delay_seconds': 2}


def main():
    # check_command.sh passes one of these exact verbs; never evaluate a shell fragment.
    args = sys.argv[1:]
    if args == ['status']:
        result = status()
    elif args == ['sessions']:
        result = {'sessions': sessions()}
    elif args == ['telemetry']:
        result = {'online': True, 'recording_active': active(), 'telemetry': telemetry()}
    elif args == ['preview']:
        result = preview()
    elif args == ['start']:
        result = start()
    elif args == ['stop']:
        result = stop()
    elif args == ['poweroff']:
        result = poweroff()
    elif len(args) == 2 and args[0] == 'mode':
        result = set_mode(args[1])
    elif len(args) == 3 and args[0] == 'export':
        # stdout is the file body: any byte on it is streamed to the user as the
        # export. Report failures on stderr only, so the dashboard answers 404/503.
        try:
            export_stream(args[1], args[2])
        except Exception as exc:
            sys.stderr.write(str(exc)[:400] + '\n')
            raise SystemExit(1)
        return
    elif len(args) == 2 and args[0] == 'delete':
        result = delete_session(args[1])
    elif len(args) == 4 and args[0] == 'cleanup':
        result = cleanup(args[1], args[2], args[3])
    else:
        raise ValueError('unsupported operation')
    print(json.dumps(result))


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        print(json.dumps({'error': str(exc)}))
        raise SystemExit(1)
