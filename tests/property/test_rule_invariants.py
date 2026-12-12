"""Property-based safety invariants of stage 1 (P-1 from the plan).

Hypothesis generates arbitrary combinations of senders, headers, subjects, dates
and attachments. Whatever the input, a protection signal must never lead to a
cleanup proposal.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

from hypothesis import given, settings
from hypothesis import strategies as st

from app.models import CLEANUP_ELIGIBLE, Category
from app.rules.engine import MessageFacts, classify, critical_reason

from ..rules.helpers import NOW, RULES, SENT_ID, context

LOCAL_PARTS = st.sampled_from(
    ["noreply", "info", "news", "mama.k", "lena.schmidt", "deals", "security", "x", "tan"]
)
DOMAINS = st.sampled_from(
    [
        "store-alpha.example",
        "freemail.example",
        "gmail.com",
        "kanzlei-mueller.example",
        "sparbank-direkt.example",
        "socialnet.example",
        "zoll.bund.de",
        "acme.example",
        "linkedin.com",
    ]
)
SUBJECTS = st.sampled_from(
    [
        "Hello",
        "Your verification code: 123456",
        "Ihre Rechnung RE-1",
        "50% off",
        "Order confirmation #1",
        "Dein Anmeldecode: ABC-123",
        "Re: Sonntag",
        "",
    ]
)
OPTIONAL_TEXT = st.one_of(st.none(), st.text(max_size=40))


@st.composite
def message_facts(draw: st.DrawFn) -> MessageFacts:
    local = draw(LOCAL_PARTS)
    domain = draw(DOMAINS)
    with_sender = draw(st.booleans())
    age = draw(st.one_of(st.none(), st.integers(min_value=-100, max_value=24 * 800)))
    return MessageFacts(
        from_addr=f"{local}@{domain}" if with_sender else None,
        from_domain=domain if with_sender else None,
        subject=draw(st.one_of(SUBJECTS, st.text(max_size=80))),
        snippet=draw(st.one_of(SUBJECTS, st.text(max_size=200))),
        date_utc=None if age is None else NOW - timedelta(hours=age),
        in_reply_to=draw(st.sampled_from([None, SENT_ID, "<other@x.example>"])),
        references_ids=tuple(draw(st.lists(st.sampled_from([SENT_ID, "<o@x>"]), max_size=3))),
        list_unsubscribe=draw(st.one_of(st.none(), st.just("<mailto:u@x.example>"))),
        list_id=draw(OPTIONAL_TEXT),
        precedence=draw(st.sampled_from([None, "bulk", "list", "junk", "first-class"])),
        auto_submitted=draw(st.sampled_from([None, "no", "auto-generated", "auto-replied"])),
        bulk_markers=tuple(draw(st.lists(st.sampled_from(["x-campaign-id"]), max_size=1))),
        has_pdf=draw(st.booleans()),
    )


EXAMPLES = settings(max_examples=600, deadline=None)


@EXAMPLES
@given(message_facts())
def test_pdf_never_cleanup(f: MessageFacts) -> None:
    assert classify(replace(f, has_pdf=True), context(), RULES).category not in CLEANUP_ELIGIBLE


@EXAMPLES
@given(message_facts())
def test_thread_reply_never_cleanup(f: MessageFacts) -> None:
    result = classify(replace(f, in_reply_to=SENT_ID), context(), RULES)
    assert result.category not in CLEANUP_ELIGIBLE


@EXAMPLES
@given(message_facts())
def test_sent_contact_never_cleanup(f: MessageFacts) -> None:
    contact = replace(f, from_addr="lena.schmidt@freemail.example", from_domain="freemail.example")
    assert classify(contact, context(), RULES).category is Category.PROTECTED_HUMAN


@EXAMPLES
@given(message_facts())
def test_critical_domain_always_protected(f: MessageFacts) -> None:
    result = classify(f, context(), RULES)
    if critical_reason(f.from_domain, RULES) is not None:
        assert result.category is Category.PROTECTED_CRITICAL


@EXAMPLES
@given(message_facts())
def test_otp_expired_only_when_older_than_limit(f: MessageFacts) -> None:
    result = classify(f, context(), RULES)
    if result.category is Category.OTP_EXPIRED:
        assert f.date_utc is not None
        assert NOW - f.date_utc > timedelta(hours=48)


@EXAMPLES
@given(message_facts())
def test_cleanup_requires_positive_evidence(f: MessageFacts) -> None:
    result = classify(f, context(), RULES)
    if result.category in {Category.PROMO_NEWSLETTER}:
        assert (
            f.list_unsubscribe
            or f.list_id
            or f.bulk_markers
            or f.precedence
            in {
                "bulk",
                "list",
                "junk",
            }
        )
    if result.category is Category.SOCIAL_PING:
        assert f.from_domain in RULES.social_domains


@EXAMPLES
@given(message_facts())
def test_removing_all_signals_never_creates_cleanup(f: MessageFacts) -> None:
    bare = replace(
        f,
        list_unsubscribe=None,
        list_id=None,
        precedence=None,
        bulk_markers=(),
        subject="Hello",
        snippet="",
    )
    category = classify(bare, context(), RULES).category
    if bare.from_domain not in RULES.social_domains:
        assert category not in CLEANUP_ELIGIBLE


@EXAMPLES
@given(message_facts())
def test_always_stage_one_and_deterministic(f: MessageFacts) -> None:
    first = classify(f, context(), RULES)
    assert first.stage == 1
    assert classify(f, context(), RULES) == first
    assert first.reason
