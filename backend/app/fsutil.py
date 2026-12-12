"""File system helpers that keep local mailbox data private to the current user."""

from __future__ import annotations

import os
from pathlib import Path

PRIVATE_DIR_MODE = 0o700
PRIVATE_FILE_MODE = 0o600


def make_private_dir(path: Path) -> Path:
    """Create path and any missing parents with mode 0700.

    Directories that already exist are left untouched, so pointing the data
    directory at an existing folder never changes that folder's permissions.
    """
    missing: list[Path] = []
    current = path
    while not current.exists():
        missing.append(current)
        if current.parent == current:
            break
        current = current.parent
    for directory in reversed(missing):
        directory.mkdir(mode=PRIVATE_DIR_MODE, exist_ok=True)
        directory.chmod(PRIVATE_DIR_MODE)  # mkdir mode is filtered by the umask
    return path


def write_private_file(path: Path, data: bytes) -> None:
    """Create a new file with mode 0600. Fails if the file already exists."""
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, PRIVATE_FILE_MODE)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
