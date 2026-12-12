"""List-Unsubscribe parsing accepts only safe https and mailto targets."""

from __future__ import annotations

import pytest

from app.clustering.unsubscribe import best_unsubscribe, parse_list_unsubscribe


def test_https_and_mailto_extracted() -> None:
    t = parse_list_unsubscribe("<mailto:u@x.example?subject=unsub>, <https://x.example/u?id=1>")
    assert t.https == "https://x.example/u?id=1"
    assert t.mailto == "mailto:u@x.example?subject=unsub"
    assert t.preferred == t.https


def test_mailto_only() -> None:
    t = parse_list_unsubscribe("<mailto:u@x.example>")
    assert t.preferred == "mailto:u@x.example"


@pytest.mark.parametrize(
    "header",
    [
        None,
        "",
        "<javascript:alert(1)>",
        "<http://x.example/u>",
        "<data:text/html;base64,PHNjcmlwdD4=>",
        "<file:///etc/passwd>",
        "<https://user:pass@x.example/u>",
        "<https:///no-host>",
        '<https://x.example/u"onmouseover="alert(1)>',
        "<https://x.example/u\r\nInjected: 1>",
        "<https://x.example/ u>",
        "<mailto:not-an-address>",
        "<mailto:@x.example>",
        "<mailto:a@b@c.example>",
        "https://x.example/u-without-brackets",
        "<https://x.example/" + "a" * 2000 + ">",
    ],
)
def test_unsafe_or_malformed_targets_rejected(header: str | None) -> None:
    assert parse_list_unsubscribe(header).preferred is None


def test_best_unsubscribe_prefers_https_over_newer_mailto() -> None:
    headers: list[tuple[str, str | None]] = [
        ("2026-05-01", "<mailto:new@x.example>"),
        ("2025-01-01", "<https://x.example/old>"),
        ("2024-01-01", "<https://x.example/older>"),
    ]
    assert best_unsubscribe(headers) == "https://x.example/old"


def test_best_unsubscribe_falls_back_to_mailto() -> None:
    assert best_unsubscribe([("1", "<mailto:a@x.example>"), ("2", None)]) == "mailto:a@x.example"
    assert best_unsubscribe([]) is None
