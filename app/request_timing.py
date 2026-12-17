"""Measure HTTP requests without buffering or logging request data."""

import logging
import os
from time import perf_counter

from starlette.datastructures import MutableHeaders

logger = logging.getLogger("uvicorn.error.timing")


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
            log_enabled = os.getenv("REQUEST_TIMING_LOG", "1").strip().lower() not in {"0", "false"}
            if log_enabled and path != "/health" and not path.startswith("/static/"):
                route = getattr(scope.get("route"), "path", "unmatched")
                logger.info(
                    "request_timing method=%s route=%s status=%s duration_ms=%.2f",
                    scope["method"], route, status, (perf_counter() - started) * 1000,
                )
