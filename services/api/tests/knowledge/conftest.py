"""Shared fixtures for knowledge tests: an owner session with an isolated blob store."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pyotp
import pytest
from fastapi.testclient import TestClient

from app.auth import service
from app.auth.deps import CSRF_HEADER
from app.auth.service import AuthKeys
from app.core.config import Settings
from app.main import create_app
from tests.auth.test_auth_api import OWNER, PASSWORD, SECRET_KEY, Env, _run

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
