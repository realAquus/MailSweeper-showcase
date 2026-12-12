"""Ruleset loading, validation and regular expression safety (ReDoS)."""

from __future__ import annotations

import re
import time
import tomllib
from importlib import resources
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.rules.ruleset import Ruleset, load_ruleset, parse_ruleset_toml

DEFAULT_TEXT = (resources.files("app.rules") / "rulesets" / "default.toml").read_text("utf-8")
ALL_PATTERNS = [
    p
    for section, keys in {
        "receipts": ("subject_patterns", "snippet_patterns"),
        "otp": ("keyword_patterns", "code_patterns"),
    }.items()
    for key in keys
    for p in tomllib.loads(DEFAULT_TEXT)[section][key]
]
# A quantified group that itself contains a quantifier, e.g. (a+)+ or (\w*)*.
NESTED_QUANTIFIER = re.compile(r"\([^)]*[+*][^)]*\)[+*{]")


def test_default_ruleset_loads_with_version() -> None:
    rules = load_ruleset()
    assert isinstance(rules, Ruleset)
    assert rules.version
    assert "kanzlei" in rules.critical_substrings
    assert "gmail.com" in rules.freemail_domains


@pytest.mark.parametrize("pattern", ALL_PATTERNS)
def test_patterns_have_no_nested_quantifiers(pattern: str) -> None:
    assert not NESTED_QUANTIFIER.search(pattern), pattern


@pytest.mark.parametrize("pattern", ALL_PATTERNS)
def test_patterns_run_in_linear_time_on_hostile_input(pattern: str) -> None:
    compiled = re.compile(pattern, re.IGNORECASE)
    hostile = [
        "a" * 20_000,
        "1" * 20_000,
        "A-" * 10_000,
        "best" * 5000 + "!",
        " " * 20_000 + "x",
    ]
    start = time.perf_counter()
    for text in hostile:
        compiled.search(text)
    assert time.perf_counter() - start < 0.5, pattern


def test_ruleset_file_from_path(tmp_path: Path) -> None:
    path = tmp_path / "rules.toml"
    path.write_text(DEFAULT_TEXT.replace('version = "', 'version = "custom-'), encoding="utf-8")
    assert load_ruleset(path).version.startswith("custom-")


def test_unknown_key_rejected() -> None:
    with pytest.raises(ValidationError):
        parse_ruleset_toml(DEFAULT_TEXT + "\n[extra]\nx = 1\n")


def test_invalid_regex_rejected() -> None:
    broken = DEFAULT_TEXT.replace("'\\brechnung\\b',", "'([unclosed',", 1)
    with pytest.raises(ValidationError, match="invalid pattern"):
        parse_ruleset_toml(broken)


def test_overlong_pattern_rejected() -> None:
    long_pattern = "'" + "a" * 400 + "',"
    broken = DEFAULT_TEXT.replace("'\\brechnung\\b',", long_pattern, 1)
    with pytest.raises(ValidationError, match="too long"):
        parse_ruleset_toml(broken)


def test_otp_patterns_required() -> None:
    data = tomllib.loads(DEFAULT_TEXT)
    data["otp"]["code_patterns"] = []
    from app.rules.ruleset import RulesetFile  # noqa: PLC0415

    with pytest.raises(ValidationError):
        RulesetFile.model_validate(data)


def test_domains_are_normalized() -> None:
    data = tomllib.loads(DEFAULT_TEXT)
    data["human"]["freemail_domains"] = [" Mail.Example. ", "", "mail.example"]
    from app.rules.ruleset import RulesetFile  # noqa: PLC0415

    parsed = RulesetFile.model_validate(data)
    assert parsed.human.freemail_domains == ["mail.example"]
