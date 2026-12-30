"""Process metrics and shared AnyIO limiter for the web event loop."""
import asyncio
import os
from contextlib import suppress
from datetime import datetime, timezone

import psutil
from anyio import to_thread


def configure_threadpool():
    limiter = to_thread.current_default_thread_limiter()
    value = os.getenv("DIP_THREADPOOL_TOKENS")
    if value is not None:
        try:
            if not value.isascii() or not value.isdecimal() or int(value) <= 0:
                raise ValueError
            limiter.total_tokens = int(value)
        except (ValueError, OverflowError):
            raise ValueError("DIP_THREADPOOL_TOKENS harus integer positif") from None
    with suppress(Exception):
        print(f"threadpool total_tokens={limiter.total_tokens}", flush=True)


class RuntimeMetrics:
    def __init__(self):
        self.active = 0
        self.task = None

    def start(self):
        if os.getenv("DIP_MEMORY_LOG", "0").strip().lower() in {"1", "true"}:
            if self.task is None or self.task.done():
                self.task = asyncio.create_task(self._sample())

    async def stop(self):
        if self.task is not None:
            self.task.cancel()
            with suppress(asyncio.CancelledError):
                await self.task
            self.task = None

    async def _sample(self):
        while True:
            # Retry on the next tick if process stats or stdout are unavailable.
            with suppress(Exception):
                process = psutil.Process()
                stats = to_thread.current_default_thread_limiter().statistics()
                print(
                    f"runtime_memory timestamp={datetime.now(timezone.utc).isoformat()} "
                    f"rss_mib={process.memory_info().rss / 2**20:.2f} "
                    f"threads={process.num_threads()} active_requests={self.active} "
                    f"borrowed_tokens={stats.borrowed_tokens} total_tokens={stats.total_tokens} "
                    f"tasks_waiting={stats.tasks_waiting}",
                    flush=True,
                )
            await asyncio.sleep(30)
