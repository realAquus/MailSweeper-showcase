"""Execute a plan with journaled UID MOVE, roll a batch back, recover after a crash.

Order for every chunk of messages:
  1. the pending actions are written and committed to the journal,
  2. the messages are moved with UID MOVE,
  3. the actions are marked done with the destination UID (COPYUID or a
     Message-ID search).
If the process stops between 1 and 3, `recover` finds out where each message
is by asking the server. Nothing is ever deleted: the only server write besides
creating folders is UID MOVE, and servers without MOVE are refused.
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from email import policy
from email.parser import BytesHeaderParser

from app.connectors.base import CAP_MOVE, BackendError, MailboxBackend
from app.db.connection import transaction
from app.db.repository import utc_now_iso
from app.executor.planner import Plan, PlanItem, load_plan, plan_hash_matches
from app.executor.receipts import pending_receipts

HEADER_PEEK_BYTES = 64 * 1024
DONE_STATES = ("done", "partial", "recovered")


class ExecutionError(RuntimeError):
    pass


@dataclass
class ExecutionReport:
    plan_id: int
    dry_run: bool
    batch_id: int | None = None
    would_move: int = 0
    moved: int = 0
    skipped: int = 0
    failed: int = 0
    by_destination: dict[str, int] = field(default_factory=dict)
    skip_reasons: dict[str, int] = field(default_factory=dict)
    # Preflight problems. A dry run reports them; a real run refuses to start.
    blockers: list[str] = field(default_factory=list)


@dataclass
class RollbackReport:
    batch_id: int
    dry_run: bool
    would_restore: int = 0
    restored: int = 0
    failed: int = 0
    already_rolled_back: bool = False


@dataclass
class RecoverReport:
    batches: int = 0
    confirmed_moved: int = 0
    not_moved: int = 0
    lost: int = 0


# -- helpers -------------------------------------------------------------------------


def _chunks(items: list[PlanItem], size: int) -> Iterable[list[PlanItem]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


def header_message_ids(
    backend: MailboxBackend, folder: str, uids: Iterable[int]
) -> dict[int, str | None]:
    """Read the Message-ID of each UID from the first bytes of the message (read-only)."""
    result: dict[int, str | None] = {}
    parser = BytesHeaderParser(policy=policy.default)
    for fetched in backend.fetch_uids(folder, uids, max_bytes=HEADER_PEEK_BYTES):
        value = parser.parsebytes(fetched.raw).get("Message-ID")
        result[fetched.uid] = str(value).strip() if value is not None else None
    return result


def _locate(
    backend: MailboxBackend, folder: str, message_id: str | None, claimed: set[int]
) -> int | None:
    """Find a not yet claimed UID in folder with this Message-ID."""
    if not message_id:
        return None
    for uid in backend.search_message_id(folder, message_id):
        if uid not in claimed:
            claimed.add(uid)
            return uid
    return None


def running_batches(conn: sqlite3.Connection, acc_id: int) -> list[int]:
    return [
        int(r[0])
        for r in conn.execute(
            "SELECT id FROM batches WHERE account_id = ? AND status = 'running' ORDER BY id",
            (acc_id,),
        )
    ]


def preflight(
    conn: sqlite3.Connection,
    backend: MailboxBackend,
    plan: Plan,
    *,
    skip_receipt_export: bool,
) -> list[str]:
    """Return the reasons why this plan must not run. Empty means it may run."""
    problems: list[str] = []
    if plan.status != "draft":
        problems.append(f"plan {plan.id} is {plan.status}, not draft")
    if not plan_hash_matches(plan):
        problems.append(f"plan {plan.id} was modified after it was created; create a new plan")
    if CAP_MOVE not in backend.capabilities():
        problems.append(
            "the server does not support MOVE (RFC 6851); MailSweeper refuses to "
            "emulate it with copy and delete"
        )
    if running_batches(conn, plan.account_id):
        problems.append("an earlier batch was interrupted; run recover first")
    if not skip_receipt_export:
        pending = len(pending_receipts(conn, plan.account_id))
        if pending:
            problems.append(
                f"{pending} receipt message(s) with PDF attachments have not been exported; "
                "run export-receipts first or skip it explicitly"
            )
    return problems


def _verify(
    conn: sqlite3.Connection, backend: MailboxBackend, plan: Plan
) -> tuple[list[PlanItem], list[tuple[PlanItem, str]]]:
    """Split plan items into (still valid, skipped with reason). Read-only."""
    valid: list[PlanItem] = []
    skipped: list[tuple[PlanItem, str]] = []
    by_folder: dict[str, list[PlanItem]] = defaultdict(list)
    for item in plan.items:
        by_folder[item.folder].append(item)
    for folder, items in by_folder.items():
        try:
            status = backend.folder_status(folder)
        except BackendError:
            skipped.extend((i, "source folder not found") for i in items)
            continue
        present = set(backend.list_uids(folder))
        ids = header_message_ids(backend, folder, [i.uid for i in items if i.uid in present])
        for item in items:
            stored = None
            if item.message_pk is not None:
                stored = conn.execute(
                    "SELECT category FROM classifications WHERE message_pk = ?",
                    (item.message_pk,),
                ).fetchone()
            if status.uidvalidity != item.uidvalidity:
                skipped.append((item, "UIDVALIDITY changed"))
            elif item.uid not in present:
                skipped.append((item, "no longer in the source folder"))
            elif ids.get(item.uid) != item.message_id:
                skipped.append((item, "Message-ID does not match"))
            elif stored is None or stored["category"] != item.category.value:
                skipped.append((item, "classification changed since planning"))
            else:
                valid.append(item)
    return valid, skipped


# -- execute ---------------------------------------------------------------------------


def execute_plan(
    conn: sqlite3.Connection,
    backend: MailboxBackend,
    plan_id: int,
    *,
    dry_run: bool = True,
    confirm: str | None = None,
    skip_receipt_export: bool = False,
    batch_size: int = 500,
) -> ExecutionReport:
    plan = load_plan(conn, plan_id)
    problems = preflight(conn, backend, plan, skip_receipt_export=skip_receipt_export)
    if problems and not dry_run:
        raise ExecutionError("; ".join(problems))
    if not dry_run and confirm != plan.confirmation_code:
        msg = "confirmation code does not match this plan; see plan show"
        raise ExecutionError(msg)

    valid, skipped = _verify(conn, backend, plan)
    report = ExecutionReport(
        plan_id=plan.id, dry_run=dry_run, skipped=len(skipped), blockers=problems
    )
    for _, reason in skipped:
        report.skip_reasons[reason] = report.skip_reasons.get(reason, 0) + 1
    for item in valid:
        dest = plan.destination(item)
        report.by_destination[dest] = report.by_destination.get(dest, 0) + 1
    report.would_move = len(valid)
    if dry_run:
        return report

    now = utc_now_iso()
    with transaction(conn):
        cur = conn.execute(
            "INSERT INTO batches (plan_id, account_id, status, receipt_gate, started_at, skipped) "
            "VALUES (?, ?, 'running', ?, ?, ?)",
            (
                plan.id,
                plan.account_id,
                "skipped" if skip_receipt_export else "passed",
                now,
                len(skipped),
            ),
        )
        batch_id = int(cur.lastrowid or 0)
        conn.executemany(
            "INSERT INTO batch_actions (batch_id, plan_item_id, src_folder, src_uidvalidity, "
            "src_uid, dst_folder, message_id, status, detail, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'skipped', ?, ?)",
            [
                (
                    batch_id,
                    i.id,
                    i.folder,
                    i.uidvalidity,
                    i.uid,
                    plan.destination(i),
                    i.message_id,
                    reason,
                    now,
                )
                for i, reason in skipped
            ],
        )
    report.batch_id = batch_id

    for dest in sorted({plan.destination(i) for i in valid}):
        backend.create_folder(dest)

    groups: dict[tuple[str, str], list[PlanItem]] = defaultdict(list)
    for item in valid:
        groups[(item.folder, plan.destination(item))].append(item)
    for (src, dst), items in sorted(groups.items()):
        dst_uidvalidity = backend.folder_status(dst).uidvalidity
        claimed: set[int] = set()
        for chunk in _chunks(items, batch_size):
            _move_chunk(
                conn,
                backend,
                batch_id,
                src=src,
                dst=dst,
                dst_uidvalidity=dst_uidvalidity,
                chunk=chunk,
                claimed=claimed,
            )
            report.moved += len(chunk)

    with transaction(conn):
        conn.execute(
            "UPDATE batches SET status = 'done', finished_at = ?, moved = ? WHERE id = ?",
            (utc_now_iso(), report.moved, batch_id),
        )
        conn.execute(
            "UPDATE plans SET status = 'executed', executed_at = ? WHERE id = ?",
            (utc_now_iso(), plan.id),
        )
    return report


def _move_chunk(
    conn: sqlite3.Connection,
    backend: MailboxBackend,
    batch_id: int,
    *,
    src: str,
    dst: str,
    dst_uidvalidity: int,
    chunk: list[PlanItem],
    claimed: set[int],
) -> None:
    now = utc_now_iso()
    with transaction(conn):  # journal first, then move
        action_ids = [
            int(
                conn.execute(
                    "INSERT INTO batch_actions (batch_id, plan_item_id, src_folder, "
                    "src_uidvalidity, src_uid, dst_folder, dst_uidvalidity, message_id, "
                    "status, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)",
                    (
                        batch_id,
                        i.id,
                        src,
                        i.uidvalidity,
                        i.uid,
                        dst,
                        dst_uidvalidity,
                        i.message_id,
                        now,
                    ),
                ).lastrowid
                or 0
            )
            for i in chunk
        ]
    try:
        mapping = backend.uid_move(src, [i.uid for i in chunk], dst)
    except BackendError as exc:
        msg = f"move failed ({exc}); the batch is journaled, run recover"
        raise ExecutionError(msg) from exc
    claimed.update(mapping.values())
    updates = []
    for action_id, item in zip(action_ids, chunk, strict=True):
        dst_uid = mapping.get(item.uid)
        if dst_uid is None:
            dst_uid = _locate(backend, dst, item.message_id, claimed)
        updates.append((dst_uid, utc_now_iso(), action_id))
    with transaction(conn):
        conn.executemany(
            "UPDATE batch_actions SET status = 'done', dst_uid = ?, updated_at = ? WHERE id = ?",
            updates,
        )


# -- rollback --------------------------------------------------------------------------


def rollback_batch(
    conn: sqlite3.Connection,
    backend: MailboxBackend,
    batch_id: int,
    *,
    dry_run: bool = True,
) -> RollbackReport:
    """Move the messages of a batch back to their source folders. Idempotent."""
    batch = conn.execute("SELECT status FROM batches WHERE id = ?", (batch_id,)).fetchone()
    if batch is None:
        msg = f"no batch with id {batch_id}"
        raise ExecutionError(msg)
    report = RollbackReport(batch_id=batch_id, dry_run=dry_run)
    if batch["status"] == "running":
        msg = "batch was interrupted; run recover first"
        raise ExecutionError(msg)
    actions = conn.execute(
        "SELECT * FROM batch_actions WHERE batch_id = ? AND status = 'done' ORDER BY id",
        (batch_id,),
    ).fetchall()
    if batch["status"] == "rolled_back" or not actions:
        report.already_rolled_back = batch["status"] == "rolled_back"
        return report
    report.would_restore = len(actions)
    if dry_run:
        return report

    by_route: dict[tuple[str, str], list[sqlite3.Row]] = defaultdict(list)
    for action in actions:
        by_route[(str(action["dst_folder"]), str(action["src_folder"]))].append(action)
    for (dst, src), rows in sorted(by_route.items()):
        found, missing = _find_in_destination(backend, dst, rows)
        now = utc_now_iso()
        if missing:
            with transaction(conn):
                conn.executemany(
                    "UPDATE batch_actions SET status = 'rollback_failed', detail = ?, "
                    "updated_at = ? WHERE id = ?",
                    [(reason, now, int(r["id"])) for r, reason in missing],
                )
            report.failed += len(missing)
        if not found:
            continue
        backend.create_folder(src)
        try:
            backend.uid_move(dst, [uid for _, uid in found], src)
        except BackendError as exc:
            msg = f"rollback move failed ({exc}); run rollback again"
            raise ExecutionError(msg) from exc
        with transaction(conn):
            conn.executemany(
                "UPDATE batch_actions SET status = 'rolled_back', updated_at = ? WHERE id = ?",
                [(now, int(r["id"])) for r, _ in found],
            )
        report.restored += len(found)

    with transaction(conn):
        conn.execute(
            "UPDATE batches SET status = ?, finished_at = ? WHERE id = ?",
            ("partial" if report.failed else "rolled_back", utc_now_iso(), batch_id),
        )
    return report


def _find_in_destination(
    backend: MailboxBackend, dst: str, rows: list[sqlite3.Row]
) -> tuple[list[tuple[sqlite3.Row, int]], list[tuple[sqlite3.Row, str]]]:
    try:
        status = backend.folder_status(dst)
    except BackendError:
        return [], [(r, "destination folder not found") for r in rows]
    present = set(backend.list_uids(dst))
    known = [
        int(r["dst_uid"])
        for r in rows
        if r["dst_uid"] is not None
        and r["dst_uidvalidity"] == status.uidvalidity
        and r["dst_uid"] in present
    ]
    ids = header_message_ids(backend, dst, known)
    claimed: set[int] = set()
    found: list[tuple[sqlite3.Row, int]] = []
    missing: list[tuple[sqlite3.Row, str]] = []
    for row in rows:
        uid = row["dst_uid"]
        if (
            uid is not None
            and row["dst_uidvalidity"] == status.uidvalidity
            and ids.get(int(uid), "") == row["message_id"]
            and uid not in claimed
        ):
            claimed.add(int(uid))
            found.append((row, int(uid)))
            continue
        located = _locate(backend, dst, row["message_id"], claimed)
        if located is None:
            missing.append((row, "message not found in the destination folder"))
        else:
            found.append((row, located))
    return found, missing


# -- recover ---------------------------------------------------------------------------


def recover(conn: sqlite3.Connection, backend: MailboxBackend, account_pk: int) -> RecoverReport:
    """Resolve batches that stopped between journaling and confirming a move."""
    report = RecoverReport()
    for batch_id in running_batches(conn, account_pk):
        report.batches += 1
        pending = conn.execute(
            "SELECT * FROM batch_actions WHERE batch_id = ? AND status = 'pending' ORDER BY id",
            (batch_id,),
        ).fetchall()
        claimed: dict[str, set[int]] = defaultdict(set)
        updates: list[tuple[str, int | None, str, str, int]] = []
        for row in pending:
            status, dst_uid, detail = _resolve_pending(backend, row, claimed)
            if status == "done":
                report.confirmed_moved += 1
            elif dst_uid == 0:
                report.lost += 1
            else:
                report.not_moved += 1
            updates.append((status, dst_uid or None, detail, utc_now_iso(), int(row["id"])))
        with transaction(conn):
            conn.executemany(
                "UPDATE batch_actions SET status = ?, dst_uid = ?, detail = ?, updated_at = ? "
                "WHERE id = ?",
                updates,
            )
            counts = conn.execute(
                "SELECT SUM(status = 'done'), SUM(status = 'failed') FROM batch_actions "
                "WHERE batch_id = ?",
                (batch_id,),
            ).fetchone()
            conn.execute(
                "UPDATE batches SET status = 'recovered', finished_at = ?, moved = ?, failed = ? "
                "WHERE id = ?",
                (utc_now_iso(), int(counts[0] or 0), int(counts[1] or 0), batch_id),
            )
    return report


def _resolve_pending(
    backend: MailboxBackend, row: sqlite3.Row, claimed: dict[str, set[int]]
) -> tuple[str, int | None, str]:
    """Where is the message of a pending action now? dst_uid 0 marks a lost message."""
    src, dst = str(row["src_folder"]), str(row["dst_folder"])
    try:
        if backend.folder_status(src).uidvalidity == row["src_uidvalidity"] and int(
            row["src_uid"]
        ) in set(backend.list_uids(src)):
            return "failed", None, "not moved before the interruption"
    except BackendError:
        pass
    try:
        dst_uid = _locate(backend, dst, row["message_id"], claimed[dst])
    except BackendError:
        dst_uid = None
    if dst_uid is None:
        return "failed", 0, "not found in source or destination"
    return "done", dst_uid, "confirmed by recover"


def list_batches(conn: sqlite3.Connection, account_pk: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT id, plan_id, status, receipt_gate, started_at, finished_at, moved, skipped, "
        "failed FROM batches WHERE account_id = ? ORDER BY id DESC",
        (account_pk,),
    ).fetchall()
