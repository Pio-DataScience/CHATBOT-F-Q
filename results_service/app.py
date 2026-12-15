from __future__ import annotations

import html
import json
import os
import re
import secrets
import shutil
import sqlite3
from email.parser import BytesHeaderParser
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
from tempfile import mkdtemp
from typing import Any, BinaryIO
from urllib.parse import parse_qs, quote

from fastapi import FastAPI, HTTPException, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from src.results.pio import PIO_CATALOG_VERSION

from .config import Settings
from .database import Database, utc_now
from .packages import PackageError, backfill_pio_language_metadata, delete_job, import_package
from .security import (
    SESSION_COOKIE,
    Identity,
    LoginLimiter,
    bearer_identity,
    create_session,
    delete_session,
    hash_opaque_token,
    hash_password,
    session_identity,
    verify_password,
)


LOGIN_CSRF_COOKIE = "results_login_csrf"
_BASE64_IMAGE_RE = re.compile(
    r"(data:image/[a-z0-9.+-]+(?:;[^,]*)?;base64,)[a-z0-9+/=\s]+",
    re.IGNORECASE,
)


def _client_ip(request: Request) -> str | None:
    return request.client.host if request.client else None


async def _urlencoded_form(request: Request, maximum: int = 16 * 1024) -> dict[str, str]:
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type != "application/x-www-form-urlencoded":
        raise HTTPException(400, "Expected a URL-encoded form")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > maximum:
            raise HTTPException(413, "Form is too large")
    try:
        parsed = parse_qs(bytes(body).decode("utf-8"), keep_blank_values=True, strict_parsing=False)
    except UnicodeDecodeError as exc:
        raise HTTPException(400, "Form is not valid UTF-8") from exc
    return {key: values[-1] for key, values in parsed.items() if values}


def _page(title: str, body: str, *, refresh: bool = False) -> HTMLResponse:
    safe_title = html.escape(title)
    return HTMLResponse(
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        + ("<meta http-equiv='refresh' content='10'>" if refresh else "") +
        f"<title>{safe_title}</title><style>"
        ":root{color-scheme:light;background:#f4f1e8;color:#17231e;font:16px/1.45 system-ui,sans-serif}"
        "body{margin:0}header,main{max-width:1100px;margin:auto;padding:1rem 1.25rem}header{display:flex;gap:1rem;align-items:center;justify-content:space-between;border-bottom:3px solid #274c3a}"
        "a{color:#075c49}table{width:100%;border-collapse:collapse;background:#fff}th,td{text-align:left;padding:.65rem;border-bottom:1px solid #d6d0c2;vertical-align:top}"
        "input,select,button{font:inherit;padding:.45rem;border:1px solid #777;border-radius:3px}button{background:#274c3a;color:#fff;cursor:pointer}.danger{background:#8b2525}"
        ".filters{display:flex;gap:.55rem;flex-wrap:wrap;margin:1rem 0}.card{background:#fff;border-left:5px solid #c48235;padding:1rem;margin:1rem 0;overflow:auto}"
        "pre{white-space:pre-wrap;overflow-wrap:anywhere}small,.muted{color:#5f665f}.error{color:#8b2525;font-weight:700}"
        "@media(max-width:700px){table,tbody,tr,td{display:block}thead{display:none}td{border:0;padding:.3rem .65rem}tr{border-bottom:2px solid #d6d0c2;padding:.5rem 0}}"
        f"</style></head><body>{body}</body></html>"
    )


def _header(identity: Identity, csrf: str) -> str:
    return (
        "<header><strong>Results catalog</strong><nav>"
        "<a href='/results'>All results</a> &nbsp; "
        f"<span>{html.escape(identity.username)}</span> "
        "<form action='/logout' method='post' style='display:inline'>"
        f"<input type='hidden' name='csrf_token' value='{html.escape(csrf, quote=True)}'>"
        "<button type='submit'>Sign out</button></form></nav></header>"
    )


def _json_error(status: int, code: str, message: str, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status, headers=headers)


def _require_session(request: Request, db: Database) -> Identity:
    identity = session_identity(request, db)
    if identity is None:
        raise HTTPException(401, "Authentication required")
    return identity


def _require_api(request: Request, db: Database, scope: str, allow_session: bool = False) -> Identity:
    identity = bearer_identity(request, db, scope)
    if identity is None and allow_session:
        identity = session_identity(request, db)
    if identity is None:
        raise HTTPException(401, f"Bearer token with '{scope}' scope required", headers={"WWW-Authenticate": "Bearer"})
    return identity


def _require_csrf(identity: Identity, supplied: str | None) -> None:
    if not supplied or not identity.csrf_token or not secrets.compare_digest(supplied, identity.csrf_token):
        raise HTTPException(403, "Invalid CSRF token")


def _job_row(db: Database, job_id: str) -> sqlite3.Row | None:
    with db.connect() as connection:
        return connection.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()


def _artifacts(db: Database, job_id: str) -> list[sqlite3.Row]:
    with db.connect() as connection:
        return connection.execute("SELECT * FROM artifacts WHERE job_id = ? ORDER BY id", (job_id,)).fetchall()


def _artifact_row(db: Database, job_id: str, artifact_id: int) -> sqlite3.Row | None:
    with db.connect() as connection:
        return connection.execute(
            "SELECT * FROM artifacts WHERE job_id = ? AND id = ?", (job_id, artifact_id)
        ).fetchone()


def _artifact_path(settings: Settings, job_id: str, relative: str) -> Path:
    return settings.jobs_dir.joinpath(job_id, *PurePosixPath(relative).parts)


def _language_label(row: sqlite3.Row) -> str:
    if row["schema_version"] != PIO_CATALOG_VERSION:
        return row["language"] or "Unknown"
    metadata = json.loads(row["compilation_metadata_json"])
    if metadata.get("compilation_mode") == "hybrid":
        return "Arabic + English — hybrid originals/translated gaps"
    names = {1: "Arabic", 2: "English"}
    source = metadata.get("source_language")
    languages = metadata.get("content_languages", [])
    if source in names:
        return names[source] + " original" + (" + " + names[3 - source] + " translation" if metadata.get("translation_requested") else "")
    return ", ".join(names[lang] for lang in languages if lang in names) + " (source unknown)" if languages else "Unknown"


def _job_json(row: sqlite3.Row, artifacts: list[sqlite3.Row] | None = None) -> dict[str, Any]:
    is_v2 = row["schema_version"] == "2.0"
    value: dict[str, Any] = {
        "job_id": row["job_id"],
        "schema_version": row["schema_version"],
        "product": row["product"],
        "status": "available",
        "created_at": row["created_at"],
        "imported_at": row["imported_at"],
        "source": {
            "filename": row["source_filename"],
            "sha256": row["source_sha256"],
            "size_bytes": row["source_size_bytes"],
        },
        "counts": {
            "answers" if is_v2 else "sections": row["answers_count"] if is_v2 else row["sections_count"],
            "questions": row["questions_count"], "assets": row["assets_count"],
        },
        "language": row["language"],
        "console": row["console"],
        "subconsole": row["subconsole"],
    }
    if row["schema_version"] == PIO_CATALOG_VERSION:
        manifest = json.loads(row["manifest_json"])
        value.update({
            "format": manifest["format"], "format_version": manifest["format_version"],
            "name": manifest["name"], "version": manifest["version"],
            "source": manifest["source"], "counts": manifest["counts"],
        })
        provenance = json.loads(row["compilation_metadata_json"])
        if provenance.get("compilation_mode") == "hybrid":
            value.update({k: provenance[k] for k in ("compilation_mode", "source_languages", "source_documents", "summary")})
            value["processing_report_url"] = f"/api/v1/jobs/{row['job_id']}/processing-report"
        if "terminology" in provenance:
            value["terminology"] = provenance["terminology"]
        value.update({
            "source_language": provenance.get("source_language"),
            "content_languages": provenance.get("content_languages", []),
            "translation_requested": provenance.get("translation_requested"),
            "translation_status": provenance.get("translation_status", "unknown"),
        })
    if artifacts is not None:
        value["artifacts"] = [
            {
                "id": artifact["id"], "type": artifact["type"], "path": artifact["path"],
                "size_bytes": artifact["size_bytes"], "sha256": artifact["sha256"],
                "records": artifact["records"],
            }
            for artifact in artifacts
        ]
    return value


def _load_sections(settings: Settings, row: sqlite3.Row, artifacts: list[sqlite3.Row]) -> list[Any]:
    complete_id = row["complete_artifact_id"]
    artifact = next((item for item in artifacts if item["id"] == complete_id), None)
    if artifact is None:
        return []
    try:
        with _artifact_path(settings, row["job_id"], artifact["path"]).open("r", encoding="utf-8") as source:
            document = json.load(source)
    except (OSError, UnicodeError, json.JSONDecodeError):
        return []
    if isinstance(document, dict) and isinstance(document.get("sections"), list):
        return document["sections"]
    if isinstance(document, list):
        return document
    return []


def _load_recordset(settings: Settings, row: sqlite3.Row, artifacts: list[sqlite3.Row]) -> list[dict[str, Any]]:
    complete_id = row["complete_artifact_id"]
    artifact = next((item for item in artifacts if item["id"] == complete_id), None)
    if artifact is None:
        return []
    try:
        with _artifact_path(settings, row["job_id"], artifact["path"]).open("r", encoding="utf-8") as source:
            document = json.load(source)
    except (OSError, UnicodeError, json.JSONDecodeError):
        return []
    if isinstance(document, dict) and isinstance(document.get("recordset"), list):
        return document["recordset"]
    return []


def _load_intents(settings: Settings, row: sqlite3.Row) -> list[dict[str, Any]]:
    with _artifact_path(settings, row["job_id"], "intents.jsonl").open(encoding="utf-8") as source:
        return [json.loads(line) for line in source if line.strip()]


class _PlainTextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def _plain_html(value: str) -> str:
    parser = _PlainTextParser()
    parser.feed(value)
    parser.close()
    return " ".join(" ".join(parser.parts).split())


def _redact_base64_images(value: str) -> str:
    return _BASE64_IMAGE_RE.sub(r"\1[data omitted]", value)


def _section_id(section: Any, index: int) -> str:
    if isinstance(section, dict):
        for key in ("section_id", "id", "slug"):
            if isinstance(section.get(key), (str, int)):
                return str(section[key])
    return str(index + 1)


def _query_jobs(db: Database, parameters: Any, *, page: int, page_size: int) -> tuple[list[sqlite3.Row], int]:
    clauses: list[str] = []
    values: list[Any] = []
    q = (parameters.get("q") or "").strip()
    if q:
        clauses.append("(LOWER(job_id) LIKE ? OR LOWER(source_filename) LIKE ?)")
        term = f"%{q.lower()}%"
        values.extend([term, term])
    for query_name, column in (
        ("filename", "source_filename"), ("job_id", "job_id"), ("language", "language"),
        ("product", "product"), ("console", "console"), ("subconsole", "subconsole"),
    ):
        value = (parameters.get(query_name) or "").strip()
        if value:
            if query_name == "language":
                clauses.append("(LOWER(language) LIKE ? OR EXISTS (SELECT 1 FROM json_each(jobs.compilation_metadata_json, '$.content_languages') WHERE CAST(value AS TEXT) = ?))")
                values.extend([f"%{value.lower()}%", value])
            else:
                clauses.append(f"LOWER({column}) LIKE ?")
                values.append(f"%{value.lower()}%")
    date_from = (parameters.get("date_from") or "").strip()
    date_to = (parameters.get("date_to") or "").strip()
    if date_from:
        clauses.append("created_at >= ?")
        values.append(date_from)
    if date_to:
        if len(date_to) == 10:
            clauses.append("substr(created_at, 1, 10) <= ?")
        else:
            clauses.append("created_at <= ?")
        values.append(date_to)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    with db.connect() as connection:
        total = connection.execute("SELECT COUNT(*) FROM jobs" + where, values).fetchone()[0]
        rows = connection.execute(
            "SELECT * FROM jobs" + where + " ORDER BY created_at DESC, job_id DESC LIMIT ? OFFSET ?",
            [*values, page_size, (page - 1) * page_size],
        ).fetchall()
    return rows, total


def _multipart_boundary(content_type: str) -> bytes | None:
    parser = BytesHeaderParser()
    message = parser.parsebytes(f"Content-Type: {content_type}\r\n\r\n".encode("latin-1", "replace"))
    boundary = message.get_boundary()
    try:
        return boundary.encode("ascii") if boundary else None
    except UnicodeEncodeError:
        return None


def _copy_until_boundary(source: BinaryIO, target: BinaryIO, boundary: bytes, maximum: int) -> tuple[int, bool]:
    marker = b"\r\n--" + boundary
    retained = len(marker) + 2
    buffer = b""
    written = 0
    while True:
        chunk = source.read(64 * 1024)
        if not chunk:
            raise PackageError("invalid_multipart", "multipart upload ended unexpectedly")
        buffer += chunk
        index = buffer.find(marker)
        if index >= 0:
            data = buffer[:index]
            if written + len(data) > maximum:
                raise PackageError("upload_too_large", "compressed upload exceeds the configured limit", 413)
            target.write(data)
            written += len(data)
            remainder = buffer[index + len(marker):]
            source.seek(-len(remainder), os.SEEK_CUR)
            suffix = source.read(2)
            if suffix == b"--":
                return written, True
            if suffix == b"\r\n":
                return written, False
            raise PackageError("invalid_multipart", "multipart boundary is malformed")
        if len(buffer) > retained:
            data, buffer = buffer[:-retained], buffer[-retained:]
            if written + len(data) > maximum:
                raise PackageError("upload_too_large", "compressed upload exceeds the configured limit", 413)
            target.write(data)
            written += len(data)


def _extract_multipart(envelope: Path, destination: Path, content_type: str, maximum: int) -> None:
    boundary = _multipart_boundary(content_type)
    if not boundary or len(boundary) > 200:
        raise PackageError("invalid_multipart", "multipart boundary is missing or invalid")
    delimiter = b"--" + boundary
    file_parts = 0
    with envelope.open("rb") as source:
        if source.readline(4096).rstrip(b"\r\n") != delimiter:
            raise PackageError("invalid_multipart", "multipart body is malformed")
        final = False
        while not final:
            header_bytes = b""
            while True:
                line = source.readline(8192)
                if not line:
                    raise PackageError("invalid_multipart", "multipart headers ended unexpectedly")
                header_bytes += line
                if len(header_bytes) > 64 * 1024:
                    raise PackageError("invalid_multipart", "multipart headers are too large")
                if line in {b"\r\n", b"\n"}:
                    break
            headers = BytesHeaderParser().parsebytes(header_bytes)
            disposition = headers.get("Content-Disposition", "")
            disposition_message = BytesHeaderParser().parsebytes(
                f"Content-Disposition: {disposition}\r\n\r\n".encode("latin-1", "replace")
            )
            filename = disposition_message.get_param("filename", header="content-disposition")
            if filename is not None:
                file_parts += 1
                if file_parts > 1:
                    raise PackageError("invalid_multipart", "provide exactly one uploaded ZIP file")
                with destination.open("xb") as target:
                    _, final = _copy_until_boundary(source, target, boundary, maximum)
            else:
                with open(os.devnull, "wb") as target:
                    _, final = _copy_until_boundary(source, target, boundary, 64 * 1024)
    if file_parts != 1:
        raise PackageError("invalid_multipart", "provide exactly one uploaded ZIP file")


async def _receive_zip(request: Request, stage_dir: Path, maximum: int) -> Path:
    content_type = request.headers.get("content-type", "")
    zip_path = stage_dir / "upload.zip"
    if content_type.lower().startswith("multipart/form-data"):
        envelope = stage_dir / "request.multipart"
        received = 0
        with envelope.open("xb") as target:
            async for chunk in request.stream():
                received += len(chunk)
                if received > maximum + 1024 * 1024:
                    raise PackageError("upload_too_large", "compressed upload exceeds the configured limit", 413)
                target.write(chunk)
        _extract_multipart(envelope, zip_path, content_type, maximum)
        envelope.unlink(missing_ok=True)
    else:
        received = 0
        with zip_path.open("xb") as target:
            async for chunk in request.stream():
                received += len(chunk)
                if received > maximum:
                    raise PackageError("upload_too_large", "compressed upload exceeds the configured limit", 413)
                target.write(chunk)
    if not zip_path.is_file() or zip_path.stat().st_size == 0:
        raise PackageError("empty_upload", "uploaded ZIP is empty")
    return zip_path


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    settings.initialize_directories()
    db = Database(settings.db_path)
    db.initialize()
    backfill_pio_language_metadata(db, settings)
    limiter = LoginLimiter()
    dummy_password_hash = hash_password("not-a-real-user-password")
    app = FastAPI(title="Internal Results Service", version="2.0.0")
    app.state.settings = settings
    app.state.db = db

    @app.exception_handler(PackageError)
    async def package_error_handler(_request: Request, exc: PackageError) -> JSONResponse:
        return _json_error(exc.status_code, exc.code, exc.message)

    @app.exception_handler(StarletteHTTPException)
    async def clean_http_error(request: Request, exc: StarletteHTTPException):
        if request.url.path.startswith("/api/"):
            detail = exc.detail if isinstance(exc.detail, str) else "Request failed"
            code = "authentication_required" if exc.status_code == 401 else "request_error"
            return _json_error(exc.status_code, code, detail, exc.headers)
        return await http_exception_handler(request, exc)

    @app.exception_handler(Exception)
    async def unexpected_error(request: Request, _exc: Exception):
        if request.url.path.startswith("/api/"):
            return _json_error(500, "internal_error", "The request could not be completed")
        return _page("Error", "<main><h1>Request failed</h1><p>The request could not be completed.</p></main>")

    @app.get("/", include_in_schema=False)
    async def root(request: Request):
        return RedirectResponse("/results" if session_identity(request, db) else "/login", 303)

    @app.get("/health")
    async def health():
        with db.connect() as connection:
            connection.execute("SELECT 1").fetchone()
        return {"status": "healthy"}

    @app.get("/login", response_class=HTMLResponse)
    async def login_page(request: Request):
        if session_identity(request, db):
            return RedirectResponse("/results", 303)
        csrf = secrets.token_urlsafe(24)
        response = _page(
            "Sign in",
            "<main><h1>Results catalog</h1><div class='card'><form method='post' action='/login'>"
            f"<input type='hidden' name='csrf_token' value='{html.escape(csrf, quote=True)}'>"
            "<p><label>Username<br><input name='username' autocomplete='username' required></label></p>"
            "<p><label>Password<br><input type='password' name='password' autocomplete='current-password' required></label></p>"
            "<button type='submit'>Sign in</button></form></div></main>",
        )
        response.set_cookie(LOGIN_CSRF_COOKIE, csrf, httponly=True, secure=settings.secure_cookies, samesite="lax", max_age=600)
        return response

    @app.post("/login", response_class=HTMLResponse)
    async def login(request: Request):
        form = await _urlencoded_form(request)
        cookie_csrf = request.cookies.get(LOGIN_CSRF_COOKIE, "")
        supplied_csrf = form.get("csrf_token", "")
        if not cookie_csrf or not supplied_csrf or not secrets.compare_digest(cookie_csrf, supplied_csrf):
            raise HTTPException(403, "Invalid login CSRF token")
        username = form.get("username", "").strip()
        key = f"{_client_ip(request) or '-'}:{username.lower()}"
        if not limiter.allowed(key):
            response = _page("Sign in", "<main><h1>Sign in</h1><p class='error'>Too many attempts. Try again later.</p></main>")
            response.status_code = 429
            return response
        with db.connect() as connection:
            user = connection.execute(
                "SELECT id, username, password_hash FROM users WHERE username = ? AND active = 1", (username,)
            ).fetchone()
        password_valid = verify_password(
            user["password_hash"] if user is not None else dummy_password_hash,
            form.get("password", ""),
        )
        valid = user is not None and password_valid
        if not valid:
            limiter.failure(key)
            with db.connect() as connection:
                db.audit(connection, "login.failure", actor_type="anonymous", actor_id=username[:100], remote_ip=_client_ip(request))
                connection.commit()
            response = _page("Sign in", "<main><h1>Sign in</h1><p class='error'>Invalid username or password.</p><p><a href='/login'>Try again</a></p></main>")
            response.delete_cookie(LOGIN_CSRF_COOKIE)
            return response
        limiter.success(key)
        token, _csrf = create_session(db, user["id"], _client_ip(request), settings.session_seconds)
        with db.connect() as connection:
            db.audit(connection, "login.success", actor_type="user", actor_id=str(user["id"]), remote_ip=_client_ip(request))
            connection.commit()
        response = RedirectResponse("/results", 303)
        response.set_cookie(
            SESSION_COOKIE, token, httponly=True, secure=settings.secure_cookies,
            samesite="lax", max_age=settings.session_seconds,
        )
        response.delete_cookie(LOGIN_CSRF_COOKIE)
        return response

    @app.post("/logout")
    async def logout(request: Request):
        identity = _require_session(request, db)
        form = await _urlencoded_form(request)
        _require_csrf(identity, form.get("csrf_token"))
        delete_session(db, request.cookies.get(SESSION_COOKIE))
        response = RedirectResponse("/login", 303)
        response.delete_cookie(SESSION_COOKIE)
        return response

    @app.get("/results", response_class=HTMLResponse)
    async def results(request: Request):
        identity = session_identity(request, db)
        if identity is None:
            return RedirectResponse("/login", 303)
        rows, total = _query_jobs(db, request.query_params, page=1, page_size=500)
        fields = "".join(
            f"<input name='{name}' placeholder='{label}' value='{html.escape(request.query_params.get(name, ''), quote=True)}'>"
            for name, label in (
                ("q", "Filename or job ID"), ("date_from", "From date"), ("date_to", "To date"),
                ("language", "Language"), ("product", "Product"), ("console", "Console"),
                ("subconsole", "Subconsole"),
            )
        )
        table_rows = "".join(
            "<tr>"
            f"<td><a href='/results/{quote(row['job_id'], safe='')}'>{html.escape(row['job_id'])}</a></td>"
            f"<td>{html.escape(row['source_filename'])}</td><td>{html.escape(row['created_at'])}</td>"
            f"<td>{html.escape(_language_label(row))}</td><td>{html.escape(row['product'] or '')}</td>"
            f"<td>{html.escape(row['console'] or '')}</td>"
            f"<td>{row['answers_count'] if row['schema_version'] == '2.0' else row['sections_count']} "
            f"{'answers' if row['schema_version'] == '2.0' else 'intents' if row['schema_version'] == PIO_CATALOG_VERSION else 'sections'} / {row['questions_count']} questions / "
            f"{row['assets_count']} assets</td></tr>"
            for row in rows
        )
        pending = ""
        if not request.query_params:
            with db.connect() as connection:
                snapshots = connection.execute("SELECT job_id, status, filename FROM compilation_snapshots AS s WHERE NOT EXISTS (SELECT 1 FROM jobs WHERE job_id = s.job_id) ORDER BY updated_at DESC LIMIT 50").fetchall()
            if snapshots:
                links = "".join(f"<li><a href='/results/{s['job_id']}'>{html.escape(s['filename'])}</a> — {html.escape(s['status'])}</li>" for s in snapshots)
                pending = f"<h2>Compilation jobs</h2><ul>{links}</ul>"
        body = (
            _header(identity, identity.csrf_token or "") + "<main><h1>Available results</h1>"
            f"<form class='filters' method='get'>{fields}<button>Filter</button></form><p>{total} job(s)</p>"
            "<table><thead><tr><th>Job</th><th>Source</th><th>Created</th><th>Language</th><th>Product</th><th>Console</th><th>Counts</th></tr></thead>"
            f"<tbody>{table_rows}</tbody></table>{pending}</main>"
        )
        return _page("Results", body)

    @app.get("/results/{job_id}", response_class=HTMLResponse)
    async def result_detail(job_id: str, request: Request):
        identity = session_identity(request, db)
        if identity is None:
            return RedirectResponse("/login", 303)
        row = _job_row(db, job_id)
        if row is None:
            with db.connect() as connection:
                stored = connection.execute("SELECT snapshot_json FROM compilation_snapshots WHERE job_id = ?", (job_id,)).fetchone()
            if stored is None:
                raise HTTPException(404, "Job not found")
            snapshot = json.loads(stored["snapshot_json"])
            status = snapshot["status"]
            heading = {"partial": "Available content — bilingual package incomplete", "failed": "Compilation failed"}.get(status, "Compilation " + status)
            body = _header(identity, identity.csrf_token or "") + f"<main><h1>{heading}</h1><p>{html.escape(snapshot['filename'])} — {html.escape(job_id)}</p><p>{html.escape(snapshot['message'])}</p>"
            progress = snapshot.get("progress")
            if progress:
                body += f"<p>{progress['processed']} / {progress['total']} intents processed</p>"
            refreshing = status in {"queued", "processing", "publishing"}
            if refreshing:
                body += "<p>This page refreshes automatically.</p>"
            if status == "failed" and "report" in snapshot:
                body += f"<p><a href='/api/v1/jobs/{job_id}/processing-report'>Download interrupted processing report (JSON)</a></p>"
            if status == "partial":
                from src.results.report import answer_label
                try:
                    page = min(max(1, int(request.query_params.get("page", "1"))), (len(snapshot["rows"]) + 24) // 25)
                except ValueError:
                    page = 1
                offset = (page - 1) * 25
                body += f"<p><a href='/api/v1/jobs/{job_id}/compilation'>Download preview and diagnostics (JSON, not a PIO package)</a></p>"
                for item, info in zip(snapshot["rows"][offset:offset + 25], snapshot["report"]["sections"][offset:offset + 25]):
                    title = " / ".join(source["heading"] for source in info["sources"].values())
                    body += f"<section class='card'><h3>{html.escape(title)}</h3>"
                    for lang, label in (("1", "Arabic"), ("2", "English")):
                        body += f"<h4>{label}</h4>"
                        if lang not in item["answers"]:
                            notice = "Translation unavailable" if lang not in info["sources"] else "Original answer unavailable"
                            body += f"<p>{notice}</p>"
                        else:
                            body += f"<p><strong>{html.escape(answer_label(info['answers'][lang], lang))}</strong></p><p>{html.escape(item['answers'][lang])}</p>"
                        phrases = [html.escape(p["text"]) for p in item["phrases"] if str(p["lang"]) == lang]
                        if phrases:
                            body += "<h5>Heading and questions</h5><ol><li>" + "</li><li>".join(phrases) + "</li></ol>"
                    if info["errors"]:
                        body += "<p>" + html.escape("; ".join(info["errors"])) + "</p>"
                    body += "</section>"
                if page > 1:
                    body += f"<a href='?page={page - 1}'>Previous sections</a> "
                if offset + 25 < len(snapshot["rows"]):
                    body += f"<a href='?page={page + 1}'>Next sections</a>"
            if status in {"failed", "partial"} and identity.role == "admin":
                body += (f"<form method='post' action='/results/{job_id}/delete'>"
                         f"<input type='hidden' name='csrf_token' value='{html.escape(identity.csrf_token or '', quote=True)}'>"
                         "<button class='danger'>Delete compilation result</button></form>")
            response = _page(job_id, body + "</main>", refresh=refreshing)
            response.headers["Cache-Control"] = "private, no-store"
            return response
        artifacts = _artifacts(db, job_id)
        artifact_items = "".join(
            f"<li><a href='/results/{quote(job_id, safe='')}/artifacts/{item['id']}'>{html.escape(item['path'])}</a> "
            f"<small>{html.escape(item['type'])}, {item['size_bytes']} bytes</small></li>"
            for item in artifacts
        )
        if row["schema_version"] == PIO_CATALOG_VERSION:
            result_heading = "Intents in source order"
            cards = []
            from src.results.report import answer_label
            with db.connect() as connection:
                stored_report = connection.execute("SELECT report_json FROM processing_reports WHERE job_id = ?", (job_id,)).fetchone()
            report = json.loads(stored_report["report_json"]) if stored_report else None
            provenance_rows = {r["intent_key"]: r for r in report["sections"]} if report else {}
            if json.loads(row["compilation_metadata_json"]).get("compilation_mode") == "hybrid":
                if report:
                    artifact_items += f"<li><a href='/api/v1/jobs/{quote(job_id, safe='')}/processing-report'>Download source/translation processing report</a></li>"
                else:
                    cards.append("<p class='card'>Hybrid source indicators are pending processing-report publication; publication retry will attach the report.</p>")
            for intent in _load_intents(settings, row):
                phrases = "".join(
                    f"<li>Language {p['lang']}: {html.escape(p['text'])}</li>"
                    for p in intent["phrases"]
                )
                answers = "".join(
                    f"<h4>Answer — language {html.escape(lang)}</h4>"
                    + (f"<p><strong>{html.escape(answer_label(provenance_rows[intent['key']]['answers'][lang], lang))}</strong></p>" if intent["key"] in provenance_rows else "")
                    + f"<p>{html.escape(_plain_html(answer))}</p>"
                    f"<details><summary>HTML source</summary><pre>{html.escape(answer)}</pre></details>"
                    for lang, answer in intent["answers"].items()
                )
                cards.append(
                    f"<section class='card'><h3>{html.escape(intent['title'])}</h3>"
                    f"<p>{html.escape(intent['key'])} — {html.escape(intent['status'])}</p>"
                    f"{answers}<h4>Phrases</h4><ol>{phrases}</ol></section>"
                )
            result_cards = "".join(cards) or "<p>No intents were found.</p>"
        elif row["schema_version"] == "2.0":
            recordset = _load_recordset(settings, row, artifacts)
            answer_cards: list[str] = []
            for answer in recordset:
                answer_html = answer["ANSWER_TEXT_AR"] if answer["ANSWER_TEXT_AR"] is not None else answer["ANSWER_TEXT_OTH"]
                questions = "".join(
                    f"<li><strong>{question['ID']}</strong>: {html.escape(question['QUESTION_TEXT'])}</li>"
                    for question in answer["questions"]
                ) or "<li class='muted'>No questions</li>"
                answer_cards.append(
                    f"<section class='card'><h3>Answer {answer['ID']}</h3>"
                    f"<h4>Plain text</h4><p>{html.escape(_plain_html(answer_html))}</p>"
                    f"<h4>HTML source</h4><pre>{html.escape(_redact_base64_images(answer_html))}</pre>"
                    f"<h4>Questions</h4><ol>{questions}</ol></section>"
                )
            result_heading = "Answers"
            result_cards = "".join(answer_cards) or "<p class='muted'>No answers were found.</p>"
        else:
            sections = _load_sections(settings, row, artifacts)
            result_heading = "Sections in source order"
            result_cards = "".join(
                f"<section class='card'><h3>Section {html.escape(_section_id(section, index))}</h3>"
                f"<pre>{html.escape(json.dumps(section, ensure_ascii=False, indent=2) if not isinstance(section, str) else section)}</pre></section>"
                for index, section in enumerate(sections)
            ) or "<p class='muted'>No complete JSON sections were found.</p>"
        admin_form = ""
        if identity.role == "admin":
            admin_form = (
                f"<form method='post' action='/results/{quote(job_id, safe='')}/delete' onsubmit=\"return confirm('Delete this job?')\">"
                f"<input type='hidden' name='csrf_token' value='{html.escape(identity.csrf_token or '', quote=True)}'>"
                "<button class='danger' type='submit'>Delete job</button></form>"
            )
        metadata = html.escape(json.dumps(_job_json(row), ensure_ascii=False, indent=2))
        original_link = (
            f"<a href='/results/{quote(job_id, safe='')}/original'>Download original DOCX</a> &nbsp; "
            if row["schema_version"] != PIO_CATALOG_VERSION else ""
        )
        body = (
            _header(identity, identity.csrf_token or "") + f"<main><h1>{html.escape(job_id)}</h1>"
            f"<p>{original_link}"
            f"<a href='/results/{quote(job_id, safe='')}/bundle'>Download complete ZIP</a></p>"
            f"<div class='card'><h2>Metadata</h2><pre>{metadata}</pre><h2>Artifacts</h2><ul>{artifact_items}</ul>{admin_form}</div>"
            f"<h2>{result_heading}</h2>{result_cards}</main>"
        )
        return _page(job_id, body)

    @app.post("/results/{job_id}/delete")
    async def result_delete(job_id: str, request: Request):
        identity = _require_session(request, db)
        if identity.role != "admin":
            raise HTTPException(403, "Administrator access required")
        form = await _urlencoded_form(request)
        _require_csrf(identity, form.get("csrf_token"))
        if not delete_job(db, settings, job_id, identity.id, _client_ip(request)):
            with db.connect() as connection:
                if not connection.execute("DELETE FROM compilation_snapshots WHERE job_id = ? AND status IN ('partial', 'failed')", (job_id,)).rowcount:
                    raise HTTPException(404, "Job not found")
                db.audit(connection, "compilation.delete", actor_type="user", actor_id=identity.id, job_id=job_id)
                connection.commit()
        else:
            with db.connect() as connection:
                connection.execute("DELETE FROM compilation_snapshots WHERE job_id = ?", (job_id,))
                connection.commit()
        return RedirectResponse("/results", 303)

    def artifact_response(job_id: str, artifact_id: int) -> FileResponse:
        artifact = _artifact_row(db, job_id, artifact_id)
        if artifact is None:
            raise HTTPException(404, "Artifact not found")
        path = _artifact_path(settings, job_id, artifact["path"])
        if not path.is_file():
            raise HTTPException(404, "Artifact file is unavailable")
        return FileResponse(path, filename=PurePosixPath(artifact["path"]).name)

    def bundle_response(job_id: str) -> FileResponse:
        if _job_row(db, job_id) is None:
            raise HTTPException(404, "Job not found")
        path = settings.bundles_dir / f"{job_id}.zip"
        if not path.is_file():
            raise HTTPException(404, "Bundle is unavailable")
        return FileResponse(path, media_type="application/zip", filename=f"{job_id}.zip")

    def asset_response(job_id: str, asset_path: str) -> FileResponse:
        if not asset_path or "\\" in asset_path:
            raise HTTPException(404, "Asset not found")
        relative = PurePosixPath(asset_path)
        if relative.is_absolute() or any(part in {"", ".", ".."} for part in relative.parts):
            raise HTTPException(404, "Asset not found")
        stored_path = "assets/" + relative.as_posix()
        with db.connect() as connection:
            artifact = connection.execute(
                "SELECT * FROM artifacts WHERE job_id = ? AND type = 'asset' AND path = ?",
                (job_id, stored_path),
            ).fetchone()
        if artifact is None:
            raise HTTPException(404, "Asset not found")
        path = _artifact_path(settings, job_id, stored_path)
        if not path.is_file():
            raise HTTPException(404, "Asset file is unavailable")
        return FileResponse(
            path,
            filename=relative.name,
            headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"},
        )

    @app.get("/results/{job_id}/artifacts/{artifact_id}")
    async def portal_artifact(job_id: str, artifact_id: int, request: Request):
        _require_session(request, db)
        return artifact_response(job_id, artifact_id)

    @app.get("/results/{job_id}/assets/{asset_path:path}")
    async def portal_asset(job_id: str, asset_path: str, request: Request):
        _require_session(request, db)
        return asset_response(job_id, asset_path)

    @app.get("/results/{job_id}/bundle")
    async def portal_bundle(job_id: str, request: Request):
        _require_session(request, db)
        return bundle_response(job_id)

    @app.get("/results/{job_id}/original")
    async def portal_original(job_id: str, request: Request):
        _require_session(request, db)
        row = _job_row(db, job_id)
        if row is None:
            raise HTTPException(404, "Job not found")
        artifacts = _artifacts(db, job_id)
        source_name = Path(row["source_filename"]).name.lower()
        artifact = next(
            (item for item in artifacts if PurePosixPath(item["path"]).name.lower() == source_name),
            next((item for item in artifacts if item["path"].lower().endswith(".docx")), None),
        )
        if artifact is None:
            raise HTTPException(404, "Original document is unavailable")
        path = _artifact_path(settings, job_id, artifact["path"])
        if not path.is_file():
            raise HTTPException(404, "Original document is unavailable")
        return FileResponse(path, filename=Path(row["source_filename"]).name)

    @app.post("/api/v1/jobs/import", status_code=201)
    async def api_import(request: Request):
        identity = _require_api(request, db, "publish")
        from src.results.metadata import METADATA_HEADER
        raw_metadata = request.headers.get(METADATA_HEADER)
        compilation_metadata = None
        if raw_metadata is not None:
            try:
                if len(raw_metadata) > 4096:
                    raise ValueError("metadata too large")
                compilation_metadata = json.loads(raw_metadata)
                if not isinstance(compilation_metadata, dict):
                    raise ValueError("metadata must be an object")
            except ValueError as exc:
                raise PackageError("invalid_compilation_metadata", "Invalid compilation metadata header") from exc
        stage_dir = Path(mkdtemp(prefix="import-", dir=settings.staging_dir))
        try:
            zip_path = await _receive_zip(request, stage_dir, settings.max_compressed_bytes)
            result = import_package(
                zip_path, stage_dir, settings, db, actor_type="token", actor_id=identity.id,
                remote_ip=_client_ip(request),
                compilation_metadata=compilation_metadata,
            )
            return result
        finally:
            shutil.rmtree(stage_dir, ignore_errors=True)

    @app.get("/api/v1/jobs")
    async def api_jobs(request: Request):
        _require_api(request, db, "read")
        try:
            page = int(request.query_params.get("page", "1"))
            page_size = int(request.query_params.get("page_size", "20"))
        except ValueError as exc:
            raise HTTPException(400, "page and page_size must be integers") from exc
        if page < 1 or page_size < 1 or page_size > 100:
            raise HTTPException(400, "page must be positive and page_size must be between 1 and 100")
        rows, total = _query_jobs(db, request.query_params, page=page, page_size=page_size)
        return {"items": [_job_json(row) for row in rows], "page": page, "page_size": page_size, "total": total}

    @app.get("/api/v1/jobs/{job_id}")
    async def api_job(job_id: str, request: Request):
        _require_api(request, db, "read", allow_session=True)
        row = _job_row(db, job_id)
        if row is None:
            raise HTTPException(404, "Job not found")
        value = _job_json(row, _artifacts(db, job_id))
        if value.get("compilation_mode") == "hybrid":
            with db.connect() as connection:
                available = connection.execute("SELECT 1 FROM processing_reports WHERE job_id = ?", (job_id,)).fetchone()
            value["processing_report_status"] = "available" if available else "pending"
        return value

    @app.post("/api/v1/jobs/{job_id}/compilation")
    async def publish_compilation(job_id: str, request: Request):
        from src.results.compilation import MAX_SNAPSHOT_BYTES, validate_snapshot
        identity = _require_api(request, db, "publish")
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > MAX_SNAPSHOT_BYTES:
                raise HTTPException(413, "Compilation snapshot exceeds size limit")
            body.extend(chunk)
        try:
            snapshot = validate_snapshot(json.loads(body), job_id)
        except (ValueError, TypeError, KeyError, RecursionError) as exc:
            raise HTTPException(400, "Invalid compilation snapshot") from exc
        state = snapshot["status"]
        with db.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            old = connection.execute("SELECT status FROM compilation_snapshots WHERE job_id = ?", (job_id,)).fetchone()
            already_imported = connection.execute("SELECT 1 FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if not already_imported and (not old or (old["status"] not in {"partial", "failed"} and state != "queued")):
                connection.execute("INSERT INTO compilation_snapshots VALUES (?, ?, ?, ?, ?) ON CONFLICT(job_id) DO UPDATE SET status=excluded.status, snapshot_json=excluded.snapshot_json, updated_at=excluded.updated_at",
                                   (job_id, state, snapshot["filename"], json.dumps(snapshot, ensure_ascii=False), utc_now()))
                if not old or old["status"] != state:
                    db.audit(connection, "compilation." + state, actor_type="token", actor_id=identity.id, job_id=job_id)
            connection.commit()
        return {"job_id": job_id}

    @app.get("/api/v1/jobs/{job_id}/compilation")
    async def get_compilation(job_id: str, request: Request):
        from fastapi.responses import Response
        _require_api(request, db, "read", allow_session=True)
        if _job_row(db, job_id) is not None:
            return {"job_id": job_id, "status": "published"}
        with db.connect() as connection:
            row = connection.execute("SELECT status, snapshot_json FROM compilation_snapshots WHERE job_id = ?", (job_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "Compilation not yet available")
        headers = {"Cache-Control": "no-store"}
        if row["status"] == "partial":
            headers["Content-Disposition"] = f'attachment; filename="{job_id}.preview.json"'
        return Response(content=row["snapshot_json"], media_type="application/json", headers=headers)

    @app.post("/api/v1/jobs/{job_id}/processing-report")
    async def publish_processing_report(job_id: str, request: Request):
        import hashlib
        from src.results.report import MAX_REPORT_BYTES, validate_report
        identity = _require_api(request, db, "publish")
        row = _job_row(db, job_id)
        if row is None:
            raise HTTPException(404, "Job not found")
        metadata = json.loads(row["compilation_metadata_json"])
        descriptor = metadata.get("processing_report")
        if metadata.get("compilation_mode") != "hybrid" or not descriptor:
            raise HTTPException(409, "This job does not declare a processing report")
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > min(MAX_REPORT_BYTES, descriptor["size"]):
                raise HTTPException(413, "Processing report exceeds its declared size")
            body.extend(chunk)
        try:
            if len(body) != descriptor["size"] or hashlib.sha256(body).hexdigest() != descriptor["sha256"]:
                raise ValueError("Processing report checksum/size mismatch")
            text = bytes(body).decode("utf-8")
            report = validate_report(json.loads(text), job_id=job_id, bundle_sha256=metadata["bundle_sha256"],
                                     intent_keys=[i["key"] for i in _load_intents(settings, row)], complete=True)
            sources = [{k: d[k] for k in ("lang", "filename", "sha256")} | {"sections_count": len(d["sections"])} for d in report["documents"]]
            if sources != metadata["source_documents"] or report.get("summary") != metadata["summary"]:
                raise ValueError("Processing report source/summary provenance mismatch")
            from src.terminology import validate_terms
            terminology = report.get("terminology", {})
            if terminology.get("policy") != "user_approved":
                raise ValueError("Invalid processing-report terminology policy")
            validate_terms(terminology.get("approved_terms"))
        except (ValueError, UnicodeError, KeyError, TypeError) as exc:
            raise PackageError("invalid_processing_report", str(exc)) from exc
        with db.connect() as connection:
            connection.execute("INSERT INTO processing_reports(job_id, report_json, received_at) VALUES (?, ?, ?) ON CONFLICT(job_id) DO UPDATE SET report_json=excluded.report_json", (job_id, text, utc_now()))
            db.audit(connection, "job.processing_report", actor_type="token", actor_id=identity.id, job_id=job_id, remote_ip=_client_ip(request))
            connection.commit()
        return {"job_id": job_id, "status": "available"}

    @app.get("/api/v1/jobs/{job_id}/processing-report")
    async def get_processing_report(job_id: str, request: Request):
        from fastapi.responses import Response
        _require_api(request, db, "read", allow_session=True)
        if _job_row(db, job_id) is None:
            with db.connect() as connection:
                snapshot = connection.execute("SELECT snapshot_json FROM compilation_snapshots WHERE job_id = ? AND status = 'failed'", (job_id,)).fetchone()
            checkpoint = json.loads(snapshot["snapshot_json"]).get("report") if snapshot else None
            if checkpoint is None:
                raise HTTPException(404, "Processing report is not available")
            return JSONResponse(checkpoint, headers={"Cache-Control": "no-store", "Content-Disposition": f'attachment; filename="{job_id}.processing.json"'})
        with db.connect() as connection:
            report = connection.execute("SELECT report_json FROM processing_reports WHERE job_id = ?", (job_id,)).fetchone()
        if report is None:
            raise HTTPException(404, "Processing report is not available yet")
        return Response(content=report["report_json"].encode("utf-8"), media_type="application/json", headers={"Content-Disposition": f'attachment; filename="{job_id}.processing.json"'})

    @app.get("/api/v1/jobs/{job_id}/manifest")
    async def api_manifest(job_id: str, request: Request):
        _require_api(request, db, "read", allow_session=True)
        row = _job_row(db, job_id)
        if row is None:
            raise HTTPException(404, "Job not found")
        return JSONResponse(json.loads(row["manifest_json"]))

    @app.get("/api/v1/jobs/{job_id}/sections")
    async def api_sections(job_id: str, request: Request):
        _require_api(request, db, "read", allow_session=True)
        row = _job_row(db, job_id)
        if row is None:
            raise HTTPException(404, "Job not found")
        if row["schema_version"] != "1.0":
            raise HTTPException(409, "This job does not contain v1 sections; use its format-specific API")
        sections = _load_sections(settings, row, _artifacts(db, job_id))
        return {"job_id": job_id, "sections": sections}

    @app.get("/api/v1/jobs/{job_id}/sections/{section_id}")
    async def api_section(job_id: str, section_id: str, request: Request):
        _require_api(request, db, "read", allow_session=True)
        row = _job_row(db, job_id)
        if row is None:
            raise HTTPException(404, "Job not found")
        if row["schema_version"] != "1.0":
            raise HTTPException(409, "This job does not contain v1 sections")
        sections = _load_sections(settings, row, _artifacts(db, job_id))
        for index, section in enumerate(sections):
            if _section_id(section, index) == section_id:
                return {"job_id": job_id, "section_id": section_id, "section": section}
        raise HTTPException(404, "Section not found")

    @app.get("/api/v1/jobs/{job_id}/artifacts/{artifact_id}")
    async def api_artifact(job_id: str, artifact_id: int, request: Request):
        _require_api(request, db, "read", allow_session=True)
        return artifact_response(job_id, artifact_id)

    @app.get("/api/v1/jobs/{job_id}/bundle")
    async def api_bundle(job_id: str, request: Request):
        _require_api(request, db, "read", allow_session=True)
        return bundle_response(job_id)

    @app.get("/api/v2/jobs/{job_id}/recordset")
    async def api_recordset(job_id: str, request: Request):
        _require_api(request, db, "read", allow_session=True)
        row = _job_row(db, job_id)
        if row is None:
            raise HTTPException(404, "Job not found")
        if row["schema_version"] != "2.0":
            raise HTTPException(409, "This job does not contain a v2 recordset")
        return {"job_id": job_id, "recordset": _load_recordset(settings, row, _artifacts(db, job_id))}

    @app.get("/api/v2/jobs/{job_id}/answers/{answer_id}")
    async def api_answer(job_id: str, answer_id: int, request: Request):
        _require_api(request, db, "read", allow_session=True)
        row = _job_row(db, job_id)
        if row is None:
            raise HTTPException(404, "Job not found")
        if row["schema_version"] != "2.0":
            raise HTTPException(409, "This job does not contain v2 answers")
        answer = next(
            (item for item in _load_recordset(settings, row, _artifacts(db, job_id)) if item["ID"] == answer_id),
            None,
        )
        if answer is None:
            raise HTTPException(404, "Answer not found")
        return {"job_id": job_id, "answer_id": answer_id, "answer": answer}

    @app.get("/api/v2/jobs/{job_id}/assets/{asset_path:path}")
    async def api_asset(job_id: str, asset_path: str, request: Request):
        _require_api(request, db, "read", allow_session=True)
        return asset_response(job_id, asset_path)

    @app.get("/api/pio/jobs/{job_id}/intents")
    async def api_intents(job_id: str, request: Request):
        _require_api(request, db, "read", allow_session=True)
        row = _job_row(db, job_id)
        if row is None:
            raise HTTPException(404, "Job not found")
        if row["schema_version"] != PIO_CATALOG_VERSION:
            raise HTTPException(409, "This job does not contain PIO intents")
        return {"job_id": job_id, "intents": _load_intents(settings, row)}

    @app.get("/api/pio/jobs/{job_id}/intents/{intent_key}")
    async def api_intent(job_id: str, intent_key: str, request: Request):
        result = await api_intents(job_id, request)
        intent = next((item for item in result["intents"] if item["key"] == intent_key), None)
        if intent is None:
            raise HTTPException(404, "Intent not found")
        return {"job_id": job_id, "intent": intent}

    @app.get("/api/pio/jobs/{job_id}/assets/{asset_path:path}")
    async def api_pio_asset(job_id: str, asset_path: str, request: Request):
        _require_api(request, db, "read", allow_session=True)
        return asset_response(job_id, asset_path)

    return app
