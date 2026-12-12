"""Logging configuration with secret redaction.

Every handler installed by setup_logging carries a RedactingFilter. Secrets
registered with register_secret (for example the IMAP password once it is
resolved) are replaced by a placeholder, and IMAP LOGIN/AUTHENTICATE command
arguments are masked even if a library logs protocol traffic.
"""

from __future__ import annotations

import logging
import re
import threading

REDACTED = "[REDACTED]"
_MIN_SECRET_LENGTH = 4

# An IMAP command line: "<tag> LOGIN <args>" or "<tag> AUTHENTICATE <args>".
_IMAP_AUTH_PATTERN = re.compile(
    r"(?P<cmd>\b[A-Za-z0-9.]{1,32} (?:LOGIN|AUTHENTICATE))(?P<args> [^\r\n]*)", re.IGNORECASE
)

_lock = threading.Lock()
_secrets: set[str] = set()


def register_secret(value: str | None) -> None:
    """Remember a secret so that it never appears in log output."""
    if value and len(value) >= _MIN_SECRET_LENGTH:
        with _lock:
            _secrets.add(value)


def clear_secrets() -> None:
    """Forget all registered secrets (used by tests)."""
    with _lock:
        _secrets.clear()


def redact(text: str) -> str:
    """Return text with registered secrets and IMAP auth arguments masked."""
    with _lock:
        secrets = sorted(_secrets, key=len, reverse=True)
    for secret in secrets:
        text = text.replace(secret, REDACTED)
    return _IMAP_AUTH_PATTERN.sub(lambda m: f"{m.group('cmd')} {REDACTED}", text)


class RedactingFilter(logging.Filter):
    """Rewrite each record's final message with secrets removed."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        cleaned = redact(message)
        if cleaned != message or record.args:
            record.msg = cleaned
            record.args = None
        return True


def setup_logging(level: int = logging.INFO) -> None:
    """Install a redacting stderr handler on the root logger (idempotent)."""
    root = logging.getLogger()
    for handler in root.handlers:
        if any(isinstance(f, RedactingFilter) for f in handler.filters):
            root.setLevel(level)
            return
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    handler.addFilter(RedactingFilter())
    root.addHandler(handler)
    root.setLevel(level)
