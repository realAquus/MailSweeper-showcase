"""Synthetic mailbox generator: distribution, determinism, realism and safety of fixtures."""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from collections import Counter
from datetime import datetime, timedelta

import pytest

from app.connectors.mock_generator import (
    DISTRIBUTION,
    FREEMAIL_DOMAINS,
    INBOX,
    SENT,
    GeneratedMailbox,
    category_counts,
    generate_mailbox,
    read_truth,
)
from app.models import Category
from app.parsing.message import parse_message

# Digest over stable message metadata for seed=42. It is identical on Python 3.12 and
# 3.13. Raw MIME bytes differ slightly between versions, so they are not snapshotted.
# It changes only if the generator logic changes. Update it together with the benchmark.
EXPECTED_METADATA_DIGEST = "6a19ad2f833afffdf0a1838ca9e6653c233e41f03c02d42e5f16310593e8af48"


def metadata_digest(box: GeneratedMailbox) -> str:
    h = hashlib.sha256()
    for m in box.messages:
        parsed = parse_message(m.raw)
        line = "|".join(
            [
                m.folder,
                m.message_id,
                m.date.isoformat(),
                str(m.truth),
                m.detail,
                parsed.from_addr or "",
                parsed.subject,
                ",".join(sorted(m.flags)),
            ]
        )
        h.update(line.encode("utf-8") + b"\n")
    return h.hexdigest()


def test_distribution_matches_blueprint_exactly(mailbox_42: GeneratedMailbox) -> None:
    counts = Counter(m.truth for m in mailbox_42.inbox())
    assert dict(counts) == dict(DISTRIBUTION)
    assert len(mailbox_42.inbox()) == 2000


def test_metadata_snapshot(mailbox_42: GeneratedMailbox) -> None:
    assert metadata_digest(mailbox_42) == EXPECTED_METADATA_DIGEST


def test_same_seed_gives_identical_bytes() -> None:
    a = generate_mailbox(seed=3, count=150)
    b = generate_mailbox(seed=3, count=150)
    assert [m.raw for m in a.messages] == [m.raw for m in b.messages]


def test_different_seed_differs() -> None:
    a = generate_mailbox(seed=1, count=50)
    b = generate_mailbox(seed=2, count=50)
    assert [m.raw for m in a.messages] != [m.raw for m in b.messages]


def test_deterministic_across_processes_and_hash_seeds() -> None:
    code = (
        "import hashlib;from app.connectors.mock_generator import generate_mailbox;"
        "h=hashlib.sha256();"
        "[h.update(m.raw) for m in generate_mailbox(seed=42, count=120).messages];"
        "print(h.hexdigest())"
    )
    digests = set()
    for hash_seed in ("0", "12345"):
        env = {**os.environ, "PYTHONHASHSEED": hash_seed}
        out = subprocess.run(  # noqa: S603 - fixed interpreter and code
            [sys.executable, "-c", code], capture_output=True, text=True, check=True, env=env
        )
        digests.add(out.stdout.strip())
    assert len(digests) == 1


def test_generator_does_not_touch_global_random_state() -> None:
    import random  # noqa: PLC0415

    random.seed(99)
    before = random.getstate()
    generate_mailbox(seed=5, count=30)
    assert random.getstate() == before


@pytest.mark.parametrize("count", [0, 1, 7, 100, 999, 2000, 3001])
def test_category_counts_sum_to_count(count: int) -> None:
    counts = category_counts(count)
    assert sum(counts.values()) == count
    assert set(counts) == {c for c, _ in DISTRIBUTION}


def test_category_counts_rejects_negative() -> None:
    with pytest.raises(ValueError, match="negative"):
        category_counts(-1)


def test_naive_now_rejected() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        generate_mailbox(now=datetime(2026, 1, 1))  # noqa: DTZ001


def test_only_reserved_domains_are_used(mailbox_42: GeneratedMailbox) -> None:
    for m in mailbox_42.messages:
        parsed = parse_message(m.raw)
        for addr in (parsed.from_addr, *parsed.to_addrs):
            assert addr is not None
            assert addr.endswith(".example"), addr


def test_message_ids_unique(mailbox_42: GeneratedMailbox) -> None:
    ids = [m.message_id for m in mailbox_42.messages]
    assert len(ids) == len(set(ids))


def test_truth_headers_present_on_inbox_only(mailbox_42: GeneratedMailbox) -> None:
    for m in mailbox_42.messages:
        truth, detail = read_truth(m.raw)
        if m.folder == INBOX:
            assert truth == str(m.truth)
            assert detail == m.detail
        else:
            assert truth is None


def test_otp_messages_are_older_than_48_hours(mailbox_42: GeneratedMailbox) -> None:
    otps = [m for m in mailbox_42.inbox() if m.truth == Category.OTP_EXPIRED]
    assert otps
    assert all(mailbox_42.now - m.date > timedelta(hours=48) for m in otps)
    boundary = [m for m in otps if m.detail == "boundary_48h_plus"]
    assert boundary
    assert all(mailbox_42.now - m.date < timedelta(hours=49) for m in boundary)


def test_human_replies_reference_owner_sent_mail(mailbox_42: GeneratedMailbox) -> None:
    sent_ids = {m.message_id for m in mailbox_42.messages if m.folder == SENT}
    replies = [
        m
        for m in mailbox_42.inbox()
        if m.truth in {Category.PROTECTED_HUMAN, Category.PROTECTED_CRITICAL}
        and m.detail == "reply_in_thread"
    ]
    assert replies
    for m in replies:
        parsed = parse_message(m.raw)
        assert parsed.in_reply_to in sent_ids
        assert parsed.subject.startswith("Re: ")


def test_humans_write_from_freemail(mailbox_42: GeneratedMailbox) -> None:
    for m in mailbox_42.inbox():
        if m.truth == Category.PROTECTED_HUMAN:
            parsed = parse_message(m.raw)
            assert parsed.from_domain in FREEMAIL_DOMAINS
            assert parsed.list_unsubscribe is None
            assert parsed.precedence is None


def test_edge_cases_are_present(mailbox_42: GeneratedMailbox) -> None:
    details = {(m.truth, m.detail) for m in mailbox_42.inbox()}
    expected = {
        (Category.PROMO_NEWSLETTER, "spoofed_display_name"),
        (Category.PROMO_NEWSLETTER, "social"),
        (Category.PROMO_NEWSLETTER, "precedence_only"),
        (Category.PROMO_NEWSLETTER, "listid_only"),
        (Category.OTP_EXPIRED, "boundary_48h_plus"),
        (Category.INVOICE_RECEIPT, "pdf_octet_stream"),
        (Category.INVOICE_RECEIPT, "noreply_with_unsubscribe"),
        (Category.INVOICE_RECEIPT, "order_confirmation"),
        (Category.AMBIGUOUS_SHOP, "transactional"),
        (Category.AMBIGUOUS_SHOP, "promotional"),
        (Category.PROTECTED_HUMAN, "mentions_code"),
        (Category.PROTECTED_HUMAN, "forwarded_promo"),
        (Category.PROTECTED_HUMAN, "unknown_freemail"),
        (Category.PROTECTED_CRITICAL, "newsletter_from_protected"),
        (Category.PROTECTED_CRITICAL, "otp_from_bank"),
        (Category.PROTECTED_CRITICAL, "letter_with_pdf"),
    }
    assert expected <= details


def test_pdf_attachments_detected(mailbox_42: GeneratedMailbox) -> None:
    for m in mailbox_42.inbox():
        if m.detail in {"pdf_attachment", "pdf_octet_stream", "letter_with_pdf"}:
            assert parse_message(m.raw).has_pdf, m.detail


def test_small_count_still_includes_every_category() -> None:
    box = generate_mailbox(seed=1, count=50)
    assert {m.truth for m in box.inbox()} == {c for c, _ in DISTRIBUTION}
