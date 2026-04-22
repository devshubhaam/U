"""
bot.py - Telegram bot entry-point.

Handlers:
  /start   → welcome + owner setup
  /status  → current queue state
  /cancel  → (placeholder — single task cancellation)
  <url>    → enqueue a leech job
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import config
from downloader import download as do_download
from queue import job_queue, Job
from uploader import upload as do_upload
from utils import ThrottledMessage, human_size

# ─── URL detection regex ──────────────────────────────────────────────────────

URL_RE = re.compile(
    r"https?://"
    r"(?:(?:[A-Z0-9](?:[A-Z0-9-]{0,61}[A-Z0-9])?\.)+[A-Z]{2,6}\.?|"
    r"localhost|"
    r"\d{1,3}(?:\.\d{1,3}){3})"
    r"(?::\d+)?"
    r"(?:/?|[/?]\S+)",
    re.IGNORECASE,
)


# ─── Auth guard ───────────────────────────────────────────────────────────────

async def _is_authorized(update: Update) -> bool:
    uid = update.effective_user.id
    if config.OWNER_ID is None:
        return True  # First-run mode; /start will set it
    return uid == config.OWNER_ID


async def _deny(update: Update) -> None:
    await update.message.reply_text("⛔ Unauthorized.")


# ─── Handlers ─────────────────────────────────────────────────────────────────

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid  = update.effective_user.id
    name = update.effective_user.first_name or "there"

    if config.OWNER_ID is None:
        # First ever /start — inform the user of their ID
        await update.message.reply_text(
            f"👋 Hi {name}!\n\n"
            f"Your Telegram user ID is `{uid}`.\n"
            f"Set `OWNER_ID={uid}` in your environment variables to lock this bot to you.\n\n"
            f"Until then, *anyone* who finds this bot can use it.",
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    if not await _is_authorized(update):
        await _deny(update)
        return

    await update.message.reply_text(
        f"👋 Hi {name}! I'm your personal Leech Bot.\n\n"
        "Send me any download link and I'll fetch it and upload to Telegram as a streamable video.\n\n"
        "Commands:\n"
        "• `/status` — check queue\n"
        "• `/cancel` — cancel current job (if possible)\n",
        parse_mode=ParseMode.MARKDOWN,
    )


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _is_authorized(update):
        await _deny(update)
        return

    active  = job_queue.active_job
    pending = job_queue.pending_count

    if active:
        text = (
            f"⚙️ **Active job #{active.id}**\n"
            f"🔗 `{active.url[:80]}`\n"
            f"📋 Jobs in queue: {pending}"
        )
    else:
        text = f"😴 Bot is idle. Queue depth: {pending}"

    await update.message.reply_text(text, parse_mode=ParseMode.MARKDOWN)


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _is_authorized(update):
        await _deny(update)
        return
    # TODO: implement per-task cancellation via asyncio.Task.cancel()
    await update.message.reply_text(
        "⚠️ Cancel support is limited in this build. "
        "Restart the bot to abort all tasks.",
    )


async def handle_url(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _is_authorized(update):
        await _deny(update)
        return

    text = (update.message.text or "").strip()
    urls = URL_RE.findall(text)
    if not urls:
        await update.message.reply_text("⚠️ No valid URL found in your message.")
        return

    url = urls[0]

    # Inform the user about queue position
    pending = job_queue.pending_count
    active  = job_queue.active_job
    if active or pending:
        pos_text = f"⏳ Added to queue (position {pending + 1}). Waiting for current task to finish…"
    else:
        pos_text = "⏳ Starting download…"

    status_msg = await update.message.reply_text(
        f"{pos_text}\n🔗 `{url[:80]}`",
        parse_mode=ParseMode.MARKDOWN,
    )

    await job_queue.enqueue(
        url=url,
        chat_id=update.effective_chat.id,
        message_id=status_msg.message_id,
        handler=_make_job_handler(
            bot=context.bot,
            chat_id=update.effective_chat.id,
            status_msg=status_msg,
            url=url,
        ),
    )


# ─── Job handler factory ──────────────────────────────────────────────────────

def _make_job_handler(bot, chat_id: int, status_msg, url: str):
    """
    Return an async callable that downloads + uploads one URL.
    Bound to a specific status message for progress updates.
    """

    async def _handler(job: Job) -> None:
        throttled = ThrottledMessage(status_msg, min_interval=3.0)

        async def progress_cb(text: str) -> None:
            await throttled.update(text)

        local_file: Path | None = None

        try:
            # ── Download ──────────────────────────────────────────────
            config.logger.info("Job #%d: downloading %s", job.id, url)
            local_file = await do_download(url, progress_cb)
            config.logger.info(
                "Job #%d: downloaded → %s (%s)",
                job.id, local_file.name, human_size(local_file.stat().st_size),
            )

            # ── Upload ────────────────────────────────────────────────
            config.logger.info("Job #%d: uploading %s", job.id, local_file.name)
            await do_upload(
                bot=bot,
                chat_id=chat_id,
                file_path=local_file,
                status_msg_id=status_msg.message_id,
                progress_cb_text=progress_cb,
            )

            await throttled.flush(
                f"✅ **Done!** `{local_file.name}` uploaded successfully."
            )

        except Exception as exc:
            config.logger.error("Job #%d error: %s", job.id, exc, exc_info=True)
            await throttled.flush(f"❌ **Error:** {exc}")

            # Best-effort cleanup on failure
            if local_file and local_file.exists():
                try:
                    local_file.unlink()
                except Exception:
                    pass

    return _handler


# ─── Application setup & run ──────────────────────────────────────────────────

def build_app() -> Application:
    app = (
        Application.builder()
        .token(config.BOT_TOKEN)
        .read_timeout(300)
        .write_timeout(300)
        .connect_timeout(60)
        .build()
    )

    app.add_handler(CommandHandler("start",  cmd_start))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handle_url)
    )

    return app


async def main() -> None:
    config.logger.info("Starting Leech Bot…")

    app = build_app()

    # Start the job queue worker
    await job_queue.start()

    config.logger.info("Bot is running. Press Ctrl+C to stop.")
    await app.run_polling(
        allowed_updates=["message"],
        drop_pending_updates=True,
    )


if __name__ == "__main__":
    asyncio.run(main())
