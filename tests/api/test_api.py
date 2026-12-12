"""Local API: host, origin and token checks, security headers, and the review workflow."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.api.security import CSP, LocalGuard, allowed_hosts
from app.api.server import ApiDeps, guarded_app
from app.classifier.mock import MockProvider
from app.config import Settings, load_settings
from app.connectors.mock_generator import REFERENCE_NOW, generate_mailbox
from app.connectors.opener import MailboxOpener
from app.rules.ruleset import load_ruleset

TOKEN = "t" * 43
BASE = "http://127.0.0.1:8765"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    return load_settings(tmp_path / "absent.toml", data_dir=tmp_path / "data", **overrides)


def make_client(settings: Settings, ui_dir: Path | None = None) -> TestClient:
    opener = MailboxOpener(settings, "mock", None)
    deps = ApiDeps(
        settings=settings,
        account=opener.account,
        source="mock",
        open_mailbox=opener.open,
        ruleset=load_ruleset(),
        provider_factory=MockProvider,
        now=lambda: REFERENCE_NOW,
    )
    return TestClient(guarded_app(deps, token=TOKEN, ui_dir=ui_dir), base_url=BASE)


@pytest.fixture
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    monkeypatch.delenv("MAILSWEEPER_CONFIG", raising=False)
    result = make_settings(tmp_path)
    generate_mailbox(seed=7, count=120).to_mock_mailbox(result.data_dir / "mock").save()
    return result


@pytest.fixture
def client(settings: Settings) -> Iterator[TestClient]:
    with make_client(settings) as test_client:
        yield test_client


def post(client: TestClient, path: str, body: dict[str, Any] | None = None) -> Any:
    return client.post(path, json=body or {}, headers=AUTH)


# -- request checks ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer wrong"},
        {"Authorization": f"Basic {TOKEN}"},
        {"Authorization": TOKEN},
    ],
)
def test_token_is_required(client: TestClient, headers: dict[str, str]) -> None:
    response = client.get("/api/status", headers=headers)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert response.json() == {"detail": "missing or wrong session token"}


def test_bearer_scheme_is_case_insensitive(client: TestClient) -> None:
    assert (
        client.get("/api/status", headers={"Authorization": f"bearer {TOKEN}"}).status_code == 200
    )


@pytest.mark.parametrize(
    "host", ["evil.example:8765", "127.0.0.1:9999", "127.0.0.1", "192.168.1.10:8765", ""]
)
def test_unexpected_host_is_refused(client: TestClient, host: str) -> None:
    """DNS rebinding: a page on another name that resolves to 127.0.0.1 is refused."""
    response = client.get("/api/status", headers={**AUTH, "Host": host})
    assert response.status_code == 421


@pytest.mark.parametrize("host", ["localhost:8765", "127.0.0.1:8765"])
def test_loopback_host_names_are_accepted(client: TestClient, host: str) -> None:
    assert client.get("/api/status", headers={**AUTH, "Host": host}).status_code == 200


@pytest.mark.parametrize(
    "origin", ["http://evil.example", "http://127.0.0.1:9999", "https://127.0.0.1:8765", "null"]
)
def test_foreign_origin_is_refused(client: TestClient, origin: str) -> None:
    response = client.post("/api/refresh", json={}, headers={**AUTH, "Origin": origin})
    assert response.status_code == 403


def test_same_origin_is_accepted(client: TestClient) -> None:
    response = client.get("/api/status", headers={**AUTH, "Origin": BASE})
    assert response.status_code == 200


def test_state_changes_need_json(client: TestClient) -> None:
    response = client.post(
        "/api/refresh", content="use_llm=false", headers={**AUTH, "Content-Type": "text/plain"}
    )
    assert response.status_code == 415


def test_unknown_fields_are_rejected(client: TestClient) -> None:
    assert post(client, "/api/refresh", {"use_llm": False, "evil": 1}).status_code == 422


def test_security_headers_on_every_response(client: TestClient) -> None:
    for response in (
        client.get("/api/status", headers=AUTH),
        client.get("/api/status"),
        client.get("/", headers={"Host": "evil.example"}),
    ):
        assert response.headers["content-security-policy"] == CSP
        assert response.headers["x-frame-options"] == "DENY"
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["referrer-policy"] == "no-referrer"
        assert response.headers["cache-control"] == "no-store"
    assert "server" not in {k.lower() for k in client.get("/api/status", headers=AUTH).headers}


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
def test_no_interactive_docs(client: TestClient, path: str) -> None:
    assert client.get(path, headers=AUTH).status_code == 404


def test_short_tokens_are_refused() -> None:
    async def app(scope: Any, receive: Any, send: Any) -> None:  # pragma: no cover
        return None

    with pytest.raises(ValueError, match="too short"):
        LocalGuard(app, token="short", hosts=frozenset())


def test_allowed_hosts() -> None:
    assert allowed_hosts("127.0.0.1", 8765) == {"127.0.0.1:8765", "localhost:8765"}
    assert allowed_hosts("localhost", 1234) == {"127.0.0.1:1234", "localhost:1234"}
    assert allowed_hosts("::1", 8765) == {"[::1]:8765"}


def test_api_host_must_be_loopback(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="loopback"):
        make_settings(tmp_path, api={"host": "0.0.0.0"})  # noqa: S104 - the case under test
    with pytest.raises(ValueError, match="loopback"):
        make_settings(tmp_path, api={"host": "192.168.1.5"})


# -- workflow ---------------------------------------------------------------------------


def test_status_before_and_after_refresh(client: TestClient) -> None:
    before = client.get("/api/status", headers=AUTH).json()
    assert before["synced"] is False
    assert before["messages"] == 0
    assert client.get("/api/clusters", headers=AUTH).status_code == 409

    result = post(client, "/api/refresh").json()
    assert result["fetched"] > 0
    assert result["llm_calls"] > 0
    status = client.get("/api/status", headers=AUTH).json()
    assert status["synced"] is True
    assert status["counts"]["PROMO_NEWSLETTER"] > 0
    assert "AMBIGUOUS_SHOP" not in status["counts"]
    assert status["pending_receipts"] > 0

    rules_only = post(client, "/api/refresh", {"use_llm": False}).json()
    assert rules_only["llm_calls"] == 0
    assert rules_only["fetched"] == 0


def test_review_plan_execute_and_rollback(client: TestClient) -> None:  # noqa: PLR0915 - one scenario
    post(client, "/api/refresh")
    clusters = client.get("/api/clusters", headers=AUTH).json()
    cleanup = [c["id"] for c in clusters if c["action"] == "TRASH_BATCH"]
    protected = [c["id"] for c in clusters if c["action"] == "KEEP_PROTECTED"]
    assert cleanup
    assert protected
    filtered = client.get("/api/clusters?action=KEEP_PROTECTED", headers=AUTH).json()
    assert {c["id"] for c in filtered} == set(protected)
    assert client.get("/api/senders?limit=3", headers=AUTH).json()[0]["rank"] == 1

    refused = post(client, "/api/plans", {"cluster_ids": protected[:1]})
    assert refused.status_code == 400
    assert "protected" in refused.json()["detail"]
    assert post(client, "/api/plans", {"cluster_ids": []}).status_code == 422

    plan = post(client, "/api/plans", {"cluster_ids": cleanup}).json()
    assert plan["status"] == "draft"
    assert plan["integrity_ok"] is True
    assert sum(r["count"] for r in plan["rows"]) == plan["item_count"]
    plan_id = plan["id"]
    assert client.get(f"/api/plans/{plan_id}", headers=AUTH).json() == plan
    assert client.get("/api/plans/999", headers=AUTH).status_code == 404
    assert [p["id"] for p in client.get("/api/plans", headers=AUTH).json()] == [plan_id]

    dry = post(client, f"/api/plans/{plan_id}/execute").json()
    assert dry["dry_run"] is True
    assert dry["would_move"] == plan["item_count"]
    assert any("export-receipts" in b for b in dry["blockers"])

    blocked = post(
        client,
        f"/api/plans/{plan_id}/execute",
        {"dry_run": False, "confirm": plan["confirmation_code"]},
    )
    assert blocked.status_code == 409
    assert post(client, f"/api/plans/{999}/execute").status_code == 404

    exported = post(client, "/api/receipts/export").json()
    assert exported["exported"] > 0
    receipts = client.get("/api/receipts", headers=AUTH).json()
    assert receipts["pending"] == 0
    assert all(r["file"].endswith(".pdf") and "/" not in r["file"] for r in receipts["exported"])

    wrong = post(client, f"/api/plans/{plan_id}/execute", {"dry_run": False, "confirm": "x"})
    assert wrong.status_code == 409
    assert "confirmation" in wrong.json()["detail"]

    done = post(
        client,
        f"/api/plans/{plan_id}/execute",
        {"dry_run": False, "confirm": plan["confirmation_code"]},
    ).json()
    assert done["moved"] == plan["item_count"]
    batch_id = done["batch_id"]
    batches = client.get("/api/batches", headers=AUTH).json()
    assert batches[0]["status"] == "done"
    assert batches[0]["receipt_gate"] == "passed"
    status = client.get("/api/status", headers=AUTH).json()
    assert "PROMO_NEWSLETTER" not in status["counts"]  # moved messages are not classified

    preview = post(client, f"/api/batches/{batch_id}/rollback").json()
    assert preview["would_restore"] == done["moved"]
    restored = post(client, f"/api/batches/{batch_id}/rollback", {"dry_run": False}).json()
    assert restored["restored"] == done["moved"]
    assert restored["failed"] == 0
    again = post(client, f"/api/batches/{batch_id}/rollback", {"dry_run": False}).json()
    assert again["already_rolled_back"] is True
    assert post(client, "/api/batches/77/rollback").status_code == 409

    assert post(client, "/api/recover").json() == {
        "batches": 0,
        "confirmed_moved": 0,
        "not_moved": 0,
        "lost": 0,
    }


def test_recover_resyncs_after_an_interrupted_batch(client: TestClient, settings: Settings) -> None:
    from app.db.connection import connect  # noqa: PLC0415

    post(client, "/api/refresh")
    clusters = client.get("/api/clusters?action=TRASH_BATCH", headers=AUTH).json()
    plan = post(client, "/api/plans", {"cluster_ids": [clusters[0]["id"]]}).json()
    conn = connect(settings.db_path)
    try:
        conn.execute(
            "INSERT INTO batches (plan_id, account_id, status, receipt_gate, started_at) "
            "VALUES (?, 1, 'running', 'skipped', '2026-06-01T00:00:00+00:00')",
            (plan["id"],),
        )
    finally:
        conn.close()
    assert client.get("/api/status", headers=AUTH).json()["interrupted_batches"] == 1
    assert post(client, "/api/recover").json()["batches"] == 1
    assert client.get("/api/status", headers=AUTH).json()["interrupted_batches"] == 0


def test_mailbox_errors_become_502(settings: Settings, tmp_path: Path) -> None:
    broken = settings.model_copy(update={"data_dir": tmp_path / "elsewhere"})
    with make_client(broken) as client:
        response = post(client, "/api/refresh")
    assert response.status_code == 502


def test_trash_target(settings: Settings) -> None:
    trash = settings.model_copy(
        update={"cleanup": settings.cleanup.model_copy(update={"target": "trash"})}
    )
    with make_client(trash) as client:
        post(client, "/api/refresh")
        clusters = client.get("/api/clusters?action=TRASH_BATCH", headers=AUTH).json()
        plan = post(client, "/api/plans", {"cluster_ids": [clusters[0]["id"]]}).json()
    assert plan["cleanup_folder"] == "Trash"


def test_ui_files_are_served_without_token(settings: Settings, tmp_path: Path) -> None:
    ui = tmp_path / "ui"
    ui.mkdir()
    (ui / "index.html").write_text("<!doctype html><title>MailSweeper</title>")
    with make_client(settings, ui_dir=ui) as client:
        page = client.get("/")
        assert page.status_code == 200
        assert "MailSweeper" in page.text
        assert page.headers["content-security-policy"] == CSP
        assert client.get("/api/status").status_code == 401
    with make_client(settings) as client:
        assert client.get("/").status_code == 404
