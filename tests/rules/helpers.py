"""Builders for stage 1 test input."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

from app.parsing.message import parse_message
from app.rules.engine import MailboxContext, MessageFacts
from app.rules.ruleset import load_ruleset

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
RULES = load_ruleset()
SENT_ID = "<sent-1@home.example>"
OWNER = "owner@home.example"


def facts(**changes: object) -> MessageFacts:
    """A neutral message: unknown business sender, no signals. Classifies as KEEP_REVIEW."""
    base = MessageFacts(
        from_addr="clerk@acme-supplies.example",
        from_domain="acme-supplies.example",
        subject="Hello",
        snippet="Some text.",
        date_utc=NOW - timedelta(days=3),
        in_reply_to=None,
        references_ids=(),
        list_unsubscribe=None,
        list_id=None,
        precedence=None,
        auto_submitted=None,
        bulk_markers=(),
        has_pdf=False,
    )
    if "from_addr" in changes and "from_domain" not in changes:
        addr = changes["from_addr"]
        changes["from_domain"] = addr.rsplit("@", 1)[1] if isinstance(addr, str) else None
    return replace(base, **changes)  # type: ignore[arg-type]


def context(**changes: object) -> MailboxContext:
    base = MailboxContext(
        now=NOW,
        otp_max_age=timedelta(hours=48),
        # Canonical form, as build_context produces it (gmail ignores dots).
        sent_contacts=frozenset({"lena.schmidt@freemail.example", "annaberg@gmail.com"}),
        sent_message_ids=frozenset({SENT_ID}),
        owner_addresses=frozenset({OWNER}),
    )
    return replace(base, **changes)  # type: ignore[arg-type]


def facts_from_raw(raw: bytes) -> MessageFacts:
    """Run real bytes through the parser, as sync does."""
    p = parse_message(raw)
    return MessageFacts(
        from_addr=p.from_addr,
        from_domain=p.from_domain,
        subject=p.subject,
        snippet=p.snippet,
        date_utc=p.date_utc,
        in_reply_to=p.in_reply_to,
        references_ids=p.references_ids,
        list_unsubscribe=p.list_unsubscribe,
        list_id=p.list_id,
        precedence=p.precedence,
        auto_submitted=p.auto_submitted,
        bulk_markers=p.bulk_markers,
        has_pdf=p.has_pdf,
    )
