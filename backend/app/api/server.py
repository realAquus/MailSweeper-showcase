"""FastAPI app for the local review UI.

All work is done by the same functions the CLI uses. Mailbox and database writes
run one at a time behind a lock. Every route is synchronous, so FastAPI runs it in
a worker thread with its own SQLite connection.
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from app import __version__
from app.api.security import LocalGuard, allowed_hosts
from app.classifier.provider import LlmProvider
from app.clustering.clusters import list_clusters
from app.clustering.scoreboard import top_senders
from app.config import Settings
from app.connectors.base import BackendError, MailboxBackend
from app.connectors.credentials import CredentialError
from app.db.connection import connect
from app.executor.executor import (
    ExecutionError,
    execute_plan,
    list_batches,
    recover,
    rollback_batch,
    running_batches,
)
from app.executor.planner import (
    PlanError,
    create_plan,
    list_plans,
    load_plan,
    plan_hash_matches,
    summarize_plan,
)
from app.executor.receipts import export_receipts, pending_receipts
from app.models import Category, ClusterAction
from app.pipeline import CleanupTargetError, category_counts, classify_all, cleanup_folder
from app.rules.ruleset import Ruleset
from app.rules.runner import AccountNotFoundError, account_id
from app.sync import sync_mailbox

MailboxFactory = Callable[[], AbstractContextManager[MailboxBackend]]


@dataclass(frozen=True)
class ApiDeps:
    settings: Settings
    account: str
    source: str
    open_mailbox: MailboxFactory
    ruleset: Ruleset
    provider_factory: Callable[[], LlmProvider]
    now: Callable[[], datetime] = lambda: datetime.now(UTC)
    lock: threading.Lock = field(default_factory=threading.Lock)


# -- request and response models ---------------------------------------------------------


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RefreshRequest(Strict):
    use_llm: bool = True


class PlanRequest(Strict):
    cluster_ids: list[int] = Field(min_length=1, max_length=10_000)


class ExecuteRequest(Strict):
    dry_run: bool = True
    confirm: str | None = Field(default=None, max_length=64)
    skip_receipt_export: bool = False


class RollbackRequest(Strict):
    dry_run: bool = True


class Status(BaseModel):
    version: str
    account: str
    source: str
    llm_provider: str
    synced: bool
    messages: int
    counts: dict[str, int]
    pending_receipts: int
    interrupted_batches: int
    cleanup_target: str


class ClusterOut(BaseModel):
    id: int
    category: Category
    action: ClusterAction
    sender: str
    message_count: int
    total_bytes: int
    oldest_date: str | None
    newest_date: str | None
    list_unsubscribe: str | None
    sample_subjects: list[str]


class SenderOut(BaseModel):
    rank: int
    sender: str
    message_count: int
    share: float
    main_category: Category | None
    protected: bool
    unsubscribe: str | None


class PlanRow(BaseModel):
    action: str
    destination: str
    cluster_key: str
    count: int


class PlanOut(BaseModel):
    id: int
    status: str
    created_at: str
    executed_at: str | None
    item_count: int
    confirmation_code: str
    integrity_ok: bool
    cleanup_folder: str
    receipts_folder: str
    rows: list[PlanRow]


# -- helpers -------------------------------------------------------------------------------


def _error(status: int, exc: Exception) -> HTTPException:
    return HTTPException(status_code=status, detail=str(exc))


def _plan_out(conn: sqlite3.Connection, plan_id: int) -> PlanOut:
    plan = load_plan(conn, plan_id)
    return PlanOut(
        id=plan.id,
        status=plan.status,
        created_at=plan.created_at,
        executed_at=plan.executed_at,
        item_count=plan.item_count,
        confirmation_code=plan.confirmation_code,
        integrity_ok=plan_hash_matches(plan),
        cleanup_folder=plan.cleanup_folder,
        receipts_folder=plan.receipts_folder,
        rows=[
            PlanRow(action=a, destination=d, cluster_key=k, count=n)
            for a, d, k, n in summarize_plan(plan)
        ],
    )


def get_deps(request: Request) -> ApiDeps:
    deps: ApiDeps = request.app.state.deps
    return deps


Deps = Annotated[ApiDeps, Depends(get_deps)]


def get_db(deps: Deps) -> Iterator[sqlite3.Connection]:
    conn = connect(deps.settings.db_path)
    try:
        yield conn
    finally:
        conn.close()


Db = Annotated[sqlite3.Connection, Depends(get_db)]
router = APIRouter(prefix="/api")


@contextmanager
def _mailbox(deps: ApiDeps) -> Iterator[MailboxBackend]:
    try:
        with deps.open_mailbox() as backend:
            yield backend
    except (BackendError, CredentialError) as exc:
        raise _error(502, exc) from None


def _resync(conn: sqlite3.Connection, backend: MailboxBackend, deps: ApiDeps) -> None:
    sync_mailbox(
        conn,
        backend,
        account=deps.account,
        source=deps.source,
        snippet_max_chars=deps.settings.snippet_max_chars,
        max_message_bytes=deps.settings.max_message_bytes,
    )


# -- read-only routes ---------------------------------------------------------


@router.get("/status")
def status(deps: Deps, conn: Db) -> Status:
    row = conn.execute("SELECT id FROM accounts WHERE name = ?", (deps.account,)).fetchone()
    counts: dict[str, int] = {}
    messages = pending = interrupted = 0
    if row is not None:
        acc_id = int(row[0])
        counts = {c.value: n for c, n in category_counts(conn, deps.account).items()}
        messages = int(
            conn.execute(
                "SELECT COUNT(*) FROM messages m JOIN folders f ON f.id = m.folder_id "
                "WHERE f.account_id = ?",
                (acc_id,),
            ).fetchone()[0]
        )
        pending = len(pending_receipts(conn, acc_id))
        interrupted = len(running_batches(conn, acc_id))
    return Status(
        version=__version__,
        account=deps.account,
        source=deps.source,
        llm_provider=deps.settings.llm.provider,
        synced=row is not None,
        messages=messages,
        counts=counts,
        pending_receipts=pending,
        interrupted_batches=interrupted,
        cleanup_target=deps.settings.cleanup.target,
    )


@router.get("/clusters")
def clusters(deps: Deps, conn: Db, action: ClusterAction | None = None) -> list[ClusterOut]:
    return [
        ClusterOut(
            id=c.id,
            category=c.category,
            action=c.action,
            sender=c.sender,
            message_count=c.message_count,
            total_bytes=c.total_bytes,
            oldest_date=c.oldest_date,
            newest_date=c.newest_date,
            list_unsubscribe=c.list_unsubscribe,
            sample_subjects=list(c.sample_subjects),
        )
        for c in list_clusters(conn, deps.account, action=action)
    ]


@router.get("/senders")
def senders(deps: Deps, conn: Db, limit: int = 20) -> list[SenderOut]:
    return [
        SenderOut(
            rank=s.rank,
            sender=s.sender,
            message_count=s.message_count,
            share=s.share,
            main_category=s.main_category,
            protected=s.protected,
            unsubscribe=s.unsubscribe,
        )
        for s in top_senders(conn, deps.account, limit=max(1, min(limit, 500)))
    ]


@router.get("/plans")
def plans(deps: Deps, conn: Db) -> list[PlanOut]:
    return [_plan_out(conn, int(r["id"])) for r in list_plans(conn, deps.account)]


@router.get("/plans/{plan_id}")
def plan(deps: Deps, conn: Db, plan_id: int) -> PlanOut:
    try:
        return _plan_out(conn, plan_id)
    except PlanError as exc:
        raise _error(404, exc) from None


@router.get("/receipts")
def receipts(deps: Deps, conn: Db) -> dict[str, Any]:
    acc_id = account_id(conn, deps.account)
    exported = conn.execute(
        "SELECT r.path, r.size_bytes, r.exported_at, m.from_domain, m.subject "
        "FROM receipt_exports r LEFT JOIN messages m ON m.id = r.message_pk "
        "ORDER BY r.exported_at DESC, r.id DESC"
    ).fetchall()
    rejected = conn.execute(
        "SELECT detail, checked_at FROM receipt_checks WHERE outcome = 'no_valid_pdf' "
        "ORDER BY checked_at DESC"
    ).fetchall()
    return {
        "directory": str(deps.settings.receipts_dir),
        "pending": len(pending_receipts(conn, acc_id)),
        "exported": [
            {
                "file": Path(r["path"]).name,
                "size_bytes": r["size_bytes"],
                "exported_at": r["exported_at"],
                "sender_domain": r["from_domain"],
                "subject": r["subject"],
            }
            for r in exported
        ],
        "rejected": [{"detail": r["detail"], "checked_at": r["checked_at"]} for r in rejected],
    }


@router.get("/batches")
def batches(deps: Deps, conn: Db) -> list[dict[str, Any]]:
    return [dict(r) for r in list_batches(conn, account_id(conn, deps.account))]


# -- routes that touch the mailbox -------------------------------------------------


@router.post("/refresh")
def refresh(deps: Deps, conn: Db, body: RefreshRequest) -> dict[str, Any]:
    """Sync (read-only), classify and rebuild clusters."""
    with deps.lock, _mailbox(deps) as backend:
        report = sync_mailbox(
            conn,
            backend,
            account=deps.account,
            source=deps.source,
            snippet_max_chars=deps.settings.snippet_max_chars,
            max_message_bytes=deps.settings.max_message_bytes,
        )
        outcome = classify_all(
            conn,
            deps.settings,
            deps.account,
            deps.ruleset,
            now=deps.now(),
            provider=deps.provider_factory() if body.use_llm else None,
        )
    return {
        "fetched": report.fetched,
        "classified": outcome.report.total,
        "llm_calls": outcome.stage2.asked if outcome.stage2 else 0,
        "clusters": outcome.clusters,
    }


@router.post("/plans")
def new_plan(deps: Deps, conn: Db, body: PlanRequest) -> PlanOut:
    with deps.lock:
        folders = []
        if deps.settings.cleanup.target == "trash":
            with _mailbox(deps) as backend:
                folders = backend.list_folders()
        try:
            report = create_plan(
                conn,
                deps.account,
                sorted(set(body.cluster_ids)),
                cleanup_folder=cleanup_folder(deps.settings, folders),
                receipts_folder=deps.settings.cleanup.receipts_folder,
            )
        except (PlanError, CleanupTargetError) as exc:
            raise _error(400, exc) from None
    return _plan_out(conn, report.plan_id)


@router.post("/plans/{plan_id}/execute")
def execute(deps: Deps, conn: Db, plan_id: int, body: ExecuteRequest) -> dict[str, Any]:
    with deps.lock, _mailbox(deps) as backend:
        try:
            report = execute_plan(
                conn,
                backend,
                plan_id,
                dry_run=body.dry_run,
                confirm=body.confirm,
                skip_receipt_export=body.skip_receipt_export,
                batch_size=deps.settings.cleanup.max_batch_size,
            )
        except PlanError as exc:
            raise _error(404, exc) from None
        except ExecutionError as exc:
            raise _error(409, exc) from None
        if not body.dry_run:
            _resync(conn, backend, deps)
    return {
        "dry_run": report.dry_run,
        "batch_id": report.batch_id,
        "would_move": report.would_move,
        "moved": report.moved,
        "skipped": report.skipped,
        "by_destination": report.by_destination,
        "skip_reasons": report.skip_reasons,
        "blockers": report.blockers,
    }


@router.post("/receipts/export")
def export(deps: Deps, conn: Db) -> dict[str, Any]:
    with deps.lock, _mailbox(deps) as backend:
        report = export_receipts(
            conn,
            backend,
            deps.account,
            deps.settings.receipts_dir,
            max_pdf_bytes=deps.settings.cleanup.max_pdf_bytes,
            max_message_bytes=deps.settings.max_message_bytes,
        )
    return {
        "messages": report.messages,
        "exported": report.exported,
        "already_exported": report.already_exported,
        "no_valid_pdf": report.no_valid_pdf,
        "problems": report.problems[:200],
    }


@router.post("/batches/{batch_id}/rollback")
def rollback(deps: Deps, conn: Db, batch_id: int, body: RollbackRequest) -> dict[str, Any]:
    with deps.lock, _mailbox(deps) as backend:
        try:
            report = rollback_batch(conn, backend, batch_id, dry_run=body.dry_run)
        except ExecutionError as exc:
            raise _error(409, exc) from None
        if not body.dry_run:
            _resync(conn, backend, deps)
    return {
        "dry_run": report.dry_run,
        "would_restore": report.would_restore,
        "restored": report.restored,
        "failed": report.failed,
        "already_rolled_back": report.already_rolled_back,
    }


@router.post("/recover")
def recover_route(deps: Deps, conn: Db) -> dict[str, int]:
    with deps.lock, _mailbox(deps) as backend:
        report = recover(conn, backend, account_id(conn, deps.account))
        if report.batches:
            _resync(conn, backend, deps)
    return {
        "batches": report.batches,
        "confirmed_moved": report.confirmed_moved,
        "not_moved": report.not_moved,
        "lost": report.lost,
    }


def _no_account(request: Request, exc: Exception) -> JSONResponse:
    return JSONResponse({"detail": str(exc)}, status_code=409)


def create_app(deps: ApiDeps, *, ui_dir: Path | None = None) -> FastAPI:
    """Build the unguarded app. Serve it only through guarded_app()."""
    app = FastAPI(
        title="MailSweeper",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.deps = deps
    app.add_exception_handler(AccountNotFoundError, _no_account)
    app.include_router(router)
    if ui_dir is not None and (ui_dir / "index.html").is_file():
        app.mount("/", StaticFiles(directory=ui_dir, html=True), name="ui")
    return app


def guarded_app(deps: ApiDeps, *, token: str, ui_dir: Path | None = None) -> LocalGuard:
    """The ASGI app to serve: host, origin and session token checks around the API.

    `token` is the per-session secret the UI must send as a bearer token."""
    api = deps.settings.api
    return LocalGuard(
        create_app(deps, ui_dir=ui_dir), token=token, hosts=allowed_hosts(api.host, api.port)
    )
