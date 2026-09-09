from __future__ import annotations

import hashlib
import io
import json
import re
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from results_service import create_app
from results_service.database import utc_now
from results_service.security import hash_opaque_token, hash_password
from src.results import create_job_bundle, export_job


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _package(job_id: str = "job-001", *, wrong_checksum: bool = False, extra_entries=None) -> bytes:
    document = b"PK\x03\x04fake-docx-for-results-service"
    complete = json.dumps(
        {
            "language": "en",
            "console": "support",
            "subconsole": "faq",
            "sections": [
                {"section_id": "intro", "title": "<Introduction>", "questions": ["One?"]},
                {"section_id": "next", "title": "Next", "questions": ["Two?"]},
            ],
        },
        separators=(",", ":"),
    ).encode()
    manifest = {
        "schema_version": "1.0",
        "job_id": job_id,
        "status": "available",
        "created_at": "2026-09-09T10:00:00Z",
        "source": {"filename": "source.docx", "sha256": _digest(document), "size_bytes": len(document)},
        "counts": {"sections": 2, "questions": 2, "assets": 0},
        "artifacts": [
            {
                "type": "original_docx", "path": "source.docx", "size_bytes": len(document),
                "sha256": _digest(document),
            },
            {
                "type": "complete_json", "path": "complete.json", "size_bytes": len(complete),
                "sha256": "0" * 64 if wrong_checksum else _digest(complete), "records": 2,
            },
        ],
    }
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(f"{job_id}/manifest.json", json.dumps(manifest))
        archive.writestr(f"{job_id}/source.docx", document)
        archive.writestr(f"{job_id}/complete.json", complete)
        for name, value in extra_entries or []:
            archive.writestr(name, value)
    return output.getvalue()


@pytest.fixture()
def service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    storage = tmp_path / "storage"
    database = tmp_path / "catalog.sqlite3"
    monkeypatch.setenv("RESULTS_STORAGE_DIR", str(storage))
    monkeypatch.setenv("RESULTS_DB_PATH", str(database))
    monkeypatch.setenv("RESULTS_SECURE_COOKIES", "false")
    app = create_app()
    db = app.state.db
    with db.connect() as connection:
        admin = connection.execute(
            "INSERT INTO users(username, password_hash, role, created_at) VALUES (?, ?, 'admin', ?)",
            ("admin", hash_password("correct horse battery staple"), utc_now()),
        ).lastrowid
        user = connection.execute(
            "INSERT INTO users(username, password_hash, role, created_at) VALUES (?, ?, 'user', ?)",
            ("reader", hash_password("reader password long"), utc_now()),
        ).lastrowid
        connection.execute(
            "INSERT INTO api_tokens(name, token_hash, scopes, created_at) VALUES (?, ?, ?, ?)",
            ("publisher", hash_opaque_token("publish-secret"), "publish", utc_now()),
        )
        connection.execute(
            "INSERT INTO api_tokens(name, token_hash, scopes, created_at) VALUES (?, ?, ?, ?)",
            ("reader", hash_opaque_token("read-secret"), "read", utc_now()),
        )
        connection.commit()
    with TestClient(app) as client:
        yield client, app, storage, {"admin": admin, "user": user}


def _import(client: TestClient, package: bytes, token: str = "publish-secret"):
    return client.post(
        "/api/v1/jobs/import", content=package,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/zip"},
    )


def _login(client: TestClient, username: str, password: str):
    page = client.get("/login")
    csrf = re.search(r"name='csrf_token' value='([^']+)'", page.text).group(1)
    return client.post(
        "/login", data={"username": username, "password": password, "csrf_token": csrf},
        follow_redirects=False,
    )


def test_import_validates_and_persists_package(service):
    client, app, storage, _ = service
    package = _package()
    response = _import(client, package)
    assert response.status_code == 201
    assert response.json() == {"job_id": "job-001", "status": "available", "artifacts": 2}
    assert (storage / "jobs" / "job-001" / "manifest.json").is_file()
    assert (storage / "jobs" / "job-001" / "complete.json").is_file()
    assert (storage / "bundles" / "job-001.zip").read_bytes() == package
    with app.state.db.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0] == 2
        assert connection.execute("SELECT action FROM audit_events WHERE job_id = 'job-001'").fetchone()[0] == "job.import"
    duplicate = _import(client, _package())
    assert duplicate.status_code == 409
    assert duplicate.json()["error"]["code"] == "duplicate_job"


def test_accepts_streamed_multipart_upload(service):
    client, _app, storage, _ = service
    package = _package("multipart-job")
    response = client.post(
        "/api/v1/jobs/import",
        files={"file": ("job.zip", package, "application/zip")},
        headers={"Authorization": "Bearer publish-secret"},
    )
    assert response.status_code == 201
    assert response.json()["job_id"] == "multipart-job"
    assert (storage / "bundles" / "multipart-job.zip").read_bytes() == package


def test_imports_real_exporter_package_and_indexes_nested_metadata(service, tmp_path: Path):
    client, _app, _storage, _ = service
    source = tmp_path / "manual.docx"
    source.write_bytes(b"PK\x03\x04test-document")
    item = {
        "slug": "sec-login",
        "level": 2,
        "heading": "How do I log in?",
        "fragment_html": (
            '<section class="faq-item"><h2 class="faq-q">How do I log in?</h2>'
            '<div class="faq-a"><p>Use your credentials.</p></div></section>'
        ),
    }
    job_dir = tmp_path / "exported-job"
    export_job(
        job_dir,
        source,
        [item],
        [{"slug": "sec-login", "heading": item["heading"], "level": 2, "alternatives": []}],
        {"language": 2, "console": 10, "subconsole": 20},
        "exported-job",
    )
    bundle = create_job_bundle(job_dir)

    assert _import(client, bundle.read_bytes()).status_code == 201
    listing = client.get(
        "/api/v1/jobs?language=2&console=10&subconsole=20",
        headers={"Authorization": "Bearer read-secret"},
    )
    assert listing.status_code == 200
    assert listing.json()["total"] == 1
    assert listing.json()["items"][0]["job_id"] == "exported-job"

    assert _login(client, "admin", "correct horse battery staple").status_code == 303
    original = client.get("/results/exported-job/original")
    assert original.status_code == 200
    assert 'filename="manual.docx"' in original.headers["content-disposition"]


def test_health_is_available_without_authentication(service):
    client, _app, _storage, _ = service
    assert client.get("/health").json() == {"status": "healthy"}


def test_rejects_path_traversal_without_writing_outside_storage(service, tmp_path: Path):
    client, _app, storage, _ = service
    response = _import(client, _package(extra_entries=[("../escaped.txt", b"bad")]))
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "unsafe_path"
    assert not (tmp_path / "escaped.txt").exists()
    assert not any((storage / "jobs").iterdir())


def test_rejects_checksum_mismatch(service):
    client, app, storage, _ = service
    response = _import(client, _package(wrong_checksum=True))
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "checksum_mismatch"
    assert not any((storage / "jobs").iterdir())
    with app.state.db.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0


def test_token_scopes_and_authentication(service):
    client, _app, _storage, _ = service
    assert client.get("/api/v1/jobs").status_code == 401
    assert client.get("/api/v1/jobs", headers={"Authorization": "Bearer publish-secret"}).status_code == 401
    assert _import(client, _package(), token="read-secret").status_code == 401
    assert _import(client, _package()).status_code == 201
    response = client.get("/api/v1/jobs", headers={"Authorization": "Bearer read-secret"})
    assert response.status_code == 200
    assert response.json()["total"] == 1


def test_listing_detail_sections_and_downloads(service):
    client, _app, _storage, _ = service
    package = _package()
    assert _import(client, package).status_code == 201
    headers = {"Authorization": "Bearer read-secret"}
    listing = client.get("/api/v1/jobs?page=1&page_size=1&language=en", headers=headers)
    assert listing.status_code == 200
    assert listing.json()["items"][0]["job_id"] == "job-001"
    detail = client.get("/api/v1/jobs/job-001", headers=headers)
    assert detail.status_code == 200
    artifacts = detail.json()["artifacts"]
    assert len(artifacts) == 2
    sections = client.get("/api/v1/jobs/job-001/sections", headers=headers)
    assert [item["section_id"] for item in sections.json()["sections"]] == ["intro", "next"]
    section = client.get("/api/v1/jobs/job-001/sections/intro", headers=headers)
    assert section.json()["section"]["title"] == "<Introduction>"
    artifact_id = next(item["id"] for item in artifacts if item["path"] == "complete.json")
    assert client.get(f"/api/v1/jobs/job-001/artifacts/{artifact_id}", headers=headers).status_code == 200
    assert client.get("/api/v1/jobs/job-001/bundle", headers=headers).content == package


def test_browser_login_escapes_preview_and_admin_deletes(service):
    client, app, storage, _ = service
    assert _import(client, _package()).status_code == 201
    failed = _login(client, "admin", "wrong password")
    assert "Invalid username or password" in failed.text
    logged_in = _login(client, "admin", "correct horse battery staple")
    assert logged_in.status_code == 303
    page = client.get("/results/job-001")
    assert page.status_code == 200
    assert "&lt;Introduction&gt;" in page.text
    assert "<Introduction>" not in page.text
    assert client.get("/results/job-001/original").status_code == 200
    assert client.post("/results/job-001/delete", data={"csrf_token": "bad"}).status_code == 403
    assert (storage / "jobs" / "job-001").exists()
    csrf = re.findall(r"name='csrf_token' value='([^']+)'", page.text)[-1]
    deleted = client.post("/results/job-001/delete", data={"csrf_token": csrf}, follow_redirects=False)
    assert deleted.status_code == 303
    assert not (storage / "jobs" / "job-001").exists()
    assert not (storage / "bundles" / "job-001.zip").exists()
    with app.state.db.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
        assert connection.execute("SELECT action FROM audit_events WHERE job_id = 'job-001' ORDER BY id DESC").fetchone()[0] == "job.delete"


def test_non_admin_cannot_delete(service):
    client, _app, storage, _ = service
    assert _import(client, _package()).status_code == 201
    assert _login(client, "reader", "reader password long").status_code == 303
    assert client.post("/results/job-001/delete", data={"csrf_token": "bad"}).status_code == 403
    assert (storage / "jobs" / "job-001").exists()
