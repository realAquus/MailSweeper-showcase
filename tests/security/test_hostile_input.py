"""Property tests: the parser must survive arbitrary input (P-3)."""

from __future__ import annotations

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from app.parsing.message import MAX_HEADER_VALUE_CHARS, parse_message

HEADER_NAMES = st.sampled_from(
    [
        "From",
        "To",
        "Cc",
        "Subject",
        "Date",
        "Message-ID",
        "In-Reply-To",
        "References",
        "List-Unsubscribe",
        "Precedence",
        "Content-Type",
        "Content-Transfer-Encoding",
        "Content-Disposition",
        "MIME-Version",
    ]
)
HEADER_VALUES = st.text(
    alphabet=st.characters(codec="utf-8", exclude_categories=("Cs",)), max_size=300
)


@settings(max_examples=300, suppress_health_check=[HealthCheck.too_slow], deadline=None)
@given(st.binary(max_size=4096))
def test_arbitrary_bytes_never_crash(data: bytes) -> None:
    parsed = parse_message(data)
    assert parsed.size_bytes == len(data)


@settings(max_examples=300, suppress_health_check=[HealthCheck.too_slow], deadline=None)
@given(st.lists(st.tuples(HEADER_NAMES, HEADER_VALUES), max_size=12), st.text(max_size=500))
def test_arbitrary_headers_never_crash(headers: list[tuple[str, str]], body: str) -> None:
    text = "".join(f"{name}: {value}\r\n" for name, value in headers) + "\r\n" + body
    parsed = parse_message(text.encode("utf-8", errors="surrogatepass"), snippet_max_chars=100)
    assert len(parsed.snippet) <= 100
    assert len(parsed.subject) <= MAX_HEADER_VALUE_CHARS
    if parsed.from_addr is not None:
        assert parsed.from_addr.count("@") == 1
        assert parsed.from_addr == parsed.from_addr.lower()


def test_deeply_nested_multipart_is_bounded() -> None:
    depth = 300
    parts = []
    for i in range(depth):
        parts.append(f'--b{i}\r\nContent-Type: multipart/mixed; boundary="b{i + 1}"\r\n\r\n')
    raw = (
        'From: a@x.example\r\nContent-Type: multipart/mixed; boundary="b0"\r\n\r\n' + "".join(parts)
    ).encode()
    parsed = parse_message(raw)
    assert parsed.from_addr == "a@x.example"
