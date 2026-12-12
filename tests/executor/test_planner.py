"""Dry-run plans: only reviewed cleanup or archive clusters, frozen and hashed."""

from __future__ import annotations

import sqlite3

import pytest

from app.executor.planner import (
    PlanError,
    compute_hash,
    create_plan,
    list_plans,
    load_plan,
    plan_hash_matches,
    summarize_plan,
)
from app.models import CLEANUP_ELIGIBLE, Category, ClusterAction
from tests.executor.conftest import (
    ACCOUNT,
    RECEIPTS,
    STAGING,
    Env,
    cluster_ids,
    new_plan,
)


def test_plan_contains_only_cleanup_eligible_messages(classified: Env) -> None:
    db, _ = classified
    plan = load_plan(db, new_plan(db))
    assert plan.items
    assert plan.status == "draft"
    assert {i.category for i in plan.items} <= CLEANUP_ELIGIBLE
    assert {plan.destination(i) for i in plan.items} == {STAGING}
    assert plan_hash_matches(plan)
    assert len(plan.confirmation_code) == 8
    assert plan.plan_hash.startswith(plan.confirmation_code)


def test_archive_clusters_go_to_the_receipts_folder(classified: Env) -> None:
    db, _ = classified
    plan = load_plan(db, new_plan(db, ClusterAction.SAFE_ARCHIVE))
    assert plan.items
    assert {i.category for i in plan.items} == {Category.INVOICE_RECEIPT}
    assert {(i.action, plan.destination(i)) for i in plan.items} == {("archive", RECEIPTS)}


def test_protected_clusters_are_refused(classified: Env) -> None:
    db, _ = classified
    protected = cluster_ids(db, ClusterAction.KEEP_PROTECTED)
    assert protected
    with pytest.raises(PlanError, match="protected"):
        create_plan(db, ACCOUNT, protected[:1], cleanup_folder=STAGING, receipts_folder=RECEIPTS)
    assert db.execute("SELECT COUNT(*) FROM plans").fetchone()[0] == 0


@pytest.mark.parametrize(
    ("ids", "cleanup", "receipts", "message"),
    [
        ([], STAGING, RECEIPTS, "no clusters"),
        ([999_999], STAGING, RECEIPTS, "unknown cluster"),
        ([1], STAGING, STAGING, "must differ"),
    ],
)
def test_invalid_plan_requests(
    classified: Env, ids: list[int], cleanup: str, receipts: str, message: str
) -> None:
    db, _ = classified
    with pytest.raises(PlanError, match=message):
        create_plan(db, ACCOUNT, ids, cleanup_folder=cleanup, receipts_folder=receipts)


def test_database_refuses_protected_plan_items(classified: Env) -> None:
    """Even a buggy planner cannot insert a protected message as a cleanup item."""
    db, _ = classified
    plan_id = new_plan(db)
    human = db.execute(
        "SELECT m.id, m.uid FROM messages m JOIN classifications c ON c.message_pk = m.id "
        "WHERE c.category = 'PROTECTED_HUMAN' LIMIT 1"
    ).fetchone()
    for category in ("PROTECTED_HUMAN", "PROMO_NEWSLETTER"):
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                "INSERT INTO plan_items (plan_id, message_pk, cluster_key, action, category, "
                "folder, uidvalidity, uid, message_id, content_sha256) "
                "VALUES (?, ?, 'x', 'cleanup', ?, 'INBOX', 1, ?, '<a@b.example>', 'h')",
                (plan_id, human["id"], category, human["uid"] + 100_000),
            )


def test_tampering_with_a_plan_is_detected(classified: Env) -> None:
    db, _ = classified
    plan_id = new_plan(db)
    db.execute(
        "UPDATE plan_items SET uid = uid + 1000000 WHERE id = "
        "(SELECT MIN(id) FROM plan_items WHERE plan_id = ?)",
        (plan_id,),
    )
    assert not plan_hash_matches(load_plan(db, plan_id))


def test_deleting_a_plan_item_is_detected(classified: Env) -> None:
    db, _ = classified
    plan_id = new_plan(db)
    plan = load_plan(db, plan_id)
    db.execute("DELETE FROM plan_items WHERE id = ?", (plan.items[0].id,))
    db.execute(
        "UPDATE plans SET plan_hash = ? WHERE id = ?",
        (
            compute_hash(
                plan.cleanup_folder,
                plan.receipts_folder,
                [
                    {
                        "action": i.action,
                        "category": i.category.value,
                        "folder": i.folder,
                        "uidvalidity": i.uidvalidity,
                        "uid": i.uid,
                        "message_id": i.message_id,
                        "content_sha256": i.content_sha256,
                    }
                    for i in plan.items[1:]
                ],
            ),
            plan_id,
        ),
    )
    reloaded = load_plan(db, plan_id)
    assert not plan_hash_matches(reloaded)  # the stored item count no longer fits


def test_hash_is_independent_of_item_order() -> None:
    a = {"folder": "INBOX", "uid": 1, "action": "cleanup"}
    b = {"folder": "INBOX", "uid": 2, "action": "cleanup"}
    assert compute_hash("S", "R", [a, b]) == compute_hash("S", "R", [b, a])
    assert compute_hash("S", "R", [a, b]) != compute_hash("T", "R", [a, b])


def test_messages_without_message_id_or_in_destination_are_left_out(classified: Env) -> None:
    db, _ = classified
    first, second = db.execute(
        "SELECT m.id FROM messages m JOIN cluster_members cm ON cm.message_pk = m.id "
        "JOIN clusters c ON c.id = cm.cluster_id WHERE c.proposed_action = 'TRASH_BATCH' "
        "ORDER BY m.id LIMIT 2"
    ).fetchall()
    db.execute("UPDATE messages SET message_id = NULL WHERE id = ?", (first[0],))
    db.execute(
        "INSERT INTO folders (account_id, name, uidvalidity, last_uid) "
        "SELECT account_id, ?, 1, 0 FROM folders LIMIT 1",
        (STAGING,),
    )
    db.execute(
        "UPDATE messages SET folder_id = (SELECT id FROM folders WHERE name = ?) WHERE id = ?",
        (STAGING, second[0]),
    )
    report = create_plan(
        db,
        ACCOUNT,
        cluster_ids(db, ClusterAction.TRASH_BATCH),
        cleanup_folder=STAGING,
        receipts_folder=RECEIPTS,
    )
    assert report.skipped_no_message_id == 1
    assert report.skipped_in_destination == 1


def test_summary_and_listing(classified: Env) -> None:
    db, _ = classified
    plan_id = new_plan(db)
    plan = load_plan(db, plan_id)
    rows = summarize_plan(plan)
    assert sum(n for *_, n in rows) == len(plan.items)
    assert rows == sorted(rows, key=lambda r: (-r[3], r[:3]))
    listed = list_plans(db, ACCOUNT)
    assert [r["id"] for r in listed] == [plan_id]


def test_unknown_plan(classified: Env) -> None:
    db, _ = classified
    with pytest.raises(PlanError, match="no plan"):
        load_plan(db, 12345)
