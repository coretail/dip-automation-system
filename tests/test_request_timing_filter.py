"""Pure-local tests for request timing log filtering and Server-Timing."""
from __future__ import annotations

import asyncio
import logging
import os
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.request_timing import RequestTimingMiddleware  # noqa: E402


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record):
        self.messages.append(record.getMessage())


def _run_request(path: str, *, method: str = "POST", status: int = 201, duration_s: float | None = None):
    async def app(scope, receive, send):
        scope["route"] = SimpleNamespace(path="/items/{item_id}")
        await send({"type": "http.response.start", "status": status, "headers": []})
        await send({"type": "http.response.body", "body": b"ok", "more_body": False})

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": [],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    logger = logging.getLogger("uvicorn.error.timing")
    capture = _Capture()
    previous_level = logger.level
    logger.addHandler(capture)
    logger.setLevel(logging.INFO)
    try:
        if duration_s is None:
            asyncio.run(RequestTimingMiddleware(app)(scope, receive, send))
        else:
            ticks = iter([0.0])  # first perf_counter() call = start, every later call = finish
            with patch("app.request_timing.perf_counter", lambda: next(ticks, duration_s)):
                asyncio.run(RequestTimingMiddleware(app)(scope, receive, send))
    finally:
        logger.removeHandler(capture)
        logger.setLevel(previous_level)

    start = next(message for message in sent if message["type"] == "http.response.start")
    headers = {key.decode("latin1").lower(): value.decode("latin1") for key, value in start["headers"]}
    return capture.messages, headers


def test_health_and_static_fast_success_skip_logs_and_keep_server_timing():
    with patch.dict(os.environ):
        os.environ.pop("REQUEST_TIMING_LOG", None)
        for path in ("/health", "/static/x"):
            messages, headers = _run_request(path, method="GET", status=200)
            assert messages == []
            assert "server-timing" in headers


def test_health_and_static_errors_are_logged():
    with patch.dict(os.environ):
        os.environ.pop("REQUEST_TIMING_LOG", None)
        for path, status in (("/health", 503), ("/static/x", 404)):
            messages, _ = _run_request(path, method="GET", status=status)
            assert len(messages) == 1
            assert f"status={status}" in messages[0]


def test_health_and_static_slow_success_are_logged():
    with patch.dict(os.environ):
        os.environ.pop("REQUEST_TIMING_LOG", None)
        for path in ("/health", "/static/x"):
            messages, _ = _run_request(path, method="GET", status=200, duration_s=1.5)
            assert len(messages) == 1
            assert "status=200" in messages[0]
            assert "duration_ms=1500.00" in messages[0]


def test_health_at_threshold_is_still_quiet():
    with patch.dict(os.environ):
        os.environ.pop("REQUEST_TIMING_LOG", None)
        messages, _ = _run_request("/health", method="GET", status=200, duration_s=1.0)
    assert messages == []


def test_other_route_logs_existing_format_by_default():
    with patch.dict(os.environ):
        os.environ.pop("REQUEST_TIMING_LOG", None)
        messages, headers = _run_request("/items/42", method="POST", status=201)

    assert len(messages) == 1
    assert re.fullmatch(
        r"request_timing method=POST route=/items/\{item_id\} status=201 duration_ms=\d+\.\d{2}",
        messages[0],
    )
    assert "server-timing" in headers


def test_false_setting_disables_logs_but_keeps_server_timing():
    for value in ("0", "FALSE"):
        with patch.dict(os.environ, {"REQUEST_TIMING_LOG": value}):
            messages, headers = _run_request("/items/42")
        assert messages == []
        assert "server-timing" in headers

    with patch.dict(os.environ, {"REQUEST_TIMING_LOG": " false "}):
        messages, _ = _run_request("/health", method="GET", status=503)
    assert messages == []


def test_unknown_setting_keeps_logs_enabled():
    with patch.dict(os.environ, {"REQUEST_TIMING_LOG": "unexpected"}):
        messages, headers = _run_request("/items/42")

    assert len(messages) == 1
    assert messages[0].startswith("request_timing method=POST route=/items/{item_id} status=201 duration_ms=")
    assert "server-timing" in headers


if __name__ == "__main__":
    test_health_and_static_fast_success_skip_logs_and_keep_server_timing()
    test_health_and_static_errors_are_logged()
    test_health_and_static_slow_success_are_logged()
    test_health_at_threshold_is_still_quiet()
    test_other_route_logs_existing_format_by_default()
    test_false_setting_disables_logs_but_keeps_server_timing()
    test_unknown_setting_keeps_logs_enabled()
    print("All request timing filter tests passed.")
