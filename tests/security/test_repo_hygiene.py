"""Repository hygiene: style rules and guarantees that are checked on every test run."""

from __future__ import annotations

import fnmatch
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend" / "app"
LONG_DASHES = (chr(0x2013), chr(0x2014))

FORBIDDEN_PATTERNS = (
    ".env",
    ".env.*",
    "*.db",
    "*.sqlite",
    "*.sqlite3",
    "*.pem",
    "*.key",
    "credentials.json",
    "token.json",
    "mailsweeper.toml",
    ".claude/*",
    ".cursor/*",
    "agent_logs/*",
    "data/*",
    "exports/*",
)
ALLOWED = {".env.example"}


def repo_files() -> list[str]:
    """Tracked files plus untracked files that are not ignored."""
    try:
        out = subprocess.run(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard"],  # noqa: S607
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("git is not available")
    return [line for line in out.splitlines() if line and (ROOT / line).is_file()]


def test_no_long_dashes_in_repository() -> None:
    offenders = []
    for name in repo_files():
        try:
            text = (ROOT / name).read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for number, line in enumerate(text.splitlines(), start=1):
            if any(dash in line for dash in LONG_DASHES):
                offenders.append(f"{name}:{number}")
    assert not offenders, f"en/em dashes found (punctuation rule): {offenders}"


def test_no_secrets_databases_or_agent_files_in_repository() -> None:
    offenders = []
    for name in repo_files():
        base = name.rsplit("/", 1)[-1]
        if base in ALLOWED:
            continue
        for pattern in FORBIDDEN_PATTERNS:
            if fnmatch.fnmatch(name, pattern) or fnmatch.fnmatch(base, pattern):
                offenders.append(name)
    assert not offenders, f"files that must never be committed: {offenders}"


def test_env_example_has_no_values() -> None:
    for line in (ROOT / ".env.example").read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            key, _, value = stripped.partition("=")
            assert re.fullmatch(r"MAILSWEEPER_[A-Z_]+", key), key
            assert value == "", f"{key} must stay empty in .env.example"


def test_no_permanent_deletion_in_backend() -> None:
    """No code path may permanently delete mail (safety invariant 3)."""
    pattern = re.compile(r"expunge", re.IGNORECASE)
    offenders = [
        str(path.relative_to(ROOT))
        for path in BACKEND.rglob("*")
        if path.is_file() and path.suffix in {".py", ".sql"} and pattern.search(path.read_text())
    ]
    assert not offenders, offenders


def test_gitignore_covers_blueprint_entries() -> None:
    text = (ROOT / ".gitignore").read_text(encoding="utf-8")
    for entry in (".env", ".env.*", "!.env.example", "*.db", "data/", "exports/", ".claude/"):
        assert entry in text.splitlines(), entry


def test_imap_backend_never_flags_deletes_copies_or_closes() -> None:
    """Static guard: STORE \\Deleted, COPY, DELETE and CLOSE never appear in IMAP code.

    CLOSE on a writable folder removes messages flagged as deleted, so it counts
    as permanent deletion. Moving uses UID MOVE only.
    """
    source = (BACKEND / "connectors" / "imap_backend.py").read_text(encoding="utf-8")
    code = "\n".join(line.split("#", 1)[0] for line in source.splitlines())
    forbidden = [
        r"\.store\(",
        r"\\\\Deleted",
        r"\.copy\(",
        r'"COPY"',
        r"\.delete\(",
        r"conn\.close\(",
        r"\.expunge",
    ]
    offenders = [p for p in forbidden if re.search(p, code, re.IGNORECASE)]
    assert not offenders, offenders
    assert '"MOVE"' in code
