"""Backend protocol shared by the mock mailbox and the IMAP client.

The protocol mirrors the IMAP operations MailSweeper needs and nothing more.
There is intentionally no operation for permanent deletion.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Protocol

# Capabilities the executor relies on (RFC 6851 MOVE, RFC 4315 UIDPLUS, RFC 6154 SPECIAL-USE).
CAP_MOVE = "MOVE"
CAP_UIDPLUS = "UIDPLUS"
CAP_SPECIAL_USE = "SPECIAL-USE"


class BackendError(RuntimeError):
    """Raised for mailbox access failures."""


@dataclass(frozen=True, slots=True)
class FolderInfo:
    name: str
    special_use: str | None = None  # e.g. "\\Sent", "\\Trash"


@dataclass(frozen=True, slots=True)
class FolderStatus:
    uidvalidity: int
    uidnext: int
    exists: int


@dataclass(frozen=True, slots=True)
class FetchedMessage:
    uid: int
    raw: bytes
    flags: frozenset[str]


class MailboxBackend(Protocol):
    def capabilities(self) -> frozenset[str]: ...

    def list_folders(self) -> list[FolderInfo]: ...

    def folder_status(self, folder: str) -> FolderStatus: ...

    def fetch_after(
        self, folder: str, after_uid: int, *, max_bytes: int
    ) -> Iterator[FetchedMessage]:
        """Yield messages with UID > after_uid in ascending UID order, read-only."""
        ...

    def fetch_uids(
        self, folder: str, uids: Iterable[int], *, max_bytes: int
    ) -> Iterator[FetchedMessage]:
        """Yield the given messages (missing UIDs are skipped), read-only."""
        ...

    def list_uids(self, folder: str) -> list[int]:
        """All UIDs currently in the folder, ascending, read-only."""
        ...

    def search_message_id(self, folder: str, message_id: str) -> list[int]:
        """UIDs of messages in folder whose Message-ID header equals message_id."""
        ...

    def create_folder(self, name: str) -> None:
        """Create a folder. Creating an existing folder is not an error."""
        ...

    def uid_move(self, folder: str, uids: Iterable[int], destination: str) -> dict[int, int]:
        """Move messages and return {source_uid: destination_uid} where known.

        This is the only state-changing operation. There is no delete operation.
        """
        ...

    def close(self) -> None: ...


_MESSAGE_ID = re.compile(r"^<[^<>\s\"\\]{1,500}>$")
_FOLDER_FORBIDDEN = re.compile(r"[\x00-\x1f\x7f*%]")


def valid_message_id(value: str) -> bool:
    """True for a plain <local@domain> Message-ID that is safe to put in a search."""
    return bool(_MESSAGE_ID.fullmatch(value))


def valid_folder_name(name: str) -> bool:
    """True for a folder name without control or wildcard characters."""
    return bool(name.strip()) and len(name) <= 500 and not _FOLDER_FORBIDDEN.search(name)
