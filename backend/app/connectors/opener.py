"""Open the configured mailbox (mock directory or IMAP) for one operation at a time."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

from app.config import Settings
from app.connectors.base import BackendError, MailboxBackend
from app.connectors.credentials import resolve_password
from app.connectors.imap_backend import ImapBackend
from app.connectors.mock_backend import MockMailbox

MOCK_ACCOUNT = "mock"
SourceName = Literal["mock", "imap"]


class MailboxOpener:
    """Opens a fresh connection per operation. The IMAP password is resolved once
    (environment, keyring or prompt) and kept in memory only."""

    def __init__(self, settings: Settings, source: SourceName, mock_dir: Path | None) -> None:
        self.settings = settings
        self.source = source
        self.mock_dir = mock_dir or settings.data_dir / "mock"
        self._password: str | None = None

    def _imap_identity(self) -> tuple[str, str]:
        imap = self.settings.imap
        if not imap.host or not imap.username:
            msg = "imap.host and imap.username must be set in the config file"
            raise BackendError(msg)
        return imap.host, imap.username

    @property
    def account(self) -> str:
        if self.source == "mock":
            return MOCK_ACCOUNT
        host, username = self._imap_identity()
        return f"imap:{username}@{host}"

    def resolve_credentials(self) -> None:
        """Ask for the IMAP password now (raises CredentialError). No-op for mock."""
        if self.source == "imap" and self._password is None:
            host, username = self._imap_identity()
            self._password = resolve_password(host, username)

    @contextmanager
    def open(self) -> Iterator[MailboxBackend]:
        backend: MailboxBackend
        if self.source == "mock":
            backend = MockMailbox.load(self.mock_dir)
        else:
            self.resolve_credentials()
            backend = ImapBackend(self.settings.imap, str(self._password))
        try:
            yield backend
        finally:
            backend.close()
