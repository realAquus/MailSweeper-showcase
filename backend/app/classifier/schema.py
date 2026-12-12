"""Strict input and output models for stage 2."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field


class LlmLabel(StrEnum):
    RECEIPT = "RECEIPT"  # invoice, payment or order confirmation
    SHIPPING = "SHIPPING"  # shipping, delivery, return or order status
    ACCOUNT = "ACCOUNT"  # account or security notice
    PROMO = "PROMO"  # advertising, recommendations, newsletter
    UNSURE = "UNSURE"


class LlmInput(BaseModel):
    """The only data that leaves the rule engine. No addresses, no full body."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    sender_domain: str = Field(max_length=253)
    subject: str = Field(max_length=500)
    excerpt: str = Field(max_length=1000)


class LlmVerdict(BaseModel):
    """Model output. Anything that does not validate is treated as UNSURE."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    label: LlmLabel
    confidence: float = Field(ge=0.0, le=1.0)


VERDICT_JSON_SCHEMA = LlmVerdict.model_json_schema()
