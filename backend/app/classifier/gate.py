"""The only code path that calls a language model.

ask_llm() refuses every category except AMBIGUOUS_SHOP, so protected mail, people,
receipts and anything else never reach a model, even if a caller passes it by
mistake. The model can only move a message towards more protection or towards a
cleanup proposal that a human still has to approve:

    RECEIPT (any confidence)              -> INVOICE_RECEIPT
    PROMO with confidence >= threshold    -> PROMO_NEWSLETTER
    everything else, errors, low trust    -> KEEP_REVIEW
"""

from __future__ import annotations

import sqlite3
from collections import Counter
from dataclasses import dataclass, field

from app.classifier.provider import LlmProvider, ProviderError
from app.classifier.schema import LlmInput, LlmLabel, LlmVerdict
from app.db.connection import transaction
from app.models import Category
from app.rules.runner import account_id

STAGE2_CATEGORIES = frozenset({Category.AMBIGUOUS_SHOP})


class LlmGateError(RuntimeError):
    """Raised when a caller tries to send a non-eligible message to a model."""


@dataclass(frozen=True, slots=True)
class Stage2Decision:
    category: Category
    rule_id: str
    reason: str
    confidence: float | None


def ask_llm(
    provider: LlmProvider,
    category: Category,
    *,
    sender_domain: str | None,
    subject: str,
    snippet: str,
) -> LlmVerdict:
    if category not in STAGE2_CATEGORIES:
        msg = f"{category.value} messages must never be sent to a language model"
        raise LlmGateError(msg)
    item = LlmInput(
        sender_domain=(sender_domain or "")[:253],
        subject=subject[:500],
        excerpt=snippet[:1000],
    )
    return provider.classify(item)


def decide(verdict: LlmVerdict | None, min_confidence: float) -> Stage2Decision:
    if verdict is None:
        return Stage2Decision(
            Category.KEEP_REVIEW, "llm.error", "stage 2 failed; kept for review", None
        )
    if verdict.label is LlmLabel.RECEIPT:
        return Stage2Decision(
            Category.INVOICE_RECEIPT,
            "llm.receipt",
            f"local model: receipt ({verdict.confidence:.2f})",
            verdict.confidence,
        )
    if verdict.label is LlmLabel.PROMO and verdict.confidence >= min_confidence:
        return Stage2Decision(
            Category.PROMO_NEWSLETTER,
            "llm.promo",
            f"local model: advertising ({verdict.confidence:.2f})",
            verdict.confidence,
        )
    return Stage2Decision(
        Category.KEEP_REVIEW,
        "llm.keep",
        f"local model: {verdict.label.value.lower()} ({verdict.confidence:.2f}); kept for review",
        verdict.confidence,
    )


@dataclass
class Stage2Report:
    asked: int = 0
    errors: int = 0
    message_pks: list[int] = field(default_factory=list)
    outcomes: Counter[Category] = field(default_factory=Counter)


def run_stage2(
    conn: sqlite3.Connection,
    account: str,
    provider: LlmProvider,
    *,
    min_confidence: float,
) -> Stage2Report:
    """Ask the provider about every stage 1 AMBIGUOUS_SHOP message of the account."""
    acc_id = account_id(conn, account)
    rows = conn.execute(
        "SELECT m.id, m.from_domain, m.subject, m.snippet, c.category FROM classifications c "
        "JOIN messages m ON m.id = c.message_pk JOIN folders f ON f.id = m.folder_id "
        "WHERE f.account_id = ? AND c.category = ? AND c.stage = 1 ORDER BY m.id",
        (acc_id, Category.AMBIGUOUS_SHOP.value),
    ).fetchall()
    report = Stage2Report()
    updates: list[tuple[object, ...]] = []
    for row in rows:
        verdict: LlmVerdict | None
        try:
            verdict = ask_llm(
                provider,
                Category(row["category"]),
                sender_domain=row["from_domain"],
                subject=row["subject"],
                snippet=row["snippet"],
            )
        except ProviderError:
            verdict = None
            report.errors += 1
        report.asked += 1
        report.message_pks.append(int(row["id"]))
        decision = decide(verdict, min_confidence)
        report.outcomes[decision.category] += 1
        updates.append(
            (
                decision.category.value,
                decision.rule_id,
                decision.reason,
                decision.confidence,
                int(row["id"]),
            )
        )
    with transaction(conn):
        # Clusters are rebuilt afterwards; the guards forbid reclassifying members.
        conn.execute("DELETE FROM clusters WHERE account_id = ?", (acc_id,))
        conn.executemany(
            "UPDATE classifications SET category = ?, stage = 2, rule_id = ?, reason = ?, "
            "confidence = ? WHERE message_pk = ? AND category = 'AMBIGUOUS_SHOP'",
            updates,
        )
    return report
