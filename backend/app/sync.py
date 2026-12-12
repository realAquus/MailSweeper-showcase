"""Incremental, read-only mailbox synchronization into the local SQLite store."""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass, field

from app.connectors.base import MailboxBackend
from app.db import repository as repo
from app.db.connection import transaction
from app.parsing.message import parse_message

log = logging.getLogger(__name__)


@dataclass
class FolderReport:
    name: str
    fetched: int = 0
    uidvalidity_reset: bool = False
    removed: int = 0
    vanished: int = 0


@dataclass
class SyncReport:
    account: str
    folders: list[FolderReport] = field(default_factory=list)
    contacts: int = 0

    @property
    def fetched(self) -> int:
        return sum(f.fetched for f in self.folders)


def sync_mailbox(
    conn: sqlite3.Connection,
    backend: MailboxBackend,
    *,
    account: str,
    source: str,
    snippet_max_chars: int,
    max_message_bytes: int,
) -> SyncReport:
    """Fetch messages newer than the stored high-water mark for every folder.

    A UIDVALIDITY change invalidates all cached UIDs of that folder, so its rows
    are dropped and the folder is fetched again from the start.
    """
    report = SyncReport(account=account)
    with transaction(conn):
        account_id = repo.get_or_create_account(conn, account, source)
    for info in backend.list_folders():
        status = backend.folder_status(info.name)
        folder_report = FolderReport(info.name)
        with transaction(conn):
            existing = repo.get_folder(conn, account_id, info.name)
            folder = repo.upsert_folder(
                conn, account_id, info.name, info.special_use, status.uidvalidity
            )
            if existing is not None and existing.uidvalidity != status.uidvalidity:
                log.warning("UIDVALIDITY changed for folder %s, resyncing", info.name)
                folder_report.uidvalidity_reset = True
                folder_report.removed = repo.reset_folder(conn, folder.id, status.uidvalidity)
                folder = repo.upsert_folder(
                    conn, account_id, info.name, info.special_use, status.uidvalidity
                )
            if existing is not None and not folder_report.uidvalidity_reset:
                # Messages moved or deleted elsewhere since the last sync.
                on_server = set(backend.list_uids(info.name))
                gone = [u for u in repo.cached_uids(conn, folder.id) if u not in on_server]
                folder_report.vanished = repo.remove_cached_messages(conn, folder.id, gone)
            highest = folder.last_uid
            for fetched in backend.fetch_after(
                info.name, folder.last_uid, max_bytes=max_message_bytes
            ):
                parsed = parse_message(fetched.raw, snippet_max_chars=snippet_max_chars)
                repo.insert_message(conn, folder.id, fetched.uid, fetched.flags, parsed)
                highest = max(highest, fetched.uid)
                folder_report.fetched += 1
            repo.set_last_uid(conn, folder.id, highest)
        report.folders.append(folder_report)
    with transaction(conn):
        report.contacts = repo.rebuild_sent_contacts(conn, account_id)
    return report


@dataclass(frozen=True)
class MailboxSummary:
    total: int
    per_folder: list[tuple[str, int]]
    with_list_unsubscribe: int
    with_pdf: int
    with_parse_defects: int
    contacts: int
    top_domains: list[tuple[str, int]]


def summarize(conn: sqlite3.Connection, account: str, top: int = 10) -> MailboxSummary:
    acc = conn.execute("SELECT id FROM accounts WHERE name = ?", (account,)).fetchone()
    if acc is None:
        return MailboxSummary(0, [], 0, 0, 0, 0, [])
    account_id = int(acc["id"])
    per_folder = [
        (str(r["name"]), int(r["n"]))
        for r in conn.execute(
            "SELECT f.name, COUNT(m.id) AS n FROM folders f "
            "LEFT JOIN messages m ON m.folder_id = f.id WHERE f.account_id = ? "
            "GROUP BY f.id ORDER BY f.name",
            (account_id,),
        )
    ]
    stats = conn.execute(
        "SELECT COUNT(*) AS total, "
        "COALESCE(SUM(m.list_unsubscribe IS NOT NULL), 0) AS unsub, "
        "COALESCE(SUM(m.has_pdf), 0) AS pdf, "
        "COALESCE(SUM(m.parse_defects > 0), 0) AS defects "
        "FROM messages m JOIN folders f ON f.id = m.folder_id WHERE f.account_id = ?",
        (account_id,),
    ).fetchone()
    top_domains = [
        (str(r["from_domain"]), int(r["n"]))
        for r in conn.execute(
            "SELECT m.from_domain, COUNT(*) AS n FROM messages m "
            "JOIN folders f ON f.id = m.folder_id "
            "WHERE f.account_id = ? AND f.special_use IS NOT '\\Sent' "
            "AND m.from_domain IS NOT NULL "
            "GROUP BY m.from_domain ORDER BY n DESC, m.from_domain LIMIT ?",
            (account_id, top),
        )
    ]
    contacts = conn.execute(
        "SELECT COUNT(*) FROM contacts WHERE account_id = ?", (account_id,)
    ).fetchone()[0]
    return MailboxSummary(
        total=int(stats["total"]),
        per_folder=per_folder,
        with_list_unsubscribe=int(stats["unsub"]),
        with_pdf=int(stats["pdf"]),
        with_parse_defects=int(stats["defects"]),
        contacts=int(contacts),
        top_domains=top_domains,
    )
