"""
utils.py - Shared utility helpers
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import time
from pathlib import Path
from typing import Optional

import config


# ─── Human-readable sizes ─────────────────────────────────────────────────────

def human_size(n_bytes: int) -> str:
    """Return bytes as a human-readable string (e.g. '1.23 GB')."""
    for unit in ("B", "KB", "MB", "GB"):
        if n_bytes < 1024:
            return f"{n_bytes:.2f} {unit}"
        n_bytes /= 1024
    return f"{n_bytes:.2f} TB"


def human_speed(bytes_per_sec: float) -> str:
    return human_size(int(bytes_per_sec)) + "/s"


def human_eta(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60}s"
    return f"{seconds // 3600}h {(seconds % 3600) // 60}m"


# ─── Progress bar ─────────────────────────────────────────────────────────────

FILLED = "█"
EMPTY  = "░"
BAR_LEN = 10


def progress_bar(pct: float) -> str:
    """Return an ASCII progress bar for 0–100 percentage."""
    pct = max(0.0, min(100.0, pct))
    filled = int(pct / 100 * BAR_LEN)
    return FILLED * filled + EMPTY * (BAR_LEN - filled)


def format_progress(
    phase: str,
    pct: float,
    downloaded: int,
    total: int,
    speed: float = 0.0,
    eta: float = 0.0,
) -> str:
    lines = [
        f"**{phase}**",
        f"{progress_bar(pct)} `{pct:.1f}%`",
        f"⬇️ {human_size(downloaded)} / {human_size(total)}",
    ]
    if speed > 0:
        lines.append(f"⚡ {human_speed(speed)}")
    if eta > 0:
        lines.append(f"⏱ ETA: {human_eta(eta)}")
    return "\n".join(lines)


# ─── Filename helpers ─────────────────────────────────────────────────────────

VIDEO_EXTENSIONS = {".mp4", ".mkv", ".webm", ".avi", ".mov", ".flv", ".wmv", ".m4v", ".ts", ".3gp"}
AUDIO_EXTENSIONS = {".mp3", ".flac", ".aac", ".ogg", ".wav", ".m4a"}


def is_video(path: Path) -> bool:
    return path.suffix.lower() in VIDEO_EXTENSIONS


def is_audio(path: Path) -> bool:
    return path.suffix.lower() in AUDIO_EXTENSIONS


def sanitize_filename(name: str) -> str:
    """Strip unsafe characters from a filename."""
    name = re.sub(r'[\\/*?:"<>|]', "_", name)
    return name.strip()[:200]


def unique_dir(url: str) -> Path:
    """Create a unique temp subdirectory for a download based on URL hash."""
    digest = hashlib.md5(url.encode()).hexdigest()[:8]
    d = config.DOWNLOAD_DIR / digest
    d.mkdir(parents=True, exist_ok=True)
    return d


# ─── Rate-limited Telegram message updater ───────────────────────────────────

class ThrottledMessage:
    """
    Wraps a telegram.Message and throttles edits to ≤1 per `min_interval` seconds.
    Call `update(text)` freely; actual edits happen at most every interval.
    Always call `flush()` at the end to force the final state.
    """

    def __init__(self, message, min_interval: float = 3.0):
        self._msg = message
        self._interval = min_interval
        self._last_edit: float = 0.0
        self._last_text: str = ""

    async def update(self, text: str) -> None:
        now = time.monotonic()
        if text == self._last_text:
            return
        if (now - self._last_edit) < self._interval:
            return
        await self._edit(text)

    async def flush(self, text: str) -> None:
        """Force an edit regardless of throttle."""
        if text != self._last_text:
            await self._edit(text)

    async def _edit(self, text: str) -> None:
        try:
            await self._msg.edit_text(text, parse_mode="Markdown")
            self._last_text = text
            self._last_edit = time.monotonic()
        except Exception:
            pass  # Ignore "message not modified" etc.


# ─── Retry decorator ─────────────────────────────────────────────────────────

async def retry_async(coro_fn, retries: int = config.MAX_RETRIES, delay: float = 5.0):
    """
    Call an async callable `coro_fn()` up to `retries+1` times.
    Raises the last exception if all attempts fail.
    """
    last_exc: Optional[Exception] = None
    for attempt in range(retries + 1):
        try:
            return await coro_fn()
        except Exception as exc:
            last_exc = exc
            if attempt < retries:
                config.logger.warning(
                    "Attempt %d/%d failed: %s – retrying in %.0fs",
                    attempt + 1, retries + 1, exc, delay,
                )
                await asyncio.sleep(delay)
    raise last_exc
