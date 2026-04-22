"""
converter.py - Video conversion via ffmpeg.

Flow:
  1. probe_file()  → detect if the file is a streamable MP4 or needs work
  2. convert_to_mp4() → re-encode / remux into a Telegram-friendly MP4
  3. get_video_metadata() → width, height, duration for send_video()
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Optional

import config
from utils import ProgressCB, is_video

# ffprobe / ffmpeg binary names (may be overridden by env)
FFMPEG  = os.environ.get("FFMPEG_BIN", "ffmpeg")
FFPROBE = os.environ.get("FFPROBE_BIN", "ffprobe")


# ─── Probe ────────────────────────────────────────────────────────────────────

async def probe_file(path: Path) -> dict:
    """
    Run ffprobe and return the parsed JSON result.
    Returns {} if ffprobe is unavailable or fails.
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            FFPROBE,
            "-v", "quiet",
            "-print_format", "json",
            "-show_streams",
            "-show_format",
            str(path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await proc.communicate()
        if proc.returncode == 0:
            return json.loads(stdout)
    except FileNotFoundError:
        config.logger.warning("ffprobe not found; skipping probe.")
    except Exception as exc:
        config.logger.warning("ffprobe error: %s", exc)
    return {}


def _is_h264_aac_mp4(probe: dict) -> bool:
    """
    Return True if the file is already an MP4 with H.264 video + AAC audio —
    in which case a simple remux (no re-encode) suffices or it can upload as-is.
    """
    fmt = probe.get("format", {}).get("format_name", "")
    if "mp4" not in fmt and "mov" not in fmt:
        return False
    streams = probe.get("streams", [])
    has_h264 = any(s.get("codec_name") == "h264" for s in streams if s.get("codec_type") == "video")
    has_audio = any(
        s.get("codec_name") in {"aac", "mp3"} for s in streams if s.get("codec_type") == "audio"
    )
    return has_h264  # audio may be absent in mute clips — that's fine


def needs_conversion(path: Path, probe: dict) -> bool:
    """
    Decide whether the file needs ffmpeg conversion before uploading.
    True  → convert to MP4
    False → upload as-is (already a Telegram-streamable MP4 or safe format)
    """
    if not probe:
        # ffprobe unavailable: convert anything that isn't already .mp4
        return path.suffix.lower() != ".mp4"
    if not is_video(path):
        return True  # not a recognised video extension → try to convert
    return not _is_h264_aac_mp4(probe)


# ─── Metadata ─────────────────────────────────────────────────────────────────

async def get_video_metadata(path: Path) -> dict:
    """
    Return dict with keys: width, height, duration (seconds).
    Falls back to zeros if unavailable.
    """
    probe = await probe_file(path)
    streams = probe.get("streams", [])
    video_streams = [s for s in streams if s.get("codec_type") == "video"]
    meta: dict = {"width": 0, "height": 0, "duration": 0}

    if video_streams:
        vs = video_streams[0]
        meta["width"]  = vs.get("width", 0)
        meta["height"] = vs.get("height", 0)

        # Duration can be in stream or format
        for key in ("duration", "tags.DURATION"):
            raw = vs.get("duration") or probe.get("format", {}).get("duration")
            if raw:
                try:
                    meta["duration"] = int(float(raw))
                except (ValueError, TypeError):
                    pass
                break

    return meta


# ─── Conversion ───────────────────────────────────────────────────────────────

async def convert_to_mp4(
    src: Path,
    progress_cb: ProgressCB,
) -> Path:
    """
    Convert `src` to a Telegram-streamable MP4.
    Tries fast remux first; falls back to re-encode if needed.
    Returns the Path of the output .mp4 file (placed beside the source).
    """
    out = src.with_suffix(".mp4")
    if out == src:
        # Avoid overwriting: give the output a different name
        out = src.with_name(src.stem + "_conv.mp4")

    await progress_cb("🔄 Converting to MP4 for Telegram streaming…")
    config.logger.info("Converting %s → %s", src.name, out.name)

    # ── Phase 1: try fast remux (stream copy) ─────────────────────────────
    success = await _run_ffmpeg(
        [
            FFMPEG, "-y",
            "-i", str(src),
            "-c", "copy",
            "-movflags", "+faststart",
            str(out),
        ],
        label="remux",
    )
    if success and out.exists() and out.stat().st_size > 0:
        config.logger.info("Fast remux succeeded.")
        return out

    # ── Phase 2: full re-encode to H.264 + AAC ─────────────────────────────
    await progress_cb("🔄 Re-encoding video (this may take a while)…")
    success = await _run_ffmpeg(
        [
            FFMPEG, "-y",
            "-i", str(src),
            "-c:v", "libx264",
            "-preset", "fast",
            "-crf", "23",
            "-c:a", "aac",
            "-b:a", "128k",
            "-movflags", "+faststart",
            str(out),
        ],
        label="re-encode",
    )
    if success and out.exists() and out.stat().st_size > 0:
        config.logger.info("Re-encode succeeded.")
        return out

    raise RuntimeError(f"ffmpeg could not convert {src.name} to MP4.")


async def _run_ffmpeg(cmd: list[str], label: str) -> bool:
    """Run an ffmpeg command; return True on success."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
        if proc.returncode != 0:
            config.logger.warning(
                "ffmpeg %s failed (rc=%d): %s",
                label, proc.returncode,
                stderr.decode(errors="replace")[-500:],
            )
            return False
        return True
    except FileNotFoundError:
        config.logger.warning("ffmpeg binary not found; skipping %s.", label)
        return False
    except Exception as exc:
        config.logger.warning("ffmpeg %s exception: %s", label, exc)
        return False
