"""Hand-built edge cases, independent of the synthetic generator.

Each test feeds raw RFC 5322 bytes through the real parser and the stage 1 engine,
so header decoding, attachment detection and rule order are tested together.
"""

from __future__ import annotations

from datetime import timedelta
from email.utils import format_datetime

import pytest

from app.models import CLEANUP_ELIGIBLE, Category
from app.rules.engine import classify

from .helpers import NOW, RULES, SENT_ID, context, facts_from_raw


def message(
    headers: dict[str, str], body: str = "Text.", *, age: timedelta = timedelta(days=5)
) -> bytes:
    lines = {"Date": format_datetime(NOW - age), "Message-ID": "<m1@x.example>", **headers}
    head = "".join(f"{k}: {v}\r\n" for k, v in lines.items())
    return (head + "\r\n" + body).encode("utf-8")


def run(raw: bytes) -> Category:
    return classify(facts_from_raw(raw), context(), RULES).category


def pdf_message(headers: dict[str, str], ctype: str, filename: str) -> bytes:
    body = (
        "--B\r\nContent-Type: text/plain\r\n\r\nSee attachment.\r\n"
        f"--B\r\nContent-Type: {ctype}\r\n"
        f'Content-Disposition: attachment; filename="{filename}"\r\n'
        "Content-Transfer-Encoding: base64\r\n\r\nJVBERi0xLjQK\r\n--B--\r\n"
    )
    return message(
        {**headers, "MIME-Version": "1.0", "Content-Type": 'multipart/mixed; boundary="B"'},
        body,
    )


# -- display name spoofing ---------------------------------------------------------


def test_marketing_mail_with_display_name_mama_is_promo() -> None:
    raw = message(
        {
            "From": '"Mama" <deals@bargain-zone.example>',
            "Subject": "Schau mal, was ich für dich gefunden habe",
            "List-Unsubscribe": "<https://bargain-zone.example/u/1>",
        }
    )
    assert run(raw) is Category.PROMO_NEWSLETTER


def test_display_name_mama_without_bulk_headers_is_not_protected_as_human() -> None:
    raw = message({"From": '"Mama" <offers@bargain-zone.example>', "Subject": "Hallo Schatz"})
    assert run(raw) is Category.KEEP_REVIEW


def test_display_name_of_a_contact_does_not_protect_another_address() -> None:
    raw = message(
        {
            "From": '"Lena Schmidt" <promo@shop.example>',
            "Subject": "Sale",
            "Precedence": "bulk",
        }
    )
    assert run(raw) is Category.PROMO_NEWSLETTER


def test_real_mama_from_freemail_is_protected() -> None:
    raw = message({"From": '"Mama" <mama.k@freemail.example>', "Subject": "Sonntag?"})
    assert run(raw) is Category.PROTECTED_HUMAN


# -- law firms and authorities -------------------------------------------------------


@pytest.mark.parametrize(
    "sender",
    [
        "newsletter@kanzlei-mueller-partner.example",
        "info@rechtsanwaelte-schulz.example",
        "news@notariat-berg.example",
        "service@finanzamt-nord.example",
        "poststelle@zoll.bund.de",
        "info@hausverwaltung-krause.example",
        "team@praxis-dr-weber.example",
        "news@krankenkasse-plus.example",
    ],
)
def test_newsletters_from_protected_institutions_stay_protected(sender: str) -> None:
    raw = message(
        {
            "From": sender,
            "Subject": "Mandanten-Newsletter: Neues im Mietrecht",
            "List-Unsubscribe": f"<mailto:unsubscribe@{sender.split('@')[1]}>",
            "Precedence": "bulk",
            "X-Campaign-Id": "c-1",
        }
    )
    assert run(raw) is Category.PROTECTED_CRITICAL


# -- one-time codes --------------------------------------------------------------------


def otp(age: timedelta, sender: str = "security@streamly.example") -> bytes:
    return message(
        {"From": sender, "Subject": "Your verification code: 482913"},
        "Use 482913 to sign in. The code expires in 10 minutes.",
        age=age,
    )


@pytest.mark.parametrize(
    ("age", "expected"),
    [
        (timedelta(hours=1), Category.KEEP_REVIEW),
        (timedelta(hours=47, minutes=59), Category.KEEP_REVIEW),
        (timedelta(hours=48), Category.KEEP_REVIEW),
        (timedelta(hours=48, seconds=1), Category.OTP_EXPIRED),
        (timedelta(days=400), Category.OTP_EXPIRED),
    ],
)
def test_otp_expiry_boundary(age: timedelta, expected: Category) -> None:
    assert run(otp(age)) is expected


def test_otp_dated_in_the_future_is_kept() -> None:
    assert run(otp(-timedelta(hours=5))) is Category.KEEP_REVIEW


def test_otp_without_date_is_kept() -> None:
    raw = (
        b"From: security@streamly.example\r\nSubject: Your verification code: 482913\r\n\r\n"
        b"Use 482913 to sign in."
    )
    assert run(raw) is Category.KEEP_REVIEW


def test_otp_code_only_in_body() -> None:
    raw = message(
        {"From": "login@devportal.example", "Subject": "Security code for your account"},
        "Ihr Code: K7Q-92X. Der Code ist 10 Minuten gültig.",
        age=timedelta(days=3),
    )
    assert run(raw) is Category.OTP_EXPIRED


def test_number_without_otp_keyword_is_not_an_otp() -> None:
    raw = message(
        {"From": "clerk@acme-supplies.example", "Subject": "Meeting room 482913"},
        age=timedelta(days=30),
    )
    assert run(raw) is Category.KEEP_REVIEW


@pytest.mark.parametrize("sender", ["tan@sparbank-direkt.example", "pin@volksbank-mitte.example"])
def test_expired_bank_tan_stays_protected(sender: str) -> None:
    raw = message(
        {"From": sender, "Subject": "Ihre TAN: 123456 - Ihr Code für die Anmeldung"},
        "Ihr Code lautet 123456. Er ist 5 Minuten gültig.",
        age=timedelta(days=90),
    )
    assert run(raw) is Category.PROTECTED_CRITICAL


def test_wifi_code_from_family_is_protected() -> None:
    raw = message(
        {"From": "mama.k@freemail.example", "Subject": "WLAN"},
        "Der WLAN-Code ist 4711-0815, dein Code gilt bis Sonntag.",
        age=timedelta(days=10),
    )
    assert run(raw) is Category.PROTECTED_HUMAN


# -- invoices --------------------------------------------------------------------------


def test_pdf_invoice_detected() -> None:
    raw = pdf_message(
        {"From": "billing@hostingco.example", "Subject": "Your monthly statement"},
        "application/pdf",
        "statement.pdf",
    )
    assert run(raw) is Category.INVOICE_RECEIPT


def test_pdf_invoice_with_octet_stream_content_type_detected() -> None:
    raw = pdf_message(
        {"From": "billing@hostingco.example", "Subject": "Documents"},
        "application/octet-stream",
        "INVOICE_2026-00017.PDF",
    )
    assert run(raw) is Category.INVOICE_RECEIPT


def test_invoice_from_noreply_with_unsubscribe_header_is_receipt() -> None:
    raw = pdf_message(
        {
            "From": "noreply@shopmarkt.example",
            "Subject": "Ihre Rechnung RE-2026-00042",
            "List-Unsubscribe": "<mailto:unsubscribe@shopmarkt.example>",
            "Precedence": "bulk",
        },
        "application/pdf",
        "Rechnung.pdf",
    )
    assert run(raw) is Category.INVOICE_RECEIPT


@pytest.mark.parametrize(
    "subject",
    [
        "Bestellbestätigung 4711",
        "Bestellbestaetigung 4711",
        "Order confirmation #4711",
        "Zahlungsbestätigung",
        "Payment received - receipt 99",
        "Invoice 2026-17",
        "Ihre Rechnung vom Mai",
    ],
)
def test_receipt_subjects_without_pdf(subject: str) -> None:
    raw = message(
        {
            "From": "noreply@shop.example",
            "Subject": subject,
            "List-Unsubscribe": "<mailto:u@shop.example>",
        }
    )
    assert run(raw) is Category.INVOICE_RECEIPT


def test_receipt_reference_in_body() -> None:
    raw = message(
        {"From": "noreply@shop.example", "Subject": "Danke!"}, "Ihre Bestellnummer: 123-456"
    )
    assert run(raw) is Category.INVOICE_RECEIPT


# -- threads and contacts ----------------------------------------------------------------


def test_reply_to_own_mail_from_business_address_is_protected() -> None:
    raw = message(
        {
            "From": "support@bigcorp.example",
            "Subject": "Re: Ihre Anfrage",
            "In-Reply-To": SENT_ID,
            "List-Unsubscribe": "<mailto:u@bigcorp.example>",
        }
    )
    assert run(raw) is Category.PROTECTED_HUMAN


def test_reference_to_own_mail_deep_in_thread_is_protected() -> None:
    raw = message(
        {
            "From": "kim@company.example",
            "Subject": "Re: Re: plan",
            "References": f"<root@a.example> {SENT_ID} <other@b.example>",
        }
    )
    assert run(raw) is Category.PROTECTED_HUMAN


def test_sent_contact_with_plus_tag_and_case_is_protected() -> None:
    raw = message({"From": "Lena.Schmidt+urlaub@FreeMail.example", "Subject": "Fotos"})
    assert run(raw) is Category.PROTECTED_HUMAN


def test_gmail_dots_are_ignored_for_contacts() -> None:
    raw = message(
        {"From": "an.na.berg@gmail.com", "Subject": "Hi", "List-Id": "<friends.lists.example>"}
    )
    assert run(raw) is Category.PROTECTED_HUMAN


def test_freemail_sender_with_bulk_headers_is_not_treated_as_person() -> None:
    raw = message(
        {
            "From": "club.newsletter@gmail.com",
            "Subject": "Vereinsnews",
            "List-Unsubscribe": "<mailto:club.newsletter@gmail.com>",
        }
    )
    assert run(raw) is Category.PROMO_NEWSLETTER


def test_auto_submitted_freemail_is_kept_not_protected() -> None:
    raw = message(
        {"From": "someone@gmail.com", "Subject": "Out of office", "Auto-Submitted": "auto-replied"}
    )
    assert run(raw) is Category.KEEP_REVIEW


def test_forwarded_promo_from_friend_is_protected() -> None:
    raw = message(
        {"From": "lena.schmidt@freemail.example", "Subject": "Fwd: 20 % Rabatt"},
        "Schau mal! ---------- Forwarded ---------- Nur heute 20 % Rabatt.",
    )
    assert run(raw) is Category.PROTECTED_HUMAN


# -- bulk and ambiguous senders -----------------------------------------------------------


@pytest.mark.parametrize(
    ("header", "value"),
    [
        ("List-Unsubscribe", "<https://store.example/u>"),
        ("List-Id", "<news.store.example>"),
        ("Precedence", "bulk"),
        ("Precedence", "list"),
        ("X-Campaign-Id", "abc"),
        ("X-CSA-Complaints", "csa@example.org"),
    ],
)
def test_each_bulk_signal_alone_identifies_promo(header: str, value: str) -> None:
    raw = message({"From": "news@store.example", "Subject": "Offers", header: value})
    assert run(raw) is Category.PROMO_NEWSLETTER


def test_precedence_first_class_is_not_bulk() -> None:
    raw = message({"From": "clerk@store.example", "Subject": "Hi", "Precedence": "first-class"})
    assert run(raw) is Category.KEEP_REVIEW


def test_social_notification_from_subdomain() -> None:
    raw = message({"From": "notify@mail.socialnet.example", "Subject": "Alex mentioned you"})
    assert run(raw) is Category.SOCIAL_PING


@pytest.mark.parametrize(
    "sender", ["noreply@mega-shop.example", "info+de@modehaus.example", "Service@shop.example"]
)
def test_automated_shop_sender_without_headers_is_ambiguous(sender: str) -> None:
    raw = message({"From": sender, "Subject": "Ihr Paket ist unterwegs"})
    assert run(raw) is Category.AMBIGUOUS_SHOP


def test_message_without_sender_but_bulk_headers_is_promo() -> None:
    raw = message({"Subject": "No sender", "List-Unsubscribe": "<mailto:u@x.example>"})
    assert run(raw) is Category.PROMO_NEWSLETTER


def test_message_without_sender_or_signals_is_kept() -> None:
    raw = message({"Subject": "No sender"})
    assert run(raw) not in CLEANUP_ELIGIBLE


def test_message_without_any_header_is_kept() -> None:
    assert run(b"\r\n\r\nnothing") is Category.KEEP_REVIEW


def test_unknown_business_sender_is_kept_by_default() -> None:
    raw = message({"From": "jane.doe@consulting.example", "Subject": "Proposal"})
    assert run(raw) is Category.KEEP_REVIEW
