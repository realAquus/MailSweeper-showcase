"""Application settings loaded from a TOML file and MAILSWEEPER_* environment variables.

Secrets are deliberately not part of the settings model. The IMAP password is
resolved at connect time from the OS keyring, an interactive prompt, or the
MAILSWEEPER_IMAP_PASSWORD environment variable. A config file that contains a
password key is rejected because every model forbids unknown keys.
"""

from __future__ import annotations

import ipaddress
import os
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    TomlConfigSettingsSource,
)

DEFAULT_CONFIG_FILE = Path("mailsweeper.toml")
CONFIG_ENV_VAR = "MAILSWEEPER_CONFIG"


def is_loopback_host(host: str) -> bool:
    """Return True if host is localhost or a loopback IP literal."""
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


class ImapSettings(BaseModel):
    """IMAP connection settings. Plaintext connections are not supported."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    host: str | None = None
    port: int = Field(default=993, ge=1, le=65535)
    username: str | None = None
    security: Literal["ssl", "starttls"] = "ssl"
    # TLS 1.3 by default. Lower to "1.2" only for a server that cannot do 1.3.
    min_tls_version: Literal["1.3", "1.2"] = "1.3"
    # Extra trust anchor (PEM), e.g. for a self-hosted server with a private CA.
    ca_file: Path | None = None
    timeout_seconds: float = Field(default=30.0, gt=0, le=600)


class LlmSettings(BaseModel):
    """Stage 2 classifier settings. Only loopback Ollama endpoints are allowed by default."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: Literal["mock", "ollama"] = "mock"
    ollama_url: str = "http://127.0.0.1:11434"
    model: str = "llama3.1:8b"
    timeout_seconds: float = Field(default=60.0, gt=0, le=600)
    min_confidence: float = Field(default=0.8, ge=0.0, le=1.0)
    allow_remote: bool = False

    @model_validator(mode="after")
    def _check_endpoint(self) -> LlmSettings:
        parts = urlsplit(self.ollama_url)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            msg = "ollama_url must be an http(s) URL with a host"
            raise ValueError(msg)
        if not self.allow_remote and not is_loopback_host(parts.hostname):
            msg = (
                "ollama_url must point to a loopback address. Set llm.allow_remote = true "
                "only if you accept that message excerpts leave this machine."
            )
            raise ValueError(msg)
        return self


class CleanupSettings(BaseModel):
    """Where approved messages are moved. Nothing is ever deleted permanently."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    target: Literal["staging", "trash"] = "staging"
    staging_folder: str = "MailSweeper/Staging"
    receipts_folder: str = "MailSweeper/Receipts"
    max_batch_size: int = Field(default=500, ge=1, le=5000)
    max_pdf_bytes: int = Field(default=20 * 1024 * 1024, ge=1024)

    @field_validator("staging_folder", "receipts_folder")
    @classmethod
    def _check_folder(cls, value: str) -> str:
        if not value.strip() or any(ch in value for ch in "\r\n\x00*%"):
            msg = "folder names must be plain and non-empty"
            raise ValueError(msg)
        return value


class ApiSettings(BaseModel):
    """Local review API. It binds to loopback only; there is no option to change that."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    host: str = "127.0.0.1"
    port: int = Field(default=8765, ge=1024, le=65535)

    @field_validator("host")
    @classmethod
    def _check_host(cls, value: str) -> str:
        if not is_loopback_host(value):
            msg = "api.host must be a loopback address (127.0.0.1, ::1 or localhost)"
            raise ValueError(msg)
        return value


class RulesSettings(BaseModel):
    """User additions to the bundled stage 1 ruleset."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ruleset_file: Path | None = None
    protected_domains: tuple[str, ...] = ()
    freemail_domains: tuple[str, ...] = ()

    @field_validator("protected_domains", "freemail_domains")
    @classmethod
    def _check_domains(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        for value in values:
            domain = value.strip().lower().strip(".")
            if not domain or "@" in domain or any(ch.isspace() for ch in domain):
                msg = f"not a domain name: {value!r}"
                raise ValueError(msg)
        return values


class Settings(BaseSettings):
    """Top-level settings. Priority: init kwargs, environment, TOML file, defaults."""

    model_config = SettingsConfigDict(
        env_prefix="MAILSWEEPER_",
        env_nested_delimiter="__",
        extra="forbid",
        frozen=True,
        toml_file=DEFAULT_CONFIG_FILE,
    )

    data_dir: Path = Path("data")
    exports_dir: Path | None = None  # default: <data_dir>/exports
    snippet_max_chars: int = Field(default=200, ge=0, le=1000)
    max_message_bytes: int = Field(default=25 * 1024 * 1024, ge=1024)
    otp_max_age_hours: int = Field(default=48, ge=1)
    imap: ImapSettings = ImapSettings()
    llm: LlmSettings = LlmSettings()
    cleanup: CleanupSettings = CleanupSettings()
    rules: RulesSettings = RulesSettings()
    api: ApiSettings = ApiSettings()

    @property
    def db_path(self) -> Path:
        return self.data_dir / "mailsweeper.db"

    @property
    def receipts_dir(self) -> Path:
        return self.exports_dir or self.data_dir / "exports"

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (init_settings, env_settings, TomlConfigSettingsSource(settings_cls))


def load_settings(config_file: Path | None = None, **overrides: object) -> Settings:
    """Load settings from config_file (or $MAILSWEEPER_CONFIG, or ./mailsweeper.toml)."""
    path = config_file or Path(os.environ.get(CONFIG_ENV_VAR) or DEFAULT_CONFIG_FILE)

    class _FileSettings(Settings):
        model_config = SettingsConfigDict(toml_file=path)

    return _FileSettings(**overrides)  # type: ignore[arg-type]
