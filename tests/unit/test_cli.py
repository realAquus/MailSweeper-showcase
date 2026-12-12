"""CLI commands end to end on the mock mailbox."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from app.cli import app

runner = CliRunner()


@pytest.fixture
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("MAILSWEEPER_CONFIG", raising=False)
    return tmp_path / "data"


def invoke(data_dir: Path, *args: str) -> tuple[int, str]:
    result = runner.invoke(app, ["--data-dir", str(data_dir), *args])
    return result.exit_code, result.output


def test_version(data_dir: Path) -> None:
    code, out = invoke(data_dir, "version")
    assert code == 0
    assert out.strip() == "0.1.0"


def test_init_creates_private_database(data_dir: Path) -> None:
    code, out = invoke(data_dir, "init")
    assert code == 0, out
    assert "schema version 3" in out
    db = data_dir / "mailsweeper.db"
    assert db.stat().st_mode & 0o077 == 0
    assert data_dir.stat().st_mode & 0o077 == 0


def test_generate_sync_scan_flow(data_dir: Path) -> None:
    code, out = invoke(data_dir, "generate-mock", "--seed", "42", "--count", "120")
    assert code == 0, out
    assert "120 inbox messages" in out

    code, out = invoke(data_dir, "scan")
    assert code == 0, out
    assert "INBOX" in out
    assert "Top sender domains" in out
    assert "No messages were changed" in out

    code, out = invoke(data_dir, "sync")
    assert code == 0, out
    assert "Synced 0 new messages" in out


def test_generate_refuses_to_overwrite_without_force(data_dir: Path) -> None:
    assert invoke(data_dir, "generate-mock", "--count", "10")[0] == 0
    code, out = invoke(data_dir, "generate-mock", "--count", "10")
    assert code == 1
    assert "--force" in out
    code, out = invoke(data_dir, "generate-mock", "--count", "12", "--force")
    assert code == 0, out
    assert "12 inbox messages" in out


def test_force_refuses_to_delete_foreign_directory(data_dir: Path, tmp_path: Path) -> None:
    foreign = tmp_path / "important"
    foreign.mkdir()
    (foreign / "keep.txt").write_text("do not delete")
    code, out = invoke(data_dir, "generate-mock", "--out", str(foreign), "--force")
    assert code == 1
    assert "Refusing" in out
    assert (foreign / "keep.txt").exists()


def test_sync_without_mock_mailbox_fails_cleanly(data_dir: Path) -> None:
    code, out = invoke(data_dir, "sync")
    assert code == 1
    assert "generate-mock" in out


def test_invalid_config_exits_with_code_2(tmp_path: Path, data_dir: Path) -> None:
    cfg = tmp_path / "bad.toml"
    cfg.write_text('[imap]\npassword = "x"\n')
    result = runner.invoke(app, ["--config", str(cfg), "version"])
    assert result.exit_code == 2
    assert "invalid configuration" in result.output


def test_imap_source_requires_host_and_username(data_dir: Path) -> None:
    code, out = invoke(data_dir, "--source", "imap", "sync")
    assert code == 2
    assert "imap.host and imap.username" in out


def test_newer_database_schema_reported(data_dir: Path) -> None:
    import sqlite3  # noqa: PLC0415

    assert invoke(data_dir, "init")[0] == 0
    conn = sqlite3.connect(data_dir / "mailsweeper.db")
    conn.execute("PRAGMA user_version = 999")
    conn.close()
    code, out = invoke(data_dir, "init")
    assert code == 1
    assert "newer" in out


NOW_ARG = "2026-06-01T12:00:00+00:00"


def prepared(data_dir: Path) -> None:
    assert invoke(data_dir, "generate-mock", "--count", "200")[0] == 0
    assert invoke(data_dir, "sync")[0] == 0


def test_classify_clusters_scoreboard_flow(data_dir: Path) -> None:
    prepared(data_dir)
    code, out = invoke(data_dir, "classify", "--now", NOW_ARG, "--no-llm")
    assert code == 0, out
    assert "Classified 200 messages" in out
    assert "stage 1 only" in out
    assert "No messages were changed" in out

    code, out = invoke(data_dir, "clusters", "--limit", "2")
    assert code == 0, out
    assert "TRASH_BATCH" in out
    assert "KEEP_PROTECTED" not in out
    assert "more (use --limit)" in out

    code, out = invoke(data_dir, "clusters", "--all", "--limit", "500")
    assert code == 0, out
    assert "KEEP_PROTECTED" in out
    assert "SAFE_ARCHIVE" in out

    code, out = invoke(data_dir, "clusters", "--action", "SAFE_ARCHIVE")
    assert code == 0, out
    assert "TRASH_BATCH" not in out

    code, out = invoke(data_dir, "scoreboard", "--limit", "3")
    assert code == 0, out
    assert "  1. " in out
    assert "unsubscribe: https://" in out


def test_classify_uses_current_time_by_default(data_dir: Path) -> None:
    prepared(data_dir)
    code, out = invoke(data_dir, "classify")
    assert code == 0, out


@pytest.mark.parametrize("value", ["yesterday", "2026-06-01T12:00:00"])
def test_classify_rejects_bad_now(data_dir: Path, value: str) -> None:
    prepared(data_dir)
    code, out = invoke(data_dir, "classify", "--now", value)
    assert code == 1
    assert "--now" in out


@pytest.mark.parametrize("command", ["classify", "clusters", "scoreboard"])
def test_commands_before_sync_fail_cleanly(data_dir: Path, command: str) -> None:
    code, out = invoke(data_dir, command)
    assert code == 1
    assert "run sync first" in out


def test_clusters_before_classify(data_dir: Path) -> None:
    prepared(data_dir)
    code, out = invoke(data_dir, "clusters")
    assert code == 0
    assert "Run 'mailsweeper classify' first" in out


def test_benchmark_command(data_dir: Path) -> None:
    code, out = invoke(data_dir, "benchmark", "--count", "300")
    assert code == 0, out
    assert "pass  protected_to_cleanup" in out
    assert "FAIL" not in out


def test_benchmark_fails_with_broken_ruleset(data_dir: Path, tmp_path: Path) -> None:
    import tomllib  # noqa: PLC0415
    from importlib import resources  # noqa: PLC0415

    text = (resources.files("app.rules") / "rulesets" / "default.toml").read_text("utf-8")
    assert tomllib.loads(text)
    start = text.index("[protected_critical]")
    end = text.index("[human]")
    broken = text[:start] + "[protected_critical]\n\n" + text[end:]
    rules = tmp_path / "broken.toml"
    rules.write_text(broken, encoding="utf-8")
    cfg = tmp_path / "cfg.toml"
    cfg.write_text(f"[rules]\nruleset_file = {str(rules)!r}\n", encoding="utf-8")
    result = runner.invoke(app, ["--config", str(cfg), "benchmark", "--count", "300"])
    assert result.exit_code == 1, result.output
    assert "FAIL  protected_to_cleanup" in result.output
    assert "leak:" in result.output


def test_unreadable_ruleset_reported(data_dir: Path, tmp_path: Path) -> None:
    cfg = tmp_path / "cfg.toml"
    cfg.write_text(f"[rules]\nruleset_file = {str(tmp_path / 'missing.toml')!r}\n")
    result = runner.invoke(app, ["--config", str(cfg), "benchmark"])
    assert result.exit_code == 1
    assert "cannot load ruleset" in result.output


def test_invalid_rules_domain_rejected(tmp_path: Path, data_dir: Path) -> None:
    cfg = tmp_path / "cfg.toml"
    cfg.write_text('[rules]\nprotected_domains = ["a b@x"]\n')
    result = runner.invoke(app, ["--config", str(cfg), "version"])
    assert result.exit_code == 2


# -- phase 3: stage 2, plans, receipts, execution, rollback --------------------------------


def classified_cli(data_dir: Path) -> None:
    prepared(data_dir)
    code, out = invoke(data_dir, "classify", "--now", NOW_ARG)
    assert code == 0, out
    assert "stage 2 via mock" in out


def confirmation(out: str) -> str:
    return out.split("--confirm ", 1)[1].split("'", 1)[0]


def test_full_cleanup_flow_with_rollback(data_dir: Path) -> None:
    classified_cli(data_dir)
    code, out = invoke(data_dir, "plan", "create", "--all-cleanup", "--include-archive")
    assert code == 0, out
    assert "Plan 1 created" in out
    assert "Nothing has been moved" in out
    confirm = confirmation(out)

    code, out = invoke(data_dir, "plan", "list")
    assert "[   1] draft" in out
    code, out = invoke(data_dir, "plan", "show", "1")
    assert "integrity ok" in out

    code, out = invoke(data_dir, "execute", "1")
    assert code == 0, out
    assert "blocks execution" in out
    assert "export-receipts" in out
    code, out = invoke(data_dir, "execute", "1", "--execute", "--confirm", confirm)
    assert code == 1
    assert "export-receipts" in out

    code, out = invoke(data_dir, "export-receipts")
    assert code == 0, out
    assert "PDFs written" in out

    code, out = invoke(data_dir, "execute", "1")
    assert code == 0, out
    assert "Dry run" in out

    code, out = invoke(data_dir, "execute", "1", "--execute", "--confirm", "deadbeef")
    assert code == 1
    assert "confirmation code" in out

    code, out = invoke(data_dir, "execute", "1", "--execute", "--confirm", confirm)
    assert code == 0, out
    assert "Batch 1: moved" in out

    code, out = invoke(data_dir, "batches")
    assert "done" in out
    assert "receipts passed" in out

    code, out = invoke(data_dir, "rollback", "1")
    assert code == 0, out
    assert "Dry run" in out
    code, out = invoke(data_dir, "rollback", "1", "--execute")
    assert code == 0, out
    assert "failed 0" in out
    code, out = invoke(data_dir, "rollback", "1", "--execute")
    assert "already rolled back" in out

    code, out = invoke(data_dir, "recover")
    assert code == 0, out
    assert "Interrupted batches: 0" in out


def test_skip_receipt_export_is_explicit(data_dir: Path) -> None:
    classified_cli(data_dir)
    code, out = invoke(data_dir, "plan", "create", "--all-cleanup")
    confirm = confirmation(out)
    code, out = invoke(
        data_dir, "execute", "1", "--execute", "--confirm", confirm, "--skip-receipt-export"
    )
    assert code == 0, out
    code, out = invoke(data_dir, "batches")
    assert "receipts skipped" in out


def test_plan_errors(data_dir: Path) -> None:
    classified_cli(data_dir)
    code, out = invoke(data_dir, "plan", "create")
    assert code == 1
    assert "no clusters" in out
    code, out = invoke(data_dir, "plan", "show", "99")
    assert code == 1
    assert "no plan" in out
    code, out = invoke(data_dir, "plan", "create", "--cluster", "99999")
    assert code == 1
    assert "unknown cluster" in out
    code, out = invoke(data_dir, "rollback", "5")
    assert code == 1
    assert "no batch" in out


def test_empty_listings(data_dir: Path) -> None:
    classified_cli(data_dir)
    assert "No plans." in invoke(data_dir, "plan", "list")[1]
    assert "No batches." in invoke(data_dir, "batches")[1]


@pytest.mark.parametrize(
    "args", [("plan", "list"), ("batches",), ("recover",), ("export-receipts",)]
)
def test_new_commands_before_sync_fail_cleanly(data_dir: Path, args: tuple[str, ...]) -> None:
    assert invoke(data_dir, "generate-mock", "--count", "10")[0] == 0
    code, out = invoke(data_dir, *args)
    assert code == 1
    assert "run sync first" in out


def test_trash_target_uses_the_special_use_folder(data_dir: Path, tmp_path: Path) -> None:
    cfg = tmp_path / "trash.toml"
    cfg.write_text(f'data_dir = "{data_dir}"\n[cleanup]\ntarget = "trash"\n')
    base = ["--config", str(cfg)]
    assert runner.invoke(app, [*base, "generate-mock", "--count", "120"]).exit_code == 0
    assert runner.invoke(app, [*base, "sync"]).exit_code == 0
    assert runner.invoke(app, [*base, "classify", "--now", NOW_ARG]).exit_code == 0
    result = runner.invoke(app, [*base, "plan", "create", "--all-cleanup"])
    assert result.exit_code == 0, result.output
    assert "-> Trash" in result.output


def test_imap_source_without_password_fails_cleanly(
    tmp_path: Path, data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MAILSWEEPER_IMAP_PASSWORD", raising=False)
    cfg = tmp_path / "imap.toml"
    cfg.write_text(
        f'data_dir = "{data_dir}"\n[imap]\nhost = "imap.example"\nusername = "u@example.test"\n'
    )
    result = runner.invoke(app, ["--config", str(cfg), "--source", "imap", "sync"])
    assert result.exit_code == 1
    assert "no IMAP password" in result.output


# -- serve ---------------------------------------------------------------------------------


@pytest.fixture
def fake_uvicorn(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    import uvicorn  # noqa: PLC0415

    captured: dict[str, object] = {}

    def run(app: object, **kwargs: object) -> None:
        captured["app"] = app
        captured.update(kwargs)

    monkeypatch.setattr(uvicorn, "run", run)
    return captured


def test_serve_binds_loopback_and_prints_token_link(
    data_dir: Path, tmp_path: Path, fake_uvicorn: dict[str, object]
) -> None:
    import stat  # noqa: PLC0415

    token_file = tmp_path / "token"
    code, out = invoke(data_dir, "serve", "--port", "18999", "--token-file", str(token_file))
    assert code == 0, out
    token = token_file.read_text()
    assert len(token) >= 43
    assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
    assert f"http://127.0.0.1:18999/#token={token}" in out
    assert fake_uvicorn["host"] == "127.0.0.1"
    assert fake_uvicorn["port"] == 18999
    assert fake_uvicorn["access_log"] is False
    assert fake_uvicorn["proxy_headers"] is False

    # Two servers never share a token, and an existing token file is not overwritten.
    code, out = invoke(data_dir, "serve", "--token-file", str(token_file))
    assert code == 1
    assert "cannot write token file" in out
    assert token_file.read_text() == token


def test_serve_without_built_ui_says_so(
    data_dir: Path, tmp_path: Path, fake_uvicorn: dict[str, object]
) -> None:
    code, out = invoke(data_dir, "serve", "--ui-dir", str(tmp_path / "missing"))
    assert code == 0
    assert "only the API is served" in out


def test_serve_with_imap_needs_configuration(
    data_dir: Path, fake_uvicorn: dict[str, object]
) -> None:
    code, out = invoke(data_dir, "--source", "imap", "serve")
    assert code == 2
    assert "imap.host" in out
    assert "app" not in fake_uvicorn


def test_serve_rejects_non_loopback_config(tmp_path: Path, fake_uvicorn: dict[str, object]) -> None:
    cfg = tmp_path / "public.toml"
    cfg.write_text('[api]\nhost = "0.0.0.0"\n')
    result = runner.invoke(app, ["--config", str(cfg), "serve"])
    assert result.exit_code == 2
    assert "loopback" in result.output
    assert "app" not in fake_uvicorn
