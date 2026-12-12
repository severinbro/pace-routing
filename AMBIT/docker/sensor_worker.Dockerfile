# Environmental sensor worker: reads the I2C sensors and the USB microphone and
# publishes snapshots to Redis. Build context is AMBIT/.
FROM python:3.11-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends libportaudio2 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY sensors/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY sensors/sensor_manager.py /app/sensor_manager.py

CMD ["python", "/app/sensor_manager.py"]
