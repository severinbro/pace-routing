#!/usr/bin/env python3
"""Control socket for the local test environment.

Stands in for systemd's ambit-control.socket: it listens on the same Unix
socket path and answers each connection with the real
AMBIT/cameras/control/socket_command.py, which runs the simulated controller
(camera_controller.py) instead of check_command.sh.
"""
import os
from pathlib import Path
import socketserver
import subprocess
import sys

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(REPO / 'AMBIT/cameras/control'))
import socket_command  # noqa: E402

SOCKET = Path(os.environ.get('CONTROL_SOCKET', '/run/ambit-control/control.sock'))
COMMAND = [sys.executable, str(HERE / 'camera_controller.py')]


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        try:
            socket_command.serve(self.rfile, self.wfile, command=COMMAND)
        except (BrokenPipeError, ConnectionResetError):
            pass


def main():
    if subprocess.run([*COMMAND, 'seed']).returncode:
        print('Seeding example sessions failed; continuing without them', flush=True)
    SOCKET.parent.mkdir(parents=True, exist_ok=True)
    SOCKET.unlink(missing_ok=True)
    with socketserver.ThreadingUnixStreamServer(str(SOCKET), Handler) as server:
        os.chmod(SOCKET, 0o666)
        print(f'Simulated camera controller listening on {SOCKET}', flush=True)
        server.serve_forever()


if __name__ == '__main__':
    main()
