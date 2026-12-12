"""Password resolution: environment, keyring, prompt; always registered for redaction."""

from __future__ import annotations

import sys
import types

import pytest

from app.connectors import credentials
from app.connectors.credentials import CredentialError, resolve_password
from app.logging_setup import redact

PW = "correct horse battery staple"  # synthetic test value


@pytest.fixture(autouse=True)
def _no_env_no_keyring(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(credentials.PASSWORD_ENV_VAR, raising=False)
    monkeypatch.setitem(sys.modules, "keyring", None)  # import fails


def _never(prompt: str) -> str:  # pragma: no cover - must not be called
    raise AssertionError(prompt)


def test_environment_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(credentials.PASSWORD_ENV_VAR, PW)
    assert resolve_password("imap.example", "u", interactive=True, prompt=_never) == PW
    assert PW not in redact(f"login with {PW}")


def test_keyring(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str]] = []

    def get_password(service: str, user: str) -> str:
        calls.append((service, user))
        return PW

    module = types.SimpleNamespace(get_password=get_password)
    monkeypatch.setitem(sys.modules, "keyring", module)
    assert resolve_password("imap.example", "u", interactive=False) == PW
    assert calls == [("mailsweeper", "u@imap.example")]


def test_broken_keyring_falls_through(monkeypatch: pytest.MonkeyPatch) -> None:
    def get_password(service: str, user: str) -> str:
        raise RuntimeError("no backend")

    monkeypatch.setitem(sys.modules, "keyring", types.SimpleNamespace(get_password=get_password))
    assert resolve_password("h.example", "u", interactive=True, prompt=lambda p: PW) == PW


def test_interactive_prompt() -> None:
    prompts: list[str] = []

    def prompt(text: str) -> str:
        prompts.append(text)
        return PW

    assert resolve_password("h.example", "u", interactive=True, prompt=prompt) == PW
    assert prompts == ["IMAP password for u@h.example: "]
    assert PW not in redact(PW)


def test_no_source_raises_without_prompting() -> None:
    with pytest.raises(CredentialError, match=credentials.PASSWORD_ENV_VAR):
        resolve_password("h.example", "u", interactive=False, prompt=_never)


def test_non_tty_does_not_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    with pytest.raises(CredentialError):
        resolve_password("h.example", "u", prompt=_never)


def test_empty_prompt_answer() -> None:
    with pytest.raises(CredentialError):
        resolve_password("h.example", "u", interactive=True, prompt=lambda p: "")
