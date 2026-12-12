"""Synthetic benchmark gates (T-9) for stage 1 and stage 2 (mock provider)."""

from __future__ import annotations

import tomllib
from importlib import resources

import pytest

from app.benchmark import run_benchmark
from app.models import Category
from app.rules.ruleset import Ruleset, RulesetFile

pytestmark = pytest.mark.benchmark


@pytest.fixture(scope="module")
def result_42():  # type: ignore[no-untyped-def]
    return run_benchmark()


def test_all_gates_pass_on_seed_42(result_42) -> None:  # type: ignore[no-untyped-def]
    failed = [g for g in result_42.gates if not g.passed]
    assert not failed, (failed, result_42.leaks[:10])


def test_no_protected_message_proposed_for_cleanup(result_42) -> None:  # type: ignore[no-untyped-def]
    gate = next(g for g in result_42.gates if g.name == "protected_to_cleanup")
    assert gate.value == 0
    assert result_42.leaks == []


def test_stage1_resolves_most_mail_without_llm(result_42) -> None:  # type: ignore[no-untyped-def]
    gates = {g.name: g for g in result_42.gates}
    assert gates["stage1_resolved_share"].value >= 0.85
    assert gates["llm_calls_stage1"].value == 0


def test_stage1_alone_leaves_ambiguous_shop_mail_unresolved() -> None:
    result = run_benchmark(use_llm=False)
    ambiguous = result.truth_counts[Category.AMBIGUOUS_SHOP]
    assert result.confusion[(Category.AMBIGUOUS_SHOP, Category.AMBIGUOUS_SHOP)] == ambiguous
    assert result.llm_calls == 0
    assert result.passed


def test_only_ambiguous_shop_mail_reaches_stage_two(result_42) -> None:  # type: ignore[no-untyped-def]
    ambiguous = result_42.truth_counts[Category.AMBIGUOUS_SHOP]
    assert result_42.llm_calls == ambiguous
    gates = {g.name: g for g in result_42.gates}
    assert gates["protected_sent_to_llm"].value == 0
    # Stage 2 resolves every ambiguous message: kept for review or a promo proposal.
    assert result_42.confusion[(Category.AMBIGUOUS_SHOP, Category.AMBIGUOUS_SHOP)] == 0
    promo = result_42.confusion[(Category.AMBIGUOUS_SHOP, Category.PROMO_NEWSLETTER)]
    keep = result_42.confusion[(Category.AMBIGUOUS_SHOP, Category.KEEP_REVIEW)]
    assert promo > 0
    assert keep > 0
    assert gates["transactional_to_cleanup"].value == 0


class _AlwaysPromo:
    name = "always-promo"

    def classify(self, item):  # type: ignore[no-untyped-def]
        from app.classifier.schema import LlmLabel, LlmVerdict  # noqa: PLC0415

        return LlmVerdict(label=LlmLabel.PROMO, confidence=1.0)


def test_gates_catch_a_model_that_calls_everything_promo() -> None:
    """A careless model would propose order updates for cleanup; the gate fails."""
    result = run_benchmark(provider=_AlwaysPromo())
    gates = {g.name: g for g in result.gates}
    assert gates["transactional_to_cleanup"].value > 0
    assert not result.passed


@pytest.mark.parametrize(("seed", "count"), [(7, 600), (2026, 400)])
def test_gates_hold_for_other_seeds(seed: int, count: int) -> None:
    result = run_benchmark(seed, count)
    assert result.passed, ([g for g in result.gates if not g.passed], result.leaks[:10])


def test_gates_detect_a_broken_ruleset() -> None:
    """Without legal/authority keywords the law-firm newsletter leaks and a gate fails."""
    text = (resources.files("app.rules") / "rulesets" / "default.toml").read_text("utf-8")
    data = tomllib.loads(text)
    data["protected_critical"] = {}
    broken = Ruleset.from_file(RulesetFile.model_validate(data))
    result = run_benchmark(ruleset=broken)
    assert not result.passed
    gate = next(g for g in result.gates if g.name == "protected_to_cleanup")
    assert gate.value > 0
    assert any("newsletter_from_protected" in leak for leak in result.leaks)
