"""
uploader.py - Telegram upload engine.

Uploads files as video (streamable) whenever possible.
Falls back to document upload if the file is not video-compatible.
Shows live progress during upload.
"""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path
from typing import Optional

from telegram import Bot
from telegram.constants import ParseMode

import config
from utils import (
    ThrottledMessage,
    format_progress,
    human_size,
    is_video,
    is_audio,
)
from converter import (
    convert_to_mp4,
    get_video_metadata,
    needs_conversion,
    probe_file,
)

# ─── Upload progress callback factory ────────────────────────────────────────

def _make_upload_cb(throttled: ThrottledMessage, total_bytes: int):
    """Return an async callable compatible with python-telegram-bot's progress hooks."""

    async def _cb(current: int, total: int) -> None:
        pct   = current / total * 100 if total else 0
        await throttled.update(
            format_progress(
                "📤 Uploading to Telegram",
                pct,
                current,
                total or total_bytes,
            )
        )

    return _cb


# ─── Main upload entry-point ──────────────────────────────────────────────────

async def upload(
    bot: Bot,
    chat_id: int,
    file_path: Path,
    status_msg_id: int,
    progress_cb_text,          # async (text) → None  for status message
) -> None:
    """
    Inspect `file_path`, optionally convert, then upload to Telegram.

    1. Size guard (≤ 2 GB)
    2. Probe with ffprobe
    3. Convert to MP4 if needed
    4. Upload as video or document
    5. Delete local files
    """

    # ── 0. Size guard ──────────────────────────────────────────────────────
    size = file_path.stat().st_size
    if size > config.TELEGRAM_MAX_BYTES:
        raise ValueError(
            f"File is {human_size(size)}, exceeding Telegram's 2 GB limit."
        )

    config.logger.info("Preparing upload: %s (%s)", file_path.name, human_size(size))

    # ── 1. Probe & decide whether to convert ──────────────────────────────
    probe   = await probe_file(file_path)
    convert = needs_conversion(file_path, probe)

    upload_path = file_path
    converted   = False

    if convert and is_video(file_path) or (not is_video(file_path) and _has_video_stream(probe)):
        try:
            upload_path = await convert_to_mp4(file_path, progress_cb_text)
            converted   = True
            config.logger.info("Converted to: %s", upload_path.name)
        except Exception as exc:
            config.logger.warning("Conversion failed (%s); uploading original.", exc)
            upload_path = file_path

    # ── 2. Decide upload mode ─────────────────────────────────────────────
    do_video = is_video(upload_path)

    # ── 3. Upload ─────────────────────────────────────────────────────────
    await progress_cb_text(
        f"📤 Uploading **{upload_path.name}** ({human_size(upload_path.stat().st_size)})…"
    )
    config.logger.info(
        "Uploading %s as %s…", upload_path.name, "video" if do_video else "document"
    )

    if do_video:
        meta = await get_video_metadata(upload_path)
        caption = (
            f"🎬 **{upload_path.name}**\n"
            f"📦 {human_size(upload_path.stat().st_size)}"
        )
        with open(upload_path, "rb") as fh:
            await bot.send_video(
                chat_id=chat_id,
                video=fh,
                caption=caption,
                parse_mode=ParseMode.MARKDOWN,
                width=meta.get("width") or None,
                height=meta.get("height") or None,
                duration=meta.get("duration") or None,
                supports_streaming=True,
                read_timeout=300,
                write_timeout=300,
                connect_timeout=60,
            )
    else:
        caption = (
            f"📁 **{upload_path.name}**\n"
            f"📦 {human_size(upload_path.stat().st_size)}"
        )
        with open(upload_path, "rb") as fh:
            await bot.send_document(
                chat_id=chat_id,
                document=fh,
                caption=caption,
                parse_mode=ParseMode.MARKDOWN,
                read_timeout=300,
                write_timeout=300,
                connect_timeout=60,
            )

    config.logger.info("Upload complete: %s", upload_path.name)

    # ── 4. Cleanup ────────────────────────────────────────────────────────
    _cleanup(file_path, upload_path if converted else None)


def _has_video_stream(probe: dict) -> bool:
    return any(
        s.get("codec_type") == "video"
        for s in probe.get("streams", [])
    )


def _cleanup(*paths: Optional[Path]) -> None:
    """Delete files and their parent temp directories if empty."""
    dirs_to_check: set[Path] = set()
    for p in paths:
        if p and p.exists():
            try:
                dirs_to_check.add(p.parent)
                p.unlink()
                config.logger.debug("Deleted: %s", p)
            except Exception as exc:
                config.logger.warning("Could not delete %s: %s", p, exc)

    for d in dirs_to_check:
        try:
            # Only remove if it's a subdirectory of DOWNLOAD_DIR and now empty
            if (
                d != config.DOWNLOAD_DIR
                and d.is_relative_to(config.DOWNLOAD_DIR)
                and not any(d.iterdir())
            ):
                d.rmdir()
        except Exception:
            pass
