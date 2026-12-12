#!/usr/bin/env python3
"""Start Django for the local test environment (see dev/README.md).

Installs the simulated vcgencmd and dbus-send, writes the internal token
for the dashboard service, applies migrations, creates
the local staff account and runs the auto-reloading development server.
"""
import os
from pathlib import Path
import secrets
import subprocess
import sys

APP = Path('/app')
TOOL = APP / 'dev/mock/fake_host_tool.py'


def install_fake_tools():
    # Strip CR so the shebang also works from a Windows checkout (CRLF).
    source = TOOL.read_bytes().replace(b'\r\n', b'\n')
    for name in ('vcgencmd', 'dbus-send'):
        target = Path('/usr/local/bin') / name
        target.write_bytes(source)
        target.chmod(0o755)
    # views.py uses the host D-Bus for power off/reboot only if its socket exists.
    socket = Path('/run/dbus/system_bus_socket')
    socket.parent.mkdir(parents=True, exist_ok=True)
    socket.touch()


def write_internal_token():
    """Shared with the dashboard service through the config volume."""
    token = Path(os.environ.get('HALO_INTERNAL_TOKEN_FILE', '/config/dashboard-internal.token'))
    if not token.is_file() or not token.read_text().strip():
        token.parent.mkdir(parents=True, exist_ok=True)
        token.write_text(secrets.token_urlsafe(32) + '\n')


def manage(*args):
    subprocess.run([sys.executable, 'manage.py', *args], cwd=APP, check=True)


def main():
    install_fake_tools()
    write_internal_token()
    for folder in ('incoming', 'staging', 'metrics'):
        (Path(os.environ.get('SENSE_DATA_DIR', '/data')) / folder).mkdir(parents=True, exist_ok=True)
    manage('migrate', '--noinput')
    user = os.environ.get('DEV_ADMIN_USER', 'dev')
    password = os.environ.get('DEV_ADMIN_PASSWORD', 'dev')
    manage('shell', '-c', (
        'from django.contrib.auth import get_user_model\n'
        'User = get_user_model()\n'
        f'u, _ = User.objects.get_or_create(username={user!r})\n'
        'u.is_staff = u.is_superuser = True\n'
        f'u.set_password({password!r})\n'
        'u.save()\n'))
    print(f'Local test environment: http://localhost:8000/login/ (user {user!r})', flush=True)
    os.execvp(sys.executable, [sys.executable, 'manage.py', 'runserver', '0.0.0.0:8000'])


if __name__ == '__main__':
    main()
