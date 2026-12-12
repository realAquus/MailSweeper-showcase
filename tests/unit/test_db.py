"""SQLite setup: migrations, pragmas, permissions, constraints and FTS5."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from app.db import connection
from app.db.connection import MigrationError, connect, migrate, schema_version, transaction
from app.db.repository import fts_query, search_messages


def test_schema_created_with_wal_and_foreign_keys(db: sqlite3.Connection) -> None:
    assert schema_version(db) == len(connection.available_migrations())
    assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"accounts", "folders", "messages", "contacts", "classifications"} <= tables
    assert "messages_fts" in tables


def test_connect_is_idempotent(tmp_path: Path) -> None:
    path = tmp_path / "d" / "m.db"
    connect(path).close()
    conn = connect(path)
    assert schema_version(conn) == len(connection.available_migrations())
    conn.close()


def test_database_file_and_dir_are_private(tmp_path: Path) -> None:
    path = tmp_path / "new" / "nested" / "m.db"
    connect(path).close()
    assert path.stat().st_mode & 0o077 == 0
    assert path.parent.stat().st_mode & 0o077 == 0
    assert path.parent.parent.stat().st_mode & 0o077 == 0


def test_loose_permissions_are_tightened(tmp_path: Path) -> None:
    path = tmp_path / "m.db"
    path.touch(mode=0o644)
    path.chmod(0o644)
    connect(path).close()
    assert path.stat().st_mode & 0o077 == 0


def test_newer_schema_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "m.db"
    conn = connect(path)
    conn.execute("PRAGMA user_version = 999")
    with pytest.raises(MigrationError, match="newer"):
        migrate(conn)
    conn.close()
    with pytest.raises(MigrationError, match="newer"):
        connect(path)


def test_failed_migration_rolls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = sqlite3.connect(":memory:", isolation_level=None)
    monkeypatch.setattr(
        connection,
        "available_migrations",
        lambda: [(1, "CREATE TABLE ok (x INTEGER);"), (2, "CREATE TABLE broken (;")],
    )
    with pytest.raises(MigrationError, match="0002"):
        migrate(conn)
    assert schema_version(conn) == 1
    assert not conn.in_transaction
    conn.close()


def test_non_contiguous_migrations_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    class Entry:
        def __init__(self, name: str) -> None:
            self.name = name

        def read_text(self, encoding: str) -> str:
            return ""

    class Folder:
        def iterdir(self) -> list[Entry]:
            return [Entry("0001_a.sql"), Entry("0003_c.sql"), Entry("README.txt")]

    class Root:
        def __truediv__(self, other: str) -> Folder:
            return Folder()

    monkeypatch.setattr(connection.resources, "files", lambda _: Root())
    with pytest.raises(MigrationError, match="contiguous"):
        connection.available_migrations()


def test_transaction_rolls_back_on_error(db: sqlite3.Connection) -> None:
    def insert_then_fail() -> None:
        with transaction(db):
            db.execute(
                "INSERT INTO accounts (name, source, created_at) VALUES ('x', 'mock', 'now')"
            )
            raise RuntimeError

    with pytest.raises(RuntimeError):
        insert_then_fail()
    assert db.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 0


def test_check_constraints_reject_bad_values(db: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO accounts (name, source, created_at) VALUES ('x', 'pop3', 'now')")
    db.execute("INSERT INTO accounts (name, source, created_at) VALUES ('x', 'mock', 'now')")
    db.execute("INSERT INTO folders (account_id, name, uidvalidity) VALUES (1, 'INBOX', 1)")
    base = (
        "INSERT INTO messages (folder_id, uid, size_bytes, content_sha256, synced_at) "
        "VALUES (1, ?, 1, 'h', 'now')"
    )
    db.execute(base, (1,))
    with pytest.raises(sqlite3.IntegrityError):
        db.execute(base, (0,))
    with pytest.raises(sqlite3.IntegrityError):
        db.execute(
            "INSERT INTO classifications (message_pk, category, stage, rule_id, reason, "
            "ruleset_version, classified_at) VALUES (1, 'DELETE_ALL', 1, 'r', 'x', 'v', 'now')"
        )


def test_fts_search_and_trigger_sync(synced_small: tuple[sqlite3.Connection, object]) -> None:
    db, _ = synced_small
    hits = search_messages(db, "Rechnung")
    assert hits
    first = hits[0]
    db.execute("UPDATE messages SET subject = 'zzzuniquezzz', snippet = '' WHERE id = ?", (first,))
    assert search_messages(db, "zzzuniquezzz") == [first]
    db.execute("DELETE FROM messages WHERE id = ?", (first,))
    assert search_messages(db, "zzzuniquezzz") == []


@pytest.mark.parametrize(
    "hostile", ['"', "AND OR NOT", "subject:*", "a* NEAR(b)", ")(", "'; DROP TABLE messages;--"]
)
def test_fts_query_is_injection_safe(
    hostile: str, synced_small: tuple[sqlite3.Connection, object]
) -> None:
    db, _ = synced_small
    search_messages(db, hostile)  # must not raise
    assert db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] > 0


def test_fts_query_quotes_tokens() -> None:
    assert fts_query('a "b"') == '"a" """b"""'
    assert fts_query("   ") == ""
