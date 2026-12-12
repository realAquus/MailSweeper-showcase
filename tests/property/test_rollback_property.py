"""P-4: for any mailbox, cluster selection and server behaviour, execute then rollback
restores every message identity to its original folder, and nothing is lost."""

from __future__ import annotations

from collections import Counter
from email import policy
from email.parser import BytesHeaderParser
from pathlib import Path

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from app.connectors.mock_backend import MockMailbox
from app.connectors.mock_generator import generate_mailbox
from app.db.connection import connect
from app.executor.executor import execute_plan, rollback_batch
from app.executor.planner import create_plan, load_plan
from app.models import ClusterAction
from tests.executor.conftest import RECEIPTS, STAGING, classify, cluster_ids, resync


def snapshot(box: MockMailbox) -> dict[str, Counter[str]]:
    parser = BytesHeaderParser(policy=policy.default)
    return {
        f.name: Counter(
            str(parser.parsebytes(box.raw_message(f.name, uid)).get("Message-ID"))
            for uid in box.uids(f.name)
        )
        for f in box.list_folders()
        if box.uids(f.name)
    }


@settings(max_examples=15, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    seed=st.integers(min_value=0, max_value=10_000),
    selection=st.data(),
    batch_size=st.integers(min_value=1, max_value=50),
    copyuid=st.booleans(),
    include_archive=st.booleans(),
)
def test_execute_then_rollback_restores_the_mailbox(
    seed: int, selection: st.DataObject, batch_size: int, copyuid: bool, include_archive: bool
) -> None:
    box = generate_mailbox(seed=seed, count=40).to_mock_mailbox()
    box.report_copyuid = copyuid
    db = connect(Path(":memory:"))
    try:
        resync(db, box)
        classify(db)
        actions = [ClusterAction.TRASH_BATCH]
        if include_archive:
            actions.append(ClusterAction.SAFE_ARCHIVE)
        available = cluster_ids(db, *actions)
        if not available:
            return
        chosen = selection.draw(
            st.lists(st.sampled_from(available), min_size=1, unique=True), label="clusters"
        )
        plan_id = create_plan(
            db, "mock", chosen, cleanup_folder=STAGING, receipts_folder=RECEIPTS
        ).plan_id
        plan = load_plan(db, plan_id)
        before = snapshot(box)

        report = execute_plan(
            db,
            box,
            plan_id,
            dry_run=False,
            confirm=plan.confirmation_code,
            skip_receipt_export=True,
            batch_size=batch_size,
        )
        assert report.moved == len(plan.items)
        moved = snapshot(box)
        assert sum(moved.values(), Counter()) == sum(before.values(), Counter())

        rollback_batch(db, box, report.batch_id, dry_run=False)
        after = snapshot(box)
        assert {k: v for k, v in after.items() if k not in {STAGING, RECEIPTS}} == before
        assert not after.get(STAGING)
        assert not after.get(RECEIPTS)
    finally:
        db.close()
