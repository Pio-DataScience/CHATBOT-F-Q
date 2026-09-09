from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import uuid
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any

from .config import Settings
from .database import Database, utc_now


JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
COMPLETE_TYPES = {"complete", "complete_json", "complete-json", "results", "results_json"}
WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL", "COM1", "COM2", "COM3", "COM4", "COM5",
    "COM6", "COM7", "COM8", "COM9", "LPT1", "LPT2", "LPT3", "LPT4", "LPT5",
    "LPT6", "LPT7", "LPT8", "LPT9",
}


class PackageError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


@dataclass
class ValidatedPackage:
    job_id: str
    manifest: dict[str, Any]
    artifacts: list[dict[str, Any]]
    extracted_dir: Path
    complete_path: str | None
    language: str | None
    console: str | None
    subconsole: str | None


def _safe_relative_path(value: Any, label: str) -> PurePosixPath:
    if not isinstance(value, str) or not value or "\\" in value or "\x00" in value:
        raise PackageError("invalid_manifest", f"{label} must be a safe relative path")
    path = PurePosixPath(value)
    if path.is_absolute() or any(
        part in {"", ".", ".."}
        or ":" in part
        or part.endswith((" ", "."))
        or part.split(".", 1)[0].upper() in WINDOWS_RESERVED_NAMES
        for part in path.parts
    ):
        raise PackageError("unsafe_path", f"{label} contains an unsafe path")
    return path


def _require_int(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise PackageError("invalid_manifest", f"{label} must be a non-negative integer")
    return value


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _metadata_value(manifest: dict[str, Any], complete: Any, name: str) -> str | None:
    candidates: list[Any] = [manifest, manifest.get("metadata")]
    if isinstance(complete, dict):
        candidates.extend([complete, complete.get("metadata")])
        job = complete.get("job")
        if isinstance(job, dict):
            candidates.extend([job, job.get("metadata")])
    for candidate in candidates:
        if isinstance(candidate, dict) and isinstance(candidate.get(name), (str, int)):
            return str(candidate[name])[:200]
    return None


def _validate_manifest(manifest: Any, root: str, extracted_dir: Path) -> ValidatedPackage:
    if not isinstance(manifest, dict):
        raise PackageError("invalid_manifest", "manifest.json must contain a JSON object")
    required = {"schema_version", "job_id", "status", "created_at", "source", "counts", "artifacts"}
    missing = sorted(required - manifest.keys())
    if missing:
        raise PackageError("invalid_manifest", f"manifest.json is missing: {', '.join(missing)}")
    job_id = manifest["job_id"]
    if (
        not isinstance(job_id, str)
        or not JOB_ID_RE.fullmatch(job_id)
        or job_id in {".", ".."}
        or job_id.endswith(".")
        or job_id.split(".", 1)[0].upper() in WINDOWS_RESERVED_NAMES
    ):
        raise PackageError("invalid_job_id", "job_id contains unsupported characters")
    if job_id != root:
        raise PackageError("job_id_mismatch", "top-level directory and manifest job_id do not match")
    if manifest["schema_version"] != "1.0":
        raise PackageError("unsupported_schema", "schema_version must be 1.0")
    if manifest["status"] != "available":
        raise PackageError("invalid_status", "manifest status must be available")
    if not isinstance(manifest["created_at"], str):
        raise PackageError("invalid_manifest", "created_at must be an ISO-8601 string")
    try:
        datetime.fromisoformat(manifest["created_at"].replace("Z", "+00:00"))
    except ValueError as exc:
        raise PackageError("invalid_manifest", "created_at must be an ISO-8601 string") from exc

    source = manifest["source"]
    if not isinstance(source, dict) or not isinstance(source.get("filename"), str) or not source["filename"]:
        raise PackageError("invalid_manifest", "source must include filename, sha256, and size_bytes")
    source_size = _require_int(source.get("size_bytes"), "source.size_bytes")
    if not isinstance(source.get("sha256"), str) or not SHA256_RE.fullmatch(source["sha256"]):
        raise PackageError("invalid_manifest", "source.sha256 must be a SHA-256 hex digest")
    counts = manifest["counts"]
    if not isinstance(counts, dict):
        raise PackageError("invalid_manifest", "counts must be an object")
    for key in ("sections", "questions", "assets"):
        _require_int(counts.get(key), f"counts.{key}")
    if not isinstance(manifest["artifacts"], list):
        raise PackageError("invalid_manifest", "artifacts must be an array")

    artifacts: list[dict[str, Any]] = []
    declared: set[str] = set()
    declared_casefolded: set[str] = set()
    complete_path: str | None = None
    complete_data: Any = None
    source_candidates: list[dict[str, Any]] = []
    for index, item in enumerate(manifest["artifacts"]):
        if not isinstance(item, dict) or not isinstance(item.get("type"), str) or not item["type"]:
            raise PackageError("invalid_manifest", f"artifacts[{index}] must include type")
        relative = _safe_relative_path(item.get("path"), f"artifacts[{index}].path")
        normalized = relative.as_posix()
        if normalized.casefold() == "manifest.json" or normalized.casefold() in declared_casefolded:
            raise PackageError("invalid_manifest", f"duplicate or reserved artifact path: {normalized}")
        declared.add(normalized)
        declared_casefolded.add(normalized.casefold())
        expected_size = _require_int(item.get("size_bytes"), f"artifacts[{index}].size_bytes")
        expected_hash = item.get("sha256")
        if not isinstance(expected_hash, str) or not SHA256_RE.fullmatch(expected_hash):
            raise PackageError("invalid_manifest", f"artifacts[{index}].sha256 must be a SHA-256 hex digest")
        records = item.get("records")
        if records is not None:
            records = _require_int(records, f"artifacts[{index}].records")
        disk_path = extracted_dir.joinpath(*relative.parts)
        if not disk_path.is_file():
            raise PackageError("missing_artifact", f"declared artifact does not exist: {normalized}")
        actual_size = disk_path.stat().st_size
        if actual_size != expected_size:
            raise PackageError("size_mismatch", f"artifact size does not match manifest: {normalized}")
        if _sha256(disk_path).lower() != expected_hash.lower():
            raise PackageError("checksum_mismatch", f"artifact checksum does not match manifest: {normalized}")
        artifact = {
            "type": item["type"], "path": normalized, "size_bytes": expected_size,
            "sha256": expected_hash.lower(), "records": records,
        }
        artifacts.append(artifact)
        artifact_type = item["type"].lower()
        if (
            relative.name.casefold() == Path(source["filename"]).name.casefold()
            or "source" in artifact_type
            or "original" in artifact_type
        ):
            source_candidates.append(artifact)
        if (
            complete_path is None
            and normalized.lower().endswith(".json")
            and (artifact_type in COMPLETE_TYPES or "complete" in artifact_type or "complete" in relative.name.lower())
        ):
            complete_path = normalized

    actual_files = {
        path.relative_to(extracted_dir).as_posix()
        for path in extracted_dir.rglob("*") if path.is_file()
    }
    undeclared = actual_files - declared - {"manifest.json"}
    if undeclared:
        raise PackageError("undeclared_file", f"package contains undeclared file: {sorted(undeclared)[0]}")
    if actual_files != declared | {"manifest.json"}:
        raise PackageError("invalid_package", "package file inventory does not match manifest")

    valid_source = any(
        artifact["size_bytes"] == source_size and artifact["sha256"] == source["sha256"].lower()
        for artifact in source_candidates
    )
    if not valid_source:
        raise PackageError("source_mismatch", "source metadata does not match a declared source artifact")
    if complete_path:
        try:
            with extracted_dir.joinpath(*PurePosixPath(complete_path).parts).open("r", encoding="utf-8") as source_file:
                complete_data = json.load(source_file)
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise PackageError("invalid_complete_json", "complete JSON artifact is not valid UTF-8 JSON") from exc
    return ValidatedPackage(
        job_id, manifest, artifacts, extracted_dir, complete_path,
        _metadata_value(manifest, complete_data, "language"),
        _metadata_value(manifest, complete_data, "console"),
        _metadata_value(manifest, complete_data, "subconsole"),
    )


def validate_and_extract(zip_path: Path, extraction_parent: Path, settings: Settings) -> ValidatedPackage:
    unpacked = extraction_parent / "unpacked"
    unpacked.mkdir()
    try:
        archive = zipfile.ZipFile(zip_path)
    except (zipfile.BadZipFile, OSError) as exc:
        raise PackageError("invalid_zip", "upload is not a valid ZIP archive") from exc
    with archive:
        infos = archive.infolist()
        if not infos or len(infos) > settings.max_zip_entries:
            raise PackageError("zip_entry_limit", "ZIP contains an invalid number of entries")
        casefolded_names: set[str] = set()
        roots: set[str] = set()
        total_uncompressed = 0
        for info in infos:
            path = _safe_relative_path(info.filename.rstrip("/"), "ZIP entry")
            normalized = path.as_posix()
            if normalized.casefold() in casefolded_names:
                raise PackageError("duplicate_zip_entry", "ZIP contains duplicate entries")
            casefolded_names.add(normalized.casefold())
            roots.add(path.parts[0])
            mode = (info.external_attr >> 16) & 0xFFFF
            file_type = stat.S_IFMT(mode)
            if stat.S_ISLNK(mode) or (file_type and not (stat.S_ISREG(mode) or stat.S_ISDIR(mode))):
                raise PackageError("unsafe_zip_entry", "ZIP links and special files are not permitted")
            if info.flag_bits & 1:
                raise PackageError("encrypted_zip", "encrypted ZIP entries are not permitted")
            total_uncompressed += info.file_size
            if total_uncompressed > settings.max_uncompressed_bytes:
                raise PackageError("zip_size_limit", "ZIP uncompressed size exceeds the configured limit")
            if info.file_size and info.file_size > max(1, info.compress_size) * settings.max_compression_ratio:
                raise PackageError("zip_bomb", "ZIP entry exceeds the configured compression ratio")
        if len(roots) != 1:
            raise PackageError("invalid_layout", "ZIP must contain exactly one top-level job directory")
        root = next(iter(roots))
        written = 0
        for info in infos:
            relative = PurePosixPath(info.filename.rstrip("/"))
            destination = unpacked.joinpath(*relative.parts)
            if info.is_dir():
                destination.mkdir(parents=True, exist_ok=True)
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            try:
                with archive.open(info) as source, destination.open("xb") as target:
                    while chunk := source.read(1024 * 1024):
                        written += len(chunk)
                        if written > settings.max_uncompressed_bytes:
                            raise PackageError("zip_size_limit", "ZIP uncompressed size exceeds the configured limit")
                        target.write(chunk)
            except PackageError:
                raise
            except (OSError, RuntimeError, EOFError, zipfile.BadZipFile) as exc:
                raise PackageError("invalid_zip", "ZIP entry could not be safely extracted") from exc
            if destination.stat().st_size != info.file_size:
                raise PackageError("invalid_zip", "ZIP entry size is inconsistent")
    job_dir = unpacked / root
    manifest_path = job_dir / "manifest.json"
    if not manifest_path.is_file():
        raise PackageError("missing_manifest", "package must contain <job-id>/manifest.json")
    try:
        with manifest_path.open("r", encoding="utf-8") as manifest_file:
            manifest = json.load(manifest_file)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise PackageError("invalid_manifest", "manifest.json is not valid UTF-8 JSON") from exc
    return _validate_manifest(manifest, root, job_dir)


def import_package(
    zip_path: Path,
    stage_dir: Path,
    settings: Settings,
    db: Database,
    *,
    actor_type: str,
    actor_id: str,
    remote_ip: str | None,
) -> dict[str, Any]:
    package = validate_and_extract(zip_path, stage_dir, settings)
    final_job = settings.jobs_dir / package.job_id
    final_bundle = settings.bundles_dir / f"{package.job_id}.zip"
    moved_job = False
    moved_bundle = False
    try:
        with db.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute("SELECT 1 FROM jobs WHERE job_id = ?", (package.job_id,)).fetchone():
                raise PackageError("duplicate_job", "job_id already exists", 409)
            if final_job.exists() or final_bundle.exists():
                raise PackageError("duplicate_job", "job_id already exists in storage", 409)
            os.replace(package.extracted_dir, final_job)
            moved_job = True
            os.replace(zip_path, final_bundle)
            moved_bundle = True
            source = package.manifest["source"]
            counts = package.manifest["counts"]
            connection.execute(
                """INSERT INTO jobs
                   (job_id, created_at, imported_at, source_filename, source_sha256, source_size_bytes,
                    sections_count, questions_count, assets_count, language, console, subconsole, manifest_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    package.job_id, package.manifest["created_at"], utc_now(), source["filename"],
                    source["sha256"].lower(), source["size_bytes"], counts["sections"], counts["questions"],
                    counts["assets"], package.language, package.console, package.subconsole,
                    json.dumps(package.manifest, ensure_ascii=False, separators=(",", ":")),
                ),
            )
            complete_id = None
            for artifact in package.artifacts:
                artifact_cursor = connection.execute(
                    "INSERT INTO artifacts(job_id, type, path, size_bytes, sha256, records) VALUES (?, ?, ?, ?, ?, ?)",
                    (package.job_id, artifact["type"], artifact["path"], artifact["size_bytes"], artifact["sha256"], artifact["records"]),
                )
                if artifact["path"] == package.complete_path:
                    complete_id = artifact_cursor.lastrowid
            connection.execute("UPDATE jobs SET complete_artifact_id = ? WHERE job_id = ?", (complete_id, package.job_id))
            db.audit(connection, "job.import", actor_type=actor_type, actor_id=actor_id, job_id=package.job_id, remote_ip=remote_ip)
            connection.commit()
    except Exception:
        if moved_bundle:
            final_bundle.unlink(missing_ok=True)
        if moved_job:
            shutil.rmtree(final_job, ignore_errors=True)
        raise
    return {"job_id": package.job_id, "status": "available", "artifacts": len(package.artifacts)}


def delete_job(db: Database, settings: Settings, job_id: str, identity_id: str, remote_ip: str | None) -> bool:
    nonce = uuid.uuid4().hex
    job_path = settings.jobs_dir / job_id
    bundle_path = settings.bundles_dir / f"{job_id}.zip"
    trash_job = settings.staging_dir / f"delete-{nonce}-job"
    trash_bundle = settings.staging_dir / f"delete-{nonce}.zip"
    moved_job = moved_bundle = False
    try:
        with db.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute("SELECT 1 FROM jobs WHERE job_id = ?", (job_id,)).fetchone() is None:
                connection.rollback()
                return False
            if job_path.exists():
                os.replace(job_path, trash_job)
                moved_job = True
            if bundle_path.exists():
                os.replace(bundle_path, trash_bundle)
                moved_bundle = True
            connection.execute("DELETE FROM jobs WHERE job_id = ?", (job_id,))
            db.audit(connection, "job.delete", actor_type="user", actor_id=identity_id, job_id=job_id, remote_ip=remote_ip)
            connection.commit()
    except Exception:
        if moved_job and trash_job.exists() and not job_path.exists():
            os.replace(trash_job, job_path)
        if moved_bundle and trash_bundle.exists() and not bundle_path.exists():
            os.replace(trash_bundle, bundle_path)
        raise
    if moved_job:
        shutil.rmtree(trash_job, ignore_errors=True)
    if moved_bundle:
        trash_bundle.unlink(missing_ok=True)
    return True
