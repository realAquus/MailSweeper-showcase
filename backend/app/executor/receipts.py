"""Export PDF receipts from INVOICE_RECEIPT messages to a local directory.

- File names are generated (date, sender domain, PDF hash). Attachment file names
  from the message are never used as paths.
- A part is exported only if it starts with the PDF signature and is within the
  size limit. Everything is written with O_EXCL and mode 0600, then read back and
  verified against its SHA-256.
- The message is fetched again and its hash compared to the one recorded at sync,
  so a changed or truncated message is reported instead of exported.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from email import policy
from email.message import Message
from email.parser import BytesParser
from pathlib import Path

from app.connectors.base import BackendError, MailboxBackend
from app.db.connection import transaction
from app.db.repository import utc_now_iso
from app.fsutil import make_private_dir, write_private_file
from app.models import Category
from app.rules.runner import account_id

PDF_SIGNATURE = b"%PDF-"
_SAFE = re.compile(r"[^a-z0-9.-]+")


@dataclass
class ExportReport:
    exported: int = 0
    already_exported: int = 0
    no_valid_pdf: int = 0
    messages: int = 0
    problems: list[str] = field(default_factory=list)


def receipt_file_name(date_utc: str | None, domain: str | None, pdf_sha256: str) -> str:
    day = "undated"
    if date_utc:
        try:
            day = datetime.fromisoformat(date_utc).strftime("%Y-%m-%d")
        except ValueError:
            day = "undated"
    safe_domain = _SAFE.sub("_", (domain or "unknown").lower()).strip("._-")[:60] or "unknown"
    return f"{day}_{safe_domain}_{pdf_sha256[:16]}.pdf"


def pdf_parts(raw: bytes, max_pdf_bytes: int) -> tuple[list[bytes], list[str]]:
    """Return (valid PDF payloads, problems) for the PDF-like parts of a message."""
    msg: Message = BytesParser(policy=policy.default).parsebytes(raw)
    payloads: list[bytes] = []
    problems: list[str] = []
    for part in msg.walk():
        if part.is_multipart():
            continue
        ctype = part.get_content_type().lower()
        filename = (part.get_filename() or "").lower()
        if ctype != "application/pdf" and not filename.endswith(".pdf"):
            continue
        data = part.get_payload(decode=True)
        if not isinstance(data, bytes) or not data:
            problems.append("empty PDF attachment")
            continue
        if len(data) > max_pdf_bytes:
            problems.append(f"PDF attachment larger than {max_pdf_bytes} bytes")
            continue
        if not data.startswith(PDF_SIGNATURE):
            problems.append("attachment named or typed as PDF is not a PDF")
            continue
        payloads.append(data)
    return payloads, problems


def pending_receipts(conn: sqlite3.Connection, acc_id: int) -> list[sqlite3.Row]:
    """INVOICE_RECEIPT messages with a PDF attachment that export has not processed yet."""
    return conn.execute(
        "SELECT m.id, m.uid, m.content_sha256, m.date_utc, m.from_domain, f.name AS folder "
        "FROM messages m JOIN folders f ON f.id = m.folder_id "
        "JOIN classifications c ON c.message_pk = m.id "
        "WHERE f.account_id = ? AND c.category = ? AND m.has_pdf = 1 "
        "AND NOT EXISTS (SELECT 1 FROM receipt_checks r WHERE r.content_sha256 = m.content_sha256) "
        "ORDER BY f.name, m.uid",
        (acc_id, Category.INVOICE_RECEIPT.value),
    ).fetchall()


def export_receipts(
    conn: sqlite3.Connection,
    backend: MailboxBackend,
    account: str,
    out_dir: Path,
    *,
    max_pdf_bytes: int,
    max_message_bytes: int,
) -> ExportReport:
    acc_id = account_id(conn, account)
    rows = pending_receipts(conn, acc_id)
    report = ExportReport(messages=len(rows))
    if not rows:
        return report
    make_private_dir(out_dir)
    root = out_dir.resolve()
    by_folder: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for row in rows:
        by_folder[str(row["folder"])].append(row)
    for folder, items in by_folder.items():
        wanted = {int(r["uid"]): r for r in items}
        try:
            fetched = list(backend.fetch_uids(folder, wanted, max_bytes=max_message_bytes))
        except BackendError as exc:
            report.problems.append(f"{folder}: {exc}")
            continue
        seen = set()
        for message in fetched:
            row = wanted[message.uid]
            seen.add(message.uid)
            if hashlib.sha256(message.raw).hexdigest() != row["content_sha256"]:
                report.problems.append(
                    f"{folder} UID {message.uid}: message changed or was truncated; sync first"
                )
                continue
            _export_message(
                conn, root, row, message.raw, max_pdf_bytes=max_pdf_bytes, report=report
            )
        for uid in sorted(set(wanted) - seen):
            report.problems.append(f"{folder} UID {uid}: no longer on the server; sync first")
    return report


def _export_message(
    conn: sqlite3.Connection,
    root: Path,
    row: sqlite3.Row,
    raw: bytes,
    *,
    max_pdf_bytes: int,
    report: ExportReport,
) -> None:
    label = f"{row['folder']} UID {row['uid']}"
    payloads, problems = pdf_parts(raw, max_pdf_bytes)
    report.problems.extend(f"{label}: {p}" for p in problems)
    written: list[tuple[str, Path, int]] = []
    for data in payloads:
        result = _write_pdf(root, row, data)
        if isinstance(result, str):
            report.problems.append(result)
            continue
        path, is_new = result
        if is_new:
            report.exported += 1
        else:
            report.already_exported += 1
        written.append((hashlib.sha256(data).hexdigest(), path, len(data)))
    if len(written) < len(payloads):
        return  # a write failed; leave the message pending
    now = utc_now_iso()
    with transaction(conn):
        conn.executemany(
            "INSERT INTO receipt_exports (message_pk, content_sha256, pdf_sha256, "
            "path, size_bytes, exported_at) VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (content_sha256, pdf_sha256) DO NOTHING",
            [(int(row["id"]), row["content_sha256"], h, str(p), n, now) for h, p, n in written],
        )
        conn.execute(
            "INSERT OR REPLACE INTO receipt_checks (content_sha256, outcome, detail, "
            "checked_at) VALUES (?, ?, ?, ?)",
            (
                row["content_sha256"],
                "exported" if written else "no_valid_pdf",
                "; ".join(problems),
                now,
            ),
        )
    if not written:
        report.no_valid_pdf += 1


def _write_pdf(root: Path, row: sqlite3.Row, data: bytes) -> tuple[Path, bool] | str:
    """Write one PDF below root. Returns (path, newly written) or a problem text."""
    pdf_hash = hashlib.sha256(data).hexdigest()
    path = root / receipt_file_name(row["date_utc"], row["from_domain"], pdf_hash)
    if path.is_symlink():
        return f"{path.name} is a symbolic link; not touching it"
    if path.resolve().parent != root:  # pragma: no cover - names are generated
        return f"unsafe export path {path}"
    if path.exists():
        if hashlib.sha256(path.read_bytes()).hexdigest() != pdf_hash:
            return f"{path.name} exists with different content"
        return path, False
    write_private_file(path, data)
    if hashlib.sha256(path.read_bytes()).hexdigest() != pdf_hash:  # pragma: no cover
        return f"{path.name} failed verification after writing"
    return path, True
