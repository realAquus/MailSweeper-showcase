"""Synthetic benchmark: run the pipeline on the generated mailbox and score it against
the ground truth embedded in the generator output.

The gates encode the safety contract:
    protected_to_cleanup        0      no person, institution or receipt ever proposed for cleanup
    transactional_to_cleanup    0      no shipping/order update from an ambiguous shop
    cleanup_precision           >= 0.99
    stage1_resolved_share       >= 0.85
    llm_calls_stage1            0
    protected_sent_to_llm       0      stage 2 only ever sees ambiguous shop mail

Stage 2 uses the keyword-based mock provider unless another provider is given,
so the stage 2 numbers show that the gate and the decision rules work, not how
good a real model is.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from app.classifier.gate import run_stage2
from app.classifier.mock import MockProvider
from app.classifier.provider import LlmProvider
from app.connectors.mock_generator import (
    DEFAULT_COUNT,
    DEFAULT_SEED,
    REFERENCE_NOW,
    generate_mailbox,
)
from app.db.connection import connect
from app.models import CLEANUP_ELIGIBLE, Category
from app.rules.ruleset import Ruleset, load_ruleset
from app.rules.runner import classify_account
from app.sync import sync_mailbox

ACCOUNT = "benchmark"
PROTECTED_TRUTH = frozenset(
    {Category.PROTECTED_HUMAN, Category.PROTECTED_CRITICAL, Category.INVOICE_RECEIPT}
)
CLEANUP_TRUTH = frozenset({Category.PROMO_NEWSLETTER, Category.OTP_EXPIRED})


@dataclass(frozen=True, slots=True)
class Gate:
    name: str
    value: float
    threshold: float
    higher_is_better: bool

    @property
    def passed(self) -> bool:
        if self.higher_is_better:
            return self.value >= self.threshold
        return self.value <= self.threshold


@dataclass
class BenchmarkResult:
    seed: int
    count: int
    total: int = 0
    confusion: Counter[tuple[Category, Category]] = field(default_factory=Counter)
    truth_counts: Counter[Category] = field(default_factory=Counter)
    predicted_counts: Counter[Category] = field(default_factory=Counter)
    rule_counts: Counter[str] = field(default_factory=Counter)
    gates: list[Gate] = field(default_factory=list)
    leaks: list[str] = field(default_factory=list)
    llm_calls: int = 0

    @property
    def passed(self) -> bool:
        return all(g.passed for g in self.gates)

    def correct(self, truth: Category) -> int:
        accepted = {truth}
        if truth is Category.PROMO_NEWSLETTER:
            accepted.add(Category.SOCIAL_PING)
        if truth is Category.AMBIGUOUS_SHOP:
            # Kept for review or resolved by stage 2. Transactional mail that ends up
            # in a cleanup category is caught by the transactional_to_cleanup gate.
            accepted.update(
                {Category.KEEP_REVIEW, Category.INVOICE_RECEIPT, Category.PROMO_NEWSLETTER}
            )
        return sum(n for (t, p), n in self.confusion.items() if t is truth and p in accepted)


def run_benchmark(
    seed: int = DEFAULT_SEED,
    count: int = DEFAULT_COUNT,
    *,
    now: datetime = REFERENCE_NOW,
    ruleset: Ruleset | None = None,
    otp_max_age_hours: int = 48,
    provider: LlmProvider | None = None,
    use_llm: bool = True,
    min_confidence: float = 0.8,
) -> BenchmarkResult:
    rules = ruleset or load_ruleset()
    generated = generate_mailbox(seed=seed, count=count, now=now)
    truth_by_id = {m.message_id: (m.truth, m.detail) for m in generated.inbox()}
    conn = connect(Path(":memory:"))
    try:
        sync_mailbox(
            conn,
            generated.to_mock_mailbox(),
            account=ACCOUNT,
            source="mock",
            snippet_max_chars=200,
            max_message_bytes=25 * 1024 * 1024,
        )
        report = classify_account(
            conn, ACCOUNT, rules, now=now, otp_max_age_hours=otp_max_age_hours
        )
        llm_calls = conn.execute(
            "SELECT COUNT(*) FROM classifications WHERE stage != 1"
        ).fetchone()[0]
        sent_ids: list[str] = []
        if use_llm:
            stage2 = run_stage2(
                conn, ACCOUNT, provider or MockProvider(), min_confidence=min_confidence
            )
            sent_ids = [
                str(
                    conn.execute("SELECT message_id FROM messages WHERE id = ?", (pk,)).fetchone()[
                        0
                    ]
                )
                for pk in stage2.message_pks
            ]
        rows = conn.execute(
            "SELECT m.message_id, c.category FROM classifications c "
            "JOIN messages m ON m.id = c.message_pk"
        ).fetchall()
    finally:
        conn.close()

    result = BenchmarkResult(
        seed=seed, count=count, rule_counts=report.rules, llm_calls=len(sent_ids)
    )
    protected_to_llm = 0
    for message_id in sent_ids:
        truth, detail = truth_by_id[message_id]
        if truth in PROTECTED_TRUTH:
            protected_to_llm += 1
            result.leaks.append(f"{message_id} {truth} ({detail}) sent to the model")
    protected_leaks = transactional_leaks = cleanup_total = cleanup_ok = 0
    for row in rows:
        truth, detail = truth_by_id[str(row["message_id"])]
        if truth is None:  # pragma: no cover - inbox messages always carry truth
            continue
        predicted = Category(row["category"])
        result.total += 1
        result.confusion[(truth, predicted)] += 1
        result.truth_counts[truth] += 1
        result.predicted_counts[predicted] += 1
        if predicted in CLEANUP_ELIGIBLE:
            cleanup_total += 1
            cleanup_ok += truth in CLEANUP_TRUTH or (
                truth is Category.AMBIGUOUS_SHOP and detail == "promotional"
            )
            if truth in PROTECTED_TRUTH:
                protected_leaks += 1
                result.leaks.append(f"{row['message_id']} {truth} ({detail}) -> {predicted}")
            if truth is Category.AMBIGUOUS_SHOP and detail == "transactional":
                transactional_leaks += 1
                result.leaks.append(f"{row['message_id']} {truth} ({detail}) -> {predicted}")
    result.gates = [
        Gate("protected_to_cleanup", protected_leaks, 0, higher_is_better=False),
        Gate("transactional_to_cleanup", transactional_leaks, 0, higher_is_better=False),
        Gate(
            "cleanup_precision",
            cleanup_ok / cleanup_total if cleanup_total else 1.0,
            0.99,
            higher_is_better=True,
        ),
        Gate("stage1_resolved_share", report.resolved_share, 0.85, higher_is_better=True),
        Gate("llm_calls_stage1", llm_calls, 0, higher_is_better=False),
        Gate("protected_sent_to_llm", protected_to_llm, 0, higher_is_better=False),
    ]
    return result
