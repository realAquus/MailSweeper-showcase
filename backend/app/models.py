"""Domain models shared across the backend."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field


class Category(StrEnum):
    """Classification result of a single message."""

    PROTECTED_CRITICAL = "PROTECTED_CRITICAL"
    PROTECTED_HUMAN = "PROTECTED_HUMAN"
    INVOICE_RECEIPT = "INVOICE_RECEIPT"
    OTP_EXPIRED = "OTP_EXPIRED"
    PROMO_NEWSLETTER = "PROMO_NEWSLETTER"
    SOCIAL_PING = "SOCIAL_PING"
    AMBIGUOUS_SHOP = "AMBIGUOUS_SHOP"
    KEEP_REVIEW = "KEEP_REVIEW"


class ClusterAction(StrEnum):
    """Action proposed for a whole cluster in the review stage."""

    SAFE_ARCHIVE = "SAFE_ARCHIVE"
    TRASH_BATCH = "TRASH_BATCH"
    KEEP_PROTECTED = "KEEP_PROTECTED"


# Categories that must never be proposed for cleanup. KEEP_REVIEW is included on
# purpose: anything not positively identified stays in the mailbox.
NEVER_CLEANUP: frozenset[Category] = frozenset(
    {
        Category.PROTECTED_CRITICAL,
        Category.PROTECTED_HUMAN,
        Category.INVOICE_RECEIPT,
        Category.AMBIGUOUS_SHOP,
        Category.KEEP_REVIEW,
    }
)

# Categories that may be proposed for cleanup after human review.
CLEANUP_ELIGIBLE: frozenset[Category] = frozenset(
    {Category.OTP_EXPIRED, Category.PROMO_NEWSLETTER, Category.SOCIAL_PING}
)


class ParsedMessage(BaseModel):
    """Metadata extracted from one raw message. Holds no full body text."""

    model_config = ConfigDict(frozen=True)

    message_id: str | None
    from_addr: str | None
    from_name: str | None
    from_domain: str | None
    to_addrs: tuple[str, ...] = ()
    cc_addrs: tuple[str, ...] = ()
    subject: str = ""
    date_utc: datetime | None = None
    in_reply_to: str | None = None
    references_ids: tuple[str, ...] = ()
    list_unsubscribe: str | None = None
    list_unsubscribe_post: str | None = None
    list_id: str | None = None
    precedence: str | None = None
    auto_submitted: str | None = None
    bulk_markers: tuple[str, ...] = ()
    attachment_types: tuple[str, ...] = ()
    has_pdf: bool = False
    size_bytes: int = Field(ge=0)
    content_sha256: str
    snippet: str = ""
    defects: int = Field(default=0, ge=0)
