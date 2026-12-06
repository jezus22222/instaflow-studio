# syntax=docker/dockerfile:1

FROM python:3.11-slim AS lite

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    DATA_DIR=/app/data \
    HOST=0.0.0.0 \
    PORT=8000 \
    NO_BROWSER=1 \
    INSTAFLOW_PROFILE=lite

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    fonts-dejavu-core \
    fonts-liberation \
    fontconfig \
    curl \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

RUN useradd --create-home --shell /bin/bash appuser \
    && mkdir -p /app/data \
    && chown -R appuser:appuser /app

USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8000/api/health || exit 1

CMD ["uvicorn", "dashboard_app:app", "--host", "0.0.0.0", "--port", "8000"]


FROM lite AS full

USER root
ENV INSTAFLOW_PROFILE=full

RUN apt-get update && apt-get install -y --no-install-recommends \
    libgl1 \
    libglib2.0-0 \
    build-essential \
    && rm -rf /var/lib/apt/lists/*

COPY requirements-full.txt .
RUN pip install --no-cache-dir -r requirements-full.txt \
    && playwright install --with-deps chromium \
    && chown -R appuser:appuser /app /home/appuser

USER appuser
