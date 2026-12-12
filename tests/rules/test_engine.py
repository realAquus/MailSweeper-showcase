"""Unit tests for individual stage 1 rules and the rule order."""

from __future__ import annotations

import ast
from datetime import timedelta
from pathlib import Path

import pytest

from app.models import Category
from app.rules.engine import (
    DEFAULT_KEEP,
    bulk_signals,
    canonical_address,
    classify,
    critical_reason,
    domain_matches,
)
from app.rules.ruleset import load_ruleset

from .helpers import NOW, OWNER, RULES, SENT_ID, context, facts

BACKEND = Path(__file__).resolve().parents[2] / "backend" / "app"


def category(**changes: object) -> Category:
    return classify(facts(**changes), context(), RULES).category


def test_neutral_message_is_default_keep() -> None:
    result = classify(facts(), context(), RULES)
    assert result == DEFAULT_KEEP
    assert result.stage == 1


@pytest.mark.parametrize(
    ("domain", "protected"),
    [
        ("kanzlei-mueller.example", True),
        ("ra-kanzlei.example", True),
        ("finanzamt.example", True),
        ("mail.finanzamt-nord.example", True),
        ("zoll.bund.de", True),
        ("bund.de", True),
        ("agency.gov", True),
        ("stadt.gv.at", True),
        ("sparbank-direkt.example", True),
        ("bank.example", True),
        ("praxis-dr-weber.example", True),
        ("standesamt-mitte.example", True),
        ("legal.bigcorp.example", True),
        ("store-alpha.example", False),
        ("bankrupt-deals.example", False),
        ("lawnmower.example", False),
        ("example", False),
    ],
)
def test_critical_domain_matching(domain: str, protected: bool) -> None:
    assert (critical_reason(domain, RULES) is not None) is protected


def test_critical_reason_none_without_domain() -> None:
    assert critical_reason(None, RULES) is None
    assert critical_reason("", RULES) is None


def test_user_protected_domain_is_added() -> None:
    rules = load_ruleset(extra_protected_domains=("my-landlord.example",))
    assert critical_reason("mail.my-landlord.example", rules) is not None
    assert critical_reason("my-landlord.example", RULES) is None


def test_user_freemail_domain_is_added() -> None:
    rules = load_ruleset(extra_freemail_domains=("family-mail.example",))
    f = facts(from_addr="cousin@family-mail.example")
    assert classify(f, context(), rules).category is Category.PROTECTED_HUMAN
    assert classify(f, context(), RULES).category is Category.KEEP_REVIEW


def test_domain_matches_parent_domains_only() -> None:
    candidates = frozenset({"bund.de"})
    assert domain_matches("bund.de", candidates)
    assert domain_matches("a.b.bund.de", candidates)
    assert not domain_matches("notbund.de", candidates)


@pytest.mark.parametrize(
    ("addr", "expected"),
    [
        ("A.B+tag@GMAIL.com", "ab@gmail.com"),
        ("a.b+tag@web.de", "a.b@web.de"),
        ("no-at-sign", "no-at-sign"),
    ],
)
def test_canonical_address(addr: str, expected: str) -> None:
    assert canonical_address(addr, RULES) == expected


def test_bulk_signals_listed() -> None:
    f = facts(
        list_unsubscribe="<mailto:u@x.example>",
        list_id="<l.x.example>",
        precedence="junk",
        bulk_markers=("x-campaign-id",),
    )
    assert bulk_signals(f, RULES) == [
        "List-Unsubscribe",
        "List-Id",
        "Precedence: junk",
        "x-campaign-id header",
    ]


def test_rule_order_critical_beats_everything() -> None:
    assert (
        category(
            from_addr="info@kanzlei.example",
            in_reply_to=SENT_ID,
            has_pdf=True,
            subject="Your verification code 123456",
            list_unsubscribe="<mailto:u@kanzlei.example>",
        )
        is Category.PROTECTED_CRITICAL
    )


def test_rule_order_human_beats_receipt_otp_and_bulk() -> None:
    assert (
        category(
            from_addr="noreply@shop.example",
            in_reply_to=SENT_ID,
            has_pdf=True,
            list_unsubscribe="<mailto:u@shop.example>",
        )
        is Category.PROTECTED_HUMAN
    )


def test_rule_order_receipt_beats_otp_and_bulk() -> None:
    assert (
        category(
            subject="Your verification code 123456 and invoice",
            date_utc=NOW - timedelta(days=9),
            precedence="bulk",
        )
        is Category.INVOICE_RECEIPT
    )


def test_rule_order_otp_beats_bulk() -> None:
    assert (
        category(
            subject="Your login code is 123456",
            date_utc=NOW - timedelta(days=9),
            list_unsubscribe="<mailto:u@x.example>",
        )
        is Category.OTP_EXPIRED
    )


def test_fresh_otp_with_bulk_headers_is_kept() -> None:
    assert (
        category(
            subject="Your login code is 123456",
            date_utc=NOW - timedelta(hours=2),
            list_unsubscribe="<mailto:u@x.example>",
        )
        is Category.KEEP_REVIEW
    )


def test_social_beats_promo() -> None:
    assert (
        category(from_addr="n@linkedin.com", list_unsubscribe="<mailto:u@linkedin.com>")
        is Category.SOCIAL_PING
    )


def test_own_address_is_protected() -> None:
    assert category(from_addr=OWNER, precedence="bulk") is Category.PROTECTED_HUMAN


def test_otp_age_is_configurable() -> None:
    f = facts(subject="Your login code is 123456", date_utc=NOW - timedelta(hours=30))
    assert classify(f, context(), RULES).category is Category.KEEP_REVIEW
    short = context(otp_max_age=timedelta(hours=24))
    result = classify(f, short, RULES)
    assert result.category is Category.OTP_EXPIRED
    assert "24 hours" in result.reason


def test_reasons_are_explanatory() -> None:
    result = classify(facts(from_addr="x@kanzlei.example"), context(), RULES)
    assert result.rule_id == "critical.domain"
    assert "kanzlei" in result.reason


def test_classification_is_deterministic() -> None:
    f = facts(subject="Your login code is 123456", list_id="<x>")
    assert {classify(f, context(), RULES) for _ in range(20)} == {classify(f, context(), RULES)}


def test_overlong_text_is_bounded() -> None:
    f = facts(subject="x" * 100_000 + " invoice", snippet="y" * 100_000)
    assert classify(f, context(), RULES).category is Category.KEEP_REVIEW


# -- stage 1 makes no LLM or network calls ------------------------------------------------

FORBIDDEN_IMPORTS = (
    "app.classifier",
    "socket",
    "http",
    "urllib.request",
    "requests",
    "httpx",
    "ollama",
)


@pytest.mark.parametrize("package", ["rules", "clustering"])
def test_stage1_packages_import_no_llm_or_network_code(package: str) -> None:
    for path in (BACKEND / package).rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            for name in names:
                assert not any(
                    name == bad or name.startswith(bad + ".") for bad in FORBIDDEN_IMPORTS
                ), f"{path.name} imports {name}"
