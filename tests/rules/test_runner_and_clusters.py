"""Persisted classification, clusters, database guards and the noise scoreboard."""

from __future__ import annotations

import sqlite3
from collections import Counter

import pytest

from app.clustering.clusters import build_clusters, list_clusters, proposed_action
from app.clustering.scoreboard import top_senders
from app.connectors.mock_backend import MockMailbox
from app.models import CLEANUP_ELIGIBLE, NEVER_CLEANUP, Category, ClusterAction
from app.rules.runner import AccountNotFoundError, build_context, classify_account
from app.sync import sync_mailbox

from .helpers import NOW, RULES

Synced = tuple[sqlite3.Connection, MockMailbox]


def classify_small(db: sqlite3.Connection, **kwargs: object) -> object:
    return classify_account(db, "mock", RULES, now=NOW, **kwargs)  # type: ignore[arg-type]


def categories(db: sqlite3.Connection) -> Counter[str]:
    return Counter(r[0] for r in db.execute("SELECT category FROM classifications"))


def test_classify_persists_one_row_per_inbox_message(synced_small: Synced) -> None:
    db, _ = synced_small
    report = classify_small(db)
    assert report.total == 100  # type: ignore[attr-defined]
    rows = db.execute("SELECT stage, ruleset_version, confidence FROM classifications").fetchall()
    assert len(rows) == 100
    assert {(r[0], r[1], r[2]) for r in rows} == {(1, RULES.version, None)}


def test_sent_and_trash_are_not_classified(synced_small: Synced) -> None:
    db, box = synced_small
    box.uid_move("INBOX", box.uids("INBOX")[:5], "Trash")
    sync_mailbox(
        db, box, account="mock", source="mock", snippet_max_chars=200, max_message_bytes=10**7
    )
    report = classify_small(db)
    # The five moved messages vanished from INBOX and now sit in Trash, which is skipped.
    assert report.total == 95  # type: ignore[attr-defined]
    trash_cached = db.execute(
        "SELECT COUNT(*) FROM messages m JOIN folders f ON f.id = m.folder_id "
        "WHERE f.special_use = '\\Trash'"
    ).fetchone()[0]
    assert trash_cached == 5
    trash_classified = db.execute(
        "SELECT COUNT(*) FROM classifications c JOIN messages m ON m.id = c.message_pk "
        "JOIN folders f ON f.id = m.folder_id WHERE f.special_use IN ('\\Sent', '\\Trash')"
    ).fetchone()[0]
    assert trash_classified == 0


def test_skip_folders_excluded(synced_small: Synced) -> None:
    db, _ = synced_small
    report = classify_small(db, skip_folders=("INBOX",))
    assert report.total == 0  # type: ignore[attr-defined]


def test_reclassification_is_idempotent(synced_small: Synced) -> None:
    db, _ = synced_small
    classify_small(db)
    build_clusters(db, "mock")
    first = categories(db)
    classify_small(db)
    assert categories(db) == first
    assert db.execute("SELECT COUNT(*) FROM clusters").fetchone()[0] == 0


def test_unknown_account(db: sqlite3.Connection) -> None:
    with pytest.raises(AccountNotFoundError):
        classify_account(db, "nobody", RULES, now=NOW)


def test_context_excludes_owner_from_contacts(synced_small: Synced) -> None:
    db, _ = synced_small
    ctx = build_context(db, 1, RULES, now=NOW, otp_max_age_hours=48)
    assert "owner@home.example" in ctx.owner_addresses
    assert "owner@home.example" not in ctx.sent_contacts
    assert ctx.sent_message_ids


def test_report_shares(synced_small: Synced) -> None:
    db, _ = synced_small
    report = classify_small(db)
    assert 0.8 < report.resolved_share <= 1.0  # type: ignore[attr-defined]


# -- clusters ----------------------------------------------------------------------------


@pytest.mark.parametrize("cat", list(Category))
def test_proposed_action_mapping(cat: Category) -> None:
    action = proposed_action(cat)
    if cat in CLEANUP_ELIGIBLE:
        assert action is ClusterAction.TRASH_BATCH
    elif cat is Category.INVOICE_RECEIPT:
        assert action is ClusterAction.SAFE_ARCHIVE
    else:
        assert action is ClusterAction.KEEP_PROTECTED


def test_clusters_cover_every_classified_message_once(synced_small: Synced) -> None:
    db, _ = synced_small
    classify_small(db)
    n = build_clusters(db, "mock")
    assert n == db.execute("SELECT COUNT(*) FROM clusters").fetchone()[0]
    members = db.execute("SELECT message_pk FROM cluster_members").fetchall()
    assert len(members) == len({r[0] for r in members}) == 100


def test_trash_clusters_hold_only_cleanup_categories(synced_small: Synced) -> None:
    db, _ = synced_small
    classify_small(db)
    build_clusters(db, "mock")
    bad = db.execute(
        "SELECT COUNT(*) FROM cluster_members cm JOIN clusters cl ON cl.id = cm.cluster_id "
        "JOIN classifications c ON c.message_pk = cm.message_pk "
        "WHERE cl.proposed_action = 'TRASH_BATCH' "
        "AND c.category NOT IN ('OTP_EXPIRED', 'PROMO_NEWSLETTER', 'SOCIAL_PING')"
    ).fetchone()[0]
    assert bad == 0


def test_list_clusters_filter_and_samples(synced_small: Synced) -> None:
    db, _ = synced_small
    classify_small(db)
    build_clusters(db, "mock")
    trash = list_clusters(db, "mock", action=ClusterAction.TRASH_BATCH, samples=2)
    assert trash
    assert all(c.action is ClusterAction.TRASH_BATCH for c in trash)
    assert all(1 <= len(c.sample_subjects) <= 2 for c in trash)
    counts = [c.message_count for c in trash]
    assert counts == sorted(counts, reverse=True)
    everything = list_clusters(db, "mock")
    assert len(everything) > len(trash)
    promo = next(c for c in everything if c.category is Category.PROMO_NEWSLETTER)
    assert promo.list_unsubscribe is not None
    assert promo.list_unsubscribe.startswith("https://")
    assert promo.oldest_date is not None
    assert promo.newest_date is not None
    assert promo.oldest_date <= promo.newest_date


def test_messages_without_sender_cluster_together(db: sqlite3.Connection) -> None:
    box = MockMailbox()
    box.add_folder("INBOX")
    for i in range(2):
        box.append("INBOX", f"Subject: {i}\r\nList-Id: <l.x.example>\r\n\r\nx".encode())
    sync_mailbox(
        db, box, account="mock", source="mock", snippet_max_chars=200, max_message_bytes=10**7
    )
    classify_small(db)
    build_clusters(db, "mock")
    (cluster,) = list_clusters(db, "mock", action=None)
    assert cluster.sender == "<unknown sender>"
    assert cluster.message_count == 2


# -- database guards (defense in depth) ---------------------------------------------------


@pytest.fixture
def clustered(synced_small: Synced) -> sqlite3.Connection:
    db, _ = synced_small
    classify_small(db)
    build_clusters(db, "mock")
    return db


def _protected_pk(db: sqlite3.Connection) -> int:
    return int(
        db.execute(
            "SELECT message_pk FROM classifications WHERE category = 'PROTECTED_HUMAN' LIMIT 1"
        ).fetchone()[0]
    )


def _trash_cluster(db: sqlite3.Connection) -> int:
    row = db.execute("SELECT id FROM clusters WHERE proposed_action = 'TRASH_BATCH' LIMIT 1")
    return int(row.fetchone()[0])


def test_db_rejects_protected_message_in_trash_cluster(clustered: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.IntegrityError, match="protected message"):
        clustered.execute(
            "INSERT INTO cluster_members (cluster_id, message_pk) VALUES (?, ?)",
            (_trash_cluster(clustered), _protected_pk(clustered)),
        )


def test_db_rejects_unclassified_message_in_trash_cluster(clustered: sqlite3.Connection) -> None:
    sent_pk = clustered.execute(
        "SELECT m.id FROM messages m JOIN folders f ON f.id = m.folder_id "
        "WHERE f.special_use = '\\Sent' LIMIT 1"
    ).fetchone()[0]
    with pytest.raises(sqlite3.IntegrityError):
        clustered.execute(
            "INSERT INTO cluster_members (cluster_id, message_pk) VALUES (?, ?)",
            (_trash_cluster(clustered), sent_pk),
        )


def test_db_rejects_switching_protected_cluster_to_trash(clustered: sqlite3.Connection) -> None:
    cluster_id = clustered.execute(
        "SELECT id FROM clusters WHERE category = 'PROTECTED_HUMAN' LIMIT 1"
    ).fetchone()[0]
    with pytest.raises(sqlite3.IntegrityError):
        clustered.execute(
            "UPDATE clusters SET proposed_action = 'TRASH_BATCH' WHERE id = ?", (cluster_id,)
        )


def test_db_rejects_mislabeled_cluster_switch(clustered: sqlite3.Connection) -> None:
    cluster_id = clustered.execute(
        "SELECT id FROM clusters WHERE category = 'PROTECTED_HUMAN' LIMIT 1"
    ).fetchone()[0]
    with pytest.raises(sqlite3.IntegrityError, match="protected messages"):
        clustered.execute(
            "UPDATE clusters SET proposed_action = 'TRASH_BATCH', category = 'PROMO_NEWSLETTER' "
            "WHERE id = ?",
            (cluster_id,),
        )


def test_db_allows_switching_cleanup_cluster_back_to_trash(clustered: sqlite3.Connection) -> None:
    cluster_id = _trash_cluster(clustered)
    clustered.execute(
        "UPDATE clusters SET proposed_action = 'KEEP_PROTECTED' WHERE id = ?", (cluster_id,)
    )
    clustered.execute(
        "UPDATE clusters SET proposed_action = 'TRASH_BATCH' WHERE id = ?", (cluster_id,)
    )


def test_db_rejects_reclassifying_trash_member_as_protected(
    clustered: sqlite3.Connection,
) -> None:
    pk = clustered.execute(
        "SELECT cm.message_pk FROM cluster_members cm JOIN clusters c ON c.id = cm.cluster_id "
        "WHERE c.proposed_action = 'TRASH_BATCH' LIMIT 1"
    ).fetchone()[0]
    with pytest.raises(sqlite3.IntegrityError, match="TRASH_BATCH"):
        clustered.execute(
            "UPDATE classifications SET category = 'PROTECTED_HUMAN' WHERE message_pk = ?", (pk,)
        )
    with pytest.raises(sqlite3.IntegrityError, match="TRASH_BATCH"):
        clustered.execute("DELETE FROM classifications WHERE message_pk = ?", (pk,))


def test_db_check_rejects_trash_cluster_for_protected_category(
    clustered: sqlite3.Connection,
) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        clustered.execute(
            "INSERT INTO clusters (account_id, cluster_key, category, sender, proposed_action, "
            "message_count, created_at) VALUES (1, 'k', 'PROTECTED_CRITICAL', 's', "
            "'TRASH_BATCH', 0, 'now')"
        )


@pytest.mark.parametrize("cat", sorted(NEVER_CLEANUP))
def test_never_cleanup_categories_cannot_form_trash_clusters(
    clustered: sqlite3.Connection, cat: Category
) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        clustered.execute(
            "INSERT INTO clusters (account_id, cluster_key, category, sender, proposed_action, "
            "message_count, created_at) VALUES (1, ?, ?, 's', 'TRASH_BATCH', 0, 'now')",
            (f"k-{cat}", cat.value),
        )


# -- scoreboard ----------------------------------------------------------------------------


def test_scoreboard_ranks_by_volume(clustered: sqlite3.Connection) -> None:
    scores = top_senders(clustered, "mock", limit=5)
    assert [s.rank for s in scores] == [1, 2, 3, 4, 5]
    counts = [s.message_count for s in scores]
    assert counts == sorted(counts, reverse=True)
    assert all(0 < s.share <= 1 for s in scores)
    assert not any(s.sender.startswith("owner@") for s in scores)
    assert scores[0].main_category is not None


def test_scoreboard_prefers_https_unsubscribe(clustered: sqlite3.Connection) -> None:
    scores = top_senders(clustered, "mock", limit=50)
    links = [s.unsubscribe for s in scores if s.unsubscribe]
    assert links
    assert all(link.startswith(("https://", "mailto:")) for link in links)


def test_scoreboard_marks_protected(clustered: sqlite3.Connection) -> None:
    scores = top_senders(clustered, "mock", limit=500)
    assert any(s.protected for s in scores)


def test_scoreboard_limit_zero(clustered: sqlite3.Connection) -> None:
    assert top_senders(clustered, "mock", limit=0) == []


def test_scoreboard_before_classification(synced_small: Synced) -> None:
    db, _ = synced_small
    scores = top_senders(db, "mock", limit=3)
    assert all(s.main_category is None and not s.protected for s in scores)
