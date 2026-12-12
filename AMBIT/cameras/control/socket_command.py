#!/usr/bin/env python3
"""Run one camera controller command for a connection on the control socket.

systemd's ambit-control.socket (Accept=yes) starts this once per connection,
with the connection on stdin and stdout; the dashboard service is the client.

Request: one line with the command, e.g. ``status`` or ``export ID full``.
check_command.sh validates it (passed in AMBIT_CONTROL_REQUEST) and runs
controller.py.

Response: one header line ``<exit code> <stderr message>``, then the
command's stdout. ``export`` streams: its header (code 0) is sent as soon as
the first bytes arrive. If it produces no output, the header carries the
exit code and error message instead.
"""
import os
from pathlib import Path
import shutil
import subprocess
import sys

CHECK_COMMAND = Path(__file__).resolve().with_name('check_command.sh')
MAX_REQUEST_BYTES = 512
FIRST_CHUNK = 65536


def read_request(stream):
    line = stream.readline(MAX_REQUEST_BYTES + 1)
    if not line.endswith(b'\n') or len(line) > MAX_REQUEST_BYTES:
        return None
    try:
        request = line.decode('ascii').strip()
    except UnicodeDecodeError:
        return None
    return request or None


def header(code, message=''):
    message = ' '.join(message.split())[:300]
    return f'{code} {message}\n'.encode('utf-8')


def serve(stdin, stdout, command=None):
    request = read_request(stdin)
    if request is None:
        stdout.write(header(2, 'invalid request'))
        stdout.flush()
        return 2
    env = dict(os.environ, AMBIT_CONTROL_REQUEST=request)
    with subprocess.Popen(command or ['/bin/bash', str(CHECK_COMMAND)],
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, env=env) as proc:
        if request.split(' ', 1)[0] == 'export':
            first = proc.stdout.read(FIRST_CHUNK)
            if first:
                stdout.write(header(0))
                stdout.write(first)
                shutil.copyfileobj(proc.stdout, stdout, 262144)
                stdout.flush()
                proc.stderr.read()
                return proc.wait()
        body, errors = proc.communicate()
    stdout.write(header(proc.returncode, errors.decode('utf-8', 'replace')))
    stdout.write(body)
    stdout.flush()
    return proc.returncode


if __name__ == '__main__':
    try:
        serve(sys.stdin.buffer, sys.stdout.buffer)
    except BrokenPipeError:
        pass
