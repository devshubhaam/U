# ─────────────────────────────────────────────────────────────────────────────
# Telegram Leech Bot — Dockerfile
# Base: python:3.12-slim  (small footprint, works on Koyeb free tier)
# ─────────────────────────────────────────────────────────────────────────────

FROM python:3.12-slim

# ── System dependencies ───────────────────────────────────────────────────────
RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg \
        aria2 \
        curl \
    && rm -rf /var/lib/apt/lists/*

# ── Working directory ─────────────────────────────────────────────────────────
WORKDIR /app

# ── Python dependencies ───────────────────────────────────────────────────────
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# ── Application code ──────────────────────────────────────────────────────────
COPY . .

# ── Temp download directory ───────────────────────────────────────────────────
RUN mkdir -p /tmp/leech_downloads

# ── Environment defaults (overridden at runtime via Koyeb env vars) ───────────
ENV DOWNLOAD_DIR=/tmp/leech_downloads \
    LOG_LEVEL=INFO \
    PORT=8000

# ── Health-check (Koyeb probes this endpoint) ─────────────────────────────────
HEALTHCHECK --interval=30s --timeout=10s --start-period=15s --retries=3 \
    CMD curl -f http://localhost:${PORT}/health || exit 1

# ── Start ─────────────────────────────────────────────────────────────────────
CMD ["python", "main.py"]
