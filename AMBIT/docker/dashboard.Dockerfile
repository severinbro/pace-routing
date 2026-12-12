# Internal dashboard service (see dashboard/server.py). Build context is AMBIT/.
FROM python:3.11-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY dashboard/ /app/dashboard/
EXPOSE 8080
CMD ["python3", "/app/dashboard/server.py"]
