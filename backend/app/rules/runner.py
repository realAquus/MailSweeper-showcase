"""Run stage 1 over all stored messages of an account and persist the results."""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from app.db.connection import transaction
from app.db.repository import utc_now_iso
from app.models import Category
from app.rules.engine import (
    Classification,
    MailboxContext,
    MessageFacts,
    canonical_address,
    classify,
)
from app.rules.ruleset import Ruleset

# Folders whose content is never classified: own mail, deleted mail, drafts, spam.
SKIPPED_SPECIAL_USE = ("\\Sent", "\\Trash", "\\Drafts", "\\Junk")
UNRESOLVED = frozenset({Category.AMBIGUOUS_SHOP, Category.KEEP_REVIEW})


class AccountNotFoundError(LookupError):
    pass


@dataclass
class ClassifyReport:
    total: int = 0
    counts: Counter[Category] = field(default_factory=Counter)
    rules: Counter[str] = field(default_factory=Counter)

    @property
    def resolved(self) -> int:
        return sum(n for cat, n in self.counts.items() if cat not in UNRESOLVED)

    @property
    def resolved_share(self) -> float:
        return self.resolved / self.total if self.total else 0.0


def account_id(conn: sqlite3.Connection, account: str) -> int:
    row = conn.execute("SELECT id FROM accounts WHERE name = ?", (account,)).fetchone()
    if row is None:
        msg = f"unknown account {account!r}; run sync first"
        raise AccountNotFoundError(msg)
    return int(row["id"])


def build_context(
    conn: sqlite3.Connection,
    acc_id: int,
    ruleset: Ruleset,
    *,
    now: datetime,
    otp_max_age_hours: int,
) -> MailboxContext:
    contacts = frozenset(
        canonical_address(str(r["address"]), ruleset)
        for r in conn.execute("SELECT address FROM contacts WHERE account_id = ?", (acc_id,))
    )
    sent_rows = conn.execute(
        "SELECT m.message_id, m.from_addr FROM messages m JOIN folders f ON f.id = m.folder_id "
        "WHERE f.account_id = ? AND f.special_use = ?",
        (acc_id, "\\Sent"),
    ).fetchall()
    sent_ids = frozenset(str(r["message_id"]) for r in sent_rows if r["message_id"])
    owners = frozenset(
        canonical_address(str(r["from_addr"]), ruleset) for r in sent_rows if r["from_addr"]
    )
    return MailboxContext(
        now=now,
        otp_max_age=timedelta(hours=otp_max_age_hours),
        sent_contacts=contacts - owners,
        sent_message_ids=sent_ids,
        owner_addresses=owners,
    )


def facts_from_row(row: sqlite3.Row) -> MessageFacts:
    date = datetime.fromisoformat(row["date_utc"]) if row["date_utc"] else None
    return MessageFacts(
        from_addr=row["from_addr"],
        from_domain=row["from_domain"],
        subject=row["subject"] or "",
        snippet=row["snippet"] or "",
        date_utc=date,
        in_reply_to=row["in_reply_to"],
        references_ids=tuple(json.loads(row["references_ids"])),
        list_unsubscribe=row["list_unsubscribe"],
        list_id=row["list_id"],
        precedence=row["precedence"],
        auto_submitted=row["auto_submitted"],
        bulk_markers=tuple(json.loads(row["bulk_markers"])),
        has_pdf=bool(row["has_pdf"]),
    )


MESSAGE_COLUMNS = (
    "m.id, m.from_addr, m.from_domain, m.subject, m.snippet, m.date_utc, m.in_reply_to, "
    "m.references_ids, m.list_unsubscribe, m.list_id, m.precedence, m.auto_submitted, "
    "m.bulk_markers, m.has_pdf"
)


def classifiable_rows(
    conn: sqlite3.Connection, acc_id: int, skip_folders: tuple[str, ...] = ()
) -> list[sqlite3.Row]:
    placeholders = ",".join("?" * len(SKIPPED_SPECIAL_USE))
    folder_filter = ""
    params: list[object] = [acc_id, *SKIPPED_SPECIAL_USE]
    if skip_folders:
        folder_filter = f" AND f.name NOT IN ({','.join('?' * len(skip_folders))})"
        params.extend(skip_folders)
    query = (
        f"SELECT {MESSAGE_COLUMNS} FROM messages m JOIN folders f ON f.id = m.folder_id "  # noqa: S608 - only placeholders are interpolated
        f"WHERE f.account_id = ? AND COALESCE(f.special_use, '') NOT IN ({placeholders})"
        f"{folder_filter} ORDER BY m.id"
    )
    return conn.execute(query, params).fetchall()


def classify_account(
    conn: sqlite3.Connection,
    account: str,
    ruleset: Ruleset,
    *,
    now: datetime,
    otp_max_age_hours: int = 48,
    skip_folders: tuple[str, ...] = (),
) -> ClassifyReport:
    """Classify every message outside Sent/Trash/Drafts/Junk and the skip list.

    Existing clusters of the account are dropped first, because the database
    refuses to reclassify a message that sits in a TRASH_BATCH cluster.
    """
    acc_id = account_id(conn, account)
    ctx = build_context(conn, acc_id, ruleset, now=now, otp_max_age_hours=otp_max_age_hours)
    report = ClassifyReport()
    stamp = utc_now_iso()
    with transaction(conn):
        conn.execute("DELETE FROM clusters WHERE account_id = ?", (acc_id,))
        rows: list[tuple[object, ...]] = []
        for row in classifiable_rows(conn, acc_id, skip_folders):
            result: Classification = classify(facts_from_row(row), ctx, ruleset)
            report.total += 1
            report.counts[result.category] += 1
            report.rules[result.rule_id] += 1
            rows.append(
                (
                    int(row["id"]),
                    result.category.value,
                    result.stage,
                    result.rule_id,
                    result.reason,
                    ruleset.version,
                    stamp,
                )
            )
        conn.executemany(
            "INSERT INTO classifications (message_pk, category, stage, rule_id, reason, "
            "confidence, ruleset_version, classified_at) VALUES (?, ?, ?, ?, ?, NULL, ?, ?) "
            "ON CONFLICT (message_pk) DO UPDATE SET category = excluded.category, "
            "stage = excluded.stage, rule_id = excluded.rule_id, reason = excluded.reason, "
            "confidence = NULL, ruleset_version = excluded.ruleset_version, "
            "classified_at = excluded.classified_at",
            rows,
        )
    return report
