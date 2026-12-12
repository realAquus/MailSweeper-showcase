"""Settings validation, including the security-relevant restrictions."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from app.config import CleanupSettings, ImapSettings, LlmSettings, is_loopback_host, load_settings


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "mailsweeper.toml"
    path.write_text(text, encoding="utf-8")
    return path


def test_defaults(tmp_path: Path) -> None:
    s = load_settings(tmp_path / "missing.toml")
    assert s.snippet_max_chars == 200
    assert s.otp_max_age_hours == 48
    assert s.imap.security == "ssl"
    assert s.llm.provider == "mock"
    assert s.cleanup.target == "staging"
    assert s.db_path == Path("data") / "mailsweeper.db"


def test_toml_file_is_read(tmp_path: Path) -> None:
    path = write(tmp_path, 'snippet_max_chars = 50\n[imap]\nhost = "imap.mail.example"\n')
    s = load_settings(path)
    assert s.snippet_max_chars == 50
    assert s.imap.host == "imap.mail.example"


def test_env_overrides_toml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = write(tmp_path, "snippet_max_chars = 50\n")
    monkeypatch.setenv("MAILSWEEPER_SNIPPET_MAX_CHARS", "70")
    assert load_settings(path).snippet_max_chars == 70


def test_config_env_var_selects_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = write(tmp_path, "otp_max_age_hours = 72\n")
    monkeypatch.setenv("MAILSWEEPER_CONFIG", str(path))
    assert load_settings().otp_max_age_hours == 72


def test_password_in_config_file_is_rejected(tmp_path: Path) -> None:
    path = write(tmp_path, '[imap]\npassword = "hunter2"\n')
    with pytest.raises(ValidationError, match="password"):
        load_settings(path)


def test_unknown_top_level_key_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        load_settings(write(tmp_path, 'api_key = "x"\n'))


def test_plaintext_imap_not_supported() -> None:
    with pytest.raises(ValidationError):
        ImapSettings(security="plain")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "url", ["http://127.0.0.1:11434", "http://localhost:11434", "https://[::1]:11434"]
)
def test_loopback_llm_allowed(url: str) -> None:
    assert LlmSettings(ollama_url=url).ollama_url == url


@pytest.mark.parametrize(
    "url", ["http://10.0.0.5:11434", "https://llm.example", "http://0.0.0.0:11434"]
)
def test_remote_llm_rejected_by_default(url: str) -> None:
    with pytest.raises(ValidationError, match="loopback"):
        LlmSettings(ollama_url=url)


def test_remote_llm_requires_explicit_opt_in() -> None:
    s = LlmSettings(ollama_url="https://llm.example", allow_remote=True)
    assert s.allow_remote


@pytest.mark.parametrize("url", ["ftp://127.0.0.1", "file:///etc/passwd", "127.0.0.1:11434"])
def test_llm_url_scheme_validated(url: str) -> None:
    with pytest.raises(ValidationError, match="http"):
        LlmSettings(ollama_url=url)


@pytest.mark.parametrize("name", ["", "  ", "a\r\nb", "INBOX*", "x%", "a\x00"])
def test_staging_folder_validated(name: str) -> None:
    with pytest.raises(ValidationError):
        CleanupSettings(staging_folder=name)


@pytest.mark.parametrize("value", [-1, 1001])
def test_snippet_bounds(tmp_path: Path, value: int) -> None:
    with pytest.raises(ValidationError):
        load_settings(tmp_path / "missing.toml", snippet_max_chars=value)


@pytest.mark.parametrize(
    ("host", "expected"),
    [("localhost", True), ("127.0.0.2", True), ("::1", True), ("[::1]", True), ("8.8.8.8", False)],
)
def test_is_loopback_host(host: str, expected: bool) -> None:
    assert is_loopback_host(host) is expected


def test_example_config_is_valid() -> None:
    example = Path(__file__).resolve().parents[2] / "mailsweeper.example.toml"
    s = load_settings(example)
    assert s.imap.host == "imap.mail.example"
    assert s.cleanup.target == "staging"
