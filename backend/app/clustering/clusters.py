"""Group classified messages into (category, sender) clusters with a proposed action.

Proposals:
    OTP_EXPIRED, PROMO_NEWSLETTER, SOCIAL_PING  -> TRASH_BATCH (needs human approval)
    INVOICE_RECEIPT                             -> SAFE_ARCHIVE (move to a receipts folder)
    everything else                             -> KEEP_PROTECTED

The database enforces the same rule with CHECK constraints and triggers, so a
protected message cannot end up in a TRASH_BATCH cluster even through a bug here.
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field

from app.clustering.unsubscribe import best_unsubscribe
from app.db.connection import transaction
from app.db.repository import utc_now_iso
from app.models import CLEANUP_ELIGIBLE, Category, ClusterAction
from app.rules.runner import account_id

UNKNOWN_SENDER = "<unknown sender>"


def proposed_action(category: Category) -> ClusterAction:
    if category in CLEANUP_ELIGIBLE:
        return ClusterAction.TRASH_BATCH
    if category is Category.INVOICE_RECEIPT:
        return ClusterAction.SAFE_ARCHIVE
    return ClusterAction.KEEP_PROTECTED


@dataclass(frozen=True, slots=True)
class ClusterSummary:
    id: int
    key: str
    category: Category
    sender: str
    action: ClusterAction
    message_count: int
    total_bytes: int
    oldest_date: str | None
    newest_date: str | None
    list_unsubscribe: str | None
    sample_subjects: tuple[str, ...]


@dataclass
class _Group:
    members: list[int]
    total_bytes: int = 0
    oldest: str | None = None
    newest: str | None = None
    unsubscribe_headers: list[tuple[str, str | None]] = field(default_factory=list)


def build_clusters(conn: sqlite3.Connection, account: str) -> int:
    """Rebuild all clusters of an account from its classifications. Returns cluster count."""
    acc_id = account_id(conn, account)
    rows = conn.execute(
        "SELECT m.id, m.from_addr, m.size_bytes, m.date_utc, m.list_unsubscribe, c.category "
        "FROM classifications c JOIN messages m ON m.id = c.message_pk "
        "JOIN folders f ON f.id = m.folder_id WHERE f.account_id = ? ORDER BY m.id",
        (acc_id,),
    ).fetchall()
    groups: dict[tuple[Category, str], _Group] = defaultdict(lambda: _Group([]))
    for row in rows:
        key = (Category(row["category"]), row["from_addr"] or UNKNOWN_SENDER)
        group = groups[key]
        group.members.append(int(row["id"]))
        group.total_bytes += int(row["size_bytes"])
        date = row["date_utc"]
        if date and (group.oldest is None or date < group.oldest):
            group.oldest = date
        if date and (group.newest is None or date > group.newest):
            group.newest = date
        if row["list_unsubscribe"]:
            group.unsubscribe_headers.append((date or "", row["list_unsubscribe"]))
    stamp = utc_now_iso()
    with transaction(conn):
        conn.execute("DELETE FROM clusters WHERE account_id = ?", (acc_id,))
        for (category, sender), group in sorted(groups.items()):
            link = best_unsubscribe(group.unsubscribe_headers)
            cur = conn.execute(
                "INSERT INTO clusters (account_id, cluster_key, category, sender, "
                "proposed_action, message_count, total_bytes, oldest_date, newest_date, "
                "list_unsubscribe, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    acc_id,
                    f"{category.value}|{sender}",
                    category.value,
                    sender,
                    proposed_action(category).value,
                    len(group.members),
                    group.total_bytes,
                    group.oldest,
                    group.newest,
                    link,
                    stamp,
                ),
            )
            cluster_id = int(cur.lastrowid or 0)
            conn.executemany(
                "INSERT INTO cluster_members (cluster_id, message_pk) VALUES (?, ?)",
                [(cluster_id, pk) for pk in group.members],
            )
    return len(groups)


def list_clusters(
    conn: sqlite3.Connection,
    account: str,
    *,
    action: ClusterAction | None = None,
    samples: int = 3,
) -> list[ClusterSummary]:
    """Clusters ordered by size (largest first), with a few sample subjects each."""
    acc_id = account_id(conn, account)
    query = (
        "SELECT id, cluster_key, category, sender, proposed_action, message_count, "
        "total_bytes, oldest_date, newest_date, list_unsubscribe FROM clusters "
        "WHERE account_id = ?"
    )
    params: list[object] = [acc_id]
    if action is not None:
        query += " AND proposed_action = ?"
        params.append(action.value)
    query += " ORDER BY message_count DESC, cluster_key"
    result: list[ClusterSummary] = []
    for row in conn.execute(query, params).fetchall():
        subjects = tuple(
            str(r[0])
            for r in conn.execute(
                "SELECT m.subject FROM cluster_members cm JOIN messages m ON m.id = cm.message_pk "
                "WHERE cm.cluster_id = ? ORDER BY m.date_utc DESC, m.id LIMIT ?",
                (row["id"], samples),
            )
        )
        result.append(
            ClusterSummary(
                id=int(row["id"]),
                key=str(row["cluster_key"]),
                category=Category(row["category"]),
                sender=str(row["sender"]),
                action=ClusterAction(row["proposed_action"]),
                message_count=int(row["message_count"]),
                total_bytes=int(row["total_bytes"]),
                oldest_date=row["oldest_date"],
                newest_date=row["newest_date"],
                list_unsubscribe=row["list_unsubscribe"],
                sample_subjects=subjects,
            )
        )
    return result
