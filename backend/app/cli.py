"""Command-line interface (Typer)."""

from __future__ import annotations

import logging
import secrets
import shutil
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Annotated

import typer
from pydantic import ValidationError

from app import __version__
from app.api.server import ApiDeps, guarded_app
from app.benchmark import run_benchmark
from app.clustering.clusters import list_clusters
from app.clustering.scoreboard import top_senders
from app.config import Settings, load_settings
from app.connectors.base import BackendError, MailboxBackend
from app.connectors.credentials import CredentialError
from app.connectors.mock_generator import DEFAULT_COUNT, DEFAULT_SEED, generate_mailbox
from app.connectors.opener import MailboxOpener
from app.db.connection import MigrationError, connect
from app.executor.executor import (
    ExecutionError,
    execute_plan,
    list_batches,
    recover,
    rollback_batch,
)
from app.executor.planner import (
    Plan,
    PlanError,
    create_plan,
    list_plans,
    load_plan,
    plan_hash_matches,
    summarize_plan,
)
from app.executor.receipts import export_receipts
from app.fsutil import make_private_dir, write_private_file
from app.logging_setup import register_secret, setup_logging
from app.models import Category, ClusterAction
from app.pipeline import CleanupTargetError, classify_all, cleanup_folder, make_provider
from app.rules.ruleset import Ruleset, load_ruleset
from app.rules.runner import AccountNotFoundError, account_id
from app.sync import SyncReport, summarize, sync_mailbox

app = typer.Typer(
    name="mailsweeper",
    help="Local-first, deterministic-first email triage. Read-only unless told otherwise.",
    no_args_is_help=True,
    add_completion=False,
)

MOCK_ACCOUNT = "mock"


class Source(StrEnum):
    mock = "mock"
    imap = "imap"


@dataclass(frozen=True, slots=True)
class State:
    settings: Settings
    source: Source
    mock_dir: Path | None


def _state(ctx: typer.Context) -> State:
    state = ctx.obj
    if not isinstance(state, State):  # pragma: no cover - set by the callback
        raise typer.Exit(code=2)
    return state


def _settings(ctx: typer.Context) -> Settings:
    return _state(ctx).settings


def _opener(ctx: typer.Context) -> MailboxOpener:
    state = _state(ctx)
    return MailboxOpener(state.settings, state.source.value, state.mock_dir)


def _account(ctx: typer.Context) -> str:
    try:
        return _opener(ctx).account
    except BackendError as exc:
        raise _fail(str(exc), code=2) from None


@contextmanager
def _open_backend(ctx: typer.Context) -> Iterator[MailboxBackend]:
    """Open the mailbox of the selected source and close it afterwards."""
    _account(ctx)
    with ExitStack() as stack:
        try:
            backend = stack.enter_context(_opener(ctx).open())
        except (BackendError, CredentialError) as exc:
            raise _fail(str(exc)) from None
        yield backend


def _fail(message: str, code: int = 1) -> typer.Exit:
    typer.echo(f"Error: {message}", err=True)
    return typer.Exit(code=code)


def _default_mock_dir(settings: Settings) -> Path:
    return settings.data_dir / "mock"


@app.callback()
def main_callback(  # noqa: PLR0917 - Typer passes options by keyword
    ctx: typer.Context,
    config: Annotated[
        Path | None, typer.Option("--config", "-c", help="Path to a TOML config file.")
    ] = None,
    data_dir: Annotated[
        Path | None, typer.Option("--data-dir", help="Override the data directory.")
    ] = None,
    source: Annotated[
        Source, typer.Option(help="Mailbox source: the synthetic mock mailbox or IMAP.")
    ] = Source.mock,
    mock_dir: Annotated[
        Path | None,
        typer.Option("--mock-dir", help="Mock mailbox directory (default: <data_dir>/mock)."),
    ] = None,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Debug logging.")] = False,
) -> None:
    setup_logging(logging.DEBUG if verbose else logging.WARNING)
    overrides: dict[str, object] = {}
    if data_dir is not None:
        overrides["data_dir"] = data_dir
    try:
        settings = load_settings(config, **overrides)
    except ValidationError as exc:
        raise _fail(f"invalid configuration:\n{exc}", code=2) from None
    ctx.obj = State(settings=settings, source=source, mock_dir=mock_dir)


@app.command()
def version() -> None:
    """Print the program version."""
    typer.echo(__version__)


@app.command()
def init(ctx: typer.Context) -> None:
    """Create the data directory and the SQLite database (idempotent)."""
    settings = _settings(ctx)
    try:
        conn = connect(settings.db_path)
    except MigrationError as exc:
        raise _fail(str(exc)) from None
    version_row = conn.execute("PRAGMA user_version").fetchone()
    conn.close()
    typer.echo(f"Database ready: {settings.db_path} (schema version {version_row[0]})")


@app.command("generate-mock")
def generate_mock(
    ctx: typer.Context,
    seed: Annotated[int, typer.Option(help="Random seed.")] = DEFAULT_SEED,
    count: Annotated[
        int, typer.Option(min=0, max=100_000, help="Number of inbox messages.")
    ] = DEFAULT_COUNT,
    out: Annotated[
        Path | None, typer.Option(help="Target directory (default: <data_dir>/mock).")
    ] = None,
    force: Annotated[bool, typer.Option(help="Replace an existing mock mailbox.")] = False,
) -> None:
    """Write a deterministic synthetic mailbox for offline use."""
    target = out or _default_mock_dir(_settings(ctx))
    if target.exists() and any(target.iterdir()):
        if not force:
            raise _fail(f"{target} is not empty. Use --force to replace the mock mailbox.")
        if not (target / "mailbox.json").is_file():
            raise _fail(f"{target} does not look like a mock mailbox. Refusing to delete it.")
        shutil.rmtree(target)
    make_private_dir(target)
    generated = generate_mailbox(seed=seed, count=count)
    generated.to_mock_mailbox(target).save()
    sent = len(generated.messages) - len(generated.inbox())
    typer.echo(
        f"Mock mailbox written to {target}: {len(generated.inbox())} inbox messages, "
        f"{sent} sent messages (seed={seed})."
    )


def _sync_with(ctx: typer.Context, backend: MailboxBackend) -> SyncReport:
    settings = _settings(ctx)
    conn = connect(settings.db_path)
    try:
        return sync_mailbox(
            conn,
            backend,
            account=_account(ctx),
            source=_state(ctx).source.value,
            snippet_max_chars=settings.snippet_max_chars,
            max_message_bytes=settings.max_message_bytes,
        )
    except BackendError as exc:
        raise _fail(str(exc)) from None
    finally:
        conn.close()


def _run_sync(ctx: typer.Context) -> SyncReport:
    with _open_backend(ctx) as backend:
        return _sync_with(ctx, backend)


@app.command()
def sync(ctx: typer.Context) -> None:
    """Fetch new messages (read-only) into the local database."""
    _print_sync(_run_sync(ctx))


def _print_sync(report: SyncReport) -> None:
    for folder in report.folders:
        note = " (UIDVALIDITY changed, cache rebuilt)" if folder.uidvalidity_reset else ""
        gone = f", {folder.vanished} gone" if folder.vanished else ""
        typer.echo(f"  {folder.name:<12} {folder.fetched:>6} new{gone}{note}")
    typer.echo(f"Synced {report.fetched} new messages. Sent-folder contacts: {report.contacts}.")


@app.command()
def scan(ctx: typer.Context) -> None:
    """Sync, then print a mailbox overview. Changes nothing in the mailbox."""
    settings = _settings(ctx)
    _print_sync(_run_sync(ctx))
    conn = connect(settings.db_path)
    try:
        summary = summarize(conn, _account(ctx))
    finally:
        conn.close()
    typer.echo("")
    typer.echo(f"Messages stored:        {summary.total}")
    for name, n in summary.per_folder:
        typer.echo(f"  {name:<12} {n:>6}")
    typer.echo(f"With List-Unsubscribe:  {summary.with_list_unsubscribe}")
    typer.echo(f"With PDF attachment:    {summary.with_pdf}")
    typer.echo(f"With parse defects:     {summary.with_parse_defects}")
    typer.echo(f"Sent-folder contacts:   {summary.contacts}")
    typer.echo("Top sender domains:")
    for domain, n in summary.top_domains:
        typer.echo(f"  {n:>6}  {domain}")
    typer.echo("No messages were changed. Next: 'mailsweeper classify'.")


def _ruleset(settings: Settings) -> Ruleset:
    try:
        return load_ruleset(
            settings.rules.ruleset_file,
            extra_protected_domains=settings.rules.protected_domains,
            extra_freemail_domains=settings.rules.freemail_domains,
        )
    except (OSError, ValueError) as exc:
        raise _fail(f"cannot load ruleset: {exc}") from None


def _parse_now(value: str | None) -> datetime:
    if value is None:
        return datetime.now(UTC)
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise _fail(f"--now must be an ISO 8601 timestamp, got {value!r}") from None
    if parsed.tzinfo is None:
        raise _fail("--now must include a time zone, e.g. 2026-06-01T12:00:00+00:00")
    return parsed


@app.command()
def classify(
    ctx: typer.Context,
    now: Annotated[
        str | None,
        typer.Option(help="Reference time (ISO 8601 with zone). Default: current time."),
    ] = None,
    no_llm: Annotated[
        bool, typer.Option("--no-llm", help="Skip stage 2; ambiguous senders stay unresolved.")
    ] = False,
) -> None:
    """Run the rules (stage 1), the local model for ambiguous senders (stage 2), and
    rebuild the review clusters."""
    settings = _settings(ctx)
    ruleset = _ruleset(settings)
    reference = _parse_now(now)
    account = _account(ctx)
    conn = connect(settings.db_path)
    try:
        outcome = classify_all(
            conn,
            settings,
            account,
            ruleset,
            now=reference,
            provider=None if no_llm else make_provider(settings),
        )
    except AccountNotFoundError as exc:
        raise _fail(str(exc)) from None
    finally:
        conn.close()
    report, stage2 = outcome.report, outcome.stage2
    stages = "stage 1 only" if stage2 is None else f"stage 2 via {settings.llm.provider}"
    typer.echo(f"Classified {report.total} messages (ruleset {ruleset.version}, {stages}).")
    if stage2 is not None:
        typer.echo(
            f"Stage 2 asked about {stage2.asked} ambiguous messages ({stage2.errors} errors)."
        )
    for category in Category:
        n = outcome.counts.get(category, 0)
        share = n / report.total if report.total else 0.0
        typer.echo(f"  {category.value:<20} {n:>6}  {share:6.1%}")
    typer.echo(
        f"Resolved by rules: {report.resolved} ({report.resolved_share:.1%}). "
        f"Clusters: {outcome.clusters}. No messages were changed."
    )


@app.command()
def clusters(
    ctx: typer.Context,
    action: Annotated[
        ClusterAction | None, typer.Option(help="Only show clusters with this proposal.")
    ] = ClusterAction.TRASH_BATCH,
    show_all: Annotated[bool, typer.Option("--all", help="Show every cluster.")] = False,
    limit: Annotated[int, typer.Option(min=1, max=10_000)] = 30,
) -> None:
    """List review clusters, largest first. Default: cleanup proposals only."""
    settings = _settings(ctx)
    conn = connect(settings.db_path)
    try:
        items = list_clusters(conn, _account(ctx), action=None if show_all else action)
    except AccountNotFoundError as exc:
        raise _fail(str(exc)) from None
    finally:
        conn.close()
    if not items:
        typer.echo("No clusters. Run 'mailsweeper classify' first.")
        return
    for item in items[:limit]:
        typer.echo(
            f"[{item.id:>4}] {item.action.value:<14} {item.message_count:>5}  "
            f"{item.category.value:<18} {item.sender}"
        )
        for subject in item.sample_subjects:
            typer.echo(f"         - {subject[:90]}")
    if len(items) > limit:
        typer.echo(f"... {len(items) - limit} more (use --limit).")


@app.command()
def scoreboard(
    ctx: typer.Context, limit: Annotated[int, typer.Option(min=1, max=500)] = 20
) -> None:
    """Show the senders with the largest share of the mailbox."""
    settings = _settings(ctx)
    conn = connect(settings.db_path)
    try:
        scores = top_senders(conn, _account(ctx), limit=limit)
    except AccountNotFoundError as exc:
        raise _fail(str(exc)) from None
    finally:
        conn.close()
    for s in scores:
        category = s.main_category.value if s.main_category else "UNCLASSIFIED"
        flag = " [protected]" if s.protected else ""
        typer.echo(
            f"{s.rank:>3}. {s.message_count:>5} ({s.share:5.1%})  {s.sender}  {category}{flag}"
        )
        if s.unsubscribe:
            typer.echo(f"       unsubscribe: {s.unsubscribe}")


@app.command()
def benchmark(
    ctx: typer.Context,
    seed: Annotated[int, typer.Option(help="Random seed.")] = DEFAULT_SEED,
    count: Annotated[int, typer.Option(min=1, max=100_000)] = DEFAULT_COUNT,
    no_llm: Annotated[bool, typer.Option("--no-llm", help="Stage 1 only.")] = False,
) -> None:
    """Score the pipeline on the synthetic mailbox. Exits with 1 if a gate fails.

    Stage 2 always uses the offline mock provider here, so results are reproducible."""
    settings = _settings(ctx)
    result = run_benchmark(
        seed,
        count,
        ruleset=_ruleset(settings),
        otp_max_age_hours=settings.otp_max_age_hours,
        use_llm=not no_llm,
        min_confidence=settings.llm.min_confidence,
    )
    stage2 = "stage 1 only" if no_llm else f"stage 2 mock provider, {result.llm_calls} calls"
    typer.echo(f"Synthetic benchmark: seed={seed}, {result.total} inbox messages ({stage2})")
    typer.echo(f"  {'truth':<20} {'n':>5} {'correct':>8}  predicted as")
    for truth in sorted(result.truth_counts, key=lambda c: -result.truth_counts[c]):
        spread = ", ".join(
            f"{p.value} {n}" for (t, p), n in sorted(result.confusion.items()) if t is truth
        )
        typer.echo(
            f"  {truth.value:<20} {result.truth_counts[truth]:>5} "
            f"{result.correct(truth):>8}  {spread}"
        )
    typer.echo("Gates:")
    for gate in result.gates:
        op = ">=" if gate.higher_is_better else "<="
        status = "pass" if gate.passed else "FAIL"
        typer.echo(f"  {status}  {gate.name:<26} {gate.value:.4g} ({op} {gate.threshold:g})")
    for leak in result.leaks[:20]:
        typer.echo(f"  leak: {leak}")
    if not result.passed:
        raise typer.Exit(code=1)


plan_app = typer.Typer(help="Create and inspect dry-run cleanup plans.", no_args_is_help=True)
app.add_typer(plan_app, name="plan")


def _cleanup_folder(ctx: typer.Context) -> str:
    settings = _settings(ctx)
    folders = []
    if settings.cleanup.target == "trash":
        with _open_backend(ctx) as backend:
            try:
                folders = backend.list_folders()
            except BackendError as exc:
                raise _fail(str(exc)) from None
    try:
        return cleanup_folder(settings, folders)
    except CleanupTargetError as exc:
        raise _fail(str(exc)) from None


@plan_app.command("create")
def plan_create(
    ctx: typer.Context,
    cluster: Annotated[
        list[int] | None, typer.Option("--cluster", help="Cluster id (repeatable).")
    ] = None,
    all_cleanup: Annotated[
        bool, typer.Option("--all-cleanup", help="Every TRASH_BATCH cluster.")
    ] = False,
    include_archive: Annotated[
        bool,
        typer.Option(
            "--include-archive",
            help="With --all-cleanup, also move receipts to the receipts folder.",
        ),
    ] = False,
) -> None:
    """Create a dry-run plan from reviewed clusters. Changes nothing in the mailbox."""
    settings = _settings(ctx)
    account = _account(ctx)
    conn = connect(settings.db_path)
    try:
        ids = list(cluster or [])
        if all_cleanup:
            actions = [ClusterAction.TRASH_BATCH]
            if include_archive:
                actions.append(ClusterAction.SAFE_ARCHIVE)
            for action in actions:
                ids.extend(c.id for c in list_clusters(conn, account, action=action))
        report = create_plan(
            conn,
            account,
            sorted(set(ids)),
            cleanup_folder=_cleanup_folder(ctx),
            receipts_folder=settings.cleanup.receipts_folder,
        )
        plan = load_plan(conn, report.plan_id)
    except (AccountNotFoundError, PlanError) as exc:
        raise _fail(str(exc)) from None
    finally:
        conn.close()
    typer.echo(f"Plan {plan.id} created with {report.items} messages.")
    if report.skipped_no_message_id:
        typer.echo(f"  left out (no Message-ID): {report.skipped_no_message_id}")
    if report.skipped_in_destination:
        typer.echo(f"  left out (already in destination): {report.skipped_in_destination}")
    _print_plan(plan)


def _print_plan(plan: Plan) -> None:
    for action, destination, key, n in summarize_plan(plan):
        typer.echo(f"  {n:>6}  {action:<8} -> {destination:<24} {key}")
    typer.echo(f"Status: {plan.status}. Nothing has been moved.")
    if plan.status == "draft":
        typer.echo(
            f"Review with 'mailsweeper execute {plan.id}' (dry run), then run "
            f"'mailsweeper execute {plan.id} --execute --confirm {plan.confirmation_code}'."
        )


@plan_app.command("show")
def plan_show(ctx: typer.Context, plan_id: int) -> None:
    """Show a plan and its confirmation code."""
    conn = connect(_settings(ctx).db_path)
    try:
        plan = load_plan(conn, plan_id)
    except PlanError as exc:
        raise _fail(str(exc)) from None
    finally:
        conn.close()
    integrity = "ok" if plan_hash_matches(plan) else "MODIFIED - will not execute"
    typer.echo(f"Plan {plan.id}: {len(plan.items)} messages, integrity {integrity}")
    _print_plan(plan)


@plan_app.command("list")
def plan_list(ctx: typer.Context) -> None:
    """List plans of the account."""
    conn = connect(_settings(ctx).db_path)
    try:
        rows = list_plans(conn, _account(ctx))
    except AccountNotFoundError as exc:
        raise _fail(str(exc)) from None
    finally:
        conn.close()
    if not rows:
        typer.echo("No plans.")
    for row in rows:
        typer.echo(
            f"[{row['id']:>4}] {row['status']:<9} {row['item_count']:>6} messages  "
            f"created {row['created_at']}"
        )


@app.command("export-receipts")
def export_receipts_cmd(ctx: typer.Context) -> None:
    """Save PDF attachments of receipts to the local exports directory (read-only)."""
    settings = _settings(ctx)
    conn = connect(settings.db_path)
    try:
        with _open_backend(ctx) as backend:
            report = export_receipts(
                conn,
                backend,
                _account(ctx),
                settings.receipts_dir,
                max_pdf_bytes=settings.cleanup.max_pdf_bytes,
                max_message_bytes=settings.max_message_bytes,
            )
    except AccountNotFoundError as exc:
        raise _fail(str(exc)) from None
    finally:
        conn.close()
    typer.echo(
        f"Receipts checked: {report.messages}. PDFs written: {report.exported}, "
        f"already present: {report.already_exported}, without a valid PDF: "
        f"{report.no_valid_pdf}. Directory: {settings.receipts_dir}"
    )
    for problem in report.problems[:50]:
        typer.echo(f"  problem: {problem}")


@app.command()
def execute(
    ctx: typer.Context,
    plan_id: int,
    do_it: Annotated[
        bool, typer.Option("--execute", help="Really move messages. Default is a dry run.")
    ] = False,
    confirm: Annotated[
        str | None, typer.Option(help="Confirmation code shown by 'plan show'.")
    ] = None,
    skip_receipt_export: Annotated[
        bool,
        typer.Option(
            "--skip-receipt-export",
            help="Run although receipt PDFs have not been exported. Recorded in the journal.",
        ),
    ] = False,
) -> None:
    """Move the messages of a plan (UID MOVE, journaled). Dry run unless --execute."""
    settings = _settings(ctx)
    conn = connect(settings.db_path)
    try:
        with _open_backend(ctx) as backend:
            report = execute_plan(
                conn,
                backend,
                plan_id,
                dry_run=not do_it,
                confirm=confirm,
                skip_receipt_export=skip_receipt_export,
                batch_size=settings.cleanup.max_batch_size,
            )
            if do_it:
                _sync_with(ctx, backend)
    except (ExecutionError, PlanError, BackendError) as exc:
        raise _fail(str(exc)) from None
    finally:
        conn.close()
    for destination, n in sorted(report.by_destination.items()):
        verb = "would move" if report.dry_run else "moved"
        typer.echo(f"  {verb} {n:>6} -> {destination}")
    for reason, n in sorted(report.skip_reasons.items()):
        typer.echo(f"  skipped {n:>6}: {reason}")
    if report.dry_run:
        typer.echo(f"Dry run: {report.would_move} messages would move. Nothing was changed.")
        for blocker in report.blockers:
            typer.echo(f"  blocks execution: {blocker}")
    else:
        typer.echo(
            f"Batch {report.batch_id}: moved {report.moved}, skipped {report.skipped}. "
            f"Undo with 'mailsweeper rollback {report.batch_id} --execute'."
        )


@app.command()
def rollback(
    ctx: typer.Context,
    batch_id: int,
    do_it: Annotated[
        bool, typer.Option("--execute", help="Really move messages back. Default is a dry run.")
    ] = False,
) -> None:
    """Move the messages of a batch back to where they came from."""
    settings = _settings(ctx)
    conn = connect(settings.db_path)
    try:
        with _open_backend(ctx) as backend:
            report = rollback_batch(conn, backend, batch_id, dry_run=not do_it)
            if do_it:
                _sync_with(ctx, backend)
    except (ExecutionError, BackendError) as exc:
        raise _fail(str(exc)) from None
    finally:
        conn.close()
    if report.already_rolled_back:
        typer.echo(f"Batch {batch_id} is already rolled back. Nothing to do.")
    elif report.dry_run:
        typer.echo(
            f"Dry run: {report.would_restore} messages would move back. Nothing was changed."
        )
    else:
        typer.echo(f"Batch {batch_id}: restored {report.restored}, failed {report.failed}.")


@app.command()
def batches(ctx: typer.Context) -> None:
    """List executed batches (the rollback journal)."""
    conn = connect(_settings(ctx).db_path)
    try:
        rows = list_batches(conn, account_id(conn, _account(ctx)))
    except AccountNotFoundError as exc:
        raise _fail(str(exc)) from None
    finally:
        conn.close()
    if not rows:
        typer.echo("No batches.")
    for row in rows:
        typer.echo(
            f"[{row['id']:>4}] plan {row['plan_id']:<4} {row['status']:<11} moved {row['moved']:>6}"
            f"  skipped {row['skipped']:>5}  failed {row['failed']:>4}  receipts "
            f"{row['receipt_gate']}  {row['started_at']}"
        )


@app.command("recover")
def recover_cmd(ctx: typer.Context) -> None:
    """Resolve batches that were interrupted, by checking where each message is now."""
    settings = _settings(ctx)
    conn = connect(settings.db_path)
    try:
        with _open_backend(ctx) as backend:
            report = recover(conn, backend, account_id(conn, _account(ctx)))
            if report.batches:
                _sync_with(ctx, backend)
    except (AccountNotFoundError, BackendError) as exc:
        raise _fail(str(exc)) from None
    finally:
        conn.close()
    typer.echo(
        f"Interrupted batches: {report.batches}. Confirmed moved: {report.confirmed_moved}, "
        f"not moved: {report.not_moved}, not found: {report.lost}."
    )


DEFAULT_UI_DIR = Path(__file__).resolve().parents[2] / "frontend" / "dist"


@app.command()
def serve(
    ctx: typer.Context,
    port: Annotated[
        int | None, typer.Option(min=1024, max=65535, help="Port (default: api.port).")
    ] = None,
    ui_dir: Annotated[
        Path | None, typer.Option(help="Built UI directory (default: frontend/dist).")
    ] = None,
    token_file: Annotated[
        Path | None,
        typer.Option(help="Also write the session token to this new file (mode 0600)."),
    ] = None,
) -> None:
    """Start the local review UI and API on loopback. Stop with Ctrl+C."""
    import uvicorn  # noqa: PLC0415 - only needed for this command

    state = _state(ctx)
    settings = state.settings
    if port is not None:
        settings = settings.model_copy(
            update={"api": settings.api.model_copy(update={"port": port})}
        )
    opener = MailboxOpener(settings, state.source.value, state.mock_dir)
    try:
        account = opener.account
        opener.resolve_credentials()
    except (BackendError, CredentialError) as exc:
        raise _fail(str(exc), code=2) from None
    token = secrets.token_urlsafe(32)
    register_secret(token)
    if token_file is not None:
        try:
            write_private_file(token_file, token.encode())
        except OSError as exc:
            raise _fail(f"cannot write token file: {exc}") from None
    deps = ApiDeps(
        settings=settings,
        account=account,
        source=state.source.value,
        open_mailbox=opener.open,
        ruleset=_ruleset(settings),
        provider_factory=lambda: make_provider(settings),
    )
    folder = ui_dir or DEFAULT_UI_DIR
    if not (folder / "index.html").is_file():
        typer.echo(f"Note: no built UI in {folder}; only the API is served.", err=True)
    host = settings.api.host
    shown = f"[{host}]" if ":" in host else host
    typer.echo(f"MailSweeper UI: http://{shown}:{settings.api.port}/#token={token}")
    typer.echo("The token is valid until the server stops. Do not share the link.")
    uvicorn.run(
        guarded_app(deps, token=token, ui_dir=folder),
        host=host,
        port=settings.api.port,
        access_log=False,
        log_level="warning",
        server_header=False,
        proxy_headers=False,
    )


def main() -> None:
    app()


if __name__ == "__main__":  # pragma: no cover
    main()
