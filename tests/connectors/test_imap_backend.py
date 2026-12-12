"""IMAP backend unit tests with a scripted fake connection (no network)."""

from __future__ import annotations

import imaplib
import ssl
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.config import ImapSettings
from app.connectors import imap_backend
from app.connectors.base import BackendError
from app.connectors.imap_backend import (
    ImapBackend,
    _parse_fetch,
    decode_mutf7,
    encode_mutf7,
    format_uid_set,
    parse_copyuid,
    parse_uid_set,
    quote,
    special_use_for,
    tls_context,
)

SETTINGS = ImapSettings(host="imap.example", username="user@example.test")
RAW = b"Message-ID: <a@shop.example>\r\nSubject: hi\r\n\r\nbody"


class FakeConn:
    """Records every call. Responses can be overridden per command."""

    def __init__(self, caps: str = "IMAP4rev1 MOVE UIDPLUS") -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.caps = caps
        self.list_data: list[Any] = [
            b'(\\HasNoChildren) "/" "INBOX"',
            b'(\\HasNoChildren \\Sent) "/" "Sent"',
            b'(\\Noselect \\HasChildren) "/" "[Gmail]"',
            b'(\\HasNoChildren \\All) "/" "[Gmail]/All Mail"',
            b'(\\HasNoChildren) "/" "Papierkorb"',
            (b'(\\HasNoChildren) "/" {11}', b"Entw&APw-rfe"),
            b'(\\HasNoChildren) NIL "Bad\\"Quote"',
            b"garbage line",
            None,
        ]
        self.copyuid: list[Any] = [b"7 10:12 300:302"]
        self.search_result: list[Any] = [b"10 11 12"]
        self.fetch_result: list[Any] = [
            (b"1 (UID 10 FLAGS (\\Seen) BODY[]<0> {%d}" % len(RAW), RAW),
            b")",
        ]
        self.login_result: tuple[str, list[Any]] = ("OK", [b"logged in"])

    def login(self, user: str, password: str) -> tuple[str, list[Any]]:
        self.calls.append(("LOGIN", user))
        return self.login_result

    def capability(self) -> tuple[str, list[Any]]:
        return "OK", [self.caps.encode()]

    def select(self, mailbox: str, readonly: bool) -> tuple[str, list[Any]]:
        self.calls.append(("EXAMINE" if readonly else "SELECT", mailbox))
        return "OK", [b"3"]

    def list(self, directory: str, pattern: str) -> tuple[str, list[Any]]:
        self.calls.append(("LIST", directory, pattern))
        return "OK", self.list_data

    def status(self, mailbox: str, names: str) -> tuple[str, list[Any]]:
        self.calls.append(("STATUS", mailbox, names))
        return "OK", [b'"INBOX" (UIDVALIDITY 5 UIDNEXT 13 MESSAGES 3)']

    def uid(self, command: str, *args: Any) -> tuple[str, list[Any]]:
        self.calls.append(("UID", command, *args))
        if command == "SEARCH":
            return "OK", self.search_result
        if command == "FETCH":
            return "OK", self.fetch_result
        if command == "MOVE":
            return "OK", [b"done"]
        raise AssertionError(command)  # pragma: no cover

    def create(self, mailbox: str) -> tuple[str, list[Any]]:
        self.calls.append(("CREATE", mailbox))
        return "OK", [b"created"]

    def response(self, code: str) -> tuple[str, list[Any]]:
        self.calls.append(("RESPONSE", code))
        result = self.copyuid if any(c[:2] == ("UID", "MOVE") for c in self.calls) else [None]
        return code, result

    def logout(self) -> tuple[str, list[Any]]:
        self.calls.append(("LOGOUT",))
        return "BYE", [b""]

    def shutdown(self) -> None:
        self.calls.append(("SHUTDOWN",))

    def close(self) -> None:  # pragma: no cover - must never be called
        self.calls.append(("CLOSE",))
        msg = "CLOSE must never be sent"
        raise AssertionError(msg)

    def expunge(self) -> None:  # pragma: no cover - must never be called
        msg = "EXPUNGE must never be sent"
        raise AssertionError(msg)


def backend(conn: FakeConn | None = None) -> tuple[ImapBackend, FakeConn]:
    fake = conn or FakeConn()
    return ImapBackend(SETTINGS, "secret-pw", factory=lambda s, c: fake), fake


def commands(fake: FakeConn) -> list[str]:
    return [c[0] if c[0] != "UID" else f"UID {c[1]}" for c in fake.calls]


def test_reading_uses_examine_and_body_peek() -> None:
    imap, fake = backend()
    assert imap.list_uids("INBOX") == [10, 11, 12]
    messages = list(imap.fetch_uids("INBOX", [10, 11], max_bytes=1000))
    assert [(m.uid, m.raw, m.flags) for m in messages] == [(10, RAW, frozenset({"\\Seen"}))]
    assert ("EXAMINE", '"INBOX"') in fake.calls
    assert "SELECT" not in commands(fake)
    fetch = next(c for c in fake.calls if c[:2] == ("UID", "FETCH"))
    assert fetch[2] == "10:11"
    assert "BODY.PEEK[]<0.1000>" in fetch[3]
    imap.close()
    assert commands(fake)[-1] == "LOGOUT"
    assert "CLOSE" not in commands(fake)


def test_fetch_after_filters_the_star_range() -> None:
    imap, fake = backend()
    fake.search_result = [b"12"]
    assert [m.uid for m in imap.fetch_after("INBOX", 12, max_bytes=100)] == []
    search = next(c for c in fake.calls if c[:2] == ("UID", "SEARCH"))
    assert search[3:] == ("UID", "13:*")


def test_list_folders_parsing() -> None:
    imap, fake = backend()
    folders = {f.name: f.special_use for f in imap.list_folders()}
    assert folders == {
        "INBOX": None,
        "Sent": "\\Sent",
        "Papierkorb": "\\Trash",
        "Entwürfe": "\\Drafts",
        'Bad"Quote': None,
    }
    imap.list_folders()
    assert commands(fake).count("LIST") == 1  # cached


def test_status_and_incomplete_status() -> None:
    imap, fake = backend()
    status = imap.folder_status("INBOX")
    assert (status.uidvalidity, status.uidnext, status.exists) == (5, 13, 3)
    fake.status = lambda m, n: ("OK", [b'"INBOX" (MESSAGES 3)'])  # type: ignore[method-assign]
    with pytest.raises(BackendError, match="incomplete"):
        imap.folder_status("INBOX")


def test_uid_move_selects_writable_and_maps_copyuid() -> None:
    imap, fake = backend()
    mapping = imap.uid_move("INBOX", [12, 10, 11], "MailSweeper/Staging")
    assert mapping == {10: 300, 11: 301, 12: 302}
    assert ("SELECT", '"INBOX"') in fake.calls
    move = next(c for c in fake.calls if c[:2] == ("UID", "MOVE"))
    assert move[2:] == ("10:12", '"MailSweeper/Staging"')
    assert "CLOSE" not in commands(fake)


def test_uid_move_without_uidplus_returns_no_mapping() -> None:
    imap, fake = backend(FakeConn(caps="IMAP4rev1 MOVE"))
    fake.copyuid = [None]
    assert imap.uid_move("INBOX", [10], "Trash") == {}


def test_server_without_move_is_refused() -> None:
    imap, fake = backend(FakeConn(caps="IMAP4rev1 UIDPLUS"))
    with pytest.raises(BackendError, match="MOVE"):
        imap.uid_move("INBOX", [10], "Trash")
    assert not any(c[0] == "UID" for c in fake.calls)


def test_move_to_same_folder_is_refused() -> None:
    imap, _ = backend()
    with pytest.raises(BackendError, match="same"):
        imap.uid_move("INBOX", [1], "INBOX")


def test_create_folder_is_idempotent_and_encoded() -> None:
    imap, fake = backend()
    imap.create_folder("INBOX")
    imap.create_folder("Prüfung")
    assert [c for c in fake.calls if c[0] == "CREATE"] == [("CREATE", '"Pr&APw-fung"')]


@pytest.mark.parametrize("name", ["", "a*b", "a%b", "a\r\nb", "x" * 501])
def test_invalid_folder_names_are_refused(name: str) -> None:
    imap, fake = backend()
    with pytest.raises(BackendError, match="invalid folder"):
        imap.list_uids(name)
    assert not any(c[0] in {"EXAMINE", "SELECT"} for c in fake.calls)


def test_search_message_id_confirms_exact_header() -> None:
    imap, fake = backend()
    fake.search_result = [b"10"]
    assert imap.search_message_id("INBOX", "<a@shop.example>") == [10]
    search = next(c for c in fake.calls if c[:2] == ("UID", "SEARCH"))
    assert search[3:] == ("HEADER", "Message-ID", '"<a@shop.example>"')
    assert imap.search_message_id("INBOX", "<a@shop.exampl>") == []


@pytest.mark.parametrize("value", ['<a" OR ALL>', "no-brackets@x", "<a b@x>", "<>", "<a\r\n@x>"])
def test_search_refuses_unusual_message_ids(value: str) -> None:
    imap, fake = backend()
    with pytest.raises(BackendError, match="unusual"):
        imap.search_message_id("INBOX", value)
    assert not any(c[0] == "UID" for c in fake.calls)


def test_command_errors_become_backend_errors() -> None:
    imap, fake = backend()

    def failing(*args: Any) -> tuple[str, list[Any]]:
        raise imaplib.IMAP4.abort("connection lost")

    fake.uid = failing  # type: ignore[method-assign]
    with pytest.raises(BackendError, match="connection lost"):
        imap.list_uids("INBOX")
    fake.select = lambda m, r: ("NO", [b"no such folder"])  # type: ignore[method-assign]
    with pytest.raises(BackendError, match="no such folder"):
        imap.list_uids("Other")


def test_login_failure_closes_the_socket_and_hides_the_password() -> None:
    fake = FakeConn()
    fake.login_result = ("NO", [b"authentication failed"])
    with pytest.raises(BackendError, match="login failed") as excinfo:
        ImapBackend(SETTINGS, "secret-pw", factory=lambda s, c: fake)
    assert "secret-pw" not in str(excinfo.value)
    assert commands(fake)[-1] == "SHUTDOWN"


def test_connection_failure() -> None:
    def refuse(settings: ImapSettings, context: ssl.SSLContext) -> Any:
        raise ConnectionRefusedError("refused")

    with pytest.raises(BackendError, match="connection failed"):
        ImapBackend(SETTINGS, "pw", factory=refuse)


def test_missing_host_or_user() -> None:
    with pytest.raises(BackendError, match="must be configured"):
        ImapBackend(ImapSettings(), "pw", factory=lambda s, c: FakeConn())


def test_failed_capability_response() -> None:
    fake = FakeConn()
    fake.capability = lambda: ("NO", [None])  # type: ignore[method-assign]
    imap, _ = backend(fake)
    assert imap.capabilities() == frozenset()


def test_context_manager_logs_out_and_ignores_errors() -> None:
    fake = FakeConn()

    def broken_logout() -> None:
        raise OSError("gone")

    with ImapBackend(SETTINGS, "pw", factory=lambda s, c: fake):
        pass
    fake.logout = broken_logout  # type: ignore[method-assign]
    ImapBackend(SETTINGS, "pw", factory=lambda s, c: fake).close()


# -- TLS ---------------------------------------------------------------------------------


def test_tls_context_defaults_to_tls13_with_verification() -> None:
    context = tls_context(SETTINGS)
    assert context.minimum_version is ssl.TLSVersion.TLSv1_3
    assert context.check_hostname
    assert context.verify_mode is ssl.CERT_REQUIRED


def test_tls12_only_when_configured() -> None:
    context = tls_context(SETTINGS.model_copy(update={"min_tls_version": "1.2"}))
    assert context.minimum_version is ssl.TLSVersion.TLSv1_2
    assert context.check_hostname


class _PlainServer:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.capabilities: tuple[str, ...] = ("IMAP4REV1",)
        self.shut = False

    def shutdown(self) -> None:
        self.shut = True


def test_starttls_is_required(monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[_PlainServer] = []

    def factory(*args: Any, **kwargs: Any) -> _PlainServer:
        created.append(_PlainServer())
        return created[-1]

    monkeypatch.setattr(imap_backend.imaplib, "IMAP4", factory)
    settings = SETTINGS.model_copy(update={"security": "starttls", "port": 143})
    with pytest.raises(BackendError, match="STARTTLS"):
        imap_backend._default_factory(settings, tls_context(settings))
    assert created[0].shut


def test_starttls_upgrade(monkeypatch: pytest.MonkeyPatch) -> None:
    class Server(_PlainServer):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__()
            self.capabilities = ("IMAP4REV1", "STARTTLS")
            self.context: ssl.SSLContext | None = None

        def starttls(self, ssl_context: ssl.SSLContext) -> None:
            self.context = ssl_context

    monkeypatch.setattr(imap_backend.imaplib, "IMAP4", Server)
    settings = SETTINGS.model_copy(update={"security": "starttls"})
    context = tls_context(settings)
    conn = imap_backend._default_factory(settings, context)
    assert conn.context is context


def test_implicit_tls_uses_the_verified_context(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def fake_ssl(host: str, port: int, *, ssl_context: ssl.SSLContext, timeout: float) -> str:
        seen.update(host=host, port=port, context=ssl_context, timeout=timeout)
        return "conn"

    monkeypatch.setattr(imap_backend.imaplib, "IMAP4_SSL", fake_ssl)
    context = tls_context(SETTINGS)
    assert imap_backend._default_factory(SETTINGS, context) == "conn"
    assert seen == {"host": "imap.example", "port": 993, "context": context, "timeout": 30.0}


def test_default_factory_without_host() -> None:
    with pytest.raises(BackendError, match="host"):
        imap_backend._default_factory(ImapSettings(), tls_context(SETTINGS))


# -- pure helpers -------------------------------------------------------------------------


@given(st.text(min_size=0, max_size=40))
def test_mutf7_round_trip(name: str) -> None:
    encoded = encode_mutf7(name)
    assert encoded.isascii()
    assert decode_mutf7(encoded) == name


@pytest.mark.parametrize(
    ("plain", "encoded"),
    [("INBOX", "INBOX"), ("Entwürfe", "Entw&APw-rfe"), ("A&B", "A&-B"), ("日本語", "&ZeVnLIqe-")],
)
def test_mutf7_known_values(plain: str, encoded: str) -> None:
    assert encode_mutf7(plain) == encoded
    assert decode_mutf7(encoded) == plain


def test_quote() -> None:
    assert quote('a"b\\c') == '"a\\"b\\\\c"'


@given(st.sets(st.integers(min_value=1, max_value=10_000), min_size=1, max_size=60))
def test_uid_set_round_trip(uids: set[int]) -> None:
    assert parse_uid_set(format_uid_set(uids)) == sorted(uids)


def test_uid_set_validation() -> None:
    assert format_uid_set([3, 1, 2, 7, 9, 10]) == "1:3,7,9:10"
    assert parse_uid_set("5:3") == [5, 4, 3]
    with pytest.raises(ValueError, match="positive"):
        format_uid_set([])
    with pytest.raises(ValueError, match="positive"):
        format_uid_set([0, 1])


def test_parse_copyuid_tolerates_garbage() -> None:
    assert parse_copyuid(None) == {}
    assert parse_copyuid([None, 5, b"1 2", "9 4:5 7:8", b"9 x y", b"9 1:3 4"]) == {4: 7, 5: 8}


def test_special_use_flags_win_over_names() -> None:
    assert special_use_for("Whatever", ["\\HasNoChildren", "\\trash"]) == "\\Trash"
    assert special_use_for("[Gmail]/Sent Mail", []) == "\\Sent"
    assert special_use_for("Projects", []) is None


def test_parse_fetch_variants() -> None:
    data = [
        (b"1 (BODY[]<0> {4}", b"abcd"),
        b" UID 7 FLAGS (\\Flagged))",
        (b"2 (FLAGS () BODY[] {2}",),
        (b"3 (BODY[] {2}", b"xy"),
        b")",
        "ignored",
    ]
    parsed = list(_parse_fetch(data))
    assert [(m.uid, m.raw, m.flags) for m in parsed] == [(7, b"abcd", frozenset({"\\Flagged"}))]
