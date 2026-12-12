"""Shared fixtures. Everything here runs offline on synthetic data."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from app.config import Settings, load_settings
from app.connectors.mock_backend import MockMailbox
from app.connectors.mock_generator import GeneratedMailbox, generate_mailbox
from app.db.connection import connect
from app.logging_setup import clear_secrets
from app.sync import sync_mailbox


@pytest.fixture(scope="session")
def mailbox_42() -> GeneratedMailbox:
    """The benchmark mailbox (seed=42, 2,000 inbox messages). Generated once per run."""
    return generate_mailbox()


@pytest.fixture
def small_mailbox() -> GeneratedMailbox:
    return generate_mailbox(seed=7, count=100)


@pytest.fixture
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    monkeypatch.delenv("MAILSWEEPER_CONFIG", raising=False)
    return load_settings(tmp_path / "absent.toml", data_dir=tmp_path / "data")


@pytest.fixture
def db(settings: Settings) -> Iterator[sqlite3.Connection]:
    conn = connect(settings.db_path)
    yield conn
    conn.close()


@pytest.fixture
def synced_small(
    db: sqlite3.Connection, small_mailbox: GeneratedMailbox
) -> tuple[sqlite3.Connection, MockMailbox]:
    box = small_mailbox.to_mock_mailbox()
    sync_mailbox(
        db, box, account="mock", source="mock", snippet_max_chars=200, max_message_bytes=10**7
    )
    return db, box


@pytest.fixture(autouse=True)
def _reset_secrets() -> Iterator[None]:
    clear_secrets()
    yield
    clear_secrets()
