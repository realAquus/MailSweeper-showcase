"""Provider protocol for stage 2."""

from __future__ import annotations

from typing import Protocol

from app.classifier.schema import LlmInput, LlmVerdict


class ProviderError(RuntimeError):
    """The provider failed or returned something unusable."""


class LlmProvider(Protocol):
    name: str

    def classify(self, item: LlmInput) -> LlmVerdict: ...
