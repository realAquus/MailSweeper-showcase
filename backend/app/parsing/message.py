"""Defensive parsing of raw RFC 5322 messages into ParsedMessage records.

Rules for this module:
- Never raise on malformed input. Count problems in ParsedMessage.defects instead.
- Bound every size: header block, individual header values, snippet length.
- Never keep the full body. Only a short whitespace-normalized snippet and a hash.
- Attachment file names are used as a type hint only, never as a path.
"""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime
from email import policy
from email.errors import MessageError
from email.message import EmailMessage, Message
from email.parser import BytesParser
from email.utils import getaddresses, parsedate_to_datetime
from html.parser import HTMLParser

from app.models import ParsedMessage

MAX_HEADER_BYTES = 64 * 1024
MAX_HEADER_VALUE_CHARS = 2000
MAX_ADDRESSES = 200
MAX_REFERENCES = 100
MAX_PARTS = 200
MAX_TEXT_SCAN_CHARS = 20_000

# Headers that marketing platforms add to campaign mail. Headers that transactional
# mail shares (Feedback-ID, X-SES-Outgoing, X-Mailer) are deliberately not listed.
BULK_MARKER_HEADERS = (
    "X-Campaign-Id",
    "X-Campaign",
    "X-Mailchimp-Campaign",
    "X-Newsletter",
    "X-CSA-Complaints",
)

_MSGID = re.compile(r"<[^<>\s]{1,500}>")
_WHITESPACE = re.compile(r"\s+")
_HEADER_END = re.compile(rb"\r?\n\r?\n")
# Errors the stdlib email package is known to raise on hostile input.
_PARSE_ERRORS = (MessageError, ValueError, TypeError, IndexError, LookupError, AttributeError)


class _TextExtractor(HTMLParser):
    """Collect visible text from HTML, skipping script and style content."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style"}:
            self._skip += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"} and self._skip:
            self._skip -= 1

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    extractor = _TextExtractor()
    extractor.feed(html[:MAX_TEXT_SCAN_CHARS])
    extractor.close()
    return " ".join(extractor.parts)


def normalize_whitespace(text: str) -> str:
    return _WHITESPACE.sub(" ", text).strip()


class _Collector:
    """Tracks parse defects while reading one message."""

    def __init__(self, msg: Message) -> None:
        self.msg = msg
        self.defects = len(getattr(msg, "defects", []))

    def header(self, name: str) -> str | None:
        try:
            value = self.msg.get(name)
        except _PARSE_ERRORS:
            self.defects += 1
            return None
        if value is None:
            return None
        try:
            text = str(value)
        except _PARSE_ERRORS:
            self.defects += 1
            return None
        text = normalize_whitespace(text)
        if len(text) > MAX_HEADER_VALUE_CHARS:
            self.defects += 1
            text = text[:MAX_HEADER_VALUE_CHARS]
        return text or None

    def addresses(self, name: str) -> list[tuple[str, str]]:
        raw = self.header(name)
        if raw is None:
            return []
        try:
            pairs = getaddresses([raw])
        except _PARSE_ERRORS:
            self.defects += 1
            return []
        result: list[tuple[str, str]] = []
        for display, addr in pairs[:MAX_ADDRESSES]:
            normalized = normalize_address(addr)
            if normalized:
                result.append((normalize_whitespace(display), normalized))
            elif addr:
                self.defects += 1
        return result


def normalize_address(addr: str) -> str | None:
    """Lowercase and validate a bare address. Returns None if it is not local@domain."""
    addr = addr.strip().strip("<>").lower()
    if addr.count("@") != 1:
        return None
    local, domain = addr.split("@")
    if not local or not domain or any(ch.isspace() for ch in addr):
        return None
    return addr


def domain_of(addr: str | None) -> str | None:
    if not addr or "@" not in addr:
        return None
    return addr.rsplit("@", 1)[1]


def _parse_date(value: str | None) -> tuple[datetime | None, bool]:
    """Return (UTC datetime or None, defect flag)."""
    if value is None:
        return None, False
    try:
        parsed = parsedate_to_datetime(value)
    except _PARSE_ERRORS:
        return None, True
    if parsed.tzinfo is None:
        # RFC 5322 "-0000" means UTC with unknown local offset.
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC), False


def _message_ids(value: str | None) -> list[str]:
    if value is None:
        return []
    return _MSGID.findall(value)[:MAX_REFERENCES]


def _split_headers(raw: bytes) -> tuple[bytes, int]:
    """Bound the header block to MAX_HEADER_BYTES. Returns (bytes to parse, defects)."""
    match = _HEADER_END.search(raw, 0, MAX_HEADER_BYTES + 4)
    if match is not None:
        return raw, 0
    if len(raw) <= MAX_HEADER_BYTES:
        return raw, 0
    head = raw[:MAX_HEADER_BYTES]
    cut = head.rfind(b"\n")
    head = head[: cut + 1] if cut > 0 else head
    return head + b"\r\n", 1


def _part_text(part: Message) -> str | None:
    """Decode a text part, tolerating unknown charsets and broken encodings."""
    try:
        if isinstance(part, EmailMessage):
            content = part.get_content()
            if isinstance(content, str):
                return content
    except _PARSE_ERRORS:
        pass
    try:
        payload = part.get_payload(decode=True)
    except _PARSE_ERRORS:
        return None
    if isinstance(payload, bytes):
        return payload.decode("utf-8", errors="replace")
    return None


def _walk_parts(msg: Message) -> tuple[list[Message], int]:
    parts: list[Message] = []
    defects = 0
    try:
        for part in msg.walk():
            if len(parts) >= MAX_PARTS:
                defects += 1
                break
            parts.append(part)
    except _PARSE_ERRORS:
        defects += 1
    return parts, defects


def _attachments_and_text(msg: Message) -> tuple[list[str], bool, str, int]:
    """Return (attachment content types, has_pdf, body text for the snippet, defects)."""
    parts, defects = _walk_parts(msg)
    types: list[str] = []
    has_pdf = False
    plain: str | None = None
    html: str | None = None
    for part in parts:
        if part.is_multipart():
            continue
        try:
            ctype = part.get_content_type().lower()
            disposition = (part.get_content_disposition() or "").lower()
            filename = part.get_filename() or ""
        except _PARSE_ERRORS:
            defects += 1
            continue
        is_attachment = disposition == "attachment" or bool(filename)
        if is_attachment or not ctype.startswith(("text/", "multipart/")):
            types.append(ctype)
            if ctype == "application/pdf" or filename.lower().endswith(".pdf"):
                has_pdf = True
            continue
        if ctype == "text/plain" and plain is None:
            plain = _part_text(part)
        elif ctype == "text/html" and html is None:
            html = _part_text(part)
    if plain is not None:
        text = plain[:MAX_TEXT_SCAN_CHARS]
    elif html is not None:
        text = html_to_text(html)
    else:
        text = ""
    return sorted(set(types)), has_pdf, normalize_whitespace(text), defects


def parse_message(raw: bytes, *, snippet_max_chars: int = 200) -> ParsedMessage:
    """Parse raw message bytes into metadata. Never raises on malformed input."""
    content_sha256 = hashlib.sha256(raw).hexdigest()
    to_parse, defects = _split_headers(raw)
    try:
        msg = BytesParser(policy=policy.default).parsebytes(to_parse)
    except _PARSE_ERRORS:
        return ParsedMessage(
            message_id=None,
            from_addr=None,
            from_name=None,
            from_domain=None,
            size_bytes=len(raw),
            content_sha256=content_sha256,
            defects=defects + 1,
        )

    c = _Collector(msg)
    c.defects += defects
    senders = c.addresses("From")
    from_name, from_addr = senders[0] if senders else (None, None)
    date_utc, date_defect = _parse_date(c.header("Date"))
    c.defects += int(date_defect)
    msgids = _message_ids(c.header("Message-ID"))
    reply_ids = _message_ids(c.header("In-Reply-To"))
    types, has_pdf, text, body_defects = _attachments_and_text(msg)
    c.defects += body_defects

    return ParsedMessage(
        message_id=msgids[0] if msgids else None,
        from_addr=from_addr,
        from_name=from_name or None,
        from_domain=domain_of(from_addr),
        to_addrs=tuple(a for _, a in c.addresses("To")),
        cc_addrs=tuple(a for _, a in c.addresses("Cc")),
        subject=c.header("Subject") or "",
        date_utc=date_utc,
        in_reply_to=reply_ids[0] if reply_ids else None,
        references_ids=tuple(_message_ids(c.header("References"))),
        list_unsubscribe=c.header("List-Unsubscribe"),
        list_unsubscribe_post=c.header("List-Unsubscribe-Post"),
        list_id=c.header("List-Id"),
        precedence=(c.header("Precedence") or "").lower() or None,
        auto_submitted=(c.header("Auto-Submitted") or "").lower() or None,
        bulk_markers=tuple(h.lower() for h in BULK_MARKER_HEADERS if c.header(h) is not None),
        attachment_types=tuple(types),
        has_pdf=has_pdf,
        size_bytes=len(raw),
        content_sha256=content_sha256,
        snippet=text[:snippet_max_chars],
        defects=c.defects,
    )
