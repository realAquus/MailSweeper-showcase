"""Shared pipeline helpers and the mailbox opener."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from app.classifier.mock import MockProvider
from app.classifier.ollama import OllamaProvider
from app.config import Settings
from app.connectors import opener as opener_module
from app.connectors.base import BackendError, FolderInfo
from app.connectors.opener import MailboxOpener
from app.pipeline import CleanupTargetError, cleanup_folder, make_provider


def test_make_provider(settings: Settings) -> None:
    assert isinstance(make_provider(settings), MockProvider)
    ollama = settings.model_copy(
        update={"llm": settings.llm.model_copy(update={"provider": "ollama"})}
    )
    assert isinstance(make_provider(ollama), OllamaProvider)


def test_cleanup_folder(settings: Settings) -> None:
    folders = [FolderInfo("INBOX"), FolderInfo("Papierkorb", "\\Trash")]
    assert cleanup_folder(settings, folders) == "MailSweeper/Staging"
    trash = settings.model_copy(
        update={"cleanup": settings.cleanup.model_copy(update={"target": "trash"})}
    )
    assert cleanup_folder(trash, folders) == "Papierkorb"
    with pytest.raises(CleanupTargetError, match="Trash"):
        cleanup_folder(trash, [FolderInfo("INBOX")])


def _imap(settings: Settings) -> Settings:
    imap = settings.imap.model_copy(update={"host": "imap.example", "username": "u@example.test"})
    return settings.model_copy(update={"imap": imap})


def test_opener_mock_account_and_default_dir(settings: Settings) -> None:
    opener = MailboxOpener(settings, "mock", None)
    assert opener.account == "mock"
    assert opener.mock_dir == settings.data_dir / "mock"
    opener.resolve_credentials()  # nothing to do for mock


def test_opener_imap_needs_identity(settings: Settings) -> None:
    with pytest.raises(BackendError, match=r"imap\.host"):
        _ = MailboxOpener(settings, "imap", None).account


def test_opener_imap_asks_for_the_password_once(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[str] = []
    opened: list[Any] = []

    def fake_resolve(host: str, username: str) -> str:
        asked.append(f"{username}@{host}")
        return "synthetic-password"

    class FakeImap:
        def __init__(self, imap: Any, password: str) -> None:
            opened.append(password)
            self.closed = False

        def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(opener_module, "resolve_password", fake_resolve)
    monkeypatch.setattr(opener_module, "ImapBackend", FakeImap)
    opener = MailboxOpener(_imap(settings), "imap", Path("unused"))
    assert opener.account == "imap:u@example.test@imap.example"
    for _ in range(2):
        with opener.open() as backend:
            assert isinstance(backend, FakeImap)
        assert backend.closed
    assert asked == ["u@example.test@imap.example"]
    assert opened == ["synthetic-password", "synthetic-password"]
