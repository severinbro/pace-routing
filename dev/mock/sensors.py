#!/usr/bin/env python3
"""Simulated SENSE sensor worker for the local test environment.

Publishes the same Redis keys as sensor_manager.py: the latest snapshot in
``sensor_measurements`` every second and a 5-second average on
``sensor_db_queue``, which the real sensor-db-writer stores while a
recording runs. The values walk slowly around plausible outdoor readings;
the GNSS fix moves along a loop in Mainz. dev/mock/scenario.json switches
the worker off (sensors_online), the T/RH source and the GNSS fix.
"""
import json
import math
import os
from pathlib import Path
import random
import time

import redis

SCENARIO_FILE = Path(os.environ.get('MOCK_SCENARIO', Path(__file__).with_name('scenario.json')))
CENTER = (49.9990, 8.2460)  # Mainz, near the main station


def scenario():
    try:
        data = json.loads(SCENARIO_FILE.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        data = {}
    return {'sensors_online': True, 'temp_humidity_sensor': 'SHT45', 'gnss_fix': True, **data}


def snapshot(now, s):
    angle = now / 120
    lat = CENTER[0] + 0.0015 * math.sin(angle)
    lon = CENTER[1] + 0.0022 * math.cos(angle)
    fix = bool(s['gnss_fix'])
    return {
        'lat': round(lat + 0.00002, 7) if fix else None, 'lon': round(lon - 0.00002, 7) if fix else None,
        'alt': 92.0 if fix else None, 'sats': 0, 'accuracy': 4.8 if fix else None,
        'sensor_lat': round(lat, 7) if fix else 0.0, 'sensor_lon': round(lon, 7) if fix else 0.0,
        'sensor_alt': 91.4 if fix else 0.0, 'sensor_sats': random.randint(9, 14) if fix else 0,
        'tempC': round(21.5 + 2 * math.sin(now / 600) + random.uniform(-0.05, 0.05), 2),
        'preshPa': round(1004.2 + 0.3 * math.sin(now / 900), 2),
        'humRH': round(48 + 6 * math.cos(now / 700) + random.uniform(-0.2, 0.2), 2),
        'th_sensor': s['temp_humidity_sensor'],
        'aqi': 2 if math.sin(now / 300) < 0.6 else 3,
        'tvoc': int(180 + 90 * math.sin(now / 240) + random.uniform(-10, 10)),
        'eco2': int(620 + 150 * math.sin(now / 260) + random.uniform(-15, 15)),
        'pm1': max(0, int(4 + 2 * math.sin(now / 90) + random.uniform(-1, 1))),
        'pm25': max(0, int(7 + 3 * math.sin(now / 90) + random.uniform(-1, 1))),
        'pm10': max(0, int(11 + 4 * math.sin(now / 90) + random.uniform(-1, 1))),
        'noise': round(55 + 8 * math.sin(now / 45) + random.uniform(-3, 3), 1),
    }


def main():
    r = redis.Redis(host=os.environ.get('PACE_REDIS_HOST', 'redis'), port=6379, db=0)
    print('Simulated SENSE sensor worker running', flush=True)
    window = []
    while True:
        s = scenario()
        try:
            if not s['sensors_online']:
                r.delete('sensor_measurements')
                window = []
            else:
                data = snapshot(time.time(), s)
                r.set('sensor_measurements', json.dumps(data))
                window.append(data)
                if len(window) == 5:
                    averaged = dict(data)
                    for key in ('pm1', 'pm25', 'pm10'):
                        averaged[key] = round(sum(item[key] for item in window) / 5)
                    averaged['noise'] = round(sum(item['noise'] for item in window) / 5, 1)
                    r.rpush('sensor_db_queue', json.dumps(averaged))
                    window = []
        except redis.RedisError as exc:
            print(f'Redis unavailable: {exc}', flush=True)
        time.sleep(1)


if __name__ == '__main__':
    main()
