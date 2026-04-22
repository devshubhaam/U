"""
config.py - Central configuration management
All settings loaded from environment variables.
"""

import os
import logging
from pathlib import Path

# ─── Telegram ────────────────────────────────────────────────────────────────
BOT_TOKEN: str = os.environ["BOT_TOKEN"]
API_ID: int = int(os.environ["API_ID"])
API_HASH: str = os.environ["API_HASH"]

# Authorized user: only this Telegram user ID can interact with the bot.
# Set OWNER_ID in env; if omitted, the bot will DM you your ID on first /start.
OWNER_ID: int | None = int(os.environ["OWNER_ID"]) if os.environ.get("OWNER_ID") else None

# ─── JDownloader (MyJDownloader cloud API) ────────────────────────────────────
JD_EMAIL: str | None    = os.environ.get("JD_EMAIL")
JD_PASSWORD: str | None = os.environ.get("JD_PASSWORD")
JD_DEVICE_NAME: str     = os.environ.get("JD_DEVICE_NAME", "LeechBot")

# ─── Paths ────────────────────────────────────────────────────────────────────
DOWNLOAD_DIR: Path = Path(os.environ.get("DOWNLOAD_DIR", "/tmp/leech_downloads"))
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

# ─── Download settings ───────────────────────────────────────────────────────
MAX_RETRIES: int       = 2
TELEGRAM_MAX_BYTES: int = 2 * 1024 ** 3   # 2 GB hard Telegram cap
JD_POLL_INTERVAL: int  = 5                 # seconds between JD progress polls
JD_TIMEOUT: int        = 3600              # max seconds to wait for a JD download

# ─── aria2 (fallback) ─────────────────────────────────────────────────────────
ARIA2_HOST: str  = os.environ.get("ARIA2_HOST", "http://localhost")
ARIA2_PORT: int  = int(os.environ.get("ARIA2_PORT", "6800"))
ARIA2_SECRET: str = os.environ.get("ARIA2_SECRET", "")

# ─── Logging ─────────────────────────────────────────────────────────────────
LOG_LEVEL: str = os.environ.get("LOG_LEVEL", "INFO").upper()

logging.basicConfig(
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    level=getattr(logging, LOG_LEVEL, logging.INFO),
)
logger = logging.getLogger("leech_bot")
