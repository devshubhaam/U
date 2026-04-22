"""
main.py - Production entry point.

1. Start the HTTP health-check server (background thread, required by Koyeb).
2. Start the Telegram bot (async main loop).
"""

import asyncio
import healthcheck
from bot import main as bot_main

if __name__ == "__main__":
    healthcheck.start_in_background()
    asyncio.run(bot_main())
