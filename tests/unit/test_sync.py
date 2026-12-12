"""Incremental read-only sync into SQLite."""

from __future__ import annotations

import json
import sqlite3

import pytest

from app.connectors.mock_backend import MockMailbox
from app.connectors.mock_generator import GeneratedMailbox
from app.db.repository import get_or_create_account
from app.sync import summarize, sync_mailbox


def run_sync(db: sqlite3.Connection, box: MockMailbox, snippet: int = 200) -> object:
    return sync_mailbox(
        db, box, account="mock", source="mock", snippet_max_chars=snippet, max_message_bytes=10**7
    )


def count(db: sqlite3.Connection, folder: str | None = None) -> int:
    if folder is None:
        return int(db.execute("SELECT COUNT(*) FROM messages").fetchone()[0])
    return int(
        db.execute(
            "SELECT COUNT(*) FROM messages m JOIN folders f ON f.id = m.folder_id WHERE f.name = ?",
            (folder,),
        ).fetchone()[0]
    )


def test_first_sync_stores_all_messages(
    db: sqlite3.Connection, small_mailbox: GeneratedMailbox
) -> None:
    box = small_mailbox.to_mock_mailbox()
    report = run_sync(db, box)
    assert report.fetched == len(small_mailbox.messages)  # type: ignore[attr-defined]
    assert count(db, "INBOX") == 100


def test_second_sync_fetches_nothing(
    synced_small: tuple[sqlite3.Connection, MockMailbox],
) -> None:
    db, box = synced_small
    report = run_sync(db, box)
    assert report.fetched == 0  # type: ignore[attr-defined]


def test_incremental_sync_picks_up_new_mail(
    synced_small: tuple[sqlite3.Connection, MockMailbox],
) -> None:
    db, box = synced_small
    before = count(db, "INBOX")
    box.append("INBOX", b"From: new@x.example\r\nSubject: new\r\n\r\nhi")
    report = run_sync(db, box)
    assert report.fetched == 1  # type: ignore[attr-defined]
    assert count(db, "INBOX") == before + 1


def test_sync_is_read_only(synced_small: tuple[sqlite3.Connection, MockMailbox]) -> None:
    db, box = synced_small
    snapshot = {
        f.name: [(uid, box.flags(f.name, uid)) for uid in box.uids(f.name)]
        for f in box.list_folders()
    }
    run_sync(db, box)
    after = {
        f.name: [(uid, box.flags(f.name, uid)) for uid in box.uids(f.name)]
        for f in box.list_folders()
    }
    assert snapshot == after


def test_uidvalidity_change_rebuilds_folder_cache(
    synced_small: tuple[sqlite3.Connection, MockMailbox],
) -> None:
    db, box = synced_small
    box.uid_move("INBOX", box.uids("INBOX")[:10], "Trash")
    box.reset_uidvalidity("INBOX")
    report = run_sync(db, box)
    inbox = next(f for f in report.folders if f.name == "INBOX")  # type: ignore[attr-defined]
    assert inbox.uidvalidity_reset
    assert inbox.removed == 100
    assert count(db, "INBOX") == 90
    assert count(db, "Trash") == 10


def test_sent_contacts_whitelist(
    synced_small: tuple[sqlite3.Connection, MockMailbox],
) -> None:
    db, _ = synced_small
    contacts = {r[0] for r in db.execute("SELECT address FROM contacts")}
    assert "mama.k@freemail.example" in contacts
    assert all(not c.startswith("owner@") for c in contacts)


def test_only_metadata_and_bounded_snippet_stored(
    db: sqlite3.Connection, small_mailbox: GeneratedMailbox
) -> None:
    run_sync(db, small_mailbox.to_mock_mailbox(), snippet=40)
    longest = db.execute("SELECT MAX(LENGTH(snippet)) FROM messages").fetchone()[0]
    assert longest <= 40
    columns = {r[1] for r in db.execute("PRAGMA table_info(messages)")}
    assert not {"body", "raw", "html", "content"} & columns


def test_flags_and_json_columns_roundtrip(
    synced_small: tuple[sqlite3.Connection, MockMailbox],
) -> None:
    db, _ = synced_small
    row = db.execute(
        "SELECT flags, to_addrs FROM messages m JOIN folders f ON f.id = m.folder_id "
        "WHERE f.name = 'Sent' LIMIT 1"
    ).fetchone()
    assert json.loads(row["flags"]) == ["\\Seen"]
    assert json.loads(row["to_addrs"])


def test_account_source_conflict(db: sqlite3.Connection) -> None:
    get_or_create_account(db, "acc", "mock")
    assert get_or_create_account(db, "acc", "mock") == 1
    with pytest.raises(ValueError, match="already exists"):
        get_or_create_account(db, "acc", "imap")


def test_summary(synced_small: tuple[sqlite3.Connection, MockMailbox]) -> None:
    db, _ = synced_small
    summary = summarize(db, "mock", top=3)
    assert summary.total == count(db)
    assert len(summary.top_domains) == 3
    assert summary.with_list_unsubscribe > 0
    assert summary.with_pdf > 0
    assert summary.contacts > 0
    assert "owner" not in " ".join(d for d, _ in summary.top_domains)


def test_summary_unknown_account(db: sqlite3.Connection) -> None:
    assert summarize(db, "nobody").total == 0


def test_messages_removed_on_the_server_vanish_from_the_cache(
    synced_small: tuple[sqlite3.Connection, MockMailbox],
) -> None:
    db, box = synced_small
    inbox_before = count(db, "INBOX")
    gone = box.uids("INBOX")[:4]
    box.create_folder("Elsewhere")
    box.uid_move("INBOX", gone, "Elsewhere")
    report = run_sync(db, box)
    inbox_report = next(f for f in report.folders if f.name == "INBOX")  # type: ignore[attr-defined]
    assert inbox_report.vanished == 4
    assert count(db, "INBOX") == inbox_before - 4
    assert count(db, "Elsewhere") == 4
    remaining = {
        r[0]
        for r in db.execute(
            "SELECT m.uid FROM messages m JOIN folders f ON f.id = m.folder_id "
            "WHERE f.name = 'INBOX'"
        )
    }
    assert not remaining & set(gone)
