"""Loading and validation of the stage 1 ruleset (TOML)."""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from functools import cache
from importlib import resources
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

DEFAULT_RULESET = "default.toml"
MAX_PATTERN_LENGTH = 300


def _normalize_domains(values: list[str]) -> list[str]:
    return sorted({v.strip().lower().strip(".") for v in values if v.strip()})


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class CriticalSection(_Section):
    domains: list[str] = Field(default_factory=list)
    domain_suffixes: list[str] = Field(default_factory=list)
    keywords_token: list[str] = Field(default_factory=list)
    keywords_substring: list[str] = Field(default_factory=list)
    keywords_suffix: list[str] = Field(default_factory=list)

    @field_validator("domains")
    @classmethod
    def _domains(cls, v: list[str]) -> list[str]:
        return _normalize_domains(v)

    @field_validator("keywords_token", "keywords_substring", "keywords_suffix", "domain_suffixes")
    @classmethod
    def _lower(cls, v: list[str]) -> list[str]:
        return sorted({x.strip().lower() for x in v if x.strip()})


class HumanSection(_Section):
    freemail_domains: list[str] = Field(default_factory=list)
    dotless_domains: list[str] = Field(default_factory=list)

    @field_validator("freemail_domains", "dotless_domains")
    @classmethod
    def _domains(cls, v: list[str]) -> list[str]:
        return _normalize_domains(v)


class PatternSection(_Section):
    @staticmethod
    def check_patterns(values: list[str]) -> list[str]:
        for pattern in values:
            if len(pattern) > MAX_PATTERN_LENGTH:
                msg = f"pattern too long: {pattern[:40]}..."
                raise ValueError(msg)
            try:
                re.compile(pattern)
            except re.error as exc:
                msg = f"invalid pattern {pattern!r}: {exc}"
                raise ValueError(msg) from exc
        return values


class ReceiptSection(PatternSection):
    subject_patterns: list[str] = Field(default_factory=list)
    snippet_patterns: list[str] = Field(default_factory=list)

    @field_validator("subject_patterns", "snippet_patterns")
    @classmethod
    def _patterns(cls, v: list[str]) -> list[str]:
        return cls.check_patterns(v)


class OtpSection(PatternSection):
    keyword_patterns: list[str] = Field(min_length=1)
    code_patterns: list[str] = Field(min_length=1)

    @field_validator("keyword_patterns", "code_patterns")
    @classmethod
    def _patterns(cls, v: list[str]) -> list[str]:
        return cls.check_patterns(v)


class BulkSection(_Section):
    precedence_values: list[str] = Field(default_factory=list)
    social_domains: list[str] = Field(default_factory=list)

    @field_validator("social_domains")
    @classmethod
    def _domains(cls, v: list[str]) -> list[str]:
        return _normalize_domains(v)


class AmbiguousSection(_Section):
    automated_local_parts: list[str] = Field(default_factory=list)


class RulesetFile(_Section):
    version: str = Field(min_length=1, max_length=64)
    protected_critical: CriticalSection
    human: HumanSection
    receipts: ReceiptSection
    otp: OtpSection
    bulk: BulkSection
    ambiguous: AmbiguousSection


def _compile(patterns: list[str]) -> tuple[re.Pattern[str], ...]:
    return tuple(re.compile(p, re.IGNORECASE) for p in patterns)


@dataclass(frozen=True)
class Ruleset:
    """Validated ruleset with compiled patterns and lookup sets."""

    version: str
    critical_domains: frozenset[str]
    critical_domain_suffixes: tuple[str, ...]
    critical_tokens: frozenset[str]
    critical_substrings: tuple[str, ...]
    critical_suffixes: tuple[str, ...]
    freemail_domains: frozenset[str]
    dotless_domains: frozenset[str]
    receipt_subject: tuple[re.Pattern[str], ...]
    receipt_snippet: tuple[re.Pattern[str], ...]
    otp_keywords: tuple[re.Pattern[str], ...]
    otp_codes: tuple[re.Pattern[str], ...]
    precedence_values: frozenset[str]
    social_domains: frozenset[str]
    automated_local_parts: frozenset[str]

    @classmethod
    def from_file(
        cls,
        data: RulesetFile,
        *,
        extra_protected_domains: tuple[str, ...] = (),
        extra_freemail_domains: tuple[str, ...] = (),
    ) -> Ruleset:
        c = data.protected_critical
        return cls(
            version=data.version,
            critical_domains=frozenset(
                c.domains + _normalize_domains(list(extra_protected_domains))
            ),
            critical_domain_suffixes=tuple(c.domain_suffixes),
            critical_tokens=frozenset(c.keywords_token),
            critical_substrings=tuple(c.keywords_substring),
            critical_suffixes=tuple(c.keywords_suffix),
            freemail_domains=frozenset(
                data.human.freemail_domains + _normalize_domains(list(extra_freemail_domains))
            ),
            dotless_domains=frozenset(data.human.dotless_domains),
            receipt_subject=_compile(data.receipts.subject_patterns),
            receipt_snippet=_compile(data.receipts.snippet_patterns),
            otp_keywords=_compile(data.otp.keyword_patterns),
            otp_codes=tuple(re.compile(p) for p in data.otp.code_patterns),
            precedence_values=frozenset(v.lower() for v in data.bulk.precedence_values),
            social_domains=frozenset(data.bulk.social_domains),
            automated_local_parts=frozenset(
                v.lower() for v in data.ambiguous.automated_local_parts
            ),
        )


def parse_ruleset_toml(text: str) -> RulesetFile:
    raw: dict[str, Any] = tomllib.loads(text)
    return RulesetFile.model_validate(raw)


@cache
def _default_file() -> RulesetFile:
    text = (resources.files("app.rules") / "rulesets" / DEFAULT_RULESET).read_text("utf-8")
    return parse_ruleset_toml(text)


def load_ruleset(
    path: Path | None = None,
    *,
    extra_protected_domains: tuple[str, ...] = (),
    extra_freemail_domains: tuple[str, ...] = (),
) -> Ruleset:
    """Load the bundled ruleset, or a custom one from path, plus user additions."""
    data = _default_file() if path is None else parse_ruleset_toml(path.read_text("utf-8"))
    return Ruleset.from_file(
        data,
        extra_protected_domains=extra_protected_domains,
        extra_freemail_domains=extra_freemail_domains,
    )
