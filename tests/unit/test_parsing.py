"""Parser behavior on well-formed and malformed messages."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime

import pytest

from app.parsing.message import (
    MAX_HEADER_BYTES,
    MAX_HEADER_VALUE_CHARS,
    domain_of,
    html_to_text,
    normalize_address,
    parse_message,
)


def raw(headers: str, body: str = "Hello") -> bytes:
    return (headers.strip("\n").replace("\n", "\r\n") + "\r\n\r\n" + body).encode("utf-8")


BASIC = """
From: "Shop" <News@Shop.Example>
To: a@x.example, "B" <b@x.example>
Cc: c@x.example
Subject: =?utf-8?q?Gro=C3=9Fer_Rabatt?=
Date: Mon, 01 Jun 2026 10:00:00 +0200
Message-ID: <abc@shop.example>
In-Reply-To: <parent@x.example>
References: <root@x.example> <parent@x.example>
List-Unsubscribe: <https://shop.example/u>
List-Unsubscribe-Post: List-Unsubscribe=One-Click
List-Id: <news.shop.example>
Precedence: Bulk
Auto-Submitted: auto-generated
"""


def test_basic_headers() -> None:
    p = parse_message(raw(BASIC))
    assert p.from_addr == "news@shop.example"
    assert p.from_name == "Shop"
    assert p.from_domain == "shop.example"
    assert p.to_addrs == ("a@x.example", "b@x.example")
    assert p.cc_addrs == ("c@x.example",)
    assert p.subject == "Großer Rabatt"
    assert p.date_utc == datetime(2026, 6, 1, 8, 0, tzinfo=UTC)
    assert p.message_id == "<abc@shop.example>"
    assert p.in_reply_to == "<parent@x.example>"
    assert p.references_ids == ("<root@x.example>", "<parent@x.example>")
    assert p.list_unsubscribe == "<https://shop.example/u>"
    assert p.list_unsubscribe_post == "List-Unsubscribe=One-Click"
    assert p.list_id == "<news.shop.example>"
    assert p.precedence == "bulk"
    assert p.auto_submitted == "auto-generated"
    assert p.snippet == "Hello"
    assert p.defects == 0


def test_hash_covers_full_raw_message() -> None:
    data = raw(BASIC)
    assert parse_message(data).content_sha256 == hashlib.sha256(data).hexdigest()
    assert parse_message(data).size_bytes == len(data)


def test_missing_headers_are_none() -> None:
    p = parse_message(b"\r\n\r\nbody only")
    assert p.from_addr is None
    assert p.message_id is None
    assert p.date_utc is None
    assert p.subject == ""


def test_invalid_date_counts_defect() -> None:
    p = parse_message(raw("From: a@x.example\nDate: not a date"))
    assert p.date_utc is None
    assert p.defects >= 1


def test_naive_date_treated_as_utc() -> None:
    p = parse_message(raw("From: a@x.example\nDate: Mon, 01 Jun 2026 10:00:00 -0000"))
    assert p.date_utc == datetime(2026, 6, 1, 10, 0, tzinfo=UTC)


def test_invalid_from_address_counts_defect() -> None:
    p = parse_message(raw("From: not-an-address"))
    assert p.from_addr is None


def test_header_values_truncated() -> None:
    p = parse_message(raw("Subject: " + "x" * (MAX_HEADER_VALUE_CHARS + 500)))
    assert len(p.subject) == MAX_HEADER_VALUE_CHARS
    assert p.defects >= 1


def test_oversized_header_block_is_bounded() -> None:
    filler = "".join(f"X-Filler-{i}: {'y' * 70}\r\n" for i in range(MAX_HEADER_BYTES // 60))
    data = ("From: a@x.example\r\n" + filler).encode() + b"no blank line follows"
    p = parse_message(data)
    assert p.from_addr == "a@x.example"
    assert p.defects >= 1


def test_snippet_bounded_and_whitespace_normalized() -> None:
    p = parse_message(raw("From: a@x.example", "word  \r\n\r\n  " * 200), snippet_max_chars=50)
    assert len(p.snippet) <= 50
    assert "  " not in p.snippet


def test_snippet_can_be_disabled() -> None:
    assert parse_message(raw("From: a@x.example", "secret text"), snippet_max_chars=0).snippet == ""


def test_html_only_body_is_converted_to_text() -> None:
    headers = "From: a@x.example\nContent-Type: text/html; charset=utf-8"
    body = "<html><style>p{}</style><script>alert(1)</script><p>Hi &amp; bye</p></html>"
    p = parse_message(raw(headers, body))
    assert p.snippet == "Hi & bye"


def test_html_to_text_skips_script() -> None:
    assert html_to_text("<script>evil()</script>ok") == "ok"


def test_unknown_charset_does_not_crash() -> None:
    headers = "From: a@x.example\nContent-Type: text/plain; charset=x-unknown-42"
    p = parse_message(raw(headers, "abc"))
    assert "abc" in p.snippet


def multipart(attachment_headers: str) -> bytes:
    return raw(
        'From: a@x.example\nMIME-Version: 1.0\nContent-Type: multipart/mixed; boundary="B"',
        "--B\r\nContent-Type: text/plain\r\n\r\nSee attachment\r\n"
        f"--B\r\n{attachment_headers}\r\n\r\nJVBERi0xLjQK\r\n--B--\r\n",
    )


def test_pdf_attachment_detected() -> None:
    p = parse_message(
        multipart(
            "Content-Type: application/pdf\r\n"
            'Content-Disposition: attachment; filename="r.pdf"\r\n'
            "Content-Transfer-Encoding: base64"
        )
    )
    assert p.has_pdf
    assert p.attachment_types == ("application/pdf",)
    assert p.snippet == "See attachment"


def test_pdf_detected_by_filename_with_octet_stream() -> None:
    p = parse_message(
        multipart(
            "Content-Type: application/octet-stream\r\n"
            'Content-Disposition: attachment; filename="INVOICE.PDF"'
        )
    )
    assert p.has_pdf


def test_traversal_filename_is_only_a_hint() -> None:
    p = parse_message(
        multipart(
            "Content-Type: application/zip\r\n"
            'Content-Disposition: attachment; filename="../../x.zip"'
        )
    )
    assert p.attachment_types == ("application/zip",)
    assert not p.has_pdf


def test_truth_headers_are_not_part_of_parsed_metadata() -> None:
    p = parse_message(raw("From: a@x.example\nX-MailSweeper-Truth: PROTECTED_HUMAN"))
    assert "PROTECTED_HUMAN" not in p.model_dump_json()


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("A@B.Example", "a@b.example"),
        ("<a@b.example>", "a@b.example"),
        ("no-at-sign", None),
        ("a@b@c", None),
        ("@b.example", None),
        ("a@", None),
        ("a b@c.example", None),
    ],
)
def test_normalize_address(value: str, expected: str | None) -> None:
    assert normalize_address(value) == expected


def test_domain_of() -> None:
    assert domain_of("a@b.example") == "b.example"
    assert domain_of(None) is None
    assert domain_of("nope") is None
