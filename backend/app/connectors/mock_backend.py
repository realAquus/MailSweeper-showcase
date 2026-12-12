"""Offline mailbox that behaves like an IMAP server with MOVE, UIDPLUS and SPECIAL-USE.

State lives in a directory:
    mailbox.json        folders, UIDVALIDITY, UIDNEXT, uid -> message file and flags
    messages/<sha>.eml  raw RFC 5322 messages, named by their SHA-256

The executor runs the same code against this backend and against real IMAP, so
UID semantics match IMAP: UIDs only grow, a moved message gets a new UID in the
destination folder, and the mapping is reported like a COPYUID response.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from email import policy
from email.parser import BytesHeaderParser
from pathlib import Path
from typing import Any

from app.connectors.base import (
    CAP_MOVE,
    CAP_SPECIAL_USE,
    CAP_UIDPLUS,
    BackendError,
    FetchedMessage,
    FolderInfo,
    FolderStatus,
    valid_folder_name,
    valid_message_id,
)
from app.fsutil import make_private_dir, write_private_file

STATE_FILE = "mailbox.json"
MESSAGES_DIR = "messages"
STATE_VERSION = 1
_FILE_NAME = re.compile(r"^[0-9a-f]{64}\.eml$")


@dataclass
class _StoredMessage:
    file: str
    flags: set[str] = field(default_factory=set)


@dataclass
class _Folder:
    name: str
    special_use: str | None
    uidvalidity: int
    uidnext: int = 1
    messages: dict[int, _StoredMessage] = field(default_factory=dict)


class MockMailbox:
    """In-memory mailbox with optional persistence to a directory."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = root
        self._folders: dict[str, _Folder] = {}
        self._blobs: dict[str, bytes] = {}
        self._next_uidvalidity = 1000
        self.report_copyuid = True
        self.supports_move = True
        # Test hook: number of successful uid_move calls before a simulated failure.
        self.fail_moves_after: int | None = None

    # -- construction -----------------------------------------------------------

    def add_folder(self, name: str, special_use: str | None = None) -> None:
        """Add a folder during setup. Fails if it exists."""
        if name in self._folders:
            msg = f"folder already exists: {name}"
            raise BackendError(msg)
        if not valid_folder_name(name):
            msg = f"invalid folder name: {name!r}"
            raise BackendError(msg)
        self._folders[name] = _Folder(name, special_use, self._next_uidvalidity)
        self._next_uidvalidity += 1

    def append(self, folder: str, raw: bytes, flags: Iterable[str] = ()) -> int:
        target = self._folder(folder)
        file = hashlib.sha256(raw).hexdigest() + ".eml"
        self._blobs[file] = raw
        uid = target.uidnext
        target.messages[uid] = _StoredMessage(file, set(flags))
        target.uidnext += 1
        return uid

    def reset_uidvalidity(self, folder: str) -> None:
        """Simulate a server that renumbered a folder (UIDVALIDITY change)."""
        target = self._folder(folder)
        target.uidvalidity = self._next_uidvalidity
        self._next_uidvalidity += 1
        renumbered: dict[int, _StoredMessage] = {}
        for new_uid, uid in enumerate(sorted(target.messages), start=1):
            renumbered[new_uid] = target.messages[uid]
        target.messages = renumbered
        target.uidnext = len(renumbered) + 1

    # -- backend protocol ---------------------------------------------------------

    def capabilities(self) -> frozenset[str]:
        caps = {"IMAP4rev1", CAP_SPECIAL_USE}
        if self.supports_move:
            caps.add(CAP_MOVE)
        if self.report_copyuid:
            caps.add(CAP_UIDPLUS)
        return frozenset(caps)

    def list_folders(self) -> list[FolderInfo]:
        return [FolderInfo(f.name, f.special_use) for f in self._folders.values()]

    def folder_status(self, folder: str) -> FolderStatus:
        f = self._folder(folder)
        return FolderStatus(f.uidvalidity, f.uidnext, len(f.messages))

    def fetch_after(
        self, folder: str, after_uid: int, *, max_bytes: int
    ) -> Iterator[FetchedMessage]:
        f = self._folder(folder)
        for uid in sorted(u for u in f.messages if u > after_uid):
            stored = f.messages[uid]
            raw = self._blob(stored.file)[:max_bytes]
            yield FetchedMessage(uid, raw, frozenset(stored.flags))

    def fetch_uids(
        self, folder: str, uids: Iterable[int], *, max_bytes: int
    ) -> Iterator[FetchedMessage]:
        f = self._folder(folder)
        for uid in sorted(set(uids)):
            stored = f.messages.get(uid)
            if stored is not None:
                yield FetchedMessage(
                    uid, self._blob(stored.file)[:max_bytes], frozenset(stored.flags)
                )

    def list_uids(self, folder: str) -> list[int]:
        return sorted(self._folder(folder).messages)

    def search_message_id(self, folder: str, message_id: str) -> list[int]:
        if not valid_message_id(message_id):
            msg = f"refusing to search for an unusual Message-ID: {message_id!r}"
            raise BackendError(msg)
        f = self._folder(folder)
        found = []
        for uid, stored in sorted(f.messages.items()):
            headers = BytesHeaderParser(policy=policy.default).parsebytes(self._blob(stored.file))
            value = headers.get("Message-ID")
            if value is not None and str(value).strip() == message_id:
                found.append(uid)
        return found

    def create_folder(self, name: str) -> None:
        if name not in self._folders:
            self.add_folder(name)

    def uid_move(self, folder: str, uids: Iterable[int], destination: str) -> dict[int, int]:
        """Move messages and return {source_uid: destination_uid} like COPYUID."""
        if not self.supports_move:
            msg = "server does not support MOVE"
            raise BackendError(msg)
        if self.fail_moves_after is not None:
            if self.fail_moves_after <= 0:
                msg = "simulated connection loss during MOVE"
                raise BackendError(msg)
            self.fail_moves_after -= 1
        src = self._folder(folder)
        dst = self._folder(destination)
        if src is dst:
            msg = "source and destination folder are the same"
            raise BackendError(msg)
        mapping: dict[int, int] = {}
        for uid in sorted(set(uids)):
            stored = src.messages.pop(uid, None)
            if stored is None:
                continue
            dst.messages[dst.uidnext] = stored
            mapping[uid] = dst.uidnext
            dst.uidnext += 1
        # Servers without UIDPLUS do not report the new UIDs.
        return mapping if self.report_copyuid else {}

    def close(self) -> None:
        if self.root is not None:
            self.save()

    # -- inspection helpers for tests --------------------------------------------

    def uids(self, folder: str) -> list[int]:
        return sorted(self._folder(folder).messages)

    def raw_message(self, folder: str, uid: int) -> bytes:
        return self._blob(self._folder(folder).messages[uid].file)

    def flags(self, folder: str, uid: int) -> frozenset[str]:
        return frozenset(self._folder(folder).messages[uid].flags)

    # -- persistence ------------------------------------------------------------

    def save(self) -> None:
        if self.root is None:
            msg = "mailbox has no root directory"
            raise BackendError(msg)
        messages_dir = self.root / MESSAGES_DIR
        make_private_dir(messages_dir)
        for name, raw in self._blobs.items():
            path = messages_dir / name
            if not path.exists():
                write_private_file(path, raw)
        state = {
            "version": STATE_VERSION,
            "next_uidvalidity": self._next_uidvalidity,
            "folders": [
                {
                    "name": f.name,
                    "special_use": f.special_use,
                    "uidvalidity": f.uidvalidity,
                    "uidnext": f.uidnext,
                    "messages": [
                        {"uid": uid, "file": m.file, "flags": sorted(m.flags)}
                        for uid, m in sorted(f.messages.items())
                    ],
                }
                for f in self._folders.values()
            ],
        }
        tmp = self.root / (STATE_FILE + ".tmp")
        tmp.unlink(missing_ok=True)
        write_private_file(tmp, json.dumps(state, indent=1).encode("utf-8"))
        tmp.replace(self.root / STATE_FILE)

    @classmethod
    def load(cls, root: Path) -> MockMailbox:
        state_path = root / STATE_FILE
        if not state_path.is_file():
            msg = f"no mock mailbox found at {root} (run 'mailsweeper generate-mock' first)"
            raise BackendError(msg)
        try:
            state: dict[str, Any] = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            msg = f"unreadable mock mailbox state: {exc}"
            raise BackendError(msg) from exc
        if state.get("version") != STATE_VERSION:
            msg = f"unsupported mock mailbox version: {state.get('version')!r}"
            raise BackendError(msg)
        box = cls(root)
        box._next_uidvalidity = int(state["next_uidvalidity"])
        for folder in state["folders"]:
            f = _Folder(
                name=str(folder["name"]),
                special_use=folder["special_use"],
                uidvalidity=int(folder["uidvalidity"]),
                uidnext=int(folder["uidnext"]),
            )
            for item in folder["messages"]:
                file = str(item["file"])
                if not _FILE_NAME.fullmatch(file):
                    msg = f"invalid message file name in mock mailbox: {file!r}"
                    raise BackendError(msg)
                uid = int(item["uid"])
                if uid <= 0 or uid >= f.uidnext:
                    msg = f"invalid uid {uid} in folder {f.name!r}"
                    raise BackendError(msg)
                f.messages[uid] = _StoredMessage(file, set(item["flags"]))
            box._folders[f.name] = f
        return box

    # -- internals --------------------------------------------------------------

    def _folder(self, name: str) -> _Folder:
        try:
            return self._folders[name]
        except KeyError:
            msg = f"no such folder: {name}"
            raise BackendError(msg) from None

    def _blob(self, file: str) -> bytes:
        cached = self._blobs.get(file)
        if cached is not None:
            return cached
        if self.root is None or not _FILE_NAME.fullmatch(file):
            msg = f"message blob not available: {file}"
            raise BackendError(msg)
        try:
            raw = (self.root / MESSAGES_DIR / file).read_bytes()
        except OSError as exc:
            msg = f"message blob not readable: {file}"
            raise BackendError(msg) from exc
        if hashlib.sha256(raw).hexdigest() + ".eml" != file:
            msg = f"message blob failed integrity check: {file}"
            raise BackendError(msg)
        self._blobs[file] = raw
        return raw
