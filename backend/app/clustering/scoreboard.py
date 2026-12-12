"""Noise scoreboard: the senders that account for most of the mailbox volume."""

from __future__ import annotations

import sqlite3
from collections import Counter
from dataclasses import dataclass

from app.clustering.unsubscribe import best_unsubscribe
from app.models import Category
from app.rules.runner import account_id


@dataclass(frozen=True, slots=True)
class SenderScore:
    rank: int
    sender: str
    message_count: int
    share: float
    total_bytes: int
    main_category: Category | None
    protected: bool
    unsubscribe: str | None


def top_senders(conn: sqlite3.Connection, account: str, limit: int = 20) -> list[SenderScore]:
    """Senders ranked by message count across all folders except Sent and Trash."""
    acc_id = account_id(conn, account)
    rows = conn.execute(
        "SELECT m.from_addr, m.size_bytes, m.date_utc, m.list_unsubscribe, c.category "
        "FROM messages m JOIN folders f ON f.id = m.folder_id "
        "LEFT JOIN classifications c ON c.message_pk = m.id "
        "WHERE f.account_id = ? AND COALESCE(f.special_use, '') NOT IN (?, ?) "
        "AND m.from_addr IS NOT NULL",
        (acc_id, "\\Sent", "\\Trash"),
    ).fetchall()
    total = len(rows)
    counts: Counter[str] = Counter()
    sizes: Counter[str] = Counter()
    categories: dict[str, Counter[Category]] = {}
    headers: dict[str, list[tuple[str, str | None]]] = {}
    for row in rows:
        sender = str(row["from_addr"])
        counts[sender] += 1
        sizes[sender] += int(row["size_bytes"])
        if row["category"]:
            categories.setdefault(sender, Counter())[Category(row["category"])] += 1
        if row["list_unsubscribe"]:
            headers.setdefault(sender, []).append((row["date_utc"] or "", row["list_unsubscribe"]))
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))[: max(0, limit)]
    result: list[SenderScore] = []
    for rank, (sender, n) in enumerate(ranked, start=1):
        cats = categories.get(sender, Counter())
        main = cats.most_common(1)[0][0] if cats else None
        protected = any(c in {Category.PROTECTED_CRITICAL, Category.PROTECTED_HUMAN} for c in cats)
        result.append(
            SenderScore(
                rank=rank,
                sender=sender,
                message_count=n,
                share=n / total if total else 0.0,
                total_bytes=sizes[sender],
                main_category=main,
                protected=protected,
                unsubscribe=best_unsubscribe(headers.get(sender, [])),
            )
        )
    return result
