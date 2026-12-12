"""Stage 2 gate: only AMBIGUOUS_SHOP reaches a model, and the model can only make things safer."""

from __future__ import annotations

import sqlite3

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.classifier.gate import LlmGateError, ask_llm, decide, run_stage2
from app.classifier.mock import MockProvider
from app.classifier.provider import ProviderError
from app.classifier.schema import LlmInput, LlmLabel, LlmVerdict
from app.connectors.mock_backend import MockMailbox
from app.connectors.mock_generator import REFERENCE_NOW
from app.models import CLEANUP_ELIGIBLE, Category
from app.rules.ruleset import load_ruleset
from app.rules.runner import classify_account


class SpyProvider:
    """Records every input and answers with a fixed verdict (or fails)."""

    name = "spy"

    def __init__(self, verdict: LlmVerdict | None) -> None:
        self.verdict = verdict
        self.calls: list[LlmInput] = []

    def classify(self, item: LlmInput) -> LlmVerdict:
        self.calls.append(item)
        if self.verdict is None:
            msg = "model unavailable"
            raise ProviderError(msg)
        return self.verdict


@pytest.mark.parametrize("category", [c for c in Category if c is not Category.AMBIGUOUS_SHOP])
def test_gate_refuses_every_other_category(category: Category) -> None:
    spy = SpyProvider(LlmVerdict(label=LlmLabel.PROMO, confidence=1.0))
    with pytest.raises(LlmGateError, match="never be sent"):
        ask_llm(spy, category, sender_domain="x.example", subject="s", snippet="b")
    assert spy.calls == []


def test_gate_truncates_inputs() -> None:
    spy = SpyProvider(LlmVerdict(label=LlmLabel.UNSURE, confidence=0.1))
    ask_llm(
        spy,
        Category.AMBIGUOUS_SHOP,
        sender_domain=None,
        subject="s" * 2000,
        snippet="b" * 5000,
    )
    (item,) = spy.calls
    assert item.sender_domain == ""
    assert len(item.subject) == 500
    assert len(item.excerpt) == 1000


@pytest.mark.parametrize(
    ("verdict", "category", "rule"),
    [
        (
            LlmVerdict(label=LlmLabel.RECEIPT, confidence=0.1),
            Category.INVOICE_RECEIPT,
            "llm.receipt",
        ),
        (LlmVerdict(label=LlmLabel.PROMO, confidence=0.95), Category.PROMO_NEWSLETTER, "llm.promo"),
        (LlmVerdict(label=LlmLabel.PROMO, confidence=0.79), Category.KEEP_REVIEW, "llm.keep"),
        (LlmVerdict(label=LlmLabel.SHIPPING, confidence=1.0), Category.KEEP_REVIEW, "llm.keep"),
        (LlmVerdict(label=LlmLabel.ACCOUNT, confidence=1.0), Category.KEEP_REVIEW, "llm.keep"),
        (LlmVerdict(label=LlmLabel.UNSURE, confidence=1.0), Category.KEEP_REVIEW, "llm.keep"),
        (None, Category.KEEP_REVIEW, "llm.error"),
    ],
)
def test_decision_table(verdict: LlmVerdict | None, category: Category, rule: str) -> None:
    decision = decide(verdict, 0.8)
    assert (decision.category, decision.rule_id) == (category, rule)


@given(
    label=st.sampled_from(list(LlmLabel)),
    confidence=st.floats(min_value=0.0, max_value=1.0),
    threshold=st.floats(min_value=0.0, max_value=1.0),
)
def test_only_confident_promo_can_become_cleanup(
    label: LlmLabel, confidence: float, threshold: float
) -> None:
    decision = decide(LlmVerdict(label=label, confidence=confidence), threshold)
    if decision.category in CLEANUP_ELIGIBLE:
        assert label is LlmLabel.PROMO
        assert confidence >= threshold
    assert decision.category in {
        Category.KEEP_REVIEW,
        Category.INVOICE_RECEIPT,
        Category.PROMO_NEWSLETTER,
    }


def _classified(synced_small: tuple[sqlite3.Connection, MockMailbox]) -> sqlite3.Connection:
    db, _ = synced_small
    classify_account(db, "mock", load_ruleset(), now=REFERENCE_NOW)
    return db


def test_stage2_sees_only_ambiguous_shop_mail(synced_small) -> None:  # type: ignore[no-untyped-def]
    db = _classified(synced_small)
    ambiguous = {
        r[0]
        for r in db.execute(
            "SELECT message_pk FROM classifications WHERE category = 'AMBIGUOUS_SHOP'"
        )
    }
    assert ambiguous
    spy = SpyProvider(LlmVerdict(label=LlmLabel.UNSURE, confidence=0.0))
    report = run_stage2(db, "mock", spy, min_confidence=0.8)
    assert set(report.message_pks) == ambiguous
    assert report.asked == len(spy.calls) == len(ambiguous)
    assert report.outcomes == {Category.KEEP_REVIEW: len(ambiguous)}
    stage2 = db.execute(
        "SELECT COUNT(*) FROM classifications WHERE stage = 2 AND category = 'KEEP_REVIEW'"
    ).fetchone()[0]
    assert stage2 == len(ambiguous)
    # A second run has nothing left to ask.
    assert run_stage2(db, "mock", spy, min_confidence=0.8).asked == 0


def test_stage2_inputs_carry_no_addresses(synced_small) -> None:  # type: ignore[no-untyped-def]
    db = _classified(synced_small)
    spy = SpyProvider(LlmVerdict(label=LlmLabel.UNSURE, confidence=0.0))
    run_stage2(db, "mock", spy, min_confidence=0.8)
    for item in spy.calls:
        assert "@" not in item.sender_domain
        assert set(LlmInput.model_fields) == {"sender_domain", "subject", "excerpt"}


def test_provider_errors_keep_messages(synced_small) -> None:  # type: ignore[no-untyped-def]
    db = _classified(synced_small)
    report = run_stage2(db, "mock", SpyProvider(None), min_confidence=0.8)
    assert report.errors == report.asked > 0
    assert report.outcomes == {Category.KEEP_REVIEW: report.asked}
    rules = {r[0] for r in db.execute("SELECT rule_id FROM classifications WHERE stage = 2")}
    assert rules == {"llm.error"}


def test_prompt_injection_cannot_reach_protected_mail(synced_small) -> None:  # type: ignore[no-untyped-def]
    """A malicious model that answers PROMO for everything only affects ambiguous mail."""
    db = _classified(synced_small)
    before = dict(
        db.execute(
            "SELECT message_pk, category FROM classifications WHERE category != 'AMBIGUOUS_SHOP'"
        ).fetchall()
    )
    run_stage2(
        db,
        "mock",
        SpyProvider(LlmVerdict(label=LlmLabel.PROMO, confidence=1.0)),
        min_confidence=0.8,
    )
    after = {
        pk: db.execute(
            "SELECT category FROM classifications WHERE message_pk = ?", (pk,)
        ).fetchone()[0]
        for pk in before
    }
    assert after == before


def test_mock_provider_labels() -> None:
    provider = MockProvider()

    def label(subject: str) -> LlmLabel:
        return provider.classify(
            LlmInput(sender_domain="shop.example", subject=subject, excerpt="")
        ).label

    assert label("Your parcel is on its way - Paket unterwegs") is LlmLabel.SHIPPING
    assert label("Your account password changed") is LlmLabel.ACCOUNT
    assert label("New arrivals picked for you") is LlmLabel.PROMO
    assert label("Hello") is LlmLabel.UNSURE
    assert len(provider.calls) == 4
