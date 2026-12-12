"""End-to-end against a real IMAP server (pymap) over verified STARTTLS."""

from __future__ import annotations

import re
import sqlite3
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

import pytest

from app.classifier.gate import run_stage2
from app.classifier.mock import MockProvider
from app.clustering.clusters import build_clusters, list_clusters
from app.config import ImapSettings
from app.connectors.base import BackendError
from app.connectors.imap_backend import ImapBackend
from app.connectors.mock_generator import REFERENCE_NOW
from app.db.connection import connect
from app.executor.executor import execute_plan, rollback_batch
from app.executor.planner import create_plan, load_plan
from app.models import ClusterAction
from app.rules.ruleset import load_ruleset
from app.rules.runner import classify_account
from app.sync import sync_mailbox
from tests.integration.conftest import PASSWORD, ImapServer, make_cert

pytestmark = [pytest.mark.integration, pytest.mark.enable_socket]

ACCOUNT = "imap:demouser@localhost"
STAGING = "MailSweeper/Staging"
RECEIPTS = "MailSweeper/Receipts"


@pytest.fixture
def backend(imap_server: ImapServer) -> Iterator[ImapBackend]:
    with ImapBackend(imap_server.settings, PASSWORD) as conn:
        yield conn


def all_flags(server: ImapServer) -> dict[str, Counter[str]]:
    """Flags per folder, read with a separate raw client (EXAMINE, no side effects)."""
    client = server.raw_client()
    result: dict[str, Counter[str]] = {}
    try:
        _, folders = client.list('""', "*")
        for line in folders:
            name = line.decode().rsplit(" ", 1)[-1].strip('"')
            typ, _ = client.select(f'"{name}"', readonly=True)
            if typ != "OK":  # e.g. a \\Noselect parent such as "MailSweeper"
                continue
            _, data = client.uid("FETCH", "1:*", "(FLAGS)")
            counter: Counter[str] = Counter()
            for item in data:
                if isinstance(item, bytes) and b"FLAGS" in item:
                    match = re.search(rb"FLAGS \(([^)]*)\)", item)
                    counter.update(match.group(1).decode().split() if match else [])
                    counter["<messages>"] += 1
            result[name] = counter
    finally:
        client.logout()
    return result


def identities(backend: ImapBackend) -> dict[str, Counter[str]]:
    result: dict[str, Counter[str]] = {}
    for folder in backend.list_folders():
        ids: Counter[str] = Counter()
        for fetched in backend.fetch_uids(
            folder.name, backend.list_uids(folder.name), max_bytes=64 * 1024
        ):
            match = re.search(rb"(?im)^message-id:\s*(\S+)", fetched.raw)
            ids[match.group(1).decode() if match else "?"] += 1
        if ids:
            result[folder.name] = ids
    return result


def test_verified_starttls_session(backend: ImapBackend) -> None:
    caps = backend.capabilities()
    assert "MOVE" in caps
    names = {f.name: f.special_use for f in backend.list_folders()}
    assert "INBOX" in names
    assert names.get("Sent") == "\\Sent"
    assert backend.folder_status("INBOX").exists > 0


def test_untrusted_certificate_is_refused(imap_server: ImapServer, tmp_path: Path) -> None:
    other_cert, _ = make_cert(tmp_path, "other")
    settings = imap_server.settings.model_copy(update={"ca_file": other_cert})
    with pytest.raises(BackendError, match="IMAP connection failed"):
        ImapBackend(settings, PASSWORD)


def test_host_name_is_verified(imap_server: ImapServer) -> None:
    # The certificate is for localhost and 127.0.0.1, not for this alias.
    settings = imap_server.settings.model_copy(update={"host": "127.0.0.2"})
    with pytest.raises(BackendError, match="IMAP connection failed"):
        ImapBackend(settings, PASSWORD)


def test_wrong_password_is_refused(imap_server: ImapServer) -> None:
    with pytest.raises(BackendError):
        ImapBackend(imap_server.settings, "wrong-password")


def test_plaintext_port_without_tls_is_refused(tmp_path: Path) -> None:
    settings = ImapSettings(host="localhost", port=1, username="u", security="ssl")
    with pytest.raises(BackendError, match="IMAP connection failed"):
        ImapBackend(settings, "x")


def test_sync_is_read_only(imap_server: ImapServer, backend: ImapBackend, tmp_path: Path) -> None:
    before = all_flags(imap_server)
    db = connect(tmp_path / "db.sqlite")
    try:
        report = sync_mailbox(
            db,
            backend,
            account=ACCOUNT,
            source="imap",
            snippet_max_chars=200,
            max_message_bytes=10**7,
        )
    finally:
        db.close()
    assert report.fetched >= len(imap_server.mailbox.messages)
    assert all_flags(imap_server) == before  # no \\Seen, no \\Deleted, nothing moved


def test_search_message_id_is_exact(imap_server: ImapServer, backend: ImapBackend) -> None:
    target = next(m for m in imap_server.mailbox.inbox())
    found = backend.search_message_id("INBOX", target.message_id)
    assert len(found) == 1
    prefix = target.message_id[:-2] + ">"  # a substring of a different id must not match
    assert backend.search_message_id("INBOX", prefix) == []
    with pytest.raises(BackendError, match="unusual"):
        backend.search_message_id("INBOX", '<a" OR ALL>')


def test_unicode_folder_names_round_trip(backend: ImapBackend) -> None:
    backend.create_folder("MailSweeper/Prüfung")
    backend.create_folder("MailSweeper/Prüfung")  # idempotent
    assert "MailSweeper/Prüfung" in {f.name for f in backend.list_folders()}


def _classify(db: sqlite3.Connection) -> None:
    classify_account(
        db, ACCOUNT, load_ruleset(), now=REFERENCE_NOW, skip_folders=(STAGING, RECEIPTS)
    )
    run_stage2(db, ACCOUNT, MockProvider(), min_confidence=0.8)
    build_clusters(db, ACCOUNT)


def test_execute_and_rollback_on_a_real_server(
    imap_server: ImapServer, backend: ImapBackend, tmp_path: Path
) -> None:
    db = connect(tmp_path / "db.sqlite")
    try:
        sync_mailbox(
            db,
            backend,
            account=ACCOUNT,
            source="imap",
            snippet_max_chars=200,
            max_message_bytes=10**7,
        )
        _classify(db)
        ids = [
            c.id
            for action in (ClusterAction.TRASH_BATCH, ClusterAction.SAFE_ARCHIVE)
            for c in list_clusters(db, ACCOUNT, action=action)
        ]
        plan_id = create_plan(
            db, ACCOUNT, ids, cleanup_folder=STAGING, receipts_folder=RECEIPTS
        ).plan_id
        plan = load_plan(db, plan_id)
        assert plan.items
        before = identities(backend)
        flags_before = all_flags(imap_server)

        dry = execute_plan(db, backend, plan_id, skip_receipt_export=True)
        assert dry.would_move == len(plan.items)
        assert identities(backend) == before

        report = execute_plan(
            db,
            backend,
            plan_id,
            dry_run=False,
            confirm=plan.confirmation_code,
            skip_receipt_export=True,
            batch_size=7,
        )
        assert report.moved == len(plan.items)
        after = identities(backend)
        assert after[STAGING] == Counter(i.message_id for i in plan.items if i.action == "cleanup")
        assert sum(after.values(), Counter()) == sum(before.values(), Counter())
        missing = db.execute(
            "SELECT COUNT(*) FROM batch_actions WHERE status = 'done' AND dst_uid IS NULL"
        ).fetchone()[0]
        assert missing == 0  # COPYUID from the server

        rollback = rollback_batch(db, backend, report.batch_id, dry_run=False)
        assert rollback.restored == report.moved
        restored = identities(backend)
        assert restored["INBOX"] == before["INBOX"]
        assert not restored.get(STAGING)
        flags_after = all_flags(imap_server)
        assert sum(c["\\Deleted"] for c in flags_after.values()) == 0
        assert sum(c["\\Deleted"] for c in flags_before.values()) == 0
    finally:
        db.close()
