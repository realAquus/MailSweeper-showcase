"""Safe extraction of List-Unsubscribe targets (RFC 2369).

Only https URLs and mailto addresses are accepted. Links are returned for display;
MailSweeper never opens them, because fetching an unsubscribe URL confirms to the
sender that the address is read.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit

MAX_LINK_CHARS = 1000
_ENTRY = re.compile(r"<([^<>]{1,1000})>")
_UNSAFE = re.compile(r"[\s\x00-\x1f\x7f\"'<>\\]")


@dataclass(frozen=True, slots=True)
class UnsubscribeTargets:
    https: str | None = None
    mailto: str | None = None

    @property
    def preferred(self) -> str | None:
        return self.https or self.mailto


def _safe_https(value: str) -> str | None:
    if _UNSAFE.search(value) or len(value) > MAX_LINK_CHARS:
        return None
    parts = urlsplit(value)
    if parts.scheme.lower() != "https" or not parts.hostname or parts.username or parts.password:
        return None
    return value


def _safe_mailto(value: str) -> str | None:
    if _UNSAFE.search(value) or len(value) > MAX_LINK_CHARS:
        return None
    if not value.lower().startswith("mailto:"):
        return None
    address = value[len("mailto:") :].split("?", 1)[0]
    if address.count("@") != 1 or address.startswith("@") or address.endswith("@"):
        return None
    return value


def parse_list_unsubscribe(header: str | None) -> UnsubscribeTargets:
    """Return the first acceptable https URL and mailto address, ignoring all else."""
    if not header:
        return UnsubscribeTargets()
    https: str | None = None
    mailto: str | None = None
    for entry in _ENTRY.findall(header[: MAX_LINK_CHARS * 4]):
        candidate = entry.strip()
        if https is None:
            https = _safe_https(candidate)
        if mailto is None:
            mailto = _safe_mailto(candidate)
    return UnsubscribeTargets(https=https, mailto=mailto)


def best_unsubscribe(headers: list[tuple[str, str | None]]) -> str | None:
    """Pick a link from (date, header) pairs: newest https first, else newest mailto."""
    newest_first = sorted(headers, key=lambda item: item[0], reverse=True)
    ordered = [parse_list_unsubscribe(h) for _, h in newest_first if h]
    https = next((t.https for t in ordered if t.https), None)
    return https or next((t.mailto for t in ordered if t.mailto), None)
