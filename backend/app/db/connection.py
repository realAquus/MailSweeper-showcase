"""SQLite connection setup, file permissions and schema migrations."""

from __future__ import annotations

import re
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from importlib import resources
from pathlib import Path

from app.fsutil import PRIVATE_FILE_MODE, make_private_dir, write_private_file

_MIGRATION_NAME = re.compile(r"^(?P<version>\d{4})_[a-z0-9_]+\.sql$")


class MigrationError(RuntimeError):
    """Raised when the database schema cannot be brought up to date."""


def _secure_create(path: Path) -> None:
    """Create the data directory (0700) and an empty database file (0600)."""
    make_private_dir(path.parent)
    if not path.exists():
        write_private_file(path, b"")
    current = stat.S_IMODE(path.stat().st_mode)
    if current & 0o077:
        path.chmod(PRIVATE_FILE_MODE)


def available_migrations() -> list[tuple[int, str]]:
    """Return (version, sql) pairs for all bundled migrations, ordered by version."""
    found: list[tuple[int, str]] = []
    folder = resources.files("app.db") / "migrations"
    for entry in folder.iterdir():
        match = _MIGRATION_NAME.match(entry.name)
        if match:
            found.append((int(match.group("version")), entry.read_text(encoding="utf-8")))
    found.sort()
    versions = [v for v, _ in found]
    if versions != list(range(1, len(versions) + 1)):
        msg = f"migration versions must be contiguous from 1, got {versions}"
        raise MigrationError(msg)
    return found


def schema_version(conn: sqlite3.Connection) -> int:
    row = conn.execute("PRAGMA user_version").fetchone()
    return int(row[0])


def migrate(conn: sqlite3.Connection) -> int:
    """Apply pending migrations, each in its own transaction. Returns the new version."""
    current = schema_version(conn)
    migrations = available_migrations()
    latest = migrations[-1][0] if migrations else 0
    if current > latest:
        msg = f"database schema version {current} is newer than this program ({latest})"
        raise MigrationError(msg)
    for version, sql in migrations:
        if version <= current:
            continue
        try:
            conn.executescript(f"BEGIN;\n{sql}\nPRAGMA user_version = {version:d};\nCOMMIT;")
        except sqlite3.Error as exc:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            msg = f"migration {version:04d} failed: {exc}"
            raise MigrationError(msg) from exc
    return schema_version(conn)


def connect(path: Path) -> sqlite3.Connection:
    """Open (and create if needed) the database with WAL, foreign keys and migrations."""
    if str(path) != ":memory:":
        _secure_create(path)
    conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    if str(path) != ":memory:":
        mode = conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]
        if str(mode).lower() != "wal":
            msg = f"could not enable WAL mode (got {mode})"
            raise MigrationError(msg)
    conn.execute("PRAGMA synchronous = NORMAL")
    try:
        migrate(conn)
    except MigrationError:
        conn.close()
        raise
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Run a block inside BEGIN IMMEDIATE ... COMMIT, rolling back on any error."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")
