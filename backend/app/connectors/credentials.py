"""Resolve the IMAP password without ever storing it.

Order: MAILSWEEPER_IMAP_PASSWORD, then the OS keyring (if the optional `keyring`
package is installed), then an interactive prompt. The value is registered with
the log redaction filter as soon as it is known.
"""

from __future__ import annotations

import getpass
import importlib
import os
import sys
from collections.abc import Callable

from app.logging_setup import register_secret

PASSWORD_ENV_VAR = "MAILSWEEPER_IMAP_PASSWORD"  # noqa: S105 - variable name, not a secret
KEYRING_SERVICE = "mailsweeper"


class CredentialError(RuntimeError):
    pass


def _from_keyring(host: str, username: str) -> str | None:
    try:
        keyring = importlib.import_module("keyring")
    except ImportError:
        return None
    try:
        value = keyring.get_password(KEYRING_SERVICE, f"{username}@{host}")
    except Exception:  # noqa: BLE001 - keyring backends raise many error types
        return None
    return str(value) if value else None


def resolve_password(
    host: str,
    username: str,
    *,
    interactive: bool | None = None,
    prompt: Callable[[str], str] = getpass.getpass,
) -> str:
    """Return the IMAP password or raise CredentialError."""
    value = os.environ.get(PASSWORD_ENV_VAR) or _from_keyring(host, username)
    if not value:
        if interactive is None:
            interactive = sys.stdin.isatty()
        if interactive:
            value = prompt(f"IMAP password for {username}@{host}: ")
    if not value:
        msg = (
            f"no IMAP password: set {PASSWORD_ENV_VAR}, store it in the OS keyring "
            f"(service '{KEYRING_SERVICE}', user '{username}@{host}'), or run interactively"
        )
        raise CredentialError(msg)
    register_secret(value)
    return value
