"""Data access functions. All SQL uses bound parameters, never string formatting."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime

from app.models import ParsedMessage


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass(frozen=True, slots=True)
class FolderRow:
    id: int
    name: str
    special_use: str | None
    uidvalidity: int
    last_uid: int


def get_or_create_account(conn: sqlite3.Connection, name: str, source: str) -> int:
    row = conn.execute("SELECT id, source FROM accounts WHERE name = ?", (name,)).fetchone()
    if row is not None:
        if row["source"] != source:
            msg = f"account {name!r} already exists with source {row['source']!r}"
            raise ValueError(msg)
        return int(row["id"])
    cur = conn.execute(
        "INSERT INTO accounts (name, source, created_at) VALUES (?, ?, ?)",
        (name, source, utc_now_iso()),
    )
    return int(cur.lastrowid or 0)


def get_folder(conn: sqlite3.Connection, account_id: int, name: str) -> FolderRow | None:
    row = conn.execute(
        "SELECT id, name, special_use, uidvalidity, last_uid FROM folders "
        "WHERE account_id = ? AND name = ?",
        (account_id, name),
    ).fetchone()
    if row is None:
        return None
    return FolderRow(
        int(row["id"]),
        row["name"],
        row["special_use"],
        int(row["uidvalidity"]),
        int(row["last_uid"]),
    )


def upsert_folder(
    conn: sqlite3.Connection, account_id: int, name: str, special_use: str | None, uidvalidity: int
) -> FolderRow:
    conn.execute(
        "INSERT INTO folders (account_id, name, special_use, uidvalidity) VALUES (?, ?, ?, ?) "
        "ON CONFLICT (account_id, name) DO UPDATE SET special_use = excluded.special_use",
        (account_id, name, special_use, uidvalidity),
    )
    folder = get_folder(conn, account_id, name)
    if folder is None:  # pragma: no cover - the row was just written
        msg = "folder upsert failed"
        raise RuntimeError(msg)
    return folder


def remove_cached_messages(conn: sqlite3.Connection, folder_id: int, uids: list[int]) -> int:
    """Forget cached messages (cluster membership first, so the guards allow it)."""
    removed = 0
    for start in range(0, len(uids), 500):
        chunk = uids[start : start + 500]
        marks = ",".join("?" * len(chunk))
        params = (folder_id, *chunk)
        conn.execute(
            "DELETE FROM cluster_members WHERE message_pk IN (SELECT id FROM messages "  # noqa: S608 - placeholders only
            f"WHERE folder_id = ? AND uid IN ({marks}))",
            params,
        )
        cur = conn.execute(
            f"DELETE FROM messages WHERE folder_id = ? AND uid IN ({marks})",  # noqa: S608 - placeholders only
            params,
        )
        removed += cur.rowcount
    return removed


def cached_uids(conn: sqlite3.Connection, folder_id: int) -> list[int]:
    return [
        int(r[0])
        for r in conn.execute(
            "SELECT uid FROM messages WHERE folder_id = ? ORDER BY uid", (folder_id,)
        )
    ]


def reset_folder(conn: sqlite3.Connection, folder_id: int, uidvalidity: int) -> int:
    """Drop cached messages of a folder whose UIDVALIDITY changed. Returns rows removed."""
    removed = remove_cached_messages(conn, folder_id, cached_uids(conn, folder_id))
    conn.execute(
        "UPDATE folders SET uidvalidity = ?, last_uid = 0 WHERE id = ?", (uidvalidity, folder_id)
    )
    return removed


def set_last_uid(conn: sqlite3.Connection, folder_id: int, last_uid: int) -> None:
    conn.execute(
        "UPDATE folders SET last_uid = MAX(last_uid, ?), last_synced_at = ? WHERE id = ?",
        (last_uid, utc_now_iso(), folder_id),
    )


def insert_message(
    conn: sqlite3.Connection, folder_id: int, uid: int, flags: frozenset[str], msg: ParsedMessage
) -> None:
    conn.execute(
        """
        INSERT INTO messages (
            folder_id, uid, message_id, from_addr, from_name, from_domain, to_addrs, cc_addrs,
            subject, date_utc, in_reply_to, references_ids, list_unsubscribe,
            list_unsubscribe_post, list_id, precedence, auto_submitted, bulk_markers,
            attachment_types, has_pdf, size_bytes, flags, content_sha256, snippet,
            parse_defects, synced_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (folder_id, uid) DO NOTHING
        """,
        (
            folder_id,
            uid,
            msg.message_id,
            msg.from_addr,
            msg.from_name,
            msg.from_domain,
            json.dumps(list(msg.to_addrs)),
            json.dumps(list(msg.cc_addrs)),
            msg.subject,
            msg.date_utc.isoformat() if msg.date_utc else None,
            msg.in_reply_to,
            json.dumps(list(msg.references_ids)),
            msg.list_unsubscribe,
            msg.list_unsubscribe_post,
            msg.list_id,
            msg.precedence,
            msg.auto_submitted,
            json.dumps(list(msg.bulk_markers)),
            json.dumps(list(msg.attachment_types)),
            int(msg.has_pdf),
            msg.size_bytes,
            json.dumps(sorted(flags)),
            msg.content_sha256,
            msg.snippet,
            msg.defects,
            utc_now_iso(),
        ),
    )


def rebuild_sent_contacts(conn: sqlite3.Connection, account_id: int) -> int:
    """Recompute the Sent-folder contact whitelist. Returns the number of contacts."""
    rows = conn.execute(
        "SELECT m.to_addrs, m.cc_addrs FROM messages m JOIN folders f ON f.id = m.folder_id "
        "WHERE f.account_id = ? AND f.special_use = '\\Sent'",
        (account_id,),
    ).fetchall()
    counts: dict[str, int] = {}
    for row in rows:
        for column in ("to_addrs", "cc_addrs"):
            for addr in json.loads(row[column]):
                counts[addr] = counts.get(addr, 0) + 1
    conn.execute("DELETE FROM contacts WHERE account_id = ? AND source = 'sent'", (account_id,))
    conn.executemany(
        "INSERT INTO contacts (account_id, address, source, message_count) "
        "VALUES (?, ?, 'sent', ?)",
        [(account_id, addr, n) for addr, n in sorted(counts.items())],
    )
    return len(counts)


def fts_query(text: str) -> str:
    """Turn free text into a safe FTS5 query: every token becomes a quoted phrase."""
    tokens = [t for t in text.split() if t]
    return " ".join('"' + t.replace('"', '""') + '"' for t in tokens[:20])


def search_messages(conn: sqlite3.Connection, text: str, limit: int = 50) -> list[int]:
    """Full-text search over subject and snippet. Returns message ids."""
    query = fts_query(text)
    if not query:
        return []
    rows = conn.execute(
        "SELECT rowid FROM messages_fts WHERE messages_fts MATCH ? ORDER BY rank LIMIT ?",
        (query, max(1, min(limit, 500))),
    ).fetchall()
    return [int(r[0]) for r in rows]
