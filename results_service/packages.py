from __future__ import annotations

import base64
import binascii
import hashlib
import json
import math
import os
import re
import shutil
import stat
import time
import uuid
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import unquote, urlsplit

from .config import Settings
from .database import Database, utc_now
from src.results.pio import (
    PIO_CATALOG_VERSION, PIO_FORMAT,
    validate_manifest as validate_pio_manifest,
    validate_intents as validate_pio_intents,
)


JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
V2_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
V2_ASSET_PATH_RE = re.compile(r"^assets/[0-9a-f]{64}\.(?:avif|bmp|gif|ico|jpg|png|svg|tiff|webp)$")
V2_IMAGE_MEDIA_TYPES = {
    "image/avif",
    "image/bmp",
    "image/gif",
    "image/jpeg",
    "image/png",
    "image/svg+xml",
    "image/tiff",
    "image/vnd.microsoft.icon",
    "image/webp",
    "image/x-icon",
}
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
    schema_version: str
    product: str | None
    answers_count: int | None
    content_languages: tuple[int, ...] = ()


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


def _validate_manifest_v1(manifest: Any, root: str, extracted_dir: Path) -> ValidatedPackage:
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
        "1.0", None, None,
    )


ANSWER_FIELDS = {
    "ID", "PRODUCT", "CONSOLE_CODE", "SUB_CONSOLE_CODE", "COUNTRY_CODE",
    "INST_CODE", "LANG_ID", "BANK_MAP_CODE", "ANSWER_TEXT_AR",
    "ANSWER_TEXT_OTH", "CREATED_AT", "questions",
}
QUESTION_FIELDS = {
    "ID", "PRODUCT", "COUNTRY_CODE", "INST_CODE", "LANG_ID", "CONSOLE_CODE",
    "SUB_CONSOLE_CODE", "BANK_MAP_CODE", "QUESTION_TEXT", "VECTOR_CSV",
    "HIT_COUNT", "ANSWER_ID",
}


class _ImageSourceParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.sources: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "img":
            return
        for name, value in attrs:
            if name.lower() == "src" and value is not None:
                self.sources.append(value.strip())


def _utc_timestamp(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise PackageError("invalid_recordset", f"{label} must be a UTC ISO-8601 timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise PackageError("invalid_recordset", f"{label} must be a UTC ISO-8601 timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() != timezone.utc.utcoffset(parsed):
        raise PackageError("invalid_recordset", f"{label} must be a UTC ISO-8601 timestamp")
    return value


def _positive_id(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise PackageError("invalid_recordset", f"{label} must be a positive integer")
    return value


def _exact_fields(value: Any, expected: set[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != expected:
        raise PackageError(
            "invalid_recordset",
            f"{label} must contain exactly: {', '.join(sorted(expected))}",
        )
    return value


def _validate_dimensions(row: dict[str, Any], metadata: dict[str, Any], product: str, label: str) -> None:
    expected = {
        "PRODUCT": product,
        "CONSOLE_CODE": metadata["console"],
        "SUB_CONSOLE_CODE": metadata["subconsole"],
        "LANG_ID": metadata["lang"],
        "COUNTRY_CODE": 0,
        "INST_CODE": 0,
        "BANK_MAP_CODE": "0",
    }
    for field, value in expected.items():
        if type(row[field]) is not type(value) or row[field] != value:
            raise PackageError("dimension_mismatch", f"{label}.{field} does not match the manifest")


def _validate_base64_image_source(source: str, label: str) -> None:
    header, separator, payload = source.partition(",")
    if not separator:
        raise PackageError("invalid_base64_image", f"{label} has no Base64 payload")
    header_parts = [part.strip() for part in header[5:].split(";")]
    media_type = header_parts[0].lower()
    if media_type not in V2_IMAGE_MEDIA_TYPES:
        raise PackageError(
            "invalid_base64_image", f"{label} uses an unsupported image media type"
        )
    if "base64" not in {part.lower() for part in header_parts[1:]}:
        raise PackageError(
            "invalid_base64_image", f"{label} must use Base64 encoding"
        )
    try:
        base64.b64decode(re.sub(r"\s+", "", payload), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise PackageError(
            "invalid_base64_image", f"{label} contains invalid Base64 data"
        ) from exc


def _validate_image_sources(
    answer_html: str,
    declared_assets: set[str],
    image_mode: str,
    label: str,
) -> None:
    parser = _ImageSourceParser()
    try:
        parser.feed(answer_html)
        parser.close()
    except Exception as exc:
        raise PackageError("invalid_recordset", f"{label} contains invalid HTML") from exc
    for source in parser.sources:
        if image_mode == "base64":
            if not source.lower().startswith("data:image/"):
                raise PackageError(
                    "invalid_base64_image",
                    f"{label} images must use inline Base64 data URIs",
                )
            _validate_base64_image_source(source, label)
            continue
        parsed = urlsplit(source)
        if (
            parsed.scheme
            or parsed.netloc
            or parsed.query
            or parsed.fragment
            or not parsed.path
            or parsed.path.startswith(("/", "\\"))
            or "\\" in parsed.path
        ):
            raise PackageError("unsafe_asset_reference", f"{label} contains an unsafe local image reference")
        decoded = unquote(parsed.path)
        relative = _safe_relative_path(decoded, f"{label} image source")
        normalized = relative.as_posix()
        if not normalized.startswith("assets/") or normalized not in declared_assets:
            raise PackageError("undeclared_asset_reference", f"{label} references an undeclared asset: {normalized}")


def _validate_v2_recordset(
    document: Any,
    manifest: dict[str, Any],
    declared_assets: set[str],
) -> None:
    if not isinstance(document, dict) or set(document) != {"recordset"} or not isinstance(document["recordset"], list):
        raise PackageError("invalid_recordset", "complete/result.json root must contain exactly recordset as an array")
    metadata = manifest["metadata"]
    product = manifest["product"]
    answers_to = metadata["answers_to"]
    image_mode = metadata.get("image_mode", "assets")
    answer_ids: list[int] = []
    question_ids: list[int] = []
    question_count = 0
    for answer_index, raw_answer in enumerate(document["recordset"]):
        label = f"recordset[{answer_index}]"
        answer = _exact_fields(raw_answer, ANSWER_FIELDS, label)
        answer_id = _positive_id(answer["ID"], f"{label}.ID")
        answer_ids.append(answer_id)
        _validate_dimensions(answer, metadata, product, label)
        _utc_timestamp(answer["CREATED_AT"], f"{label}.CREATED_AT")
        populated = "ANSWER_TEXT_AR" if answers_to == "AR" else "ANSWER_TEXT_OTH"
        empty = "ANSWER_TEXT_OTH" if answers_to == "AR" else "ANSWER_TEXT_AR"
        if not isinstance(answer[populated], str) or answer[empty] is not None:
            raise PackageError("invalid_recordset", f"{label} answer text fields do not match metadata.answers_to")
        _validate_image_sources(
            answer[populated], declared_assets, image_mode, f"{label}.{populated}"
        )
        if not isinstance(answer["questions"], list) or not answer["questions"]:
            raise PackageError("invalid_recordset", f"{label}.questions must be a non-empty array")
        for question_index, raw_question in enumerate(answer["questions"]):
            question_label = f"{label}.questions[{question_index}]"
            question = _exact_fields(raw_question, QUESTION_FIELDS, question_label)
            question_ids.append(_positive_id(question["ID"], f"{question_label}.ID"))
            _validate_dimensions(question, metadata, product, question_label)
            if type(question["ANSWER_ID"]) is not int or question["ANSWER_ID"] != answer_id:
                raise PackageError("invalid_join", f"{question_label}.ANSWER_ID does not match its parent answer")
            if not isinstance(question["QUESTION_TEXT"], str) or len(question["QUESTION_TEXT"]) > 1000:
                raise PackageError("invalid_recordset", f"{question_label}.QUESTION_TEXT must be a string of at most 1000 characters")
            if question["VECTOR_CSV"] != "0" or type(question["VECTOR_CSV"]) is not str:
                raise PackageError("invalid_recordset", f"{question_label}.VECTOR_CSV must be the string 0")
            if question["HIT_COUNT"] != 0 or type(question["HIT_COUNT"]) is not int:
                raise PackageError("invalid_recordset", f"{question_label}.HIT_COUNT must be integer 0")
            question_count += 1
    if answer_ids != list(range(1, len(answer_ids) + 1)):
        raise PackageError("invalid_ids", "answer IDs must be unique and sequential from 1 for id_scope job")
    if question_ids != list(range(1, len(question_ids) + 1)):
        raise PackageError("invalid_ids", "question IDs must be unique and sequential from 1 for id_scope job")
    counts = manifest["counts"]
    if len(answer_ids) != counts["answers"] or question_count != counts["questions"]:
        raise PackageError("count_mismatch", "recordset counts do not match the manifest")


def _validate_manifest_v2(manifest: dict[str, Any], root: str, extracted_dir: Path) -> ValidatedPackage:
    required = {
        "schema_version", "job_id", "id_scope", "status", "created_at", "product",
        "metadata", "source", "counts", "artifacts",
    }
    missing = sorted(required - manifest.keys())
    if missing:
        raise PackageError("invalid_manifest", f"manifest.json is missing: {', '.join(missing)}")
    if set(manifest) != required:
        raise PackageError("invalid_manifest", "v2 manifest contains unsupported fields")
    job_id = manifest["job_id"]
    if not isinstance(job_id, str) or not JOB_ID_RE.fullmatch(job_id) or job_id in {".", ".."} or job_id.endswith(".") or job_id.split(".", 1)[0].upper() in WINDOWS_RESERVED_NAMES:
        raise PackageError("invalid_job_id", "job_id contains unsupported characters")
    if job_id != root:
        raise PackageError("job_id_mismatch", "top-level directory and manifest job_id do not match")
    if manifest["id_scope"] != "job":
        raise PackageError("invalid_manifest", "id_scope must be job")
    if manifest["status"] != "available":
        raise PackageError("invalid_status", "manifest status must be available")
    if not isinstance(manifest["product"], str) or manifest["product"] not in {"BANKBI", "BPM"}:
        raise PackageError("invalid_manifest", "product must be BANKBI or BPM")
    _utc_timestamp(manifest["created_at"], "created_at")

    metadata = manifest["metadata"]
    if not isinstance(metadata, dict):
        raise PackageError("invalid_manifest", "metadata must be an object")
    if metadata.get("product") != manifest["product"] or type(metadata.get("product")) is not str:
        raise PackageError("invalid_manifest", "metadata.product must match product")
    for field in ("console", "subconsole", "lang"):
        if isinstance(metadata.get(field), bool) or not isinstance(metadata.get(field), int):
            raise PackageError("invalid_manifest", f"metadata.{field} must be an integer")
    if not isinstance(metadata.get("answers_to"), str) or metadata["answers_to"] not in {"AR", "OTH"}:
        raise PackageError("invalid_manifest", "metadata.answers_to must be AR or OTH")
    if "image_mode" in metadata and metadata["image_mode"] not in {"assets", "base64"}:
        raise PackageError(
            "invalid_manifest", "metadata.image_mode must be assets or base64"
        )
    for field, value in metadata.items():
        if not isinstance(field, str) or not isinstance(value, (str, int, float, bool, type(None))):
            raise PackageError("invalid_manifest", "metadata values must be JSON scalars")
        if isinstance(value, float) and not math.isfinite(value):
            raise PackageError("invalid_manifest", f"metadata.{field} must be finite")

    source = manifest["source"]
    if not isinstance(source, dict) or set(source) != {"filename", "sha256", "size_bytes"}:
        raise PackageError("invalid_manifest", "source must contain exactly filename, sha256, and size_bytes")
    if not isinstance(source["filename"], str) or not source["filename"]:
        raise PackageError("invalid_manifest", "source.filename must be a non-empty string")
    source_size = _require_int(source["size_bytes"], "source.size_bytes")
    if not isinstance(source["sha256"], str) or not V2_SHA256_RE.fullmatch(source["sha256"]):
        raise PackageError("invalid_manifest", "source.sha256 must be a lowercase SHA-256 hex digest")

    counts = manifest["counts"]
    if not isinstance(counts, dict) or set(counts) != {"answers", "questions", "assets", "artifacts"}:
        raise PackageError("invalid_manifest", "v2 counts must contain exactly answers, questions, assets, and artifacts")
    for field in counts:
        _require_int(counts[field], f"counts.{field}")
    if not isinstance(manifest["artifacts"], list) or len(manifest["artifacts"]) != counts["artifacts"]:
        raise PackageError("count_mismatch", "counts.artifacts must match the artifact array")

    artifacts: list[dict[str, Any]] = []
    declared: set[str] = set()
    declared_casefolded: set[str] = set()
    assets: set[str] = set()
    source_artifacts: list[dict[str, Any]] = []
    complete_artifacts: list[dict[str, Any]] = []
    for index, item in enumerate(manifest["artifacts"]):
        if not isinstance(item, dict) or not {"type", "path", "size_bytes", "sha256"}.issubset(item):
            raise PackageError("invalid_manifest", f"artifacts[{index}] is incomplete")
        artifact_type = item["type"]
        if not isinstance(artifact_type, str) or artifact_type not in {"source", "complete", "asset"}:
            raise PackageError("invalid_manifest", "v2 artifacts may only be source, complete, or asset")
        allowed_fields = {"type", "path", "size_bytes", "sha256", "records"}
        if set(item) - allowed_fields:
            raise PackageError("invalid_manifest", f"artifacts[{index}] contains unsupported fields")
        relative = _safe_relative_path(item["path"], f"artifacts[{index}].path")
        normalized = relative.as_posix()
        if normalized.casefold() == "manifest.json" or normalized.casefold() in declared_casefolded:
            raise PackageError("invalid_manifest", f"duplicate or reserved artifact path: {normalized}")
        if normalized.startswith("shards/") or artifact_type in {"section", "size"}:
            raise PackageError("invalid_manifest", "v2 packages may not contain shard artifacts")
        if artifact_type == "complete" and normalized != "complete/result.json":
            raise PackageError("invalid_manifest", "the complete artifact path must be complete/result.json")
        if artifact_type == "source" and normalized != "source/original.docx":
            raise PackageError("invalid_manifest", "the source artifact path must be source/original.docx")
        if artifact_type == "asset" and not V2_ASSET_PATH_RE.fullmatch(normalized):
            raise PackageError("invalid_manifest", "asset artifact path does not match the v2 asset format")
        expected_size = _require_int(item["size_bytes"], f"artifacts[{index}].size_bytes")
        expected_hash = item["sha256"]
        if not isinstance(expected_hash, str) or not V2_SHA256_RE.fullmatch(expected_hash):
            raise PackageError("invalid_manifest", f"artifacts[{index}].sha256 must be a lowercase SHA-256 hex digest")
        records = item.get("records")
        if records is not None:
            records = _require_int(records, f"artifacts[{index}].records")
        if artifact_type == "complete":
            if records != counts["answers"]:
                raise PackageError("count_mismatch", "complete artifact records must match counts.answers")
        elif "records" in item:
            raise PackageError("invalid_manifest", "only the complete artifact may declare records")
        disk_path = extracted_dir.joinpath(*relative.parts)
        if not disk_path.is_file():
            raise PackageError("missing_artifact", f"declared artifact does not exist: {normalized}")
        if disk_path.stat().st_size != expected_size:
            raise PackageError("size_mismatch", f"artifact size does not match manifest: {normalized}")
        if _sha256(disk_path).lower() != expected_hash.lower():
            raise PackageError("checksum_mismatch", f"artifact checksum does not match manifest: {normalized}")
        if artifact_type == "asset" and PurePosixPath(normalized).stem != expected_hash:
            raise PackageError("checksum_mismatch", f"asset filename does not match its checksum: {normalized}")
        artifact = {"type": artifact_type, "path": normalized, "size_bytes": expected_size, "sha256": expected_hash.lower(), "records": records}
        artifacts.append(artifact)
        declared.add(normalized)
        declared_casefolded.add(normalized.casefold())
        if artifact_type == "source":
            source_artifacts.append(artifact)
        elif artifact_type == "complete":
            complete_artifacts.append(artifact)
        else:
            assets.add(normalized)

    actual_files = {path.relative_to(extracted_dir).as_posix() for path in extracted_dir.rglob("*") if path.is_file()}
    if actual_files != declared | {"manifest.json"}:
        extra = actual_files - declared - {"manifest.json"}
        if extra:
            raise PackageError("undeclared_file", f"package contains undeclared file: {sorted(extra)[0]}")
        raise PackageError("invalid_package", "package file inventory does not match manifest")
    if len(source_artifacts) != 1 or source_artifacts[0]["size_bytes"] != source_size or source_artifacts[0]["sha256"] != source["sha256"].lower():
        raise PackageError("source_mismatch", "source metadata must match exactly one source artifact")
    if len(complete_artifacts) != 1:
        raise PackageError("invalid_manifest", "v2 packages require exactly one complete/result.json complete artifact")
    if len(assets) != counts["assets"]:
        raise PackageError("count_mismatch", "counts.assets must match asset artifacts")
    if metadata.get("image_mode", "assets") == "base64" and assets:
        raise PackageError(
            "invalid_manifest", "base64 image mode may not contain asset artifacts"
        )
    try:
        with (extracted_dir / "complete" / "result.json").open("r", encoding="utf-8") as complete_file:
            document = json.load(complete_file)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise PackageError("invalid_complete_json", "complete/result.json is not valid UTF-8 JSON") from exc
    _validate_v2_recordset(document, manifest, assets)
    return ValidatedPackage(
        job_id, manifest, artifacts, extracted_dir, "complete/result.json",
        str(metadata["lang"]), str(metadata["console"]), str(metadata["subconsole"]),
        "2.0", manifest["product"], counts["answers"],
    )


def _validate_manifest_pio(manifest: dict, extracted_dir: Path) -> ValidatedPackage:
    try:
        validate_pio_manifest(manifest)
    except ValueError as exc:
        raise PackageError("invalid_manifest", str(exc)) from exc
    files = manifest["files"]
    actual = {path.relative_to(extracted_dir).as_posix() for path in extracted_dir.rglob("*") if path.is_file()}
    if actual != set(files) | {"manifest.json"}:
        raise PackageError("invalid_package", "PIO file inventory does not match manifest")
    artifacts = []
    for relative, entry in files.items():
        path = extracted_dir / relative
        if path.stat().st_size != entry["size"]:
            raise PackageError("size_mismatch", f"file size does not match manifest: {relative}")
        if _sha256(path) != entry["sha256"]:
            raise PackageError("checksum_mismatch", f"file checksum does not match manifest: {relative}")
        artifacts.append({
            "type": "intents" if relative == "intents.jsonl" else "asset",
            "path": relative, "size_bytes": entry["size"], "sha256": entry["sha256"],
            "records": manifest["counts"]["intents"] if relative == "intents.jsonl" else None,
        })
    try:
        with (extracted_dir / "intents.jsonl").open(encoding="utf-8") as source:
            intents = [json.loads(line) for line in source if line.strip()]
        validate_pio_intents(intents, manifest)
    except (ValueError, UnicodeError, OSError) as exc:
        raise PackageError("invalid_intents", str(exc)) from exc

    def single(values):
        values = set(values)
        return str(next(iter(values))) if len(values) == 1 else None

    return ValidatedPackage(
        manifest["package_id"], manifest, artifacts, extracted_dir, "intents.jsonl",
        single(p["lang"] for i in intents for p in i["phrases"]),
        single(i["console_code"] for i in intents),
        single(i["sub_console_code"] for i in intents),
        PIO_CATALOG_VERSION, None, manifest["counts"]["answers"],
        tuple(sorted({int(lang) for i in intents for lang in i["answers"]} | {p["lang"] for i in intents for p in i["phrases"]})),
    )


def _validate_manifest(manifest: Any, root: str, extracted_dir: Path) -> ValidatedPackage:
    if not isinstance(manifest, dict):
        raise PackageError("invalid_manifest", "manifest.json must contain a JSON object")
    if manifest.get("format") == PIO_FORMAT:
        return _validate_manifest_pio(manifest, extracted_dir)
    if manifest.get("schema_version") == "2.0":
        return _validate_manifest_v2(manifest, root, extracted_dir)
    return _validate_manifest_v1(manifest, root, extracted_dir)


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
        flat = any(info.filename == "manifest.json" and not info.is_dir() for info in infos)
        if not flat and len(roots) != 1:
            raise PackageError("invalid_layout", "ZIP must contain exactly one top-level job directory")
        root = "" if flat else next(iter(roots))
        written = 0
        for info in infos:
            relative = PurePosixPath(info.filename.rstrip("/"))
            # Flat PIO archives already contain package-relative paths. For
            # legacy wrapped archives, strip the redundant directory in staging
            # to avoid exceeding Windows' path limit for hashed assets.
            parts = relative.parts if flat else relative.parts[1:]
            destination = unpacked.joinpath(*parts)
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
    job_dir = unpacked
    manifest_path = job_dir / "manifest.json"
    if not manifest_path.is_file():
        raise PackageError("missing_manifest", "package must contain manifest.json at its package root")
    try:
        with manifest_path.open("r", encoding="utf-8") as manifest_file:
            manifest = json.load(manifest_file)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise PackageError("invalid_manifest", "manifest.json is not valid UTF-8 JSON") from exc
    if flat and (not isinstance(manifest, dict) or manifest.get("format") != PIO_FORMAT):
        raise PackageError("invalid_layout", "only PIO packages may omit the top-level directory")
    return _validate_manifest(manifest, root, job_dir)


def _replace_with_retry(source: Path, destination: Path) -> None:
    last_error: OSError | None = None
    for delay in (0.0, 0.05, 0.15, 0.3):
        if delay:
            time.sleep(delay)
        try:
            os.replace(source, destination)
            return
        except OSError as exc:
            last_error = exc
    assert last_error is not None
    raise last_error


def _finalize_directory(source: Path, destination: Path) -> None:
    try:
        _replace_with_retry(source, destination)
        return
    except OSError:
        pass

    # Windows antivirus/indexers can transiently hold an extracted directory.
    # Copy to a hidden sibling first so the final job name is still atomic.
    fallback = destination.parent / f".{destination.name}.import-{uuid.uuid4().hex}"
    try:
        shutil.copytree(source, fallback)
        _replace_with_retry(fallback, destination)
    except Exception:
        shutil.rmtree(fallback, ignore_errors=True)
        raise


def import_package(
    zip_path: Path,
    stage_dir: Path,
    settings: Settings,
    db: Database,
    *,
    actor_type: str,
    actor_id: str,
    remote_ip: str | None,
    compilation_metadata: dict | None = None,
) -> dict[str, Any]:
    package = validate_and_extract(zip_path, stage_dir, settings)
    provenance = {}
    if package.schema_version == PIO_CATALOG_VERSION:
        provenance = {
            "source_language": None, "content_languages": list(package.content_languages),
            "translation_requested": None, "translation_status": "unknown",
        }
    if compilation_metadata is not None:
        from src.results.metadata import bundle_sha256, validate_metadata
        try:
            provenance = validate_metadata(compilation_metadata, package.job_id, bundle_sha256(zip_path))
            if package.schema_version != PIO_CATALOG_VERSION:
                raise ValueError("Compilation metadata is supported only for PIO packages")
            expected = set(provenance["content_languages"])
            with (package.extracted_dir / "intents.jsonl").open(encoding="utf-8") as source:
                for line in source:
                    if not line.strip():
                        continue
                    intent = json.loads(line)
                    if {int(lang) for lang in intent["answers"]} != expected or {p["lang"] for p in intent["phrases"]} != expected:
                        raise ValueError("Every intent must contain all requested answer and phrase languages")
            if list(package.content_languages) != provenance["content_languages"]:
                raise ValueError("Compilation metadata languages do not match the package")
            package.language = "bilingual" if provenance["source_language"] is None else str(provenance["source_language"])
            if provenance.get("compilation_mode") == "hybrid" and provenance["summary"]["intents"] != package.manifest["counts"]["intents"]:
                raise ValueError("Hybrid report summary does not match exported intent counts")
        except ValueError as exc:
            raise PackageError("invalid_compilation_metadata", str(exc)) from exc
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
            _finalize_directory(package.extracted_dir, final_job)
            moved_job = True
            _replace_with_retry(zip_path, final_bundle)
            moved_bundle = True
            source = package.manifest["source"]
            counts = package.manifest["counts"]
            is_pio = package.schema_version == PIO_CATALOG_VERSION
            if is_pio:
                # PIO source describes a database, not a DOCX. These catalog-only
                # fields identify the intent artifact; the manifest is unchanged.
                intent_file = package.manifest["files"]["intents.jsonl"]
                source = {"filename": package.manifest["name"], "sha256": intent_file["sha256"], "size_bytes": intent_file["size"]}
            connection.execute(
                """INSERT INTO jobs
                   (job_id, created_at, imported_at, source_filename, source_sha256, source_size_bytes,
                     sections_count, questions_count, assets_count, language, console, subconsole, manifest_json,
                      schema_version, product, answers_count, compilation_metadata_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    package.job_id, package.manifest["created_at"], utc_now(), source["filename"],
                    source["sha256"].lower(), source["size_bytes"], counts.get("intents", counts.get("sections", 0)), counts["phrases"] if is_pio else counts["questions"],
                    counts["assets"], package.language, package.console, package.subconsole,
                    json.dumps(package.manifest, ensure_ascii=False, separators=(",", ":")),
                    package.schema_version, package.product, package.answers_count,
                    json.dumps(provenance, separators=(",", ":")),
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
            connection.execute("DELETE FROM compilation_snapshots WHERE job_id = ?", (package.job_id,))
            db.audit(connection, "job.import", actor_type=actor_type, actor_id=actor_id, job_id=package.job_id, remote_ip=remote_ip)
            connection.commit()
    except Exception:
        if moved_bundle:
            final_bundle.unlink(missing_ok=True)
        if moved_job:
            shutil.rmtree(final_job, ignore_errors=True)
        raise
    return {"job_id": package.job_id, "status": "available", "artifacts": len(package.artifacts)}


def backfill_pio_language_metadata(db: Database, settings: Settings) -> None:
    """Recover available languages for old catalogs, never guess source direction."""
    with db.connect() as connection:
        rows = connection.execute(
            "SELECT job_id FROM jobs WHERE schema_version = ? AND compilation_metadata_json = '{}'",
            (PIO_CATALOG_VERSION,),
        ).fetchall()
        for row in rows:
            job_id = row["job_id"]
            if not re.fullmatch(r"[0-9a-f]{32}", job_id):
                continue
            languages = set()
            try:
                with (settings.jobs_dir / job_id / "intents.jsonl").open(encoding="utf-8") as source:
                    for line in source:
                        if not line.strip():
                            continue
                        intent = json.loads(line)
                        languages.update(int(lang) for lang in intent["answers"])
                        languages.update(p["lang"] for p in intent["phrases"])
                if not languages <= {1, 2}:
                    continue
            except (OSError, ValueError, KeyError, TypeError):
                continue
            metadata = {
                "source_language": None, "content_languages": sorted(languages),
                "translation_requested": None, "translation_status": "unknown",
            }
            connection.execute(
                "UPDATE jobs SET compilation_metadata_json = ? WHERE job_id = ? AND compilation_metadata_json = '{}'",
                (json.dumps(metadata, separators=(",", ":")), job_id),
            )
        connection.commit()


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
