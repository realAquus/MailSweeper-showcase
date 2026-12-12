"""Dry-run plans built from approved clusters.

A plan is a frozen list of (folder, UIDVALIDITY, UID, Message-ID, content hash)
entries plus a destination. Its SHA-256 over all entries is stored; the first
characters form the confirmation code that the user must type to execute it.
Messages without a Message-ID are left out, because they could not be found
again for a rollback if the server does not report new UIDs.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import Counter
from dataclasses import dataclass

from app.db.connection import transaction
from app.db.repository import utc_now_iso
from app.models import CLEANUP_ELIGIBLE, Category, ClusterAction
from app.rules.runner import account_id

CONFIRMATION_LENGTH = 8


class PlanError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class PlanItem:
    id: int
    message_pk: int | None
    cluster_key: str
    action: str  # "cleanup" or "archive"
    category: Category
    folder: str
    uidvalidity: int
    uid: int
    message_id: str | None
    content_sha256: str
    sender: str | None
    subject: str


@dataclass(frozen=True, slots=True)
class Plan:
    id: int
    account_id: int
    status: str
    plan_hash: str
    cleanup_folder: str
    receipts_folder: str
    ruleset_version: str
    created_at: str
    executed_at: str | None
    item_count: int
    items: tuple[PlanItem, ...]

    @property
    def confirmation_code(self) -> str:
        return self.plan_hash[:CONFIRMATION_LENGTH]

    def destination(self, item: PlanItem) -> str:
        return self.cleanup_folder if item.action == "cleanup" else self.receipts_folder


@dataclass
class PlanDraftReport:
    plan_id: int
    items: int
    skipped_no_message_id: int
    skipped_in_destination: int


def compute_hash(cleanup_folder: str, receipts_folder: str, items: list[dict[str, object]]) -> str:
    canonical = json.dumps(
        {
            "cleanup_folder": cleanup_folder,
            "receipts_folder": receipts_folder,
            "items": sorted(
                items, key=lambda i: (str(i["folder"]), int(str(i["uid"])), str(i["action"]))
            ),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _hash_fields(item: PlanItem | dict[str, object]) -> dict[str, object]:
    get = item.get if isinstance(item, dict) else lambda k: getattr(item, k)
    category = get("category")
    return {
        "action": get("action"),
        "category": category.value if isinstance(category, Category) else category,
        "folder": get("folder"),
        "uidvalidity": get("uidvalidity"),
        "uid": get("uid"),
        "message_id": get("message_id"),
        "content_sha256": get("content_sha256"),
    }


def create_plan(
    conn: sqlite3.Connection,
    account: str,
    cluster_ids: list[int],
    *,
    cleanup_folder: str,
    receipts_folder: str,
) -> PlanDraftReport:
    """Create a draft plan for the given clusters. Protected clusters are refused."""
    if not cluster_ids:
        msg = "no clusters selected"
        raise PlanError(msg)
    if cleanup_folder == receipts_folder:
        msg = "cleanup and receipts folder must differ"
        raise PlanError(msg)
    acc_id = account_id(conn, account)
    marks = ",".join("?" * len(cluster_ids))
    clusters = conn.execute(
        f"SELECT id, cluster_key, proposed_action FROM clusters WHERE account_id = ? AND id IN ({marks})",  # noqa: E501, S608 - placeholders only
        (acc_id, *cluster_ids),
    ).fetchall()
    found = {int(c["id"]) for c in clusters}
    missing = sorted(set(cluster_ids) - found)
    if missing:
        msg = f"unknown cluster ids: {missing} (run classify again and use current ids)"
        raise PlanError(msg)
    for cluster in clusters:
        if cluster["proposed_action"] == ClusterAction.KEEP_PROTECTED.value:
            msg = (
                f"cluster {cluster['id']} ({cluster['cluster_key']}) is protected "
                "and cannot be planned"
            )
            raise PlanError(msg)

    drafts: list[dict[str, object]] = []
    no_message_id = in_destination = 0
    for cluster in clusters:
        action = (
            "cleanup"
            if cluster["proposed_action"] == ClusterAction.TRASH_BATCH.value
            else "archive"
        )
        destination = cleanup_folder if action == "cleanup" else receipts_folder
        rows = conn.execute(
            "SELECT m.id, m.uid, m.message_id, m.content_sha256, m.from_addr, m.subject, "
            "f.name AS folder, f.uidvalidity, c.category FROM cluster_members cm "
            "JOIN messages m ON m.id = cm.message_pk JOIN folders f ON f.id = m.folder_id "
            "JOIN classifications c ON c.message_pk = m.id "
            "WHERE cm.cluster_id = ? ORDER BY f.name, m.uid",
            (cluster["id"],),
        ).fetchall()
        for row in rows:
            category = Category(row["category"])
            if action == "cleanup" and category not in CLEANUP_ELIGIBLE:  # pragma: no cover
                msg = f"message {row['id']} is not cleanup-eligible"  # guarded by the database too
                raise PlanError(msg)
            if row["folder"] == destination:
                in_destination += 1
                continue
            if not row["message_id"]:
                no_message_id += 1
                continue
            drafts.append(
                {
                    "message_pk": int(row["id"]),
                    "cluster_key": str(cluster["cluster_key"]),
                    "action": action,
                    "category": category.value,
                    "folder": str(row["folder"]),
                    "uidvalidity": int(row["uidvalidity"]),
                    "uid": int(row["uid"]),
                    "message_id": str(row["message_id"]),
                    "content_sha256": str(row["content_sha256"]),
                    "sender": row["from_addr"],
                    "subject": str(row["subject"]),
                }
            )
    plan_hash = compute_hash(cleanup_folder, receipts_folder, [_hash_fields(d) for d in drafts])
    version_row = conn.execute("SELECT ruleset_version FROM classifications LIMIT 1").fetchone()
    with transaction(conn):
        cur = conn.execute(
            "INSERT INTO plans (account_id, plan_hash, cleanup_folder, receipts_folder, "
            "ruleset_version, item_count, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                acc_id,
                plan_hash,
                cleanup_folder,
                receipts_folder,
                version_row[0] if version_row else "",
                len(drafts),
                utc_now_iso(),
            ),
        )
        plan_id = int(cur.lastrowid or 0)
        conn.executemany(
            "INSERT INTO plan_items (plan_id, message_pk, cluster_key, action, category, folder, "
            "uidvalidity, uid, message_id, content_sha256, sender, subject) VALUES "
            "(:plan_id, :message_pk, :cluster_key, :action, :category, :folder, :uidvalidity, "
            ":uid, :message_id, :content_sha256, :sender, :subject)",
            [{**d, "plan_id": plan_id} for d in drafts],
        )
    return PlanDraftReport(plan_id, len(drafts), no_message_id, in_destination)


def load_plan(conn: sqlite3.Connection, plan_id: int) -> Plan:
    row = conn.execute("SELECT * FROM plans WHERE id = ?", (plan_id,)).fetchone()
    if row is None:
        msg = f"no plan with id {plan_id}"
        raise PlanError(msg)
    items = tuple(
        PlanItem(
            id=int(r["id"]),
            message_pk=r["message_pk"],
            cluster_key=str(r["cluster_key"]),
            action=str(r["action"]),
            category=Category(r["category"]),
            folder=str(r["folder"]),
            uidvalidity=int(r["uidvalidity"]),
            uid=int(r["uid"]),
            message_id=r["message_id"],
            content_sha256=str(r["content_sha256"]),
            sender=r["sender"],
            subject=str(r["subject"]),
        )
        for r in conn.execute(
            "SELECT * FROM plan_items WHERE plan_id = ? ORDER BY folder, uid", (plan_id,)
        )
    )
    return Plan(
        id=int(row["id"]),
        account_id=int(row["account_id"]),
        status=str(row["status"]),
        plan_hash=str(row["plan_hash"]),
        cleanup_folder=str(row["cleanup_folder"]),
        receipts_folder=str(row["receipts_folder"]),
        ruleset_version=str(row["ruleset_version"]),
        created_at=str(row["created_at"]),
        executed_at=row["executed_at"],
        item_count=int(row["item_count"]),
        items=items,
    )


def plan_hash_matches(plan: Plan) -> bool:
    """Detect plan items changed in the database after the plan was created."""
    recomputed = compute_hash(
        plan.cleanup_folder, plan.receipts_folder, [_hash_fields(i) for i in plan.items]
    )
    return recomputed == plan.plan_hash and len(plan.items) == plan.item_count


def summarize_plan(plan: Plan) -> list[tuple[str, str, str, int]]:
    """(action, destination, cluster_key, count) rows, largest first."""
    counts: Counter[tuple[str, str, str]] = Counter(
        (i.action, plan.destination(i), i.cluster_key) for i in plan.items
    )
    return [(a, d, k, n) for (a, d, k), n in sorted(counts.items(), key=lambda x: (-x[1], x[0]))]


def list_plans(conn: sqlite3.Connection, account: str) -> list[sqlite3.Row]:
    acc_id = account_id(conn, account)
    return conn.execute(
        "SELECT id, status, item_count, created_at, executed_at, plan_hash FROM plans "
        "WHERE account_id = ? ORDER BY id DESC",
        (acc_id,),
    ).fetchall()
