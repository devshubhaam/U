"""
downloader.py - Download engine.

Strategy:
  1. Try JDownloader via MyJDownloader cloud API (myjdapi).
  2. Fall back to aria2 via JSON-RPC if JD fails or is unconfigured.
  3. Last resort: plain httpx streaming download.

Each engine returns the Path of the downloaded file on success.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import urllib.parse
from pathlib import Path
from typing import Optional, Callable, Awaitable

import httpx

import config
from utils import (
    ThrottledMessage,
    format_progress,
    human_size,
    retry_async,
    sanitize_filename,
    unique_dir,
)

ProgressCB = Callable[[str], Awaitable[None]]  # async text → None


# ═══════════════════════════════════════════════════════════════════════════════
#  Helper: wait for a file to appear in a directory
# ═══════════════════════════════════════════════════════════════════════════════

async def _find_completed_file(directory: Path, timeout: int = config.JD_TIMEOUT) -> Path:
    """
    Poll `directory` until a file appears that is not a .tmp/.part file.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        candidates = [
            p for p in directory.iterdir()
            if p.is_file() and p.suffix.lower() not in {".tmp", ".part", ".aria2"}
        ]
        if candidates:
            # Wait briefly to ensure the file is fully written
            await asyncio.sleep(2)
            return max(candidates, key=lambda p: p.stat().st_size)
        await asyncio.sleep(config.JD_POLL_INTERVAL)
    raise TimeoutError(f"Download timed out after {timeout}s in {directory}")


# ═══════════════════════════════════════════════════════════════════════════════
#  Engine 1 – JDownloader (MyJDownloader cloud API)
# ═══════════════════════════════════════════════════════════════════════════════

class JDownloaderEngine:
    """
    Downloads via the MyJDownloader cloud API using the myjdapi library.

    Prerequisites:
      pip install myjdapi
      A running JDownloader 2 instance connected to the MyJDownloader account.
    """

    def __init__(self) -> None:
        self._device = None

    async def _connect(self):
        """Lazy-connect to MyJDownloader and cache the device handle."""
        if self._device is not None:
            return self._device

        import myjdapi  # optional dependency

        email    = config.JD_EMAIL
        password = config.JD_PASSWORD
        if not email or not password:
            raise RuntimeError("JD_EMAIL / JD_PASSWORD not configured.")

        jd = myjdapi.Myjdapi()
        jd.set_app_key("LeechBot")

        # Run blocking connect in executor
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, jd.connect, email, password)
        await loop.run_in_executor(None, jd.update_devices)

        devices = jd.list_devices()
        if not devices:
            raise RuntimeError("No JDownloader devices connected to your MyJDownloader account.")

        # Prefer a device matching the configured name; fall back to first
        device = None
        for dev_info in devices:
            if dev_info.get("name") == config.JD_DEVICE_NAME:
                device = jd.get_device(dev_info["name"])
                break
        if device is None:
            device = jd.get_device(devices[0]["name"])

        self._device = device
        config.logger.info("JDownloader connected to device: %s", devices[0]["name"])
        return device

    async def download(
        self,
        url: str,
        dest_dir: Path,
        progress_cb: ProgressCB,
    ) -> Path:
        loop = asyncio.get_event_loop()
        device = await self._connect()

        # ── 1. Tell JD where to save the file ──────────────────────────────
        await loop.run_in_executor(
            None,
            lambda: device.config.set(
                "org.jdownloader.settings.GeneralSettings",
                None,
                "defaultdownloadfolder",
                str(dest_dir),
            ),
        )

        # ── 2. Add link to queue ────────────────────────────────────────────
        await loop.run_in_executor(
            None,
            lambda: device.linkgrabber.add_links(
                [{"autostart": True, "links": url, "destinationFolder": str(dest_dir)}]
            ),
        )
        config.logger.info("JD: link added to queue. Waiting for download…")
        await progress_cb("⏳ JDownloader picked up the link, waiting for download to start…")

        # ── 3. Poll until done ──────────────────────────────────────────────
        deadline = time.monotonic() + config.JD_TIMEOUT
        last_pct = -1.0

        while time.monotonic() < deadline:
            await asyncio.sleep(config.JD_POLL_INTERVAL)

            try:
                raw = await loop.run_in_executor(
                    None,
                    lambda: device.downloads.query_links(
                        [{"bytesLoaded": True, "bytesTotal": True, "speed": True, "status": True}]
                    ),
                )
            except Exception as exc:
                config.logger.warning("JD poll error: %s", exc)
                continue

            if not raw:
                # Not yet started or already finished
                file_path = await _find_completed_file(dest_dir, timeout=30)
                if file_path:
                    return file_path
                continue

            # Pick the latest / most relevant link (last added)
            link = raw[-1]
            status = link.get("status", "").lower()

            bytes_loaded = link.get("bytesLoaded", 0) or 0
            bytes_total  = link.get("bytesTotal", 0) or 0
            speed        = link.get("speed", 0) or 0

            if bytes_total > 0:
                pct = bytes_loaded / bytes_total * 100
                eta = (bytes_total - bytes_loaded) / speed if speed > 0 else 0
                if abs(pct - last_pct) >= 1.0:
                    last_pct = pct
                    await progress_cb(
                        format_progress(
                            "📥 Downloading (JDownloader)",
                            pct, bytes_loaded, bytes_total, speed, eta,
                        )
                    )

            if "finished" in status or "complete" in status:
                config.logger.info("JD reports download complete.")
                return await _find_completed_file(dest_dir, timeout=60)

            if "error" in status or "failed" in status:
                raise RuntimeError(f"JDownloader reported error: {status}")

        raise TimeoutError("JDownloader download timed out.")


# ═══════════════════════════════════════════════════════════════════════════════
#  Engine 2 – aria2 (JSON-RPC)
# ═══════════════════════════════════════════════════════════════════════════════

class Aria2Engine:
    """
    Downloads via a running aria2c --enable-rpc instance.
    Starts aria2c as a subprocess if not already running.
    """

    def __init__(self) -> None:
        self._proc: Optional[asyncio.subprocess.Process] = None
        self._rpc_url = f"{config.ARIA2_HOST}:{config.ARIA2_PORT}/jsonrpc"

    async def _ensure_running(self) -> None:
        """Start aria2c daemon if not reachable."""
        try:
            async with httpx.AsyncClient(timeout=3) as client:
                await client.post(
                    self._rpc_url,
                    json={"jsonrpc": "2.0", "id": "ping", "method": "aria2.getVersion", "params": []},
                )
            return  # already running
        except Exception:
            pass

        config.logger.info("Starting aria2c daemon…")
        self._proc = await asyncio.create_subprocess_exec(
            "aria2c",
            "--enable-rpc",
            f"--rpc-listen-port={config.ARIA2_PORT}",
            f"--rpc-secret={config.ARIA2_SECRET}",
            "--daemon=false",
            "--log-level=warn",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.sleep(2)  # give it a moment to bind

    async def _rpc(self, method: str, params: list) -> dict:
        token_params = (
            [f"token:{config.ARIA2_SECRET}"] + params
            if config.ARIA2_SECRET
            else params
        )
        payload = {
            "jsonrpc": "2.0",
            "id": "1",
            "method": method,
            "params": token_params,
        }
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(self._rpc_url, json=payload)
            resp.raise_for_status()
            data = resp.json()
        if "error" in data:
            raise RuntimeError(f"aria2 RPC error: {data['error']}")
        return data.get("result", {})

    async def download(
        self,
        url: str,
        dest_dir: Path,
        progress_cb: ProgressCB,
    ) -> Path:
        await self._ensure_running()

        # Add download
        gid = await self._rpc(
            "aria2.addUri",
            [
                [url],
                {
                    "dir": str(dest_dir),
                    "max-tries": "3",
                    "continue": "true",
                    "auto-file-renaming": "true",
                },
            ],
        )
        config.logger.info("aria2: gid=%s", gid)
        await progress_cb("⏳ aria2 picked up the link…")

        deadline = time.monotonic() + config.JD_TIMEOUT
        last_pct = -1.0

        while time.monotonic() < deadline:
            await asyncio.sleep(config.JD_POLL_INTERVAL)

            try:
                status = await self._rpc("aria2.tellStatus", [gid])
            except Exception as exc:
                config.logger.warning("aria2 status poll error: %s", exc)
                continue

            state       = status.get("status", "")
            total       = int(status.get("totalLength", 0))
            completed   = int(status.get("completedLength", 0))
            speed       = int(status.get("downloadSpeed", 0))
            err_msg     = status.get("errorMessage", "")

            if state == "error":
                raise RuntimeError(f"aria2 download failed: {err_msg}")

            if total > 0:
                pct = completed / total * 100
                eta = (total - completed) / speed if speed > 0 else 0
                if abs(pct - last_pct) >= 1.0:
                    last_pct = pct
                    await progress_cb(
                        format_progress(
                            "📥 Downloading (aria2)",
                            pct, completed, total, speed, eta,
                        )
                    )

            if state == "complete":
                config.logger.info("aria2 download complete.")
                files = status.get("files", [])
                if files:
                    return Path(files[0]["path"])
                return await _find_completed_file(dest_dir, timeout=30)

        raise TimeoutError("aria2 download timed out.")


# ═══════════════════════════════════════════════════════════════════════════════
#  Engine 3 – Direct HTTP streaming (last resort)
# ═══════════════════════════════════════════════════════════════════════════════

class DirectHTTPEngine:
    """Simple streaming download using httpx — works for direct links."""

    async def download(
        self,
        url: str,
        dest_dir: Path,
        progress_cb: ProgressCB,
    ) -> Path:
        parsed   = urllib.parse.urlparse(url)
        filename = sanitize_filename(Path(parsed.path).name) or "download"
        dest     = dest_dir / filename

        config.logger.info("Direct HTTP download: %s → %s", url, dest)
        await progress_cb("⏳ Starting direct download…")

        async with httpx.AsyncClient(
            follow_redirects=True,
            timeout=httpx.Timeout(30.0, read=None),
            headers={"User-Agent": "Mozilla/5.0 LeechBot/1.0"},
        ) as client:
            async with client.stream("GET", url) as resp:
                resp.raise_for_status()
                total    = int(resp.headers.get("content-length", 0))
                done     = 0
                start_t  = time.monotonic()
                last_pct = -1.0

                with open(dest, "wb") as fh:
                    async for chunk in resp.aiter_bytes(chunk_size=512 * 1024):
                        fh.write(chunk)
                        done += len(chunk)

                        if total > 0:
                            pct     = done / total * 100
                            elapsed = time.monotonic() - start_t
                            speed   = done / elapsed if elapsed > 0 else 0
                            eta     = (total - done) / speed if speed > 0 else 0
                            if abs(pct - last_pct) >= 1.0:
                                last_pct = pct
                                await progress_cb(
                                    format_progress(
                                        "📥 Downloading (direct)",
                                        pct, done, total, speed, eta,
                                    )
                                )

        return dest


# ═══════════════════════════════════════════════════════════════════════════════
#  Public download function – tries engines in order
# ═══════════════════════════════════════════════════════════════════════════════

_jd_engine     = JDownloaderEngine()
_aria2_engine  = Aria2Engine()
_direct_engine = DirectHTTPEngine()


async def download(
    url: str,
    progress_cb: ProgressCB,
) -> Path:
    """
    Download `url` using the best available engine.
    Returns the local Path of the completed file.
    Raises on failure after exhausting all engines.
    """
    dest_dir = unique_dir(url)

    # ── Try JDownloader first (if configured) ─────────────────────────────
    if config.JD_EMAIL and config.JD_PASSWORD:
        try:
            config.logger.info("Attempting JDownloader engine…")
            return await retry_async(
                lambda: _jd_engine.download(url, dest_dir, progress_cb),
                retries=config.MAX_RETRIES,
            )
        except Exception as exc:
            config.logger.warning("JDownloader engine failed (%s). Trying aria2…", exc)
            await progress_cb(f"⚠️ JDownloader failed ({exc}). Falling back to aria2…")

    # ── Try aria2 ─────────────────────────────────────────────────────────
    try:
        config.logger.info("Attempting aria2 engine…")
        return await retry_async(
            lambda: _aria2_engine.download(url, dest_dir, progress_cb),
            retries=config.MAX_RETRIES,
        )
    except Exception as exc:
        config.logger.warning("aria2 engine failed (%s). Trying direct HTTP…", exc)
        await progress_cb(f"⚠️ aria2 failed ({exc}). Falling back to direct download…")

    # ── Direct HTTP fallback ───────────────────────────────────────────────
    config.logger.info("Attempting direct HTTP engine…")
    return await retry_async(
        lambda: _direct_engine.download(url, dest_dir, progress_cb),
        retries=config.MAX_RETRIES,
    )
