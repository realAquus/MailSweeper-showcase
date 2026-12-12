"""Stage 1 rule engine.

classify() is a pure function of (MessageFacts, MailboxContext, Ruleset). It never
performs I/O and never calls a language model. Rules run in a fixed order and the
first match wins. The order is a safety property:

    1. PROTECTED_CRITICAL  legal, government, landlord, medical, insurance, bank senders
    2. PROTECTED_HUMAN     replies to own mail, Sent-folder contacts, personal free mail
    3. INVOICE_RECEIPT     PDF attachments, invoice/order/payment confirmations
    4. OTP_EXPIRED         one-time codes older than the configured age (default 48 h)
    5. SOCIAL_PING         notifications from social platforms
    6. PROMO_NEWSLETTER    List-Unsubscribe, List-Id, Precedence bulk, campaign headers
    7. AMBIGUOUS_SHOP      automated commercial sender without bulk headers (stage 2)
    8. KEEP_REVIEW         everything else (default keep)

A protection rule therefore always beats a cleanup rule. Display names are never
used for any decision, so "Mama <deals@shop.example>" gains no protection.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from app.models import Category
from app.rules.ruleset import Ruleset

MAX_MATCH_CHARS = 2000


@dataclass(frozen=True, slots=True)
class MessageFacts:
    """The message fields stage 1 looks at. Nothing else is available to the rules."""

    from_addr: str | None
    from_domain: str | None
    subject: str
    snippet: str
    date_utc: datetime | None
    in_reply_to: str | None
    references_ids: tuple[str, ...]
    list_unsubscribe: str | None
    list_id: str | None
    precedence: str | None
    auto_submitted: str | None
    bulk_markers: tuple[str, ...]
    has_pdf: bool


@dataclass(frozen=True, slots=True)
class MailboxContext:
    """Mailbox-wide knowledge: who the owner writes to and which threads they started.

    Addresses must be in canonical_address() form.
    """

    now: datetime
    otp_max_age: timedelta
    sent_contacts: frozenset[str]
    sent_message_ids: frozenset[str]
    owner_addresses: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class Classification:
    category: Category
    rule_id: str
    reason: str
    stage: int = 1


def canonical_address(addr: str, ruleset: Ruleset) -> str:
    """Lowercase, drop +tags, and drop dots for providers that ignore them."""
    addr = addr.strip().lower()
    if "@" not in addr:
        return addr
    local, domain = addr.rsplit("@", 1)
    local = local.split("+", 1)[0]
    if domain in ruleset.dotless_domains:
        local = local.replace(".", "")
    return f"{local}@{domain}"


def domain_matches(domain: str, candidates: frozenset[str]) -> bool:
    """True if domain equals a candidate or is a subdomain of one."""
    labels = domain.split(".")
    return any(".".join(labels[i:]) in candidates for i in range(len(labels)))


def _domain_labels(domain: str) -> list[str]:
    return [part for label in domain.split(".") for part in label.split("-") if part]


def critical_reason(domain: str | None, ruleset: Ruleset) -> str | None:
    """Explain why a sender domain is protected, or return None."""
    if not domain:
        return None
    if domain_matches(domain, ruleset.critical_domains):
        return f"sender domain {domain} is on the protected domain list"
    suffix = next(
        (
            s
            for s in ruleset.critical_domain_suffixes
            if domain.endswith(s) or domain == s.lstrip(".")
        ),
        None,
    )
    if suffix is not None:
        return f"sender domain {domain} ends with protected suffix {suffix}"
    return _keyword_reason(domain, ruleset)


def _keyword_reason(domain: str, ruleset: Ruleset) -> str | None:
    for label in _domain_labels(domain):
        keyword = (
            label
            if label in ruleset.critical_tokens
            else next((k for k in ruleset.critical_substrings if k in label), None)
            or next((k for k in ruleset.critical_suffixes if label.endswith(k)), None)
        )
        if keyword is not None:
            return f"sender domain {domain} contains protected keyword '{keyword}'"
    return None


def bulk_signals(facts: MessageFacts, ruleset: Ruleset) -> list[str]:
    """Header evidence that a message is automated bulk mail."""
    signals: list[str] = []
    if facts.list_unsubscribe:
        signals.append("List-Unsubscribe")
    if facts.list_id:
        signals.append("List-Id")
    if facts.precedence and facts.precedence in ruleset.precedence_values:
        signals.append(f"Precedence: {facts.precedence}")
    signals.extend(f"{marker} header" for marker in facts.bulk_markers)
    return signals


def _first_match(text: str, patterns: tuple[re.Pattern[str], ...]) -> str | None:
    text = text[:MAX_MATCH_CHARS]
    for pattern in patterns:
        match = pattern.search(text)
        if match:
            return str(match.group(0))
    return None


def _protected_critical(facts: MessageFacts, ruleset: Ruleset) -> Classification | None:
    reason = critical_reason(facts.from_domain, ruleset)
    if reason is None:
        return None
    return Classification(Category.PROTECTED_CRITICAL, "critical.domain", reason)


def _protected_human(
    facts: MessageFacts, ctx: MailboxContext, ruleset: Ruleset, signals: list[str]
) -> Classification | None:
    thread_ids = {i for i in (facts.in_reply_to, *facts.references_ids) if i}
    own = thread_ids & ctx.sent_message_ids
    if own:
        return Classification(
            Category.PROTECTED_HUMAN,
            "human.thread_reply",
            f"replies to a message you sent ({sorted(own)[0]})",
        )
    if facts.from_addr:
        sender = canonical_address(facts.from_addr, ruleset)
        if sender in ctx.owner_addresses:
            return Classification(
                Category.PROTECTED_HUMAN, "human.own_address", "sent from your own address"
            )
        if sender in ctx.sent_contacts:
            return Classification(
                Category.PROTECTED_HUMAN,
                "human.sent_contact",
                f"you have written to {sender} before",
            )
    if (
        facts.from_domain
        and domain_matches(facts.from_domain, ruleset.freemail_domains)
        and not signals
        and facts.auto_submitted in (None, "no")
    ):
        return Classification(
            Category.PROTECTED_HUMAN,
            "human.freemail_personal",
            f"personal mail from free mail provider {facts.from_domain} without bulk headers",
        )
    return None


def _receipt(facts: MessageFacts, ruleset: Ruleset) -> Classification | None:
    if facts.has_pdf:
        return Classification(
            Category.INVOICE_RECEIPT, "receipt.pdf_attachment", "has a PDF attachment"
        )
    hit = _first_match(facts.subject, ruleset.receipt_subject)
    if hit:
        return Classification(
            Category.INVOICE_RECEIPT, "receipt.subject", f"subject mentions '{hit}'"
        )
    hit = _first_match(facts.snippet, ruleset.receipt_snippet)
    if hit:
        return Classification(Category.INVOICE_RECEIPT, "receipt.body", f"body mentions '{hit}'")
    return None


def _otp(facts: MessageFacts, ctx: MailboxContext, ruleset: Ruleset) -> Classification | None:
    text = f"{facts.subject}\n{facts.snippet}"
    keyword = _first_match(text, ruleset.otp_keywords)
    if keyword is None or _first_match(text, ruleset.otp_codes) is None:
        return None
    hours = int(ctx.otp_max_age.total_seconds() // 3600)
    if facts.date_utc is None:
        return Classification(
            Category.KEEP_REVIEW, "otp.age_unknown", "one-time code without a usable date"
        )
    age = ctx.now - facts.date_utc
    if age < timedelta(0):
        return Classification(
            Category.KEEP_REVIEW, "otp.future_date", "one-time code dated in the future"
        )
    if age <= ctx.otp_max_age:
        return Classification(
            Category.KEEP_REVIEW,
            "otp.not_expired",
            f"one-time code ('{keyword}') is younger than {hours} hours",
        )
    return Classification(
        Category.OTP_EXPIRED,
        "otp.expired",
        f"one-time code ('{keyword}') older than {hours} hours",
    )


def _bulk(facts: MessageFacts, ruleset: Ruleset, signals: list[str]) -> Classification | None:
    if facts.from_domain and domain_matches(facts.from_domain, ruleset.social_domains):
        return Classification(
            Category.SOCIAL_PING,
            "bulk.social_domain",
            f"notification from social platform {facts.from_domain}",
        )
    if signals:
        return Classification(
            Category.PROMO_NEWSLETTER, "bulk.headers", "bulk mail headers: " + ", ".join(signals)
        )
    return None


def _ambiguous(facts: MessageFacts, ruleset: Ruleset) -> Classification | None:
    if not facts.from_addr or "@" not in facts.from_addr:
        return None
    local = facts.from_addr.rsplit("@", 1)[0].split("+", 1)[0]
    if local in ruleset.automated_local_parts:
        return Classification(
            Category.AMBIGUOUS_SHOP,
            "ambiguous.automated_sender",
            f"automated sender '{local}@' without bulk headers; needs stage 2 or review",
        )
    return None


DEFAULT_KEEP = Classification(
    Category.KEEP_REVIEW, "default.keep", "no rule identified this message; kept by default"
)


def classify(facts: MessageFacts, ctx: MailboxContext, ruleset: Ruleset) -> Classification:
    """Classify one message. Pure, deterministic, no I/O, no LLM."""
    signals = bulk_signals(facts, ruleset)
    steps: tuple[Callable[[], Classification | None], ...] = (
        lambda: _protected_critical(facts, ruleset),
        lambda: _protected_human(facts, ctx, ruleset, signals),
        lambda: _receipt(facts, ruleset),
        lambda: _otp(facts, ctx, ruleset),
        lambda: _bulk(facts, ruleset, signals),
        lambda: _ambiguous(facts, ruleset),
    )
    for step in steps:
        result = step()
        if result is not None:
            return result
    return DEFAULT_KEEP
