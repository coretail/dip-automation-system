"""Pure-local regressions for safe-fetch exception log redaction."""
from __future__ import annotations

import asyncio
import logging
import socket
import ssl
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402

from app.safe_fetch import fetch_storage_bytes  # noqa: E402


URL = "https://files.example.test/document.pdf?token=presigned-secret-value"


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record):
        self.messages.append(record.getMessage())


class _FailingClient:
    def __init__(self, error: Exception):
        self.error = error

    def stream(self, *args, **kwargs):
        raise self.error


def _capture_safe_fetch_log(call):
    logger = logging.getLogger("app.safe_fetch")
    capture = _Capture()
    previous_level = logger.level
    logger.addHandler(capture)
    logger.setLevel(logging.WARNING)
    try:
        result = asyncio.run(call())
    finally:
        logger.removeHandler(capture)
        logger.setLevel(previous_level)
    return result, capture.messages


def test_fetch_network_exceptions_log_only_exception_class():
    failures = (
        httpx.ConnectError(f"connection failed for {URL}"),
        httpx.ReadTimeout(f"read timed out for {URL}"),
        ssl.SSLCertVerificationError(f"certificate rejected for {URL}"),
    )

    for error in failures:
        result, messages = _capture_safe_fetch_log(
            lambda: fetch_storage_bytes(
                _FailingClient(error),
                URL,
                label="regression",
                allowed_hosts={"files.example.test"},
            )
        )
        assert result is None
        assert len(messages) == 1
        message = messages[0]
        assert "gagal_ambil" in message
        assert type(error).__name__ in message
        assert URL not in message
        assert "?token=" not in message
        assert str(error) not in message


def _connect_error_from(cause: Exception) -> httpx.ConnectError:
    try:
        raise httpx.ConnectError(f"connection failed for {URL}") from cause
    except httpx.ConnectError as error:
        return error


def _assert_exception_chain_is_redacted(error: Exception, expected_chain: str):
    result, messages = _capture_safe_fetch_log(
        lambda: fetch_storage_bytes(
            _FailingClient(error),
            URL,
            label="regression",
            allowed_hosts={"files.example.test"},
        )
    )
    assert result is None
    assert len(messages) == 1
    message = messages[0]
    assert "gagal_ambil" in message
    assert expected_chain in message
    assert URL not in message
    assert "?token=" not in message
    assert "files.example.test" not in message

    pending = [error]
    seen = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        assert str(current) not in message
        cause = current.__cause__
        next_exception = cause if cause is not None else current.__context__
        if next_exception is not None:
            pending.append(next_exception)


def test_fetch_exception_chains_log_only_the_class_chain():
    cert_error = ssl.SSLCertVerificationError(f"certificate rejected for {URL}")
    _assert_exception_chain_is_redacted(
        _connect_error_from(cert_error),
        "ConnectError > SSLCertVerificationError",
    )

    dns_error = socket.gaierror(f"DNS lookup failed for {URL}")
    _assert_exception_chain_is_redacted(
        _connect_error_from(dns_error),
        "ConnectError > gaierror",
    )


def test_fetch_exception_chain_cycle_is_bounded():
    first = RuntimeError(f"outer failure for {URL}")
    second = ValueError(f"inner failure for {URL}")
    first.__cause__ = second
    second.__cause__ = first
    _assert_exception_chain_is_redacted(first, "RuntimeError > ValueError")


def test_fetch_rejected_url_log_label_is_unchanged():
    rejected_url = "https://169.254.169.254/latest/meta-data?token=local-test"
    result, messages = _capture_safe_fetch_log(
        lambda: fetch_storage_bytes(
            _FailingClient(AssertionError("client must not be called")),
            rejected_url,
            label="regression",
            allowed_hosts={"files.example.test"},
        )
    )

    assert result is None
    assert messages == [
        "[SAFE_FETCH] regression: url_ditolak (host=169.254.169.254)"
    ]
    assert "?token=" not in messages[0]


if __name__ == "__main__":
    test_fetch_network_exceptions_log_only_exception_class()
    test_fetch_exception_chains_log_only_the_class_chain()
    test_fetch_exception_chain_cycle_is_bounded()
    test_fetch_rejected_url_log_label_is_unchanged()
    print("All safe-fetch log reason tests passed.")
