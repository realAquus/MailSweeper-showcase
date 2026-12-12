"""Secrets must never reach log output."""

from __future__ import annotations

import logging

import pytest

from app.logging_setup import REDACTED, RedactingFilter, redact, register_secret, setup_logging


def test_registered_secret_is_redacted() -> None:
    register_secret("s3cr3t-pass")
    assert redact("login with s3cr3t-pass now") == f"login with {REDACTED} now"


def test_short_values_are_not_registered() -> None:
    register_secret("ab")
    register_secret(None)
    assert redact("ab") == "ab"


@pytest.mark.parametrize(
    "line",
    [
        'a001 LOGIN user@mail.example "pa ss"',
        "a002 login user@mail.example secret",
        "a003 AUTHENTICATE PLAIN dXNlcgBwYXNz",
    ],
)
def test_imap_auth_arguments_masked(line: str) -> None:
    cleaned = redact(line)
    assert REDACTED in cleaned
    assert "secret" not in cleaned
    assert "dXNlcgBwYXNz" not in cleaned
    assert "pa ss" not in cleaned


def test_filter_rewrites_formatted_record(caplog: pytest.LogCaptureFixture) -> None:
    register_secret("hunter2hunter2")
    logger = logging.getLogger("test.redaction")
    logger.addFilter(RedactingFilter())
    try:
        with caplog.at_level(logging.INFO, logger="test.redaction"):
            logger.info("password is %s", "hunter2hunter2")
            logger.info("no args here")
    finally:
        logger.filters.clear()
    assert "hunter2hunter2" not in caplog.text
    assert REDACTED in caplog.text
    assert "no args here" in caplog.text


def test_setup_logging_is_idempotent() -> None:
    root = logging.getLogger()
    before = list(root.handlers)
    try:
        setup_logging(logging.INFO)
        setup_logging(logging.DEBUG)
        added = [h for h in root.handlers if h not in before]
        assert len(added) == 1
        assert any(isinstance(f, RedactingFilter) for f in added[0].filters)
        assert root.level == logging.DEBUG
    finally:
        for handler in root.handlers[:]:
            if handler not in before:
                root.removeHandler(handler)
