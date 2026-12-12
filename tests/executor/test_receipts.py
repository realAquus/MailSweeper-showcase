"""Receipt PDF export: generated names, PDF validation, size limit, permissions, idempotence."""

from __future__ import annotations

import hashlib
import os
import stat
from email.message import EmailMessage
from pathlib import Path

import pytest

from app.executor.receipts import (
    export_receipts,
    pdf_parts,
    pending_receipts,
    receipt_file_name,
)
from tests.executor.conftest import Env

PDF = b"%PDF-1.4\n% synthetic test invoice\n%%EOF\n"


def _export(db, box, out: Path, max_pdf_bytes: int = 10**7):  # type: ignore[no-untyped-def]
    return export_receipts(
        db, box, "mock", out, max_pdf_bytes=max_pdf_bytes, max_message_bytes=10**7
    )


def test_export_writes_private_verified_files_once(classified: Env, tmp_path: Path) -> None:
    db, box = classified
    pending = len(pending_receipts(db, 1))
    assert pending > 0
    out = tmp_path / "exports"
    report = _export(db, box, out)
    assert report.messages == pending
    assert report.exported == pending
    assert report.problems == []
    assert stat.S_IMODE(out.stat().st_mode) == 0o700
    files = sorted(out.iterdir())
    assert len(files) == pending
    for path in files:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        data = path.read_bytes()
        assert data.startswith(b"%PDF-")
        assert hashlib.sha256(data).hexdigest()[:16] in path.name
    recorded = db.execute("SELECT COUNT(*) FROM receipt_exports").fetchone()[0]
    assert recorded == pending
    assert pending_receipts(db, 1) == []

    again = _export(db, box, out)
    assert (again.messages, again.exported) == (0, 0)


def test_lost_records_are_rebuilt_from_existing_files(classified: Env, tmp_path: Path) -> None:
    db, box = classified
    out = tmp_path / "exports"
    first = _export(db, box, out)
    db.execute("DELETE FROM receipt_checks")
    db.execute("DELETE FROM receipt_exports")
    second = _export(db, box, out)
    assert second.exported == 0
    assert second.already_exported == first.exported


def test_existing_file_with_other_content_is_not_overwritten(
    classified: Env, tmp_path: Path
) -> None:
    db, box = classified
    out = tmp_path / "exports"
    _export(db, box, out)
    victim = sorted(out.iterdir())[0]
    victim.write_bytes(b"%PDF- changed by someone else")
    db.execute("DELETE FROM receipt_checks")
    report = _export(db, box, out)
    assert any("different content" in p for p in report.problems)
    assert victim.read_bytes() == b"%PDF- changed by someone else"
    assert len(pending_receipts(db, 1)) == 1  # that message stays pending


def test_symlink_at_the_target_path_is_not_followed(classified: Env, tmp_path: Path) -> None:
    db, box = classified
    out = tmp_path / "exports"
    _export(db, box, out)
    victim = sorted(out.iterdir())[0]
    target = tmp_path / "elsewhere.txt"
    target.write_text("keep")
    victim.unlink()
    victim.symlink_to(target)
    db.execute("DELETE FROM receipt_checks")
    report = _export(db, box, out)
    assert any("symbolic link" in p for p in report.problems)
    assert target.read_text() == "keep"


def test_changed_message_is_not_exported(classified: Env, tmp_path: Path) -> None:
    db, box = classified
    row = pending_receipts(db, 1)[0]
    db.execute("UPDATE messages SET content_sha256 = 'stale' WHERE id = ?", (row["id"],))
    report = _export(db, box, tmp_path / "exports")
    assert any("changed or was truncated" in p for p in report.problems)


def test_vanished_message_is_reported(classified: Env, tmp_path: Path) -> None:
    db, box = classified
    row = pending_receipts(db, 1)[0]
    box._folder(row["folder"]).messages.pop(row["uid"])
    report = _export(db, box, tmp_path / "exports")
    assert any("no longer on the server" in p for p in report.problems)


def test_unreadable_folder_is_reported(classified: Env, tmp_path: Path) -> None:
    db, box = classified
    db.execute("UPDATE folders SET name = 'Elsewhere' WHERE name = 'INBOX'")
    report = _export(db, box, tmp_path / "exports")
    assert report.exported == 0
    assert any(p.startswith("Elsewhere:") for p in report.problems)


def test_nothing_pending(classified: Env, tmp_path: Path) -> None:
    db, box = classified
    db.execute("DELETE FROM classifications WHERE category = 'INVOICE_RECEIPT'")
    out = tmp_path / "exports"
    assert _export(db, box, out).messages == 0
    assert not out.exists()


# -- PDF part validation ---------------------------------------------------------------


def _message(*parts: tuple[bytes, str, str, str | None]) -> bytes:
    msg = EmailMessage()
    msg["From"] = "billing@shop.example"
    msg["Message-ID"] = "<r1@shop.example>"
    msg.set_content("Your invoice")
    for data, maintype, subtype, filename in parts:
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=filename)
    return msg.as_bytes()


def test_pdf_parts_accepts_real_pdfs_by_type_or_name() -> None:
    raw = _message(
        (PDF, "application", "pdf", "invoice.pdf"),
        (PDF + b"2", "application", "octet-stream", "Rechnung.PDF"),
        (b"plain", "text", "csv", "data.csv"),
    )
    payloads, problems = pdf_parts(raw, 10**6)
    assert payloads == [PDF, PDF + b"2"]
    assert problems == []


@pytest.mark.parametrize(
    ("data", "problem"),
    [
        (b"MZ\x90\x00 not a pdf", "is not a PDF"),
        (b"<html><script>alert(1)</script>", "is not a PDF"),
        (PDF + b"x" * 5000, "larger than"),
    ],
)
def test_pdf_parts_rejects_disguised_or_large_files(data: bytes, problem: str) -> None:
    raw = _message((data, "application", "pdf", "invoice.pdf"))
    payloads, problems = pdf_parts(raw, 4096)
    assert payloads == []
    assert any(problem in p for p in problems)


def test_pdf_parts_empty_attachment() -> None:
    raw = _message((b"", "application", "pdf", "empty.pdf"))
    payloads, problems = pdf_parts(raw, 4096)
    assert payloads == []
    assert problems == ["empty PDF attachment"]


@pytest.mark.parametrize(
    ("date", "domain", "expected_prefix"),
    [
        ("2026-05-01T10:00:00+00:00", "shop.example", "2026-05-01_shop.example_"),
        (None, None, "undated_unknown_"),
        ("garbage", "../../etc", "undated_etc_"),
        ("2026-05-01T10:00:00+00:00", "a/b\\c\x00d", "2026-05-01_a_b_c_d_"),
        ("2026-05-01T10:00:00+00:00", "...", "2026-05-01_unknown_"),
    ],
)
def test_receipt_file_names_are_safe(
    date: str | None, domain: str | None, expected_prefix: str
) -> None:
    name = receipt_file_name(date, domain, "ab" * 32)
    assert name.startswith(expected_prefix)
    assert name.endswith("_" + "ab" * 8 + ".pdf")
    assert os.sep not in name
    assert "/" not in name
    assert ".." not in name


def test_attachment_file_name_is_never_used(classified: Env, tmp_path: Path) -> None:
    """A hostile attachment name like ../../x.pdf must not influence the path."""
    db, box = classified
    raw = _message((PDF, "application", "pdf", "../../../../outside.pdf"))
    payloads, _ = pdf_parts(raw, 10**6)
    assert payloads == [PDF]
    out = tmp_path / "exports"
    _export(db, box, out)
    assert not (tmp_path / "outside.pdf").exists()
    assert all(p.parent == out for p in out.iterdir())


def test_disguised_pdf_is_recorded_as_checked(db, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    """A fake PDF does not block execution forever: it is checked once and reported."""
    from app.connectors.mock_backend import MockMailbox  # noqa: PLC0415
    from tests.executor.conftest import classify, resync  # noqa: PLC0415

    box = MockMailbox()
    box.add_folder("INBOX")
    raw = _message((b"MZ not a pdf", "application", "pdf", "invoice.pdf"))
    box.append("INBOX", raw.replace(b"Your invoice", b"Invoice 2026-17 attached"))
    resync(db, box)
    classify(db)
    assert len(pending_receipts(db, 1)) == 1
    report = _export(db, box, tmp_path / "exports")
    assert report.no_valid_pdf == 1
    assert report.exported == 0
    assert any("is not a PDF" in p for p in report.problems)
    assert pending_receipts(db, 1) == []
    outcome = db.execute("SELECT outcome, detail FROM receipt_checks").fetchone()
    assert outcome["outcome"] == "no_valid_pdf"
    assert "not a PDF" in outcome["detail"]
