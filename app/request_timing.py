"""Measure HTTP requests without buffering or logging request data."""

from contextlib import suppress
from uuid import uuid4
import logging
import os
from time import perf_counter

import psutil
from starlette.datastructures import MutableHeaders

logger = logging.getLogger("uvicorn.error.timing")

# /health and /static/ are polled constantly; log them only when something is off.
_QUIET_SLOW_MS = 1000.0


def _rss_mib():
    try:
        return round(psutil.Process().memory_info().rss / 2**20, 1)
    except Exception:
        return None


def _bucket(path):
    if path == "/health" or path.startswith("/static/"):
        return None
    parts = path.rstrip("/").split("/")
    for name in ("download-zip", "zip", "export-xlsx", "download", "pdf", "variants", "edit",
                 "preview", "generate", "lampiran", "nies", "raw-materials"):
        if name in parts:
            return name
    return None


class RequestTimingMiddleware:
    def __init__(self, app, metrics=None):
        self.metrics = metrics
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

        path = scope.get("path", "")
        enabled = os.getenv("REQUEST_TIMING_LOG", "1").strip().lower() not in {"0", "false"}
        method = scope.get("method")
        if method not in {"GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"}:
            method = "OTHER"
        request_id = None
        if self.metrics is not None:
            self.metrics.active += 1
        try:
            if enabled and self.metrics is not None and self.metrics.task is not None:
                with suppress(Exception):
                    bucket = _bucket(path)
                    if bucket:
                        request_id = uuid4().hex
                        logger.info("request_timing event=START request_id=%s method=%s bucket=%s rss_mib=%s",
                                    request_id, method, bucket, _rss_mib())
            await self.app(scope, receive, send_timed)
        finally:
            if self.metrics is not None:
                self.metrics.active -= 1
            elapsed_ms = (perf_counter() - started) * 1000
            quiet_path = path == "/health" or path.startswith("/static/")
            routine_ok = quiet_path and status is not None and status < 400 and elapsed_ms <= _QUIET_SLOW_MS
            if enabled and not routine_ok:
                with suppress(Exception):
                    route = getattr(scope.get("route"), "path", "unmatched")
                    suffix = f" event=END request_id={request_id} rss_mib={_rss_mib()}" if request_id else ""
                    logger.info(
                        "request_timing method=%s route=%s status=%s duration_ms=%.2f%s",
                        method, route, status, elapsed_ms, suffix,
                    )
