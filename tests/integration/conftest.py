"""A real IMAP server for integration tests: pymap (in-memory backend) on loopback.

The server speaks STARTTLS with a throw-away self-signed certificate for
localhost/127.0.0.1. Clients trust exactly that certificate via imap.ca_file, so
certificate and host name verification stay on.
"""

from __future__ import annotations

import imaplib
import shutil
import socket
import ssl
import subprocess
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from app.config import ImapSettings
from app.connectors.mock_generator import GeneratedMailbox, generate_mailbox

USER = "demouser"
PASSWORD = "demopass"


@dataclass(frozen=True)
class ImapServer:
    port: int
    cert: Path
    settings: ImapSettings
    mailbox: GeneratedMailbox

    def raw_client(self) -> imaplib.IMAP4:
        context = ssl.create_default_context(cafile=str(self.cert))
        client = imaplib.IMAP4("localhost", self.port, timeout=10)
        client.starttls(ssl_context=context)
        client.login(USER, PASSWORD)
        return client


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def make_cert(directory: Path, name: str = "server") -> tuple[Path, Path]:
    openssl = shutil.which("openssl")
    if openssl is None:  # pragma: no cover - present on CI and dev machines
        pytest.skip("openssl is not installed")
    cert, key = directory / f"{name}.pem", directory / f"{name}.key"
    subprocess.run(  # noqa: S603 - fixed arguments
        [
            openssl,
            "req",
            "-x509",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:P-256",
            "-nodes",
            "-days",
            "2",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=DNS:localhost,IP:127.0.0.1",
            "-keyout",
            str(key),
            "-out",
            str(cert),
        ],
        check=True,
        capture_output=True,
    )
    return cert, key


def _wait_for(port: int, process: subprocess.Popen[bytes]) -> None:
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if process.poll() is not None:  # pragma: no cover - server crashed
            output = process.stdout.read().decode() if process.stdout else ""
            pytest.fail(f"pymap exited early:\n{output}")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return
        except OSError:
            time.sleep(0.1)
    pytest.fail("pymap did not start")  # pragma: no cover


def _populate(server: ImapServer) -> None:
    client = server.raw_client()
    try:
        _, data = client.list('""', "*")
        existing = {line.decode().rsplit(" ", 1)[-1].strip('"') for line in data if line}
        for message in sorted(server.mailbox.messages, key=lambda m: (m.date, m.message_id)):
            if message.folder not in existing:
                client.create(message.folder)
                existing.add(message.folder)
            flags = " ".join(message.flags) or None
            client.append(message.folder, f"({flags})" if flags else None, None, message.raw)
    finally:
        client.logout()


@pytest.fixture(scope="module")
def imap_server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[ImapServer]:
    pytest.importorskip("pymap")
    directory = tmp_path_factory.mktemp("pymap")
    cert, key = make_cert(directory)
    port = _free_port()
    process = subprocess.Popen(  # noqa: S603 - fixed arguments, loopback only
        [
            sys.executable,
            "-c",
            "import sys; from pymap.main import main; sys.exit(main())",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--cert",
            str(cert),
            "--key",
            str(key),
            "dict",
            "--demo-user",
            USER,
            "--demo-password",
            PASSWORD,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        _wait_for(port, process)
        server = ImapServer(
            port=port,
            cert=cert,
            settings=ImapSettings(
                host="localhost",
                port=port,
                username=USER,
                security="starttls",
                ca_file=cert,
                timeout_seconds=10,
            ),
            mailbox=generate_mailbox(seed=11, count=60),
        )
        _populate(server)
        yield server
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover
            process.kill()
        if process.stdout:
            process.stdout.close()
