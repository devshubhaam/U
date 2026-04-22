"""
queue.py - Single-worker async job queue.

Only ONE download/upload job runs at a time.
Subsequent requests are queued and processed sequentially.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import Any, Awaitable, Callable, Optional

import config


class JobStatus(Enum):
    PENDING   = auto()
    RUNNING   = auto()
    DONE      = auto()
    FAILED    = auto()
    CANCELLED = auto()


@dataclass
class Job:
    id: int
    url: str
    chat_id: int
    message_id: int          # status message the bot sent
    created_at: float = field(default_factory=time.monotonic)
    status: JobStatus = JobStatus.PENDING
    error: Optional[str] = None


class JobQueue:
    """
    FIFO queue that runs exactly one job at a time.

    Usage
    -----
    queue = JobQueue()
    await queue.start()                         # start background worker
    job = await queue.enqueue(url, chat, msg)   # add job
    await queue.stop()                          # graceful shutdown
    """

    def __init__(self) -> None:
        self._queue: asyncio.Queue[tuple[Job, Callable]] = asyncio.Queue()
        self._worker_task: Optional[asyncio.Task] = None
        self._job_counter: int = 0
        self._active_job: Optional[Job] = None

    # ── Public API ────────────────────────────────────────────────────────────

    async def start(self) -> None:
        self._worker_task = asyncio.create_task(self._worker(), name="queue_worker")
        config.logger.info("Job queue worker started.")

    async def stop(self) -> None:
        if self._worker_task:
            self._worker_task.cancel()
            try:
                await self._worker_task
            except asyncio.CancelledError:
                pass
        config.logger.info("Job queue worker stopped.")

    async def enqueue(
        self,
        url: str,
        chat_id: int,
        message_id: int,
        handler: Callable[[Job], Awaitable[Any]],
    ) -> Job:
        """Add a new job to the queue. Returns the Job object immediately."""
        self._job_counter += 1
        job = Job(
            id=self._job_counter,
            url=url,
            chat_id=chat_id,
            message_id=message_id,
        )
        await self._queue.put((job, handler))
        config.logger.info(
            "Job #%d enqueued (url=%.60s). Queue depth: %d",
            job.id, url, self._queue.qsize(),
        )
        return job

    @property
    def active_job(self) -> Optional[Job]:
        return self._active_job

    @property
    def pending_count(self) -> int:
        return self._queue.qsize()

    # ── Internal worker ───────────────────────────────────────────────────────

    async def _worker(self) -> None:
        config.logger.debug("Queue worker loop running.")
        while True:
            job, handler = await self._queue.get()
            self._active_job = job
            job.status = JobStatus.RUNNING
            config.logger.info("Job #%d starting (url=%.60s).", job.id, job.url)

            try:
                await handler(job)
                job.status = JobStatus.DONE
                config.logger.info("Job #%d completed successfully.", job.id)
            except asyncio.CancelledError:
                job.status = JobStatus.CANCELLED
                config.logger.warning("Job #%d cancelled.", job.id)
                raise
            except Exception as exc:
                job.status = JobStatus.FAILED
                job.error = str(exc)
                config.logger.error("Job #%d failed: %s", job.id, exc, exc_info=True)
            finally:
                self._active_job = None
                self._queue.task_done()


# Module-level singleton used by the rest of the app
job_queue = JobQueue()
