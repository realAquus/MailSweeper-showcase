"""IMAP backend (imaplib) with the same contract as the mock mailbox.

Safety properties:
- TLS only (implicit TLS or STARTTLS), certificate and host name always verified.
- Reading uses EXAMINE and BODY.PEEK, so scanning never sets the \\Seen flag.
- The only state-changing commands are CREATE and UID MOVE. Servers without MOVE
  are refused; there is no COPY plus delete fallback.
- CLOSE is never sent: on a writable folder it would permanently remove every
  message that another client flagged as deleted. The session ends with LOGOUT.
- Virtual folders (\\All, \\Flagged, \\Important) are skipped so that Gmail's
  "All Mail" does not duplicate every message.
"""

from __future__ import annotations

import base64
import contextlib
import imaplib
import re
import ssl
from collections.abc import Callable, Iterable, Iterator
from typing import Any

from app.config import ImapSettings
from app.connectors.base import (
    CAP_MOVE,
    BackendError,
    FetchedMessage,
    FolderInfo,
    FolderStatus,
    valid_folder_name,
    valid_message_id,
)
from app.logging_setup import register_secret

FETCH_CHUNK = 50
MOVE_CHUNK = 500
SPECIAL_USE_FLAGS = ("\\Sent", "\\Trash", "\\Junk", "\\Drafts", "\\Archive")
VIRTUAL_FLAGS = ("\\All", "\\Flagged", "\\Important")
UNSELECTABLE_FLAGS = ("\\Noselect", "\\NonExistent")

# Fallback when the server does not announce SPECIAL-USE (RFC 6154).
SPECIAL_USE_BY_NAME: dict[str, str] = {
    "sent": "\\Sent",
    "sent items": "\\Sent",
    "sent messages": "\\Sent",
    "sent mail": "\\Sent",
    "gesendet": "\\Sent",
    "gesendete objekte": "\\Sent",
    "gesendete elemente": "\\Sent",
    "[gmail]/sent mail": "\\Sent",
    "trash": "\\Trash",
    "deleted items": "\\Trash",
    "deleted messages": "\\Trash",
    "papierkorb": "\\Trash",
    "gelöschte elemente": "\\Trash",
    "gelöschte objekte": "\\Trash",
    "[gmail]/trash": "\\Trash",
    "[gmail]/papierkorb": "\\Trash",
    "junk": "\\Junk",
    "spam": "\\Junk",
    "junk e-mail": "\\Junk",
    "[gmail]/spam": "\\Junk",
    "drafts": "\\Drafts",
    "entwürfe": "\\Drafts",
    "[gmail]/drafts": "\\Drafts",
    "[gmail]/entwürfe": "\\Drafts",
    "archive": "\\Archive",
    "archiv": "\\Archive",
}

_LIST_LINE = re.compile(rb'^\((?P<flags>[^)]*)\) (?P<delim>"(?:[^"\\]|\\.)*"|NIL) (?P<name>.*)$')
_STATUS_ITEM = re.compile(rb"(UIDVALIDITY|UIDNEXT|MESSAGES) (\d+)")
_FETCH_UID = re.compile(rb"UID (\d+)")
_FETCH_FLAGS = re.compile(rb"FLAGS \(([^)]*)\)")
_LITERAL = re.compile(rb"\{\d+\}$")

ImapFactory = Callable[[ImapSettings, ssl.SSLContext], Any]


# -- modified UTF-7 (RFC 3501 section 5.1.3) ----------------------------------------------


def encode_mutf7(name: str) -> str:
    out: list[str] = []
    pending: list[str] = []

    def flush() -> None:
        if pending:
            raw = "".join(pending).encode("utf-16-be")
            out.append(
                "&" + base64.b64encode(raw).decode("ascii").rstrip("=").replace("/", ",") + "-"
            )
            pending.clear()

    for ch in name:
        if 0x20 <= ord(ch) <= 0x7E:
            flush()
            out.append("&-" if ch == "&" else ch)
        else:
            pending.append(ch)
    flush()
    return "".join(out)


def decode_mutf7(name: str) -> str:
    def repl(match: re.Match[str]) -> str:
        body = match.group(1)
        if not body:
            return "&"
        padded = body.replace(",", "/") + "=" * (-len(body) % 4)
        return base64.b64decode(padded).decode("utf-16-be")

    try:
        return re.sub(r"&([A-Za-z0-9+,]*)-", repl, name)
    except (ValueError, UnicodeDecodeError):
        return name


def quote(value: str) -> str:
    """Quote an IMAP string argument."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _unquote(raw: bytes) -> str:
    text = raw.decode("utf-8", errors="replace").strip()
    if len(text) >= 2 and text[0] == text[-1] == '"':
        text = text[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return text


# -- UID sets -------------------------------------------------------------------------------


def format_uid_set(uids: Iterable[int]) -> str:
    ordered = sorted(set(uids))
    if not ordered or ordered[0] <= 0:
        msg = "UID sets need positive UIDs"
        raise ValueError(msg)
    parts: list[str] = []
    start = prev = ordered[0]
    for uid in ordered[1:]:
        if uid == prev + 1:
            prev = uid
            continue
        parts.append(str(start) if start == prev else f"{start}:{prev}")
        start = prev = uid
    parts.append(str(start) if start == prev else f"{start}:{prev}")
    return ",".join(parts)


def parse_uid_set(text: str) -> list[int]:
    result: list[int] = []
    for part in text.split(","):
        if ":" in part:
            a, b = (int(x) for x in part.split(":", 1))
            step = 1 if b >= a else -1
            result.extend(range(a, b + step, step))
        elif part:
            result.append(int(part))
    return result


def parse_copyuid(entries: list[Any] | None) -> dict[int, int]:
    """Parse COPYUID response codes into {source_uid: destination_uid}."""
    mapping: dict[int, int] = {}
    for entry in entries or []:
        if not isinstance(entry, bytes | str):
            continue
        text = entry.decode() if isinstance(entry, bytes) else entry
        fields = text.split()
        if len(fields) != 3:
            continue
        try:
            src, dst = parse_uid_set(fields[1]), parse_uid_set(fields[2])
        except ValueError:
            continue
        if len(src) == len(dst):
            mapping.update(zip(src, dst, strict=True))
    return mapping


def special_use_for(name: str, flags: Iterable[str]) -> str | None:
    for flag in flags:
        for special in SPECIAL_USE_FLAGS:
            if flag.lower() == special.lower():
                return special
    return SPECIAL_USE_BY_NAME.get(name.lower())


def _default_factory(settings: ImapSettings, context: ssl.SSLContext) -> Any:
    if settings.host is None:
        msg = "imap.host is not configured"
        raise BackendError(msg)
    if settings.security == "ssl":
        return imaplib.IMAP4_SSL(
            settings.host, settings.port, ssl_context=context, timeout=settings.timeout_seconds
        )
    conn = imaplib.IMAP4(settings.host, settings.port, timeout=settings.timeout_seconds)
    if "STARTTLS" not in conn.capabilities:
        conn.shutdown()
        msg = "server does not offer STARTTLS; refusing an unencrypted connection"
        raise BackendError(msg)
    conn.starttls(ssl_context=context)
    return conn


def tls_context(settings: ImapSettings) -> ssl.SSLContext:
    context = ssl.create_default_context(cafile=str(settings.ca_file) if settings.ca_file else None)
    context.minimum_version = (
        ssl.TLSVersion.TLSv1_3 if settings.min_tls_version == "1.3" else ssl.TLSVersion.TLSv1_2
    )
    context.check_hostname = True
    context.verify_mode = ssl.CERT_REQUIRED
    return context


class ImapBackend:
    """MailboxBackend over IMAP. Use as a context manager or call close()."""

    def __init__(
        self, settings: ImapSettings, password: str, *, factory: ImapFactory | None = None
    ) -> None:
        if not settings.host or not settings.username:
            msg = "imap.host and imap.username must be configured"
            raise BackendError(msg)
        register_secret(password)
        self.settings = settings
        try:
            self.conn = (factory or _default_factory)(settings, tls_context(settings))
        except (imaplib.IMAP4.error, OSError, ssl.SSLError) as exc:
            msg = f"IMAP connection failed: {exc}"
            raise BackendError(msg) from None
        try:
            self._ok(self.conn.login(settings.username, password), "LOGIN")
            typ, data = self.conn.capability()
        except (imaplib.IMAP4.error, OSError, BackendError) as exc:
            with contextlib.suppress(imaplib.IMAP4.error, OSError):
                self.conn.shutdown()
            msg = f"IMAP login failed: {exc}"
            raise BackendError(msg) from None
        self._caps = (
            frozenset(c.upper() for c in b" ".join(d for d in data if d).decode().split())
            if typ == "OK"
            else frozenset()
        )
        self._selected: tuple[str, bool] | None = None
        self._folders: list[FolderInfo] | None = None

    def __enter__(self) -> ImapBackend:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- helpers --------------------------------------------------------------------------

    @staticmethod
    def _ok(result: tuple[str, list[Any]], what: str) -> list[Any]:
        typ, data = result
        if typ != "OK":
            detail = b" ".join(d for d in data if isinstance(d, bytes)).decode(errors="replace")
            msg = f"IMAP {what} failed: {typ} {detail}".strip()
            raise BackendError(msg)
        return data

    def _call(self, what: str, fn: Callable[..., tuple[str, list[Any]]], *args: Any) -> list[Any]:
        try:
            return self._ok(fn(*args), what)
        except (imaplib.IMAP4.error, OSError) as exc:
            msg = f"IMAP {what} failed: {exc}"
            raise BackendError(msg) from None

    def _mailbox(self, folder: str) -> str:
        if not valid_folder_name(folder):
            msg = f"invalid folder name: {folder!r}"
            raise BackendError(msg)
        return quote(encode_mutf7(folder))

    def _select(self, folder: str, *, writable: bool) -> None:
        if self._selected == (folder, writable):
            return
        # select(readonly=True) sends EXAMINE.
        self._call("SELECT", self.conn.select, self._mailbox(folder), not writable)
        self._selected = (folder, writable)

    def _search(self, *criteria: str) -> list[int]:
        data = self._call("UID SEARCH", self.conn.uid, "SEARCH", None, *criteria)
        return sorted(int(x) for d in data if d for x in d.split())

    # -- protocol -----------------------------------------------------------------------

    def capabilities(self) -> frozenset[str]:
        return self._caps

    def list_folders(self) -> list[FolderInfo]:
        if self._folders is not None:
            return list(self._folders)
        data = self._call("LIST", self.conn.list, '""', "*")
        folders: list[FolderInfo] = []
        for item in data:
            if isinstance(item, tuple):  # name sent as a literal
                head, literal = item[0], item[1]
                match = _LIST_LINE.match(_LITERAL.sub(b"", head).rstrip() + b' ""')
                raw_name = literal
            elif isinstance(item, bytes):
                match = _LIST_LINE.match(item)
                raw_name = match.group("name") if match else b""
            else:
                continue
            if match is None:
                continue
            flags = match.group("flags").decode().split()
            if any(
                f.lower() in {u.lower() for u in UNSELECTABLE_FLAGS + VIRTUAL_FLAGS} for f in flags
            ):
                continue
            name = decode_mutf7(_unquote(raw_name))
            if not valid_folder_name(name):
                continue
            folders.append(FolderInfo(name, special_use_for(name, flags)))
        self._folders = folders
        return list(folders)

    def folder_status(self, folder: str) -> FolderStatus:
        data = self._call(
            "STATUS", self.conn.status, self._mailbox(folder), "(UIDVALIDITY UIDNEXT MESSAGES)"
        )
        values = {k.decode(): int(v) for d in data if d for k, v in _STATUS_ITEM.findall(d)}
        try:
            return FolderStatus(values["UIDVALIDITY"], values["UIDNEXT"], values["MESSAGES"])
        except KeyError:
            msg = f"incomplete STATUS response for {folder!r}"
            raise BackendError(msg) from None

    def list_uids(self, folder: str) -> list[int]:
        self._select(folder, writable=False)
        return self._search("ALL")

    def fetch_after(
        self, folder: str, after_uid: int, *, max_bytes: int
    ) -> Iterator[FetchedMessage]:
        self._select(folder, writable=False)
        # "n:*" always includes the highest UID, even if it is below n.
        uids = [u for u in self._search("UID", f"{after_uid + 1}:*") if u > after_uid]
        yield from self.fetch_uids(folder, uids, max_bytes=max_bytes)

    def fetch_uids(
        self, folder: str, uids: Iterable[int], *, max_bytes: int
    ) -> Iterator[FetchedMessage]:
        ordered = sorted(set(uids))
        for start in range(0, len(ordered), FETCH_CHUNK):
            chunk = ordered[start : start + FETCH_CHUNK]
            self._select(folder, writable=False)
            data = self._call(
                "UID FETCH",
                self.conn.uid,
                "FETCH",
                format_uid_set(chunk),
                f"(UID FLAGS BODY.PEEK[]<0.{int(max_bytes)}>)",
            )
            found = {m.uid: m for m in _parse_fetch(data)}
            for uid in chunk:
                if uid in found:
                    yield found[uid]

    def search_message_id(self, folder: str, message_id: str) -> list[int]:
        if not valid_message_id(message_id):
            msg = f"refusing to search for an unusual Message-ID: {message_id!r}"
            raise BackendError(msg)
        self._select(folder, writable=False)
        candidates = self._search("HEADER", "Message-ID", quote(message_id))
        # SEARCH HEADER is a substring match; confirm the exact value.
        confirmed: list[int] = []
        pattern = re.compile(
            rb"(?im)^message-id:[ \t]*" + re.escape(message_id.encode()) + rb"[ \t]*\r?$"
        )
        for fetched in self.fetch_uids(folder, candidates, max_bytes=64 * 1024):
            if pattern.search(fetched.raw):
                confirmed.append(fetched.uid)
        return confirmed

    def create_folder(self, name: str) -> None:
        if any(f.name == name for f in self.list_folders()):
            return
        self._call("CREATE", self.conn.create, self._mailbox(name))
        self._folders = None

    def uid_move(self, folder: str, uids: Iterable[int], destination: str) -> dict[int, int]:
        if CAP_MOVE not in self._caps:
            msg = "server does not support MOVE (RFC 6851); MailSweeper will not move mail"
            raise BackendError(msg)
        if folder == destination:
            msg = "source and destination folder are the same"
            raise BackendError(msg)
        target = self._mailbox(destination)
        ordered = sorted(set(uids))
        mapping: dict[int, int] = {}
        for start in range(0, len(ordered), MOVE_CHUNK):
            chunk = ordered[start : start + MOVE_CHUNK]
            self._select(folder, writable=True)
            self.conn.response("COPYUID")  # clear stale response codes
            self._call("UID MOVE", self.conn.uid, "MOVE", format_uid_set(chunk), target)
            _, codes = self.conn.response("COPYUID")
            mapping.update(parse_copyuid(codes))
        return mapping

    def close(self) -> None:
        # Never CLOSE (see module docstring). LOGOUT leaves flagged messages alone.
        with contextlib.suppress(imaplib.IMAP4.error, OSError):
            self.conn.logout()
        self._selected = None


def _parse_fetch(data: list[Any]) -> Iterator[FetchedMessage]:
    """Parse UID FETCH responses. Metadata may come before or after the literal."""
    items = list(data)
    for index, item in enumerate(items):
        if not isinstance(item, tuple) or len(item) < 2:
            continue
        meta = bytes(item[0])
        following = items[index + 1] if index + 1 < len(items) else None
        if isinstance(following, bytes):
            meta += b" " + following
        uid_match = _FETCH_UID.search(meta)
        if uid_match is None:
            continue
        flags_match = _FETCH_FLAGS.search(meta)
        flags = frozenset(flags_match.group(1).decode().split()) if flags_match else frozenset()
        yield FetchedMessage(int(uid_match.group(1)), bytes(item[1]), flags)
