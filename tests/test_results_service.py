from __future__ import annotations

import base64
import hashlib
import io
import json
import re
import sqlite3
import zipfile
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from results_service import create_app
from results_service.database import Database, utc_now
from results_service.security import hash_opaque_token, hash_password
from src.results import create_job_bundle, export_job
from src.results.pio import export_pio_job, pio_options


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _pio_package(tmp_path, *, database="oracle", status="ACTIVE", mutate_manifest=None, mutate_intents=None):
    job_id = uuid.uuid4().hex
    source = tmp_path / "pio-source.docx"
    source.write_bytes(b"PK-example-docx")
    image = b"\x89PNG\r\n\x1a\npio-image"
    uri = "data:image/png;base64," + base64.b64encode(image).decode()
    item = {"slug": "topic", "heading": "Example topic", "level": 2, "fragment_html": f'<div class="faq-a"><p>Useful answer</p><img src="{uri}"></div>'}
    row = {"slug": "topic", "heading": "Example topic", "level": 2, "alternatives": ["How does it work?"]}
    options = pio_options(filename=source.name, created_by="Author", country_code=400, inst_code=1, bank_map_code="CAP", package_database=database, intent_status=status)
    root = tmp_path / job_id
    export_pio_job(root, source, [item], [row], {"console": 6, "subconsole": 0, "lang": 2}, job_id, options)
    manifest = json.loads((root / "manifest.json").read_text("utf-8"))
    if mutate_intents:
        intents = [json.loads(line) for line in (root / "intents.jsonl").read_text("utf-8").splitlines()]
        mutate_intents(intents)
        data = ("\n".join(json.dumps(i) for i in intents) + "\n").encode()
        (root / "intents.jsonl").write_bytes(data)
        manifest["files"]["intents.jsonl"] = {"size": len(data), "sha256": _digest(data)}
    if mutate_manifest:
        mutate_manifest(manifest)
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return job_id, create_job_bundle(root).read_bytes(), image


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


def _v2_package(
    job_id: str = "v2-job",
    *,
    product: str = "BANKBI",
    with_asset: bool = True,
    image_mode: str | None = None,
    answer_html: str | None = None,
    mutate_document=None,
    mutate_manifest=None,
) -> bytes:
    source = b"PK\x03\x04v2-source-document"
    asset = b"\x89PNG\r\n\x1a\nv2-image"
    asset_path = f"assets/{_digest(asset)}.png"
    if answer_html is None:
        if image_mode == "base64":
            encoded = base64.b64encode(asset).decode("ascii")
            answer_html = (
                '<div><p>Safe &amp; useful</p>'
                f'<img src="data:image/png;base64,{encoded}"></div>'
            )
        else:
            answer_html = f'<div><p>Safe &amp; useful</p><img src="{asset_path}"></div>' if with_asset else "<p>Safe answer</p>"
    metadata = {"product": product, "console": 10, "subconsole": 20, "lang": 2, "answers_to": "OTH"}
    if image_mode is not None:
        metadata["image_mode"] = image_mode
    question = {
        "ID": 1, "PRODUCT": product, "COUNTRY_CODE": 0, "INST_CODE": 0,
        "LANG_ID": 2, "CONSOLE_CODE": 10, "SUB_CONSOLE_CODE": 20,
        "BANK_MAP_CODE": "0", "QUESTION_TEXT": "How does this work?",
        "VECTOR_CSV": "0", "HIT_COUNT": 0, "ANSWER_ID": 1,
    }
    answer = {
        "ID": 1, "PRODUCT": product, "CONSOLE_CODE": 10, "SUB_CONSOLE_CODE": 20,
        "COUNTRY_CODE": 0, "INST_CODE": 0, "BANK_MAP_CODE": "0",
        "ANSWER_TEXT_AR": None, "CREATED_AT": "2026-09-09T10:00:00Z",
        "ANSWER_TEXT_OTH": answer_html, "LANG_ID": 2, "questions": [question],
    }
    document = {"recordset": [answer]}
    if mutate_document:
        mutate_document(document)
    complete = json.dumps(document, separators=(",", ":"), ensure_ascii=False).encode()
    files = {"source/original.docx": source, "complete/result.json": complete}
    if with_asset:
        files[asset_path] = asset
    artifacts = [
        {"type": "source", "path": "source/original.docx", "size_bytes": len(source), "sha256": _digest(source)},
        {"type": "complete", "path": "complete/result.json", "size_bytes": len(complete), "sha256": _digest(complete), "records": len(document["recordset"])},
    ]
    if with_asset:
        artifacts.append({"type": "asset", "path": asset_path, "size_bytes": len(asset), "sha256": _digest(asset)})
    manifest = {
        "schema_version": "2.0", "job_id": job_id, "status": "available", "id_scope": "job",
        "created_at": "2026-09-09T10:00:00Z", "product": product, "metadata": metadata,
        "source": {"filename": "manual.docx", "sha256": _digest(source), "size_bytes": len(source)},
        "counts": {"answers": len(document["recordset"]), "questions": sum(len(item["questions"]) for item in document["recordset"]), "assets": int(with_asset), "artifacts": len(artifacts)},
        "artifacts": artifacts,
    }
    if mutate_manifest:
        mutate_manifest(manifest)
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(f"{job_id}/manifest.json", json.dumps(manifest))
        for name, value in files.items():
            archive.writestr(f"{job_id}/{name}", value)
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


def test_migrates_existing_v1_catalog_in_place(tmp_path: Path):
    path = tmp_path / "old.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.executescript(
            """
            CREATE TABLE jobs (
                job_id TEXT PRIMARY KEY, created_at TEXT NOT NULL, imported_at TEXT NOT NULL,
                source_filename TEXT NOT NULL, source_sha256 TEXT NOT NULL,
                source_size_bytes INTEGER NOT NULL, sections_count INTEGER NOT NULL,
                questions_count INTEGER NOT NULL, assets_count INTEGER NOT NULL,
                language TEXT, console TEXT, subconsole TEXT, manifest_json TEXT NOT NULL,
                complete_artifact_id INTEGER
            );
            INSERT INTO jobs VALUES (
                'legacy', '2026-01-01T00:00:00Z', '2026-01-02T00:00:00Z', 'old.docx',
                'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', 12,
                3, 4, 0, 'en', '10', '20', '{}', NULL
            );
            """
        )
    Database(path).initialize()
    with sqlite3.connect(path) as connection:
        connection.row_factory = sqlite3.Row
        row = connection.execute("SELECT * FROM jobs WHERE job_id = 'legacy'").fetchone()
        assert row["sections_count"] == 3
        assert row["schema_version"] == "1.0"
        assert row["product"] is None
        assert row["answers_count"] is None
        assert row["compilation_metadata_json"] == "{}"
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 5
        indexes = {item[1] for item in connection.execute("PRAGMA index_list(jobs)")}
        assert "jobs_product_dimensions_idx" in indexes


def test_imports_strict_v2_and_filters_product(service):
    client, app, storage, _ = service
    assert _import(client, _v2_package("bank-job", product="BANKBI")).status_code == 201
    assert _import(client, _v2_package("bpm-job", product="BPM", with_asset=False)).status_code == 201
    headers = {"Authorization": "Bearer read-secret"}
    listing = client.get("/api/v1/jobs?product=BANKBI", headers=headers)
    assert listing.status_code == 200
    assert [item["job_id"] for item in listing.json()["items"]] == ["bank-job"]
    item = listing.json()["items"][0]
    assert item["schema_version"] == "2.0"
    assert item["product"] == "BANKBI"
    assert item["counts"] == {"answers": 1, "questions": 1, "assets": 1}
    with app.state.db.connect() as connection:
        row = connection.execute("SELECT * FROM jobs WHERE job_id = 'bank-job'").fetchone()
        assert row["answers_count"] == 1
        assert row["sections_count"] == 0
    assert (storage / "jobs" / "bpm-job" / "complete" / "result.json").is_file()


def test_rejects_malformed_v2_records_counts_and_assets(service):
    client, app, storage, _ = service

    def answer(document):
        return document["recordset"][0]

    cases = [
        ("bad-id", lambda doc: (answer(doc).__setitem__("ID", 2), answer(doc)["questions"][0].__setitem__("ANSWER_ID", 2)), None, True, "invalid_ids"),
        ("bad-join", lambda doc: answer(doc)["questions"][0].__setitem__("ANSWER_ID", 2), None, True, "invalid_join"),
        ("bad-dimension", lambda doc: answer(doc)["questions"][0].__setitem__("LANG_ID", 3), None, True, "dimension_mismatch"),
        ("bad-zero", lambda doc: answer(doc).__setitem__("COUNTRY_CODE", 1), None, True, "dimension_mismatch"),
        ("bad-question", lambda doc: answer(doc)["questions"][0].__setitem__("QUESTION_TEXT", "x" * 1001), None, True, "invalid_recordset"),
        ("bad-count", None, lambda manifest: manifest["counts"].__setitem__("questions", 2), True, "count_mismatch"),
        ("bad-asset-count", None, lambda manifest: manifest["counts"].__setitem__("assets", 0), True, "count_mismatch"),
        ("source-records", None, lambda manifest: manifest["artifacts"][0].__setitem__("records", None), True, "invalid_manifest"),
        ("bad-image-mode", None, lambda manifest: manifest["metadata"].__setitem__("image_mode", "other"), True, "invalid_manifest"),
    ]
    for job_id, mutate_document, mutate_manifest, with_asset, code in cases:
        response = _import(
            client,
            _v2_package(
                job_id,
                with_asset=with_asset,
                mutate_document=mutate_document,
                mutate_manifest=mutate_manifest,
            ),
        )
        assert response.status_code == 400, job_id
        assert response.json()["error"]["code"] == code, job_id

    for job_id, source in (
        ("undeclared-asset", '<img src="assets/missing.png">'),
        ("traversal-asset", '<img src="assets/../secret.png">'),
        ("absolute-asset", '<img src="/assets/secret.png">'),
        ("inline-asset", '<img src="data:image/png;base64,YQ==">'),
        ("remote-asset", '<img src="https://example.test/image.png">'),
    ):
        response = _import(client, _v2_package(job_id, with_asset=False, answer_html=source))
        assert response.status_code == 400
        assert response.json()["error"]["code"] in {"undeclared_asset_reference", "unsafe_path", "unsafe_asset_reference"}

    malformed_base64 = _import(
        client,
        _v2_package(
            "bad-base64",
            with_asset=False,
            image_mode="base64",
            answer_html='<img src="data:image/png;base64,not-valid!">',
        ),
    )
    assert malformed_base64.status_code == 400
    assert malformed_base64.json()["error"]["code"] == "invalid_base64_image"

    remote_base64 = _import(
        client,
        _v2_package(
            "remote-base64",
            with_asset=False,
            image_mode="base64",
            answer_html='<img src="https://example.test/image.png">',
        ),
    )
    assert remote_base64.status_code == 400
    assert remote_base64.json()["error"]["code"] == "invalid_base64_image"

    base64_with_asset = _import(
        client,
        _v2_package("base64-with-asset", image_mode="base64"),
    )
    assert base64_with_asset.status_code == 400
    assert base64_with_asset.json()["error"]["code"] == "invalid_manifest"

    with app.state.db.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
    assert not any((storage / "jobs").iterdir())


def test_imports_inline_base64_and_redacts_portal_preview(service):
    client, _app, storage, _ = service
    package = _v2_package(
        "inline-base64", with_asset=False, image_mode="base64"
    )

    assert _import(client, package).status_code == 201
    manifest = json.loads(
        (storage / "jobs" / "inline-base64" / "manifest.json").read_text("utf-8")
    )
    assert manifest["metadata"]["image_mode"] == "base64"
    assert manifest["counts"]["assets"] == 0
    assert not (storage / "jobs" / "inline-base64" / "assets").exists()

    headers = {"Authorization": "Bearer read-secret"}
    recordset = client.get(
        "/api/v2/jobs/inline-base64/recordset", headers=headers
    ).json()["recordset"]
    source = recordset[0]["ANSWER_TEXT_OTH"]
    payload = source.split("base64,", 1)[1].split('"', 1)[0]
    assert base64.b64decode(payload) == b"\x89PNG\r\n\x1a\nv2-image"

    assert _login(client, "admin", "correct horse battery staple").status_code == 303
    page = client.get("/results/inline-base64")
    assert page.status_code == 200
    assert "[data omitted]" in page.text
    assert payload not in page.text


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("database,status", [("oracle", "ACTIVE"), ("sql_server", "DRAFT"), ("oracle", "INACTIVE")])
def test_pio_import_api_portal_downloads_and_compatibility(service, tmp_path, database, status, wrapped):
    client, _app, storage, _ = service
    job_id, package, image = _pio_package(tmp_path, database=database, status=status)
    if wrapped:
        output = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(package)) as source, zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as target:
            for name in source.namelist():
                target.writestr(f"{job_id}/{name}", source.read(name))
        package = output.getvalue()
    response = _import(client, package)
    assert response.status_code == 201, response.text
    headers = {"Authorization": "Bearer read-secret"}
    assert client.get(f"/api/pio/jobs/{job_id}/intents").status_code == 401
    response = client.get(f"/api/pio/jobs/{job_id}/intents", headers=headers)
    assert response.status_code == 200
    intent = response.json()["intents"][0]
    assert intent["status"] == status
    assert intent["console_code"] == 6
    assert intent["sub_console_code"] == 0
    assert intent["phrases"][0] == {"lang": 2, "text": "Example topic"}
    assert client.get(f"/api/pio/jobs/{job_id}/intents/{intent['key']}", headers=headers).json()["intent"] == intent
    assert client.get(f"/api/pio/jobs/{job_id}/intents/missing", headers=headers).status_code == 404
    detail = client.get(f"/api/v1/jobs/{job_id}", headers=headers).json()
    assert detail["format"] == "pio-chatbot-faq"
    assert detail["source"]["database"] == database
    assert detail["source"]["schema"] == ("UNI_REPOS" if database == "oracle" else "")
    assert detail["counts"] == {"intents": 1, "phrases": 2, "answers": 1, "assets": 1}
    listing = client.get("/api/v1/jobs", headers=headers).json()["items"]
    assert listing[0]["counts"] == detail["counts"]
    manifest_response = client.get(f"/api/v1/jobs/{job_id}/manifest", headers=headers)
    manifest = manifest_response.json()
    assert "schema_version" not in manifest and "job_id" not in manifest
    for artifact in detail["artifacts"]:
        download = client.get(f"/api/v1/jobs/{job_id}/artifacts/{artifact['id']}", headers=headers)
        assert download.status_code == 200
        assert _digest(download.content) == artifact["sha256"]
        if artifact["type"] == "intents":
            assert json.loads(download.content.decode().strip()) == intent
    asset = next(path for path in manifest["files"] if path.startswith("assets/"))
    assert client.get(f"/api/pio/jobs/{job_id}/{asset}", headers=headers).content == image
    assert client.get(f"/api/v1/jobs/{job_id}/bundle", headers=headers).content == package
    assert client.get(f"/api/v2/jobs/{job_id}/recordset", headers=headers).status_code == 409
    assert client.get(f"/api/v1/jobs/{job_id}/sections", headers=headers).status_code == 409
    assert (storage / "jobs" / job_id / "intents.jsonl").is_file()
    assert not (storage / "jobs" / job_id / "source").exists()
    assert _import(client, package).status_code == 409
    assert _login(client, "admin", "correct horse battery staple").status_code == 303
    page = client.get(f"/results/{job_id}")
    assert page.status_code == 200
    assert "Intents in source order" in page.text
    assert "Example topic" in page.text and status in page.text
    assert "Download original DOCX" not in page.text


def test_flat_zip_layout_is_only_allowed_for_pio_and_rejects_mixed_content(service, tmp_path):
    client, _app, storage, _ = service
    for package in (_package("legacy-flat"), _v2_package("v2-flat")):
        flat = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(package)) as source, zipfile.ZipFile(flat, "w", zipfile.ZIP_DEFLATED) as target:
            for name in source.namelist():
                target.writestr(name.split("/", 1)[1], source.read(name))
        response = _import(client, flat.getvalue())
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "invalid_layout"
    _, package, _ = _pio_package(tmp_path)
    mixed = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(package)) as source, zipfile.ZipFile(mixed, "w", zipfile.ZIP_DEFLATED) as target:
        for name in source.namelist():
            target.writestr(name, source.read(name))
        target.writestr("unexpected/manifest.json", source.read("manifest.json"))
    response = _import(client, mixed.getvalue())
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_package"
    assert not any((storage / "jobs").iterdir())


def test_pio_rejects_invalid_contracts_without_publication(service, tmp_path):
    client, _app, storage, _ = service
    cases = [
        (lambda m: m["source"].__setitem__("schema", "wrong"), None),
        (lambda m: m["source"].__setitem__("database", "unknown"), None),
        (lambda m: m["counts"].__setitem__("phrases", 99), None),
        (lambda m: m["counts"].__setitem__("assets", 0), None),
        (lambda m: m["files"]["intents.jsonl"].__setitem__("sha256", "0" * 64), None),
        (lambda m: m["files"]["intents.jsonl"].__setitem__("size", 0), None),
        (lambda m: m["files"].__setitem__("../secret", {"size": 0, "sha256": "0" * 64}), None),
        (None, lambda items: items[0].__setitem__("status", "unknown")),
        (None, lambda items: items[0].__setitem__("title", "x" * 501)),
        (None, lambda items: items[0].__setitem__("key", "not-a-key")),
        (None, lambda items: items.append(items[0].copy())),
        (None, lambda items: items[0]["phrases"][0].__setitem__("text", "x" * 1001)),
        (None, lambda items: items[0]["phrases"][0].__setitem__("lang", True)),
        (None, lambda items: items[0]["answers"].__setitem__("3", "<p>Unknown language</p>")),
    ]
    for source in (
        '<img src="https://example.test/image.png">',
        '<img src="data:image/png;base64,YQ==">',
        '<img src="assets/missing.png">', '<img>',
        '<img src="cb-asset-sha:' + "0" * 64 + '">',
    ):
        cases.append((None, lambda items, source=source: items[0]["answers"].__setitem__("2", source)))
    for mutate_manifest, mutate_intents in cases:
        _, package, _ = _pio_package(tmp_path, mutate_manifest=mutate_manifest, mutate_intents=mutate_intents)
        response = _import(client, package)
        assert response.status_code == 400, response.text
        assert response.json()["error"]["code"] != "invalid_zip"
    assert not any((storage / "jobs").iterdir())


def test_pio_import_accepts_language_variants_under_one_intent(service, tmp_path):
    client, _app, _storage, _ = service

    def bilingual(items):
        items[0]["answers"]["1"] = "<p>Arabic answer variant</p>"
        items[0]["phrases"].append({"lang": 1, "text": "Arabic phrase variant"})

    def counts(manifest):
        manifest["counts"].update({"answers": 2, "phrases": 3})

    job_id, package, _ = _pio_package(tmp_path, mutate_intents=bilingual, mutate_manifest=counts)
    response = _import(client, package)
    assert response.status_code == 201, response.text
    result = client.get(f"/api/pio/jobs/{job_id}/intents", headers={"Authorization": "Bearer read-secret"})
    assert set(result.json()["intents"][0]["answers"]) == {"1", "2"}
    metadata = client.get(f"/api/v1/jobs/{job_id}", headers={"Authorization": "Bearer read-secret"}).json()
    assert metadata["source_language"] is None
    assert metadata["content_languages"] == [1, 2]
    assert metadata["translation_status"] == "unknown"


@pytest.mark.parametrize("source_language", [1, 2])
def test_pio_compilation_provenance_preserves_direction_and_language_filters(service, tmp_path, source_language):
    from src.results.metadata import METADATA_HEADER, read_bundle_metadata, write_bundle_metadata

    client, _app, storage, _ = service

    def bilingual(items):
        items[0]["answers"]["1"] = "<p>إجابة عربية</p>"
        items[0]["phrases"].append({"lang": 1, "text": "سؤال عربي؟"})

    job_id, package, _ = _pio_package(tmp_path, mutate_intents=bilingual, mutate_manifest=lambda m: m["counts"].update({"answers": 2, "phrases": 3}))
    bundle = tmp_path / f"{job_id}.zip"
    bundle.write_bytes(package)
    write_bundle_metadata(bundle, source_language, True)
    provenance = read_bundle_metadata(bundle)
    response = client.post("/api/v1/jobs/import", content=package, headers={
        "Authorization": "Bearer publish-secret", "Content-Type": "application/zip",
        METADATA_HEADER: json.dumps(provenance),
    })
    assert response.status_code == 201, response.text
    metadata = client.get(f"/api/v1/jobs/{job_id}", headers={"Authorization": "Bearer read-secret"}).json()
    assert metadata["source_language"] == source_language
    assert metadata["language"] == str(source_language)
    assert metadata["content_languages"] == [1, 2]
    assert metadata["translation_requested"] is True
    assert metadata["translation_status"] == "complete"
    assert (storage / "bundles" / f"{job_id}.zip").read_bytes() == package
    for language in (1, 2):
        result = client.get(f"/api/v1/jobs?language={language}", headers={"Authorization": "Bearer read-secret"})
        assert result.json()["total"] == 1
    _login(client, "reader", "reader password long")
    assert ("English original + Arabic translation" if source_language == 2 else "Arabic original + English translation") in client.get("/results").text


def test_pio_retains_document_term_approval_audit_without_changing_downloads(service, tmp_path):
    from src.results.metadata import METADATA_HEADER, read_bundle_metadata, write_bundle_metadata

    client, _app, storage, _ = service

    def bilingual(items):
        items[0]["answers"]["1"] = "<p>إجابة عربية Example topic</p>"
        items[0]["phrases"].append({"lang": 1, "text": "سؤال عن Example topic؟"})

    job_id, package, _ = _pio_package(tmp_path, mutate_intents=bilingual, mutate_manifest=lambda m: m["counts"].update({"answers": 2, "phrases": 3}))
    bundle = tmp_path / f"{job_id}.zip"
    bundle.write_bytes(package)
    terminology = {"source_sha256": "a" * 64, "approved_terms": ["Example topic"], "policy": "user_approved"}
    write_bundle_metadata(bundle, 2, True, terminology=terminology)
    metadata = read_bundle_metadata(bundle)
    response = client.post("/api/v1/jobs/import", content=package, headers={
        "Authorization": "Bearer publish-secret", "Content-Type": "application/zip", METADATA_HEADER: json.dumps(metadata),
    })
    assert response.status_code == 201, response.text
    result = client.get(f"/api/v1/jobs/{job_id}", headers={"Authorization": "Bearer read-secret"}).json()
    assert result["terminology"] == terminology
    assert (storage / "bundles" / f"{job_id}.zip").read_bytes() == package
    manifest = json.loads((storage / "jobs" / job_id / "manifest.json").read_text(encoding="utf-8"))
    assert "terminology" not in manifest


def test_hybrid_report_is_authenticated_bound_and_visible_per_intent(service, tmp_path):
    from hybrid_helpers import compile_fixture
    from src.results.metadata import METADATA_HEADER, read_bundle_metadata
    from src.results.report import report_path
    client, app, storage, _ = service
    result, _ = compile_fixture(tmp_path, extra=True)
    bundle = result["bundle"]
    metadata = read_bundle_metadata(bundle)
    headers = {"Authorization": "Bearer publish-secret", "Content-Type": "application/zip", METADATA_HEADER: json.dumps(metadata)}
    status_endpoint = f"/api/v1/jobs/{bundle.stem}/compilation"
    status = {"job_id": bundle.stem, "filename": "manual.docx", "status": "publishing", "message": "Uploading package"}
    assert client.post(status_endpoint, json=status, headers={"Authorization": "Bearer publish-secret"}).status_code == 200
    imported = client.post('/api/v1/jobs/import', content=bundle.read_bytes(), headers=headers)
    assert imported.status_code == 201, imported.text
    job_id = bundle.stem
    read_headers = {"Authorization": "Bearer read-secret"}
    assert client.get(status_endpoint, headers=read_headers).json()["status"] == "published"
    job = client.get(f'/api/v1/jobs/{job_id}', headers=read_headers).json()
    assert job['source_languages'] == [1, 2] and job['language'] == 'bilingual'
    assert job['processing_report_status'] == 'pending'
    endpoint = f'/api/v1/jobs/{job_id}/processing-report'
    assert client.get(endpoint).status_code == 401
    assert client.post(endpoint, content=report_path(bundle).read_bytes(), headers=read_headers).status_code == 401
    assert client.post(endpoint, content=report_path(bundle).read_bytes() + b' ', headers={"Authorization": "Bearer publish-secret"}).status_code == 413
    posted = client.post(endpoint, content=report_path(bundle).read_bytes(), headers={"Authorization": "Bearer publish-secret"})
    assert posted.status_code == 200, posted.text
    assert client.post(endpoint, content=report_path(bundle).read_bytes(), headers={"Authorization": "Bearer publish-secret"}).status_code == 200
    assert client.get(endpoint, headers=read_headers).content == report_path(bundle).read_bytes()
    assert client.get(f'/api/v1/jobs/{job_id}', headers=read_headers).json()['processing_report_status'] == 'available'
    assert (storage / 'bundles' / f'{job_id}.zip').read_bytes() == bundle.read_bytes()
    _login(client, 'reader', 'reader password long')
    page = client.get(f'/results/{job_id}').text
    assert 'no confirmed matching section' in page and 'machine-translated' in page
    assert 'original source' in page and 'Download source/translation processing report' in page
    with app.state.db.connect() as connection:
        assert connection.execute('SELECT COUNT(*) FROM processing_reports WHERE job_id = ?', (job_id,)).fetchone()[0] == 1


def test_compilation_preview_is_authenticated_retains_accepted_content_and_has_no_zip(service, tmp_path):
    from hybrid_helpers import compile_fixture, fake_translator
    from src.translation import TranslationError
    client, _, storage, _ = service
    def model(lang):
        if lang == 2:
            raise TranslationError("Model unavailable")
        return fake_translator(lang)
    result, _ = compile_fixture(tmp_path, extra=True, translator_factory=model, portal_preview=True)
    assert not result["success"]
    snapshot = json.loads((tmp_path / "work" / "portal-preview.json").read_text(encoding="utf-8"))
    job_id = snapshot["job_id"]
    endpoint = f"/api/v1/jobs/{job_id}/compilation"
    publisher = {"Authorization": "Bearer publish-secret"}
    reader = {"Authorization": "Bearer read-secret"}
    queued = {"job_id": job_id, "status": "queued", "filename": "manual.docx", "message": "Queued"}
    assert client.get(endpoint).status_code == 401
    assert client.post(endpoint, headers=reader, json=queued).status_code == 401
    assert client.post(endpoint, headers=publisher, json=queued).status_code == 200
    assert client.get(endpoint, headers=reader).json()["status"] == "queued"
    _login(client, "reader", "reader password long")
    assert "refreshes automatically" in client.get(f"/results/{job_id}").text
    broken = json.loads(json.dumps(snapshot))
    failed = next(i for i, s in enumerate(broken["report"]["sections"]) if s["status"] == "failed")
    broken["rows"][failed]["answers"]["1"] = "Unvalidated answer"
    assert client.post(endpoint, headers=publisher, json=broken).status_code == 400
    assert client.post(endpoint, headers=publisher, json=snapshot).status_code == 200
    assert client.post(endpoint, headers=publisher, json=queued).status_code == 200
    assert client.get(endpoint, headers=reader).json() == snapshot
    page = client.get(f"/results/{job_id}").text
    assert "Translation unavailable" in page and "An English-only operation" in page and "machine-translated" in page
    assert "Download complete ZIP" not in page and not (storage / "bundles" / f"{job_id}.zip").exists()
    assert client.get(f"/api/v1/jobs/{job_id}/bundle", headers=reader).status_code == 404


@pytest.mark.parametrize("change", [
    {"bundle_sha256": "0" * 64}, {"job_id": "different"},
    {"content_languages": [2]}, {"source_language": None},
    {"translation_status": "partial"}, {"translation_requested": 1},
])
def test_pio_rejects_forged_compilation_metadata_before_storage(service, tmp_path, change):
    client, app, storage, _ = service
    job_id, package, _ = _pio_package(tmp_path)
    provenance = {
        "job_id": job_id, "bundle_sha256": _digest(package), "source_language": 2,
        "content_languages": [1, 2], "translation_requested": True, "translation_status": "complete",
    } | change
    response = client.post("/api/v1/jobs/import", content=package, headers={
        "Authorization": "Bearer publish-secret", "X-Compilation-Metadata": json.dumps(provenance),
    })
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "invalid_compilation_metadata"
    assert not (storage / "jobs" / job_id).exists()
    with app.state.db.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0


def test_pio_rejects_incomplete_bilingual_package_despite_valid_metadata_hash(service, tmp_path):
    client, _, storage, _ = service
    job_id, package, _ = _pio_package(tmp_path)
    provenance = {
        "job_id": job_id, "bundle_sha256": _digest(package), "source_language": 2,
        "content_languages": [1, 2], "translation_requested": True, "translation_status": "complete",
    }
    response = client.post("/api/v1/jobs/import", content=package, headers={
        "Authorization": "Bearer publish-secret", "X-Compilation-Metadata": json.dumps(provenance),
    })
    assert response.status_code == 400
    assert "Every intent" in response.json()["error"]["message"]
    assert not any((storage / "jobs").iterdir())


def test_existing_pio_catalog_recovers_content_languages_without_inventing_source(service, tmp_path):
    from results_service.packages import backfill_pio_language_metadata

    client, app, _storage, _ = service
    job_id, package, _ = _pio_package(tmp_path)
    assert _import(client, package).status_code == 201
    with app.state.db.connect() as connection:
        connection.execute("UPDATE jobs SET compilation_metadata_json = '{}' WHERE job_id = ?", (job_id,))
        connection.commit()
    backfill_pio_language_metadata(app.state.db, app.state.settings)
    metadata = client.get(f"/api/v1/jobs/{job_id}", headers={"Authorization": "Bearer read-secret"}).json()
    assert metadata["content_languages"] == [2]
    assert metadata["source_language"] is None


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


def test_import_directory_finalization_falls_back_atomically(service, monkeypatch):
    client, _app, storage, _ = service
    destination = storage / "jobs" / "retry-job"
    original_replace = __import__("os").replace
    attempts = 0

    def locked_replace(source, target):
        nonlocal attempts
        if Path(target) == destination:
            attempts += 1
            if attempts <= 4:
                assert not destination.exists()
                raise PermissionError("temporarily locked")
        return original_replace(source, target)

    monkeypatch.setattr("results_service.packages.os.replace", locked_replace)
    monkeypatch.setattr("results_service.packages.time.sleep", lambda _delay: None)
    assert _import(client, _v2_package("retry-job", with_asset=False)).status_code == 201
    assert attempts == 5
    assert (destination / "manifest.json").is_file()
    assert not any((storage / "jobs").glob(".retry-job.import-*"))


def test_imports_real_v2_exporter_package_and_indexes_metadata(service, tmp_path: Path):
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
        {"product": "BANKBI", "lang": 2, "console": 10, "subconsole": 20, "answers_to": "OTH"},
        "exported-job",
    )
    bundle = create_job_bundle(job_dir)

    assert _import(client, bundle.read_bytes()).status_code == 201
    listing = client.get(
        "/api/v1/jobs?product=BANKBI&language=2&console=10&subconsole=20",
        headers={"Authorization": "Bearer read-secret"},
    )
    assert listing.status_code == 200
    assert listing.json()["total"] == 1
    assert listing.json()["items"][0]["job_id"] == "exported-job"
    assert listing.json()["items"][0]["schema_version"] == "2.0"
    assert listing.json()["items"][0]["counts"]["answers"] == 1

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
    assert client.get("/api/v2/jobs/job-001/recordset", headers=headers).status_code == 409


def test_v2_portal_recordset_assets_downloads_and_deletion(service):
    client, app, storage, _ = service
    package = _v2_package(
        "portal-v2",
        answer_html='<div><p>Hello <b>reader</b></p><script>alert("unsafe")</script>'
        '<img src="assets/' + _digest(b"\x89PNG\r\n\x1a\nv2-image") + '.png"></div>',
    )
    assert _import(client, package).status_code == 201
    headers = {"Authorization": "Bearer read-secret"}

    recordset = client.get("/api/v2/jobs/portal-v2/recordset", headers=headers)
    assert recordset.status_code == 200
    assert recordset.json()["recordset"][0]["ID"] == 1
    answer = client.get("/api/v2/jobs/portal-v2/answers/1", headers=headers)
    assert answer.status_code == 200
    assert answer.json()["answer"]["questions"][0]["ANSWER_ID"] == 1
    assert client.get("/api/v2/jobs/portal-v2/answers/999", headers=headers).status_code == 404
    old_sections = client.get("/api/v1/jobs/portal-v2/sections", headers=headers)
    assert old_sections.status_code == 409
    assert client.get("/api/v2/jobs/job-001/recordset", headers=headers).status_code == 404

    asset_name = _digest(b"\x89PNG\r\n\x1a\nv2-image") + ".png"
    assert client.get(f"/results/portal-v2/assets/{asset_name}").status_code == 401
    asset = client.get(f"/api/v2/jobs/portal-v2/assets/{asset_name}", headers=headers)
    assert asset.status_code == 200
    assert asset.content == b"\x89PNG\r\n\x1a\nv2-image"
    assert asset.headers["x-content-type-options"] == "nosniff"
    assert "attachment" in asset.headers["content-disposition"]
    assert client.get("/api/v1/jobs/portal-v2/bundle", headers=headers).content == package

    assert _login(client, "admin", "correct horse battery staple").status_code == 303
    page = client.get("/results/portal-v2")
    assert page.status_code == 200
    assert "Answer 1" in page.text
    assert "Hello reader alert(&quot;unsafe&quot;)" in page.text
    assert "&lt;script&gt;alert(&quot;unsafe&quot;)&lt;/script&gt;" in page.text
    assert '<script>alert("unsafe")</script>' not in page.text
    assert "How does this work?" in page.text
    assert client.get(f"/results/portal-v2/assets/{asset_name}").status_code == 200
    listing = client.get("/results")
    assert "Product" in listing.text
    assert "1 answers / 1 questions / 1 assets" in listing.text

    csrf = re.findall(r"name='csrf_token' value='([^']+)'", page.text)[-1]
    deleted = client.post("/results/portal-v2/delete", data={"csrf_token": csrf}, follow_redirects=False)
    assert deleted.status_code == 303
    assert not (storage / "jobs" / "portal-v2").exists()
    assert not (storage / "bundles" / "portal-v2.zip").exists()
    with app.state.db.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM jobs WHERE job_id = 'portal-v2'").fetchone()[0] == 0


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
