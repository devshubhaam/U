"""
healthcheck.py - Thin FastAPI app for Koyeb's HTTP health-check.

Koyeb requires a web service to listen on $PORT. This module starts
a minimal HTTP server in a background thread so the bot process
satisfies that requirement without interfering with the Telegram loop.
"""

from __future__ import annotations

import os
import threading

import uvicorn
from fastapi import FastAPI

api = FastAPI(title="LeechBot Health")


@api.get("/")
@api.get("/health")
async def health():
    return {"status": "ok"}


def start_in_background() -> None:
    port = int(os.environ.get("PORT", "8000"))

    def _run():
        uvicorn.run(api, host="0.0.0.0", port=port, log_level="warning")

    t = threading.Thread(target=_run, name="healthcheck", daemon=True)
    t.start()
