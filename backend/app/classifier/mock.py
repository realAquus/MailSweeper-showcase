"""Deterministic offline stand-in for the local LLM.

It uses keyword lists, so its accuracy says nothing about a real model. It exists
so the full pipeline, the benchmark and the tests run without Ollama.
"""

from __future__ import annotations

import re

from app.classifier.schema import LlmInput, LlmLabel, LlmVerdict

_PROMO = re.compile(
    r"ausgesucht|picked for you|wunschliste|preise gesenkt|members-only|entdecken|"
    r"gefallen|new arrivals|\bsale\b|rabatt|angebot|gutschein|% off",
    re.IGNORECASE,
)
_SHIPPING = re.compile(
    r"paket|shipped|auftrag|\breturn\b|delivery|lieferung|sendung|versand|unterwegs|zustellung",
    re.IGNORECASE,
)
_ACCOUNT = re.compile(r"kundenkonto|konto|account|passwort|password", re.IGNORECASE)


class MockProvider:
    name = "mock"

    def __init__(self) -> None:
        self.calls: list[LlmInput] = []

    def classify(self, item: LlmInput) -> LlmVerdict:
        self.calls.append(item)
        text = f"{item.subject}\n{item.excerpt}"
        if _SHIPPING.search(text):
            return LlmVerdict(label=LlmLabel.SHIPPING, confidence=0.9)
        if _ACCOUNT.search(text):
            return LlmVerdict(label=LlmLabel.ACCOUNT, confidence=0.9)
        if _PROMO.search(text):
            return LlmVerdict(label=LlmLabel.PROMO, confidence=0.9)
        return LlmVerdict(label=LlmLabel.UNSURE, confidence=0.0)
