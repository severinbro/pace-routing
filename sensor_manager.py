import os
import signal
import time
import sys
import json
import redis
import numpy as np
import sounddevice as sd
from smbus2 import SMBus, i2c_msg

# PiicoDev Modules
from PiicoDev_BME280 import PiicoDev_BME280
from PiicoDev_ENS160 import PiicoDev_ENS160

# --- Initialization ---
print("----- Initialization -----")

PMSA_ADDR = 0x12
GPS_ADDR = 0x42
SHT45_ADDR = 0x44
SHT45_MEASURE_HIGH_PRECISION = 0xFD
# Docker restarts the worker after a failed start; wait a little first so a
# missing sensor does not turn into a tight restart loop.
INIT_RETRY_DELAY_SECONDS = 5
BYTES_AVAIL_REG = 0xFD
DATA_STREAM_REG = 0xFF

# 1. Setup Redis Connection
try:
    r = redis.Redis(host=os.environ.get('PACE_REDIS_HOST', 'redis'), port=6379, db=0)
    print("Connected to Redis.")
except Exception as e:
    print(f"Redis Connection Error: {e}")
    sys.exit(1)

# 2. Init Bus 1 for PiicoDev & SAM-M10Q GNSS (all on 3.3V).
# BME280 and ENS160 are required: without them the loop cannot build a
# snapshot, so exit and let Docker restart the worker.
try:
    # The PiicoDev library defaults to Bus 1 internally
    atmo = PiicoDev_BME280()
    air = PiicoDev_ENS160()
    print("I2C Bus 1 (PiicoDev Sensors) Initialized.")
except Exception as e:
    print(f"I2C Bus 1 Error: {e}. Retrying in {INIT_RETRY_DELAY_SECONDS}s via restart.")
    time.sleep(INIT_RETRY_DELAY_SECONDS)
    sys.exit(1)

try:
    gnss_bus = SMBus(1)
    print("I2C Bus 1 (SAM-M10Q GNSS) Initialized.")
except Exception as e:
    print(f"I2C Bus 1 (GNSS) Error: {e}")

# 2b. SHT45 (temperature & humidity) on bus 1. The BME280 then only supplies
# pressure; it falls back to the BME280 for T/RH while the SHT45 fails.
try:
    sht_bus = SMBus(1)
    print("I2C Bus 1 (SHT45) Initialized.")
except Exception as e:
    sht_bus = None
    print(f"I2C Bus 1 (SHT45) Error: {e}")

# 3. Init the bus for the PMSA003I. It runs on 3.3 V in the Qwiic chain on bus 1:
# the Adafruit breakout pulls SDA/SCL up to VIN, so 5 V on VIN would put 5 V on
# the Pi's GPIO. Its on-board boost converter still feeds the fan with 5 V.
PMSA_I2C_BUS = int(os.environ.get('PMSA_I2C_BUS', '1'))
try:
    heavy_bus = SMBus(PMSA_I2C_BUS)
    print(f"I2C Bus {PMSA_I2C_BUS} (PMSA) Initialized.")
except Exception as e:
    print(f"I2C Bus {PMSA_I2C_BUS} (PMSA) Error: {e}")

# 4. Select the USB microphone. ALSA's default card on the Pi 5 is an HDMI
# output without capture, so pick the first input device whose name matches.
MIC_DEVICE_MATCH = os.environ.get('SENSE_MIC_DEVICE', 'USB')
try:
    mic_index = next(
        index for index, device in enumerate(sd.query_devices())
        if device['max_input_channels'] > 0 and MIC_DEVICE_MATCH.lower() in device['name'].lower()
    )
    sd.default.device = (mic_index, None)
    print(f"Microphone: {sd.query_devices(mic_index)['name']}")
except StopIteration:
    print(f"Microphone Error: no input device matching '{MIC_DEVICE_MATCH}'")
except Exception as e:
    print(f"Microphone Error: {e}")

# --- Global variables ---
# Two GNSS sources:
#   1. Phone GNSS — pushed by the admin smartphone's browser to Redis ('gnss_phone')
#   2. Sensor GNSS — read directly from the SAM-M10Q over I2C
gps_phone  = { "lat": 0.0, "lon": 0.0, "alt": 0.0, "sats": 0, "accuracy": 0.0 }
gps_sensor = { "lat": 0.0, "lon": 0.0, "alt": 0.0, "sats": 0 }
GNSS_STALE_SECONDS = 30  # If no phone fix in 30s, consider phone GNSS lost
# Whether each sensor answered in the last loop; published in the snapshot so
# the Controller can show every sensor on its own.
sensor_ok = {"pmsa003i": False, "gnss": False, "mic": False}

# --- Helper Functions ---
def sht4x_crc8(data):
    """CRC-8 of the SHT4x: polynomial 0x31, init 0xFF, no reflection, final
    XOR 0x00 (Sensirion SHT4x datasheet, checksum calculation;
    example from the datasheet: CRC(0xBE, 0xEF) = 0x92)."""
    crc = 0xFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = ((crc << 1) ^ 0x31) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc

def read_sht45():
    """Reads temperature (°C) and relative humidity (%) from the SHT45.

    Follows the Sensirion SHT4x datasheet: command 0xFD measures T and RH with
    high precision; the 6-byte answer is T MSB, T LSB, CRC, RH MSB, RH LSB,
    CRC. Conversion ("conversion of signal output"):
        T  = -45 + 175 * S_T  / (2^16 - 1)
        RH =  -6 + 125 * S_RH / (2^16 - 1), cropped to 0..100 %
    """
    sht_bus.i2c_rdwr(i2c_msg.write(SHT45_ADDR, [SHT45_MEASURE_HIGH_PRECISION]))
    # Wait longer than the datasheet's maximum high-precision measurement time.
    time.sleep(0.01)
    answer = i2c_msg.read(SHT45_ADDR, 6)
    sht_bus.i2c_rdwr(answer)
    raw = list(answer)
    if sht4x_crc8(raw[0:2]) != raw[2] or sht4x_crc8(raw[3:5]) != raw[5]:
        raise ValueError("SHT45 CRC mismatch")
    t_ticks = (raw[0] << 8) | raw[1]
    rh_ticks = (raw[3] << 8) | raw[4]
    temp_c = -45 + 175 * t_ticks / 65535
    rh = min(max(-6 + 125 * rh_ticks / 65535, 0.0), 100.0)
    return temp_c, rh

def get_pm_data():
    """Reads PM1.0, PM2.5, and PM10 from the PMSA003I."""
    try:
        data = heavy_bus.read_i2c_block_data(PMSA_ADDR, 0x00, 32)
        
        pm1   = (data[4] << 8) | data[5]
        pm2_5 = (data[6] << 8) | data[7]
        pm10  = (data[8] << 8) | data[9]
        
        sensor_ok["pmsa003i"] = True
        return pm1, pm2_5, pm10
    except Exception:
        sensor_ok["pmsa003i"] = False
        return 0, 0, 0

def get_noise_db(duration=0.5, fs=44100):
    """Captures audio and returns a relative dB value."""
    try:
        recording = sd.rec(int(duration * fs), samplerate=fs, channels=1, dtype='float32')
        sd.wait()
        rms = np.sqrt(np.mean(recording**2))
        db = 20 * np.log10(rms / 1e-4) if rms > 1e-9 else 0
        sensor_ok["mic"] = True
        return float(round(max(0, db), 1))
    except Exception:
        sensor_ok["mic"] = False
        return 0.0

def update_gps_phone():
    """Reads the latest GNSS fix pushed by the admin smartphone from Redis."""
    global gps_phone
    try:
        raw = r.get('gnss_phone')
        if not raw:
            return

        fix = json.loads(raw)
        received_at = fix.get('received_at', 0)
        age = time.time() - received_at

        if age > GNSS_STALE_SECONDS:
            print(f"Phone GNSS fix is stale ({age:.0f}s old). Keeping last known position.")
            return

        gps_phone["lat"] = fix.get('lat', gps_phone["lat"])
        gps_phone["lon"] = fix.get('lon', gps_phone["lon"])
        gps_phone["alt"] = fix.get('alt', gps_phone["alt"])
        gps_phone["accuracy"] = fix.get('accuracy', 0.0)
        gps_phone["sats"] = fix.get('sats', 0)

        print(f"Phone GNSS  -> Lat {gps_phone['lat']:.5f}, Lon {gps_phone['lon']:.5f}, "
              f"Alt {gps_phone['alt']}m, Acc ±{gps_phone['accuracy']:.1f}m")

    except Exception as e:
        print(f"GPS read error (Redis/phone): {e}")

def update_gps_sensor():
    """Reads GNSS data directly from the SAM-M10Q sensor over I2C Bus 1."""
    global gps_sensor
    buffer = ""
    try:
        # 1. Check how many bytes are waiting in the SAM-M10Q buffer
        waiting_bytes_list = gnss_bus.read_i2c_block_data(GPS_ADDR, BYTES_AVAIL_REG, 2)
        num_bytes = (waiting_bytes_list[0] << 8) | waiting_bytes_list[1]
        sensor_ok["gnss"] = True

        # Ignore hardware glitch readings
        if num_bytes == 0 or num_bytes == 65535 or num_bytes > 1024:
            return

        time.sleep(0.01)

        # 2. Read the bytes in chunks
        while num_bytes > 0:
            chunk_size = min(num_bytes, 16)
            data = gnss_bus.read_i2c_block_data(GPS_ADDR, DATA_STREAM_REG, chunk_size)
            for byte in data:
                if byte == 0xFF:
                    continue
                buffer += chr(byte)
            num_bytes -= chunk_size
            time.sleep(0.02)

        # 3. Parse the NMEA sentences
        if '$GNGGA' in buffer or '$GPGGA' in buffer:
            lines = buffer.split('\n')
            for line in lines:
                if (line.startswith('$GNGGA') or line.startswith('$GPGGA')):
                    parts = line.split(',')
                    if len(parts) > 9 and parts[6] != '0' and parts[6] != '':
                        try:
                            lat_raw = float(parts[2])
                            lat_deg = int(lat_raw / 100)
                            lat_min = lat_raw - (lat_deg * 100)
                            lat = lat_deg + (lat_min / 60)
                            if parts[3] == 'S': lat = -lat

                            lon_raw = float(parts[4])
                            lon_deg = int(lon_raw / 100)
                            lon_min = lon_raw - (lon_deg * 100)
                            lon = lon_deg + (lon_min / 60)
                            if parts[5] == 'W': lon = -lon

                            gps_sensor["lat"] = lat
                            gps_sensor["lon"] = lon
                            gps_sensor["alt"] = float(parts[9])
                            gps_sensor["sats"] = int(parts[7])

                            print(f"Sensor GNSS -> Lat {lat:.5f}, Lon {lon:.5f}, "
                                  f"Alt {gps_sensor['alt']}m, Sats {gps_sensor['sats']}")
                        except ValueError:
                            pass
                    else:
                        visible_sats = int(parts[7]) if len(parts) > 7 and parts[7].isdigit() else 0
                        gps_sensor["sats"] = visible_sats

    except Exception as e:
        sensor_ok["gnss"] = False
        print(f"GPS read error (I2C/sensor): {e}")

# --- Main Loop ---
# Stop between two loop iterations on SIGTERM (docker stop) instead of being
# killed mid-transfer: an interrupted I2C transaction can leave a sensor
# holding SDA low, which blocks the whole bus until it is recovered.
running = True

def request_stop(signum, frame):
    global running
    running = False

signal.signal(signal.SIGTERM, request_stop)
signal.signal(signal.SIGINT, request_stop)

print("Pace Sensor Worker Running...")

loop_count = 0

# Accumulators for 5-second averaging (noise & particulate are high-entropy)
pm_samples = {"pm1": [], "pm25": [], "pm10": []}
noise_samples = []

sht_error_logged = False

while running:
    try:
        # 1. Update GNSS State (both sources)
        update_gps_phone()
        update_gps_sensor()
        
        # 2. Collect Sensor Data
        # BME280: pressure (and T/RH fallback). SHT45: temperature & humidity.
        bmeTempC, presPa, bmeHumRH = atmo.values()
        preshPa = presPa / 100
        try:
            if sht_bus is None:
                raise OSError("bus not open")
            tempC, humRH = read_sht45()
            th_sensor = "SHT45"
            if sht_error_logged:
                print("SHT45 reading again.")
                sht_error_logged = False
        except Exception as e:
            tempC, humRH = bmeTempC, bmeHumRH
            th_sensor = "BME280"
            if not sht_error_logged:
                print(f"SHT45 read error: {e}. Using BME280 for T/RH.")
                sht_error_logged = True
        
        # Air Quality (ENS160)
        aqi_val = air.aqi.value
        eco2_val = air.eco2.value
        tvoc_val = air.tvoc 
        
        # Particulate Matter (PMSA003I)
        pm1, pm25, pm10 = get_pm_data()
        
        
        # Noise
        noise_db = get_noise_db()

        # Accumulate high-entropy readings for 5-second averaging
        pm_samples["pm1"].append(pm1)
        pm_samples["pm25"].append(pm25)
        pm_samples["pm10"].append(pm10)
        noise_samples.append(noise_db)
        
        # 3. Create Snapshot
        data = {
            # Phone GNSS
            "lat": gps_phone["lat"],
            "lon": gps_phone["lon"],
            "alt": gps_phone["alt"],
            "sats": gps_phone["sats"],
            "accuracy": gps_phone["accuracy"],
            # Sensor GNSS (SAM-M10Q)
            "sensor_lat": gps_sensor["lat"],
            "sensor_lon": gps_sensor["lon"],
            "sensor_alt": gps_sensor["alt"],
            "sensor_sats": gps_sensor["sats"],
            # Other sensors
            "tempC": round(tempC, 2),
            "preshPa": round(preshPa, 2),
            "humRH": round(humRH, 2),
            "th_sensor": th_sensor,
            "aqi": aqi_val,
            "tvoc": tvoc_val,
            "eco2": eco2_val,
            "pm1": pm1,
            "pm25": pm25,
            "pm10": pm10,
            "noise": noise_db,
            # Per-sensor state for the Controller. BME280 and ENS160 are read
            # unguarded above, so a fresh snapshot means both answered.
            "updated_at": time.time(),
            "sensor_ok": {
                "sht45": th_sensor == "SHT45",
                "bme280": True,
                "ens160": True,
                **sensor_ok,
            },
        }
        
        # 4. Push to Redis
        payload = json.dumps(data)
        
        # Overwrites the key with the newest data every second (for live dashboards)
        r.set('sensor_measurements', payload)
        
        # Only push to the database queue every 5 loops (5 seconds).
        # Noise & particulate are averaged over the last 5 seconds to reduce entropy.
        if loop_count % 5 == 0:
            avg_pm1   = round(sum(pm_samples["pm1"])   / len(pm_samples["pm1"]))
            avg_pm25  = round(sum(pm_samples["pm25"])  / len(pm_samples["pm25"]))
            avg_pm10  = round(sum(pm_samples["pm10"])  / len(pm_samples["pm10"]))
            avg_noise = round(sum(noise_samples) / len(noise_samples), 1)

            db_data = dict(data)
            db_data["pm1"]   = avg_pm1
            db_data["pm25"]  = avg_pm25
            db_data["pm10"]  = avg_pm10
            db_data["noise"] = avg_noise

            r.rpush('sensor_db_queue', json.dumps(db_data))

            # Reset accumulators for the next 5-second window
            pm_samples = {"pm1": [], "pm25": [], "pm10": []}
            noise_samples = []

            timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
            print(f"[{timestamp}] Phone: {gps_phone['lat']:.5f}, {gps_phone['lon']:.5f}, Acc ±{gps_phone['accuracy']:.1f}m | "
                  f"Sensor: {gps_sensor['lat']:.5f}, {gps_sensor['lon']:.5f}, Sats {gps_sensor['sats']} | "
                  f"Temp: {tempC:.1f}°C | Humidity: {humRH:.1f}% ({th_sensor}) | Pressure: {preshPa:.1f}hPa | AQI: {aqi_val} | eCO2: {eco2_val}ppm | "
                  f"TVOC: {tvoc_val}ppb | PM2.5(avg): {avg_pm25}µg/m³ | Noise(avg): {avg_noise}dB")
        else:
            print("...")
            
    except Exception as e:
        print(f"Loop error: {e}")
    
    # Increment the loop counter and wait for the next cycle
    loop_count += 1
    time.sleep(1)

print("Pace Sensor Worker stopped.")