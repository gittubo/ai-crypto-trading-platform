"""Knowledge source upload, listing and deletion through the HTTP app (PostgreSQL)."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pyotp
import pytest
from fastapi.testclient import TestClient

from app.auth import service
from app.auth.deps import CSRF_HEADER
from app.auth.service import AuthKeys, Scope
from app.core.config import Settings
from app.knowledge.blobs import LocalBlobStore
from app.main import create_app
from tests.auth.test_auth_api import OWNER, PASSWORD, SECRET_KEY, Env, _run
from tests.conftest import requires_db

pytestmark = requires_db

PDF = b"%PDF-1.4\n% minimal test document\n%%EOF\n"
FORM = {"title": "My notes", "rights_basis": "own_work", "allow_ai_processing": "false"}


class KEnv(Env):
    blobs: Path
    csrf: str = ""

    def owner_login(self) -> None:
        response = self.login()
        assert response.status_code == 200, response.text
        self.csrf = response.json()["csrf_token"]

    def upload(
        self,
        content: bytes,
        filename: str = "notes.txt",
        data: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        return self.client.post(
            "/knowledge/sources",
            data=FORM if data is None else data,
            files={"file": (filename, content, "application/octet-stream")},
            headers={CSRF_HEADER: self.csrf} if headers is None else headers,
        )

    def blob_files(self) -> list[Path]:
        return [p for p in self.blobs.rglob("*") if p.is_file() and p.parent.name != "tmp"]


@pytest.fixture
def kenv(
    migrated_db_url: str, make_settings: Callable[..., Settings], tmp_path: Path
) -> Iterator[KEnv]:
    keys = AuthKeys(SECRET_KEY)
    _, uri = _run(
        lambda conn: service.create_owner(conn, keys, name=OWNER, password=PASSWORD),
        migrated_db_url,
    )
    settings = make_settings(
        database_url=migrated_db_url,
        app_secret_key=SECRET_KEY,
        blob_storage_dir=tmp_path / "blobs",
        max_upload_bytes=4096,
    )
    app = create_app(settings)
    with TestClient(app, base_url="https://testserver") as client:
        e = KEnv(migrated_db_url, client, pyotp.parse_uri(uri))  # type: ignore[arg-type]
        e.blobs = tmp_path / "blobs"
        yield e
        e.sync.dispose()


def test_upload_pdf_text_markdown_records_provenance(kenv: KEnv) -> None:
    kenv.owner_login()
    for content, name, kind, media in (
        (PDF, "course.pdf", "pdf", "application/pdf"),
        ("Plain notes, naïve café ✓\n".encode(), "notes.txt", "text", "text/plain"),
        (b"# Heading\n", "summary.MD", "markdown", "text/markdown"),
    ):
        response = kenv.upload(content, name)
        assert response.status_code == 201, response.text
        body = response.json()
        assert body["duplicate"] is False
        src = body["source"]
        assert (src["source_kind"], src["media_type"]) == (kind, media)
        assert src["blob_sha256"] == hashlib.sha256(content).hexdigest()
        assert src["size_bytes"] == len(content)
        assert src["rights_basis"] == "own_work"
        assert src["allow_ai_processing"] is False
        assert src["status"] == "uploaded"
        stored = LocalBlobStore(kenv.blobs).path(src["blob_sha256"])
        assert stored.read_bytes() == content
        assert stored.stat().st_mode & 0o777 == 0o440
    assert kenv.audit_actions().count("knowledge.source_uploaded") == 3
    assert not list((kenv.blobs / "tmp").iterdir())  # no temp files left behind


def test_allow_ai_processing_must_be_stated(kenv: KEnv) -> None:
    kenv.owner_login()
    missing = {k: v for k, v in FORM.items() if k != "allow_ai_processing"}
    assert kenv.upload(b"text", data=missing).status_code == 422
    assert kenv.upload(b"text", data={**FORM, "allow_ai_processing": "yes"}).status_code == 422
    assert kenv.upload(b"text", data={**FORM, "rights_basis": "found_online"}).status_code == 422
    ok = kenv.upload(b"text", data={**FORM, "allow_ai_processing": "true"})
    assert ok.status_code == 201 and ok.json()["source"]["allow_ai_processing"] is True


@pytest.mark.parametrize(
    ("content", "filename"),
    [
        (b"MZ\x90\x00binary", "tool.exe"),
        (b"\xff\xfe\x00bad", "notes.txt"),  # not UTF-8
        (b"text\x00with nul", "notes.md"),
        (b"<html></html>", "page.html"),
        (b"plain", "no_extension"),
    ],
)
def test_unsupported_content_is_rejected_and_nothing_kept(
    kenv: KEnv, content: bytes, filename: str
) -> None:
    kenv.owner_login()
    response = kenv.upload(content, filename)
    assert response.status_code == 415, response.text
    assert kenv.blob_files() == []
    assert kenv.sql("SELECT count(*) FROM knowledge_sources").scalar_one() == 0


def test_size_limits(kenv: KEnv) -> None:
    kenv.owner_login()
    # Declared length far above the limit: refused before the body is parsed.
    huge = kenv.upload(b"x" * (4096 + 70 * 1024))
    assert huge.status_code == 413
    # Within the multipart allowance but over the file limit: refused while streaming.
    over = kenv.upload(b"x" * 5000)
    assert over.status_code == 413
    assert kenv.upload(b"").status_code == 422
    assert kenv.blob_files() == []


def test_content_length_required(kenv: KEnv) -> None:
    kenv.owner_login()

    def body() -> Iterator[bytes]:
        yield b"--x\r\n"

    response = kenv.client.post(
        "/knowledge/sources",
        content=body(),
        headers={CSRF_HEADER: kenv.csrf, "Content-Type": "multipart/form-data; boundary=x"},
    )
    assert response.status_code == 411


def test_duplicate_upload_returns_existing_source(kenv: KEnv) -> None:
    kenv.owner_login()
    first = kenv.upload(PDF, "a.pdf")
    second = kenv.upload(PDF, "b.pdf", data={**FORM, "title": "Other"})
    assert first.status_code == 201 and second.status_code == 200
    assert second.json()["duplicate"] is True
    assert second.json()["source"]["id"] == first.json()["source"]["id"]
    assert kenv.sql("SELECT count(*) FROM knowledge_sources").scalar_one() == 1


def test_filename_is_sanitised(kenv: KEnv) -> None:
    kenv.owner_login()
    response = kenv.upload(b"notes", "../../etc/evil‮.txt")
    assert response.status_code == 201, response.text
    name = response.json()["source"]["original_filename"]
    assert "/" not in name and ".." not in name and "‮" not in name


def test_upload_requires_owner_session_and_csrf(kenv: KEnv) -> None:
    assert kenv.upload(b"text", headers={}).status_code == 401
    kenv.owner_login()
    assert kenv.upload(b"text", headers={}).status_code == 403
    assert kenv.blob_files() == []


def test_agent_with_read_scope_can_list_but_not_change(kenv: KEnv) -> None:
    kenv.owner_login()
    created = kenv.upload(PDF, "a.pdf").json()["source"]
    token = _run(
        lambda conn: service.create_agent_token(
            conn,
            agent_name="researcher",
            scopes=frozenset({Scope.KNOWLEDGE_READ, Scope.KNOWLEDGE_WRITE}),
            ttl=timedelta(days=1),
            now=datetime.now(UTC),
        ),
        kenv.url,
    )
    kenv.client.cookies.clear()
    auth = {"Authorization": f"Bearer {token}"}
    listed = kenv.client.get("/knowledge/sources", headers=auth)
    assert listed.status_code == 200 and [s["id"] for s in listed.json()] == [created["id"]]
    assert kenv.client.get(f"/knowledge/sources/{created['id']}", headers=auth).status_code == 200
    # Upload and delete are owner-only, whatever scopes an agent holds.
    assert kenv.upload(PDF, "b.pdf", headers=auth).status_code == 403
    gone = kenv.client.delete(f"/knowledge/sources/{created['id']}", headers=auth)
    assert gone.status_code == 403
    assert kenv.client.get("/knowledge/sources").status_code == 401


def test_delete_removes_row_and_blob(kenv: KEnv) -> None:
    kenv.owner_login()
    src = kenv.upload(PDF, "a.pdf").json()["source"]
    assert len(kenv.blob_files()) == 1
    url = f"/knowledge/sources/{src['id']}"
    assert kenv.client.delete(url).status_code == 403  # CSRF required
    assert kenv.client.delete(url, headers={CSRF_HEADER: kenv.csrf}).status_code == 204
    assert kenv.client.get(url).status_code == 404
    assert kenv.blob_files() == []
    assert "knowledge.source_deleted" in kenv.audit_actions()
    assert kenv.client.delete(url, headers={CSRF_HEADER: kenv.csrf}).status_code == 404


def test_blob_paths_cannot_escape_root(tmp_path: Path) -> None:
    store = LocalBlobStore(tmp_path)
    for bad in ("../" + "a" * 61, "A" * 64, "a" * 63, ""):
        with pytest.raises(ValueError, match="invalid blob id"):
            store.path(bad)
