"""Fixtures for planner, executor and receipt tests: a classified small mock mailbox."""

from __future__ import annotations

import sqlite3

import pytest

from app.classifier.gate import run_stage2
from app.classifier.mock import MockProvider
from app.clustering.clusters import build_clusters, list_clusters
from app.connectors.mock_backend import MockMailbox
from app.connectors.mock_generator import REFERENCE_NOW
from app.executor.planner import create_plan
from app.models import ClusterAction
from app.rules.ruleset import load_ruleset
from app.rules.runner import classify_account
from app.sync import sync_mailbox

ACCOUNT = "mock"
STAGING = "MailSweeper/Staging"
RECEIPTS = "MailSweeper/Receipts"

Env = tuple[sqlite3.Connection, MockMailbox]


def resync(db: sqlite3.Connection, box: MockMailbox) -> None:
    sync_mailbox(
        db, box, account=ACCOUNT, source="mock", snippet_max_chars=200, max_message_bytes=10**7
    )


def classify(db: sqlite3.Connection) -> None:
    classify_account(
        db, ACCOUNT, load_ruleset(), now=REFERENCE_NOW, skip_folders=(STAGING, RECEIPTS)
    )
    run_stage2(db, ACCOUNT, MockProvider(), min_confidence=0.8)
    build_clusters(db, ACCOUNT)


def cluster_ids(db: sqlite3.Connection, *actions: ClusterAction) -> list[int]:
    return [c.id for a in actions for c in list_clusters(db, ACCOUNT, action=a)]


def new_plan(db: sqlite3.Connection, *actions: ClusterAction) -> int:
    ids = cluster_ids(db, *(actions or (ClusterAction.TRASH_BATCH,)))
    return create_plan(db, ACCOUNT, ids, cleanup_folder=STAGING, receipts_folder=RECEIPTS).plan_id


@pytest.fixture
def classified(synced_small: Env) -> Env:
    db, box = synced_small
    classify(db)
    return db, box
