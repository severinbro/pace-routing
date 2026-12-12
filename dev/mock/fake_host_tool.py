#!/usr/bin/env python3
"""Stand-in for the Pi's vcgencmd and the host's dbus-send in the local test environment.

web_entrypoint.py installs this file as /usr/local/bin/vcgencmd and
/usr/local/bin/dbus-send in the dev web container. It answers the calls
data_cube/views.py makes (PMIC voltage, throttling, NTP state, power off and
reboot) from dev/mock/scenario.json. Power off and reboot only print a note.
"""
import json
import os
from pathlib import Path
import sys

SCENARIO_FILE = Path(os.environ.get('MOCK_SCENARIO', '/app/dev/mock/scenario.json'))


def scenario():
    try:
        data = json.loads(SCENARIO_FILE.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        data = {}
    return {'ext5v_volts': 5.12, 'throttled': '0x0', 'ntp_synced': True, **data}


def vcgencmd(args):
    s = scenario()
    if args[:1] == ['pmic_read_adc']:
        print(f"     EXT5V_V volt(24)={float(s['ext5v_volts']):.8f}V")
    elif args[:1] == ['get_throttled']:
        print(f"throttled={s['throttled']}")
    else:
        return 1
    return 0


def dbus_send(args):
    s = scenario()
    text = ' '.join(args)
    if 'NTPSynchronized' in text:
        print(f"   variant       boolean {'true' if s['ntp_synced'] else 'false'}")
    elif 'ServerName' in text:
        print('   variant       string "ntp.ubuntu.com"' if s['ntp_synced'] else '   variant       string ""')
    elif 'NTPMessage' in text:
        if not s['ntp_synced']:
            return 1
        # leap, version, mode, stratum, precision; then root delay/dispersion, t1..t4, packets, jitter
        numbers = [('uint32', 0), ('uint32', 4), ('uint32', 4), ('uint32', 2), ('int32', -25),
                   ('uint64', 8000), ('uint64', 12000), ('uint64', 1_000_000), ('uint64', 1_012_000),
                   ('uint64', 1_012_100), ('uint64', 1_024_000), ('uint64', 42), ('uint64', 900)]
        print('   variant       struct {')
        for kind, value in numbers:
            print(f'         {kind} {value}')
        print('      }')
    elif '.CanPowerOff' in text or '.CanReboot' in text:
        print('   string "yes"')
    elif '.PowerOff' in text or '.Reboot' in text:
        action = 'power off' if '.PowerOff' in text else 'reboot'
        print(f'simulated: the Pi would {action} now', file=sys.stderr)
    else:
        return 1
    return 0


if __name__ == '__main__':
    name = Path(sys.argv[0]).name
    tool = vcgencmd if name == 'vcgencmd' else dbus_send
    raise SystemExit(tool(sys.argv[1:]))
