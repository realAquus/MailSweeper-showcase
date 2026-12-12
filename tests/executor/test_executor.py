"""Execution, rollback and crash recovery against the mock mailbox (with fault injection)."""

from __future__ import annotations

import sqlite3
from collections import Counter
from email import policy
from email.parser import BytesHeaderParser

import pytest

from app.connectors.base import BackendError
from app.connectors.mock_backend import MockMailbox
from app.executor.executor import (
    ExecutionError,
    execute_plan,
    header_message_ids,
    list_batches,
    preflight,
    recover,
    rollback_batch,
)
from app.executor.planner import load_plan
from app.executor.receipts import export_receipts
from app.models import CLEANUP_ELIGIBLE, ClusterAction
from tests.executor.conftest import RECEIPTS, STAGING, Env, new_plan, resync

Snapshot = dict[str, Counter[str]]


def snapshot(box: MockMailbox) -> Snapshot:
    """Message-IDs per folder (UIDs change on every move, identities do not)."""
    parser = BytesHeaderParser(policy=policy.default)
    result: Snapshot = {}
    for folder in box.list_folders():
        ids = Counter(
            str(parser.parsebytes(box.raw_message(folder.name, uid)).get("Message-ID"))
            for uid in box.uids(folder.name)
        )
        if ids:
            result[folder.name] = ids
    return result


def code(db: sqlite3.Connection, plan_id: int) -> str:
    return load_plan(db, plan_id).confirmation_code


def run(db: sqlite3.Connection, box: MockMailbox, plan_id: int, **kwargs: object):  # type: ignore[no-untyped-def]
    options: dict[str, object] = {"skip_receipt_export": True, **kwargs}
    if not options.get("dry_run", False):
        options.setdefault("confirm", code(db, plan_id))
        options["dry_run"] = False
    return execute_plan(db, box, plan_id, **options)  # type: ignore[arg-type]


def actions(db: sqlite3.Connection, batch_id: int) -> Counter[str]:
    return Counter(
        r[0] for r in db.execute("SELECT status FROM batch_actions WHERE batch_id = ?", (batch_id,))
    )


# -- dry run and preflight -----------------------------------------------------------


def test_dry_run_is_the_default_and_changes_nothing(classified: Env) -> None:
    db, box = classified
    plan_id = new_plan(db)
    before = snapshot(box)
    report = execute_plan(db, box, plan_id, skip_receipt_export=True)
    assert report.dry_run
    assert report.would_move == len(load_plan(db, plan_id).items)
    assert report.moved == 0
    assert snapshot(box) == before
    assert db.execute("SELECT COUNT(*) FROM batches").fetchone()[0] == 0
    assert STAGING not in {f.name for f in box.list_folders()}


@pytest.mark.parametrize("confirm", [None, "", "00000000", "WRONG"])
def test_wrong_confirmation_code_is_refused(classified: Env, confirm: str | None) -> None:
    db, box = classified
    plan_id = new_plan(db)
    before = snapshot(box)
    with pytest.raises(ExecutionError, match="confirmation"):
        execute_plan(db, box, plan_id, dry_run=False, confirm=confirm, skip_receipt_export=True)
    assert snapshot(box) == before


def test_receipt_gate_blocks_until_export(classified: Env, tmp_path) -> None:  # type: ignore[no-untyped-def]
    db, box = classified
    plan_id = new_plan(db)
    dry = execute_plan(db, box, plan_id)
    assert dry.would_move > 0
    assert any("export-receipts" in b for b in dry.blockers)
    with pytest.raises(ExecutionError, match="export-receipts"):
        execute_plan(db, box, plan_id, dry_run=False, confirm=code(db, plan_id))
    export_receipts(db, box, "mock", tmp_path / "out", max_pdf_bytes=10**7, max_message_bytes=10**7)
    report = execute_plan(db, box, plan_id, dry_run=False, confirm=code(db, plan_id))
    batch = list_batches(db, 1)[0]
    assert batch["receipt_gate"] == "passed"
    assert report.moved > 0


def test_skipping_the_receipt_export_is_recorded(classified: Env) -> None:
    db, box = classified
    run(db, box, new_plan(db))
    assert list_batches(db, 1)[0]["receipt_gate"] == "skipped"


def test_server_without_move_is_refused(classified: Env) -> None:
    db, box = classified
    box.supports_move = False
    plan_id = new_plan(db)
    problems = preflight(db, box, load_plan(db, plan_id), skip_receipt_export=True)
    assert any("MOVE" in p for p in problems)
    before = snapshot(box)
    with pytest.raises(ExecutionError, match="MOVE"):
        run(db, box, plan_id)
    assert snapshot(box) == before


def test_tampered_plan_is_refused(classified: Env) -> None:
    db, box = classified
    plan_id = new_plan(db)
    db.execute("UPDATE plans SET cleanup_folder = 'INBOX' WHERE id = ?", (plan_id,))
    with pytest.raises(ExecutionError, match="modified"):
        run(db, box, plan_id)


def test_executed_plan_cannot_run_twice(classified: Env) -> None:
    db, box = classified
    plan_id = new_plan(db)
    run(db, box, plan_id)
    with pytest.raises(ExecutionError, match="not draft"):
        run(db, box, plan_id)


# -- execute -------------------------------------------------------------------------


def test_execute_moves_exactly_the_plan_items(classified: Env) -> None:
    db, box = classified
    plan_id = new_plan(db, ClusterAction.TRASH_BATCH, ClusterAction.SAFE_ARCHIVE)
    plan = load_plan(db, plan_id)
    before = snapshot(box)
    report = run(db, box, plan_id)
    after = snapshot(box)

    assert report.moved == len(plan.items)
    assert report.skipped == 0
    cleanup_ids = Counter(i.message_id for i in plan.items if i.action == "cleanup")
    archive_ids = Counter(i.message_id for i in plan.items if i.action == "archive")
    assert after[STAGING] == cleanup_ids
    assert after[RECEIPTS] == archive_ids
    assert after["INBOX"] == before["INBOX"] - cleanup_ids - archive_ids
    # Nothing disappeared: same total identities as before.
    assert sum(after.values(), Counter()) == sum(before.values(), Counter())
    assert load_plan(db, plan_id).status == "executed"
    assert actions(db, report.batch_id) == Counter({"done": report.moved})
    missing_dst = db.execute(
        "SELECT COUNT(*) FROM batch_actions WHERE status = 'done' AND dst_uid IS NULL"
    ).fetchone()[0]
    assert missing_dst == 0


def test_protected_messages_are_never_moved(classified: Env) -> None:
    db, box = classified
    protected_ids = {
        r[0]
        for r in db.execute(
            "SELECT m.message_id FROM messages m JOIN classifications c ON c.message_pk = m.id "
            "WHERE c.category NOT IN ('OTP_EXPIRED', 'PROMO_NEWSLETTER', 'SOCIAL_PING', "
            "'INVOICE_RECEIPT')"
        )
    }
    assert protected_ids
    run(db, box, new_plan(db, ClusterAction.TRASH_BATCH, ClusterAction.SAFE_ARCHIVE))
    moved = snapshot(box)
    moved_ids = set(moved.get(STAGING, Counter())) | set(moved.get(RECEIPTS, Counter()))
    assert not (moved_ids & protected_ids)


def test_destination_uids_found_without_copyuid(classified: Env) -> None:
    db, box = classified
    box.report_copyuid = False
    report = run(db, box, new_plan(db))
    rows = db.execute(
        "SELECT dst_uid, message_id FROM batch_actions WHERE batch_id = ?", (report.batch_id,)
    ).fetchall()
    assert all(r["dst_uid"] is not None for r in rows)
    ids = header_message_ids(box, STAGING, [r["dst_uid"] for r in rows])
    assert all(ids[r["dst_uid"]] == r["message_id"] for r in rows)


def test_small_batches_are_journaled_per_chunk(classified: Env) -> None:
    db, box = classified
    plan_id = new_plan(db)
    report = run(db, box, plan_id, batch_size=3)
    assert report.moved == len(load_plan(db, plan_id).items)


def test_changed_mailbox_items_are_skipped(classified: Env) -> None:
    db, box = classified
    plan_id = new_plan(db)
    items = load_plan(db, plan_id).items
    inbox = box._folder("INBOX")
    # 1. a message was deleted elsewhere
    inbox.messages.pop(items[0].uid)
    # 2. the UID now holds a different message
    other = next(u for u in inbox.messages if u not in {i.uid for i in items})
    inbox.messages[items[1].uid], inbox.messages[other] = (
        inbox.messages[other],
        inbox.messages[items[1].uid],
    )
    # 3. the message was classified differently since planning
    db.execute("DELETE FROM clusters")
    db.execute(
        "UPDATE classifications SET category = 'KEEP_REVIEW' WHERE message_pk = ?",
        (items[2].message_pk,),
    )
    report = run(db, box, plan_id)
    assert report.skip_reasons == {
        "no longer in the source folder": 1,
        "Message-ID does not match": 1,
        "classification changed since planning": 1,
    }
    assert report.moved == len(items) - 3
    assert actions(db, report.batch_id)["skipped"] == 3
    assert items[2].message_id not in snapshot(box)[STAGING]


def test_uidvalidity_change_skips_the_folder(classified: Env) -> None:
    db, box = classified
    plan_id = new_plan(db)
    box.reset_uidvalidity("INBOX")
    report = run(db, box, plan_id)
    assert report.moved == 0
    assert report.skip_reasons == {"UIDVALIDITY changed": len(load_plan(db, plan_id).items)}


def test_missing_source_folder_is_skipped(classified: Env) -> None:
    db, box = classified
    plan_id = new_plan(db)
    db.execute("DELETE FROM clusters")
    db.execute("UPDATE plan_items SET folder = 'Gone'")
    db.execute(
        "UPDATE plans SET plan_hash = ? WHERE id = ?",
        (_rehash(db, plan_id), plan_id),
    )
    report = run(db, box, plan_id)
    assert report.skip_reasons == {"source folder not found": len(load_plan(db, plan_id).items)}


def _rehash(db: sqlite3.Connection, plan_id: int) -> str:
    from app.executor.planner import _hash_fields, compute_hash  # noqa: PLC0415

    plan = load_plan(db, plan_id)
    return compute_hash(
        plan.cleanup_folder, plan.receipts_folder, [_hash_fields(i) for i in plan.items]
    )


# -- rollback ------------------------------------------------------------------------


def test_rollback_restores_the_mailbox(classified: Env) -> None:
    db, box = classified
    before = snapshot(box)
    report = run(db, box, new_plan(db, ClusterAction.TRASH_BATCH, ClusterAction.SAFE_ARCHIVE))
    assert snapshot(box) != before

    dry = rollback_batch(db, box, report.batch_id)
    assert dry.dry_run
    assert dry.would_restore == report.moved
    assert dry.restored == 0

    done = rollback_batch(db, box, report.batch_id, dry_run=False)
    assert done.restored == report.moved
    assert done.failed == 0
    assert snapshot(box) == before
    assert list_batches(db, 1)[0]["status"] == "rolled_back"

    again = rollback_batch(db, box, report.batch_id, dry_run=False)
    assert again.already_rolled_back
    assert again.restored == 0
    assert snapshot(box) == before


def test_rollback_without_copyuid(classified: Env) -> None:
    db, box = classified
    box.report_copyuid = False
    before = snapshot(box)
    report = run(db, box, new_plan(db))
    rollback_batch(db, box, report.batch_id, dry_run=False)
    assert snapshot(box) == before


def test_rollback_after_staging_uidvalidity_change_uses_message_ids(classified: Env) -> None:
    db, box = classified
    before = snapshot(box)
    report = run(db, box, new_plan(db))
    box.reset_uidvalidity(STAGING)
    result = rollback_batch(db, box, report.batch_id, dry_run=False)
    assert result.restored == report.moved
    assert snapshot(box) == before


def test_rollback_reports_messages_missing_from_staging(classified: Env) -> None:
    db, box = classified
    report = run(db, box, new_plan(db))
    staging = box._folder(STAGING)
    staging.messages.pop(min(staging.messages))
    result = rollback_batch(db, box, report.batch_id, dry_run=False)
    assert result.failed == 1
    assert result.restored == report.moved - 1
    assert actions(db, report.batch_id)["rollback_failed"] == 1
    assert list_batches(db, 1)[0]["status"] == "partial"
    # A later rollback leaves the failed entry alone and moves nothing.
    assert rollback_batch(db, box, report.batch_id, dry_run=False).restored == 0


def test_rollback_with_missing_destination_folder(classified: Env) -> None:
    db, box = classified
    report = run(db, box, new_plan(db))
    db.execute("UPDATE batch_actions SET dst_folder = 'Vanished'")
    result = rollback_batch(db, box, report.batch_id, dry_run=False)
    assert result.failed == report.moved
    assert result.restored == 0


def test_interrupted_rollback_can_be_repeated(classified: Env) -> None:
    db, box = classified
    before = snapshot(box)
    report = run(db, box, new_plan(db))
    box.fail_moves_after = 0
    with pytest.raises(ExecutionError, match="rollback again"):
        rollback_batch(db, box, report.batch_id, dry_run=False)
    box.fail_moves_after = None
    rollback_batch(db, box, report.batch_id, dry_run=False)
    assert snapshot(box) == before


def test_rollback_errors(classified: Env) -> None:
    db, box = classified
    with pytest.raises(ExecutionError, match="no batch"):
        rollback_batch(db, box, 42)


# -- crash recovery --------------------------------------------------------------------


def test_connection_loss_leaves_a_recoverable_journal(classified: Env) -> None:
    db, box = classified
    before = snapshot(box)
    plan_id = new_plan(db)
    box.fail_moves_after = 1  # the second chunk fails
    with pytest.raises(ExecutionError, match="recover"):
        run(db, box, plan_id, batch_size=3)
    batch_id = int(db.execute("SELECT MAX(id) FROM batches").fetchone()[0])
    assert list_batches(db, 1)[0]["status"] == "running"
    assert actions(db, batch_id) == Counter({"done": 3, "pending": 3})

    box.fail_moves_after = None
    with pytest.raises(ExecutionError, match="recover"):
        run(db, box, plan_id)
    with pytest.raises(ExecutionError, match="recover"):
        rollback_batch(db, box, batch_id, dry_run=False)

    result = recover(db, box, 1)
    assert (result.batches, result.not_moved, result.confirmed_moved, result.lost) == (1, 3, 0, 0)
    assert list_batches(db, 1)[0]["status"] == "recovered"
    rollback_batch(db, box, batch_id, dry_run=False)
    assert snapshot(box) == before


def test_crash_after_move_before_confirmation(classified: Env, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    db, box = classified
    before = snapshot(box)
    real_move = box.uid_move

    def move_then_crash(folder, uids, destination):  # type: ignore[no-untyped-def]
        real_move(folder, uids, destination)
        msg = "connection reset after MOVE"
        raise BackendError(msg)

    monkeypatch.setattr(box, "uid_move", move_then_crash)
    with pytest.raises(ExecutionError):
        run(db, box, new_plan(db), batch_size=4)
    monkeypatch.undo()
    batch_id = int(db.execute("SELECT MAX(id) FROM batches").fetchone()[0])
    assert actions(db, batch_id) == Counter({"pending": 4})

    # One of the moved messages was then removed from staging by someone else.
    staging = box._folder(STAGING)
    staging.messages.pop(min(staging.messages))
    result = recover(db, box, 1)
    assert (result.confirmed_moved, result.lost, result.not_moved) == (3, 1, 0)
    rollback_batch(db, box, batch_id, dry_run=False)
    restored = snapshot(box)
    assert sum(before["INBOX"].values()) - sum(restored["INBOX"].values()) == 1


def test_recover_with_nothing_to_do(classified: Env) -> None:
    db, box = classified
    assert recover(db, box, 1).batches == 0


def test_cache_follows_the_server_after_resync(classified: Env) -> None:
    db, box = classified
    plan_id = new_plan(db)
    report = run(db, box, plan_id)
    resync(db, box)
    staged = db.execute(
        "SELECT COUNT(*) FROM messages m JOIN folders f ON f.id = m.folder_id WHERE f.name = ?",
        (STAGING,),
    ).fetchone()[0]
    assert staged == report.moved
    inbox_categories = {
        r[0]
        for r in db.execute(
            "SELECT c.category FROM messages m JOIN folders f ON f.id = m.folder_id "
            "JOIN classifications c ON c.message_pk = m.id WHERE f.name = 'INBOX'"
        )
    }
    assert not inbox_categories & {c.value for c in CLEANUP_ELIGIBLE}


def test_locate_skips_claimed_uids_and_missing_ids() -> None:
    from app.executor.executor import _locate  # noqa: PLC0415

    box = MockMailbox()
    box.add_folder("INBOX")
    for _ in range(2):
        box.append("INBOX", b"Message-ID: <dup@x.example>\r\n\r\nb")
    claimed: set[int] = set()
    assert _locate(box, "INBOX", "<dup@x.example>", claimed) == 1
    assert _locate(box, "INBOX", "<dup@x.example>", claimed) == 2
    assert _locate(box, "INBOX", "<dup@x.example>", claimed) is None
    assert _locate(box, "INBOX", None, claimed) is None


def test_plan_item_whose_message_left_the_cache_is_skipped(classified: Env) -> None:
    db, box = classified
    plan_id = new_plan(db)
    first = load_plan(db, plan_id).items[0]
    db.execute("UPDATE plan_items SET message_pk = NULL WHERE id = ?", (first.id,))
    report = run(db, box, plan_id)
    assert report.skip_reasons == {"classification changed since planning": 1}


def test_recover_when_folders_are_gone(classified: Env, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    db, box = classified
    real_move = box.uid_move

    def move_then_crash(folder, uids, destination):  # type: ignore[no-untyped-def]
        real_move(folder, uids, destination)
        msg = "connection reset after MOVE"
        raise BackendError(msg)

    monkeypatch.setattr(box, "uid_move", move_then_crash)
    with pytest.raises(ExecutionError):
        run(db, box, new_plan(db), batch_size=2)
    monkeypatch.undo()
    db.execute(
        "UPDATE batch_actions SET src_folder = 'GoneSource', dst_folder = 'GoneTarget' "
        "WHERE id = (SELECT MIN(id) FROM batch_actions)"
    )
    result = recover(db, box, 1)
    assert (result.confirmed_moved, result.lost) == (1, 1)
