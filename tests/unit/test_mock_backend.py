"""Mock mailbox semantics (IMAP-like UIDs, MOVE with COPYUID mapping, persistence)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.connectors.base import CAP_MOVE, CAP_SPECIAL_USE, CAP_UIDPLUS, BackendError
from app.connectors.mock_backend import MESSAGES_DIR, STATE_FILE, MockMailbox
from app.connectors.mock_generator import GeneratedMailbox


def make_box(root: Path | None = None) -> MockMailbox:
    box = MockMailbox(root)
    box.add_folder("INBOX")
    box.add_folder("Trash", "\\Trash")
    for i in range(5):
        box.append("INBOX", f"Subject: {i}\r\n\r\nbody {i}".encode(), ["\\Seen"] if i % 2 else [])
    return box


def test_capabilities_include_move_uidplus_special_use() -> None:
    caps = make_box().capabilities()
    assert {CAP_MOVE, CAP_UIDPLUS, CAP_SPECIAL_USE} <= caps


def test_uids_ascending_and_status() -> None:
    box = make_box()
    assert box.uids("INBOX") == [1, 2, 3, 4, 5]
    status = box.folder_status("INBOX")
    assert (status.uidnext, status.exists) == (6, 5)


def test_fetch_after_is_incremental_and_ordered() -> None:
    box = make_box()
    assert [m.uid for m in box.fetch_after("INBOX", 3, max_bytes=10**6)] == [4, 5]
    assert list(box.fetch_after("INBOX", 5, max_bytes=10**6)) == []


def test_fetch_respects_max_bytes() -> None:
    box = make_box()
    first = next(box.fetch_after("INBOX", 0, max_bytes=4))
    assert first.raw == b"Subj"


def test_move_returns_copyuid_mapping_and_keeps_flags() -> None:
    box = make_box()
    mapping = box.uid_move("INBOX", [2, 4, 99], "Trash")
    assert mapping == {2: 1, 4: 2}
    assert box.uids("INBOX") == [1, 3, 5]
    assert box.uids("Trash") == [1, 2]
    assert box.flags("Trash", 1) == frozenset({"\\Seen"})
    # Moving back assigns new, higher UIDs, as on a real server.
    back = box.uid_move("Trash", [1], "INBOX")
    assert back == {1: 6}


def test_move_to_same_folder_rejected() -> None:
    with pytest.raises(BackendError, match="same"):
        make_box().uid_move("INBOX", [1], "INBOX")


def test_unknown_folder_rejected() -> None:
    with pytest.raises(BackendError, match="no such folder"):
        make_box().folder_status("Nope")


def test_duplicate_folder_rejected() -> None:
    with pytest.raises(BackendError, match="exists"):
        make_box().add_folder("INBOX")


def test_uidvalidity_reset_renumbers() -> None:
    box = make_box()
    box.uid_move("INBOX", [1, 2], "Trash")
    before = box.folder_status("INBOX").uidvalidity
    box.reset_uidvalidity("INBOX")
    assert box.folder_status("INBOX").uidvalidity != before
    assert box.uids("INBOX") == [1, 2, 3]


def test_persistence_roundtrip(tmp_path: Path) -> None:
    box = make_box(tmp_path)
    box.uid_move("INBOX", [1], "Trash")
    box.close()
    loaded = MockMailbox.load(tmp_path)
    assert loaded.uids("INBOX") == [2, 3, 4, 5]
    assert loaded.uids("Trash") == [1]
    assert loaded.raw_message("INBOX", 2) == box.raw_message("INBOX", 2)
    assert loaded.folder_status("INBOX") == box.folder_status("INBOX")
    assert [f.special_use for f in loaded.list_folders()] == [None, "\\Trash"]
    # Saving again is idempotent (existing blobs are not rewritten).
    loaded.save()


def test_persisted_files_are_private(tmp_path: Path) -> None:
    root = tmp_path / "mock"
    make_box(root).save()
    assert (root / STATE_FILE).stat().st_mode & 0o077 == 0
    assert (root / MESSAGES_DIR).stat().st_mode & 0o077 == 0
    for blob in (root / MESSAGES_DIR).iterdir():
        assert blob.stat().st_mode & 0o077 == 0


def test_generated_mailbox_loads(tmp_path: Path, small_mailbox: GeneratedMailbox) -> None:
    small_mailbox.to_mock_mailbox(tmp_path).save()
    loaded = MockMailbox.load(tmp_path)
    assert len(loaded.uids("INBOX")) == 100


def test_save_without_root_rejected() -> None:
    with pytest.raises(BackendError, match="root"):
        make_box().save()


def test_missing_state_rejected(tmp_path: Path) -> None:
    with pytest.raises(BackendError, match="no mock mailbox"):
        MockMailbox.load(tmp_path)


def _tamper(root: Path, mutate: object) -> None:
    state = json.loads((root / STATE_FILE).read_text())
    assert callable(mutate)
    mutate(state)
    (root / STATE_FILE).write_text(json.dumps(state))


def test_traversal_file_name_in_state_rejected(tmp_path: Path) -> None:
    make_box(tmp_path).save()

    def mutate(state: dict) -> None:  # type: ignore[type-arg]
        state["folders"][0]["messages"][0]["file"] = "../../etc/passwd"

    _tamper(tmp_path, mutate)
    with pytest.raises(BackendError, match="invalid message file name"):
        MockMailbox.load(tmp_path)


def test_invalid_uid_in_state_rejected(tmp_path: Path) -> None:
    make_box(tmp_path).save()

    def mutate(state: dict) -> None:  # type: ignore[type-arg]
        state["folders"][0]["messages"][0]["uid"] = 999

    _tamper(tmp_path, mutate)
    with pytest.raises(BackendError, match="invalid uid"):
        MockMailbox.load(tmp_path)


def test_unsupported_version_rejected(tmp_path: Path) -> None:
    make_box(tmp_path).save()

    def mutate(state: dict) -> None:  # type: ignore[type-arg]
        state["version"] = 99

    _tamper(tmp_path, mutate)
    with pytest.raises(BackendError, match="unsupported"):
        MockMailbox.load(tmp_path)


def test_corrupt_state_rejected(tmp_path: Path) -> None:
    make_box(tmp_path).save()
    (tmp_path / STATE_FILE).write_text("{not json")
    with pytest.raises(BackendError, match="unreadable"):
        MockMailbox.load(tmp_path)


def test_tampered_blob_fails_integrity_check(tmp_path: Path) -> None:
    make_box(tmp_path).save()
    blob = next((tmp_path / MESSAGES_DIR).iterdir())
    blob.chmod(0o600)
    blob.write_bytes(b"tampered")
    loaded = MockMailbox.load(tmp_path)
    with pytest.raises(BackendError, match="integrity"):
        list(loaded.fetch_after("INBOX", 0, max_bytes=10**6))


def test_missing_blob_reported(tmp_path: Path) -> None:
    make_box(tmp_path).save()
    for blob in (tmp_path / MESSAGES_DIR).iterdir():
        blob.unlink()
    loaded = MockMailbox.load(tmp_path)
    with pytest.raises(BackendError, match="not readable"):
        list(loaded.fetch_after("INBOX", 0, max_bytes=10**6))


def test_blob_unavailable_without_root() -> None:
    box = MockMailbox()
    with pytest.raises(BackendError, match="not available"):
        box._blob("0" * 64 + ".eml")


def _with_ids() -> MockMailbox:
    box = MockMailbox()
    box.add_folder("INBOX")
    for i in range(3):
        box.append("INBOX", f"Message-ID: <m{i}@x.example>\r\nSubject: {i}\r\n\r\nb".encode())
    box.append("INBOX", b"Message-ID: <m1@x.example>\r\nSubject: copy\r\n\r\nb")
    box.append("INBOX", b"Subject: no id\r\n\r\nb")
    return box


def test_fetch_uids_skips_missing_and_truncates() -> None:
    box = _with_ids()
    fetched = list(box.fetch_uids("INBOX", [3, 1, 99, 1], max_bytes=10))
    assert [m.uid for m in fetched] == [1, 3]
    assert all(len(m.raw) == 10 for m in fetched)


def test_list_uids_and_search_message_id() -> None:
    box = _with_ids()
    assert box.list_uids("INBOX") == [1, 2, 3, 4, 5]
    assert box.search_message_id("INBOX", "<m1@x.example>") == [2, 4]
    assert box.search_message_id("INBOX", "<m1@x.exampl>") == []
    with pytest.raises(BackendError, match="unusual"):
        box.search_message_id("INBOX", "<a b>")


def test_create_folder_is_idempotent_and_validated() -> None:
    box = _with_ids()
    box.create_folder("MailSweeper/Staging")
    box.create_folder("MailSweeper/Staging")
    assert [f.name for f in box.list_folders()].count("MailSweeper/Staging") == 1
    with pytest.raises(BackendError, match="invalid folder"):
        box.add_folder("bad*name")


def test_fault_injection_hooks() -> None:
    box = _with_ids()
    box.create_folder("Trash")
    box.report_copyuid = False
    assert CAP_UIDPLUS not in box.capabilities()
    assert box.uid_move("INBOX", [1], "Trash") == {}
    box.fail_moves_after = 1
    box.uid_move("INBOX", [2], "Trash")
    with pytest.raises(BackendError, match="connection loss"):
        box.uid_move("INBOX", [3], "Trash")
    box.supports_move = False
    assert CAP_MOVE not in box.capabilities()
    with pytest.raises(BackendError, match="MOVE"):
        box.uid_move("INBOX", [3], "Trash")
    assert box.uid_move.__doc__
    assert box.uids("INBOX") == [3, 4, 5]


def test_move_ignores_unknown_uids() -> None:
    box = _with_ids()
    box.create_folder("Trash")
    assert box.uid_move("INBOX", [1, 42], "Trash") == {1: 1}
