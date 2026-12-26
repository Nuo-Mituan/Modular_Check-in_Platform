# syntax=docker/dockerfile:1

# ---------------------------------------------------------------------------
# 1. Build the Vue 3 + Element Plus frontend
# ---------------------------------------------------------------------------
FROM node:22-alpine AS frontend-builder

WORKDIR /web

COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund

COPY frontend/ ./
RUN npm run build

# ---------------------------------------------------------------------------
# 2. Build Python dependencies, including the pinned Pillow source archive
# ---------------------------------------------------------------------------
FROM python:3.13-slim AS backend-builder

RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential libjpeg-dev zlib1g-dev libwebp-dev \
    && rm -rf /var/lib/apt/lists/*
COPY backend/requirements.txt /build/requirements.txt
RUN python -m pip install --no-cache-dir --prefix=/install -r /build/requirements.txt

# ---------------------------------------------------------------------------
# 3. Runtime image: FastAPI + APScheduler + SQLite
# ---------------------------------------------------------------------------
FROM python:3.13-slim AS runtime

ARG APP_UID=10001
ARG APP_GID=10001
ENV PUID=${APP_UID} \
    PGID=${APP_GID}

LABEL org.opencontainers.image.title="Modular Check-in Platform" \
      org.opencontainers.image.description="Self-hosted daily check-in platform with hot-pluggable modules" \
      org.opencontainers.image.licenses="LicenseRef-MITNC-1.0" \
      org.opencontainers.image.version="1.1.3"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TZ=Asia/Shanghai \
    DATA_DIR=/app/data \
    MODULES_DIR=/app/modules \
    LOGS_DIR=/app/logs \
    DOWN_DIR=/app/down \
    FRONTEND_DIR=/app/static

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates tzdata passwd \
       libjpeg62-turbo zlib1g libwebp7 libwebpdemux2 libwebpmux3 \
    && rm -rf /var/lib/apt/lists/*

RUN groupadd --system --gid "${APP_GID}" app \
    && useradd --system --uid "${APP_UID}" --gid app --home-dir /app --shell /usr/sbin/nologin app

COPY --from=backend-builder /build/requirements.txt ./
COPY --from=backend-builder /install/ /usr/local/
RUN python -m pip check \
    && python -c "from PIL import features; assert all(features.check(c) for c in ('jpg', 'zlib', 'webp'))"

COPY LICENSE /app/LICENSE
COPY backend/app ./app
COPY --from=frontend-builder /web/dist ./static
COPY modules ./modules
COPY docker-entrypoint.py /usr/local/bin/docker-entrypoint.py

RUN mkdir -p /app/data /app/logs /app/modules /app/down /app/app/push_drivers/custom \
    && chmod 700 /app/data /app/logs /app/down \
    && chmod 755 /usr/local/bin/docker-entrypoint.py \
    && chmod -R a+rX /app/app /app/static /app/modules

EXPOSE 5000

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:5000/api/health', timeout=3).status == 200 else 1)"

# No USER instruction here: the entrypoint starts as root only to fix
# bind-mount ownership, then drops to PUID/PGID before exec'ing uvicorn.
ENTRYPOINT ["python", "/usr/local/bin/docker-entrypoint.py"]
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port 5000 --proxy-headers --forwarded-allow-ips \"${TRUSTED_PROXY_IPS:-127.0.0.1}\""]
