"""Classification steps shared by the CLI and the API: rules, optional stage 2, clusters."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime

from app.classifier.gate import Stage2Report, run_stage2
from app.classifier.mock import MockProvider
from app.classifier.ollama import OllamaProvider
from app.classifier.provider import LlmProvider
from app.clustering.clusters import build_clusters
from app.config import Settings
from app.connectors.base import FolderInfo
from app.models import Category
from app.rules.ruleset import Ruleset
from app.rules.runner import ClassifyReport, account_id, classify_account


class CleanupTargetError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class ClassifyOutcome:
    report: ClassifyReport
    stage2: Stage2Report | None
    clusters: int
    counts: dict[Category, int]


def make_provider(settings: Settings) -> LlmProvider:
    if settings.llm.provider == "mock":
        return MockProvider()
    return OllamaProvider(settings.llm)


def category_counts(conn: sqlite3.Connection, account: str) -> dict[Category, int]:
    rows = conn.execute(
        "SELECT c.category, COUNT(*) FROM classifications c "
        "JOIN messages m ON m.id = c.message_pk JOIN folders f ON f.id = m.folder_id "
        "WHERE f.account_id = ? GROUP BY c.category",
        (account_id(conn, account),),
    ).fetchall()
    return {Category(r[0]): int(r[1]) for r in rows}


def classify_all(
    conn: sqlite3.Connection,
    settings: Settings,
    account: str,
    ruleset: Ruleset,
    *,
    now: datetime,
    provider: LlmProvider | None,
) -> ClassifyOutcome:
    """Stage 1 for every message, stage 2 if a provider is given, then clusters."""
    report = classify_account(
        conn,
        account,
        ruleset,
        now=now,
        otp_max_age_hours=settings.otp_max_age_hours,
        skip_folders=(settings.cleanup.staging_folder, settings.cleanup.receipts_folder),
    )
    stage2 = None
    if provider is not None:
        stage2 = run_stage2(conn, account, provider, min_confidence=settings.llm.min_confidence)
    clusters = build_clusters(conn, account)
    return ClassifyOutcome(report, stage2, clusters, category_counts(conn, account))


def cleanup_folder(settings: Settings, folders: list[FolderInfo]) -> str:
    """Destination for cleanup moves: the staging folder, or the server's Trash."""
    if settings.cleanup.target == "staging":
        return settings.cleanup.staging_folder
    for folder in folders:
        if folder.special_use == "\\Trash":
            return folder.name
    msg = "no folder marked as Trash on the server; use cleanup.target = 'staging'"
    raise CleanupTargetError(msg)
