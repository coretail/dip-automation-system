"""Measure HTTP requests without buffering or logging request data."""

import logging
import os
from time import perf_counter

from starlette.datastructures import MutableHeaders

logger = logging.getLogger("uvicorn.error.timing")

# /health and /static/ are polled constantly; log them only when something is off.
_QUIET_SLOW_MS = 1000.0


class RequestTimingMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        started = perf_counter()
        status = None

        async def send_timed(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                elapsed_ms = (perf_counter() - started) * 1000
                MutableHeaders(scope=message).append("Server-Timing", f"app;dur={elapsed_ms:.2f}")
            await send(message)

        try:
            await self.app(scope, receive, send_timed)
        finally:
            path = scope.get("path", "")
            elapsed_ms = (perf_counter() - started) * 1000
            log_enabled = os.getenv("REQUEST_TIMING_LOG", "1").strip().lower() not in {"0", "false"}
            quiet_path = path == "/health" or path.startswith("/static/")
            routine_ok = quiet_path and status is not None and status < 400 and elapsed_ms <= _QUIET_SLOW_MS
            if log_enabled and not routine_ok:
                route = getattr(scope.get("route"), "path", "unmatched")
                logger.info(
                    "request_timing method=%s route=%s status=%s duration_ms=%.2f",
                    scope["method"], route, status, elapsed_ms,
                )
