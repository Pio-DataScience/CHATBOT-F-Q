"""Create self-contained v2 JSON job exports."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import math
import os
import re
import shutil
import tempfile
import time
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup


SCHEMA_VERSION = "2.0"
_JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_WINDOWS_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{number}" for number in range(1, 10)),
    *(f"LPT{number}" for number in range(1, 10)),
}
_IMAGE_EXTENSIONS = {
    "image/avif": "avif",
    "image/bmp": "bmp",
    "image/gif": "gif",
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/svg+xml": "svg",
    "image/tiff": "tiff",
    "image/vnd.microsoft.icon": "ico",
    "image/webp": "webp",
    "image/x-icon": "ico",
}
_FINALIZE_BACKOFF_SECONDS = (0.01, 0.02, 0.04)


def _json_bytes(value: Any) -> bytes:
    text = json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        indent=2,
    )
    return (text + "\n").encode("utf-8")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _validate_job_id(job_id: str) -> None:
    if not isinstance(job_id, str) or not _JOB_ID_RE.fullmatch(job_id):
        raise ValueError(
            "job_id must be a single ASCII path-safe component of 1-128 characters"
        )
    reserved_stem = job_id.split(".", 1)[0].upper()
    if (
        job_id in {".", ".."}
        or job_id.endswith(".")
        or reserved_stem in _WINDOWS_RESERVED_NAMES
    ):
        raise ValueError(f"invalid job_id: {job_id!r}")


def _data_uri_image(src: str) -> tuple[str, str, bytes] | None:
    if not src.lower().startswith("data:image/"):
        return None

    header, separator, encoded = src.partition(",")
    if not separator:
        raise ValueError("image data URI has no payload")

    header_parts = [part.strip() for part in header[5:].split(";")]
    media_type = header_parts[0].lower()
    extension = _IMAGE_EXTENSIONS.get(media_type)
    if extension is None:
        raise ValueError(f"unsupported image media type: {media_type!r}")
    if "base64" not in {part.lower() for part in header_parts[1:]}:
        raise ValueError("image data URI must use base64 encoding")

    compact_payload = re.sub(r"\s+", "", encoded)
    try:
        data = base64.b64decode(compact_payload, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("invalid base64 image data URI") from exc
    return media_type, extension, data


def _extract_answer_html(
    fragment_html: str,
    assets: dict[str, bytes],
    asset_names_by_hash: dict[str, str],
    image_mode: str,
) -> str:
    soup = BeautifulSoup(fragment_html, "html.parser")
    answer = soup.select_one("div.faq-a")
    root = answer if answer is not None else soup

    for image in root.find_all("img"):
        src = image.get("src")
        if not isinstance(src, str) or not src:
            raise ValueError("answer image must have a source")
        decoded = _data_uri_image(src)
        if decoded is None:
            raise ValueError("answer images must use embedded base64 data URIs")

        media_type, extension, data = decoded
        if image_mode == "base64":
            encoded = base64.b64encode(data).decode("ascii")
            image["src"] = f"data:{media_type};base64,{encoded}"
        else:
            digest = _sha256(data)
            filename = asset_names_by_hash.get(digest)
            if filename is None:
                filename = f"{digest}.{extension}"
                asset_names_by_hash[digest] = filename
                assets[filename] = data
            image["src"] = f"assets/{filename}"

    return str(root)


def _require_integer(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{label} must be an integer")
    return value


def _validate_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(metadata, dict):
        raise TypeError("metadata must be a dictionary")
    for key in ("product", "console", "subconsole", "lang", "answers_to"):
        if key not in metadata:
            raise ValueError(f"metadata field {key!r} is required")

    if metadata["product"] not in {"BANKBI", "BPM"}:
        raise ValueError("metadata field 'product' must be BANKBI or BPM")
    _require_integer(metadata["console"], "metadata field 'console'")
    _require_integer(metadata["subconsole"], "metadata field 'subconsole'")
    _require_integer(metadata["lang"], "metadata field 'lang'")
    if metadata["answers_to"] not in {"AR", "OTH"}:
        raise ValueError("metadata field 'answers_to' must be AR or OTH")
    image_mode = metadata.get("image_mode", "assets")
    if image_mode not in {"assets", "base64"}:
        raise ValueError("metadata field 'image_mode' must be assets or base64")

    scalar_types = (str, int, float, bool, type(None))
    for key, value in metadata.items():
        if not isinstance(key, str):
            raise TypeError("metadata keys must be strings")
        if not isinstance(value, scalar_types):
            raise TypeError(f"metadata field {key!r} must be a JSON scalar")
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError(f"metadata field {key!r} must be finite")

    # Isolate the export from later caller mutation and enforce JSON encoding.
    metadata_copy = json.loads(_json_bytes(metadata).decode("utf-8"))
    metadata_copy.setdefault("image_mode", "assets")
    return metadata_copy


def _validate_item(item: dict[str, Any], order: int) -> None:
    if not isinstance(item, dict):
        raise TypeError(f"item {order} must be a dictionary")
    for key in ("slug", "heading", "fragment_html"):
        if not isinstance(item.get(key), str):
            raise TypeError(f"item {order} field {key!r} must be a string")
    _require_integer(item.get("level"), f"item {order} field 'level'")
    if "source_order" in item:
        source_order = _require_integer(
            item["source_order"], f"item {order} field 'source_order'"
        )
        if source_order != order:
            raise ValueError(f"item {order} source_order does not match its ordinal")


def _aligned_questions(
    item: dict[str, Any], row: dict[str, Any], order: int
) -> list[str]:
    if not isinstance(row, dict):
        raise TypeError(f"question row {order} must be a dictionary")
    for key, expected in (
        ("slug", item["slug"]),
        ("heading", item["heading"]),
        ("level", item["level"]),
    ):
        if key not in row:
            raise ValueError(f"question row {order} field {key!r} is required")
        if row[key] != expected or type(row[key]) is not type(expected):
            raise ValueError(
                f"question row {order} field {key!r} does not match item {order}"
            )
    if "source_order" in row:
        source_order = _require_integer(
            row["source_order"], f"question row {order} field 'source_order'"
        )
        if source_order != order:
            raise ValueError(
                f"question row {order} source_order does not match its ordinal"
            )

    alternatives = row.get("alternatives")
    if not isinstance(alternatives, list):
        raise TypeError(f"question row {order} field 'alternatives' must be a list")
    texts = [item["heading"]]
    for alternative in alternatives:
        if not isinstance(alternative, str):
            raise TypeError(
                f"question row {order} alternatives must contain strings"
            )
        texts.append(alternative)
    for text in texts:
        if len(text) > 1000:
            raise ValueError("question text must not exceed 1000 characters")
    return texts


def _question_record(
    question_id: int,
    answer_id: int,
    text: str,
    metadata: dict[str, Any],
) -> dict[str, Any]:
    return {
        "ID": question_id,
        "PRODUCT": metadata["product"],
        "COUNTRY_CODE": 0,
        "INST_CODE": 0,
        "LANG_ID": metadata["lang"],
        "CONSOLE_CODE": metadata["console"],
        "SUB_CONSOLE_CODE": metadata["subconsole"],
        "BANK_MAP_CODE": "0",
        "QUESTION_TEXT": text,
        "VECTOR_CSV": "0",
        "HIT_COUNT": 0,
        "ANSWER_ID": answer_id,
    }


def _artifact(
    root: Path, path: Path, artifact_type: str, records: int | None = None
) -> dict[str, Any]:
    data = path.read_bytes()
    entry: dict[str, Any] = {
        "type": artifact_type,
        "path": path.relative_to(root).as_posix(),
        "size_bytes": len(data),
        "sha256": _sha256(data),
    }
    if records is not None:
        entry["records"] = records
    return entry


def _replace_with_retry(source: Path, destination: Path) -> None:
    for delay in (*_FINALIZE_BACKOFF_SECONDS, None):
        try:
            if destination.exists():
                raise FileExistsError(f"job directory already exists: {destination}")
            source.replace(destination)
            return
        except PermissionError:
            if delay is None:
                raise
            time.sleep(delay)


def _publish_staging(staging: Path, job_dir: Path) -> None:
    try:
        _replace_with_retry(staging, job_dir)
        return
    except PermissionError:
        pass

    fallback = job_dir.parent / f".{job_dir.name}.publish-{uuid.uuid4().hex}"
    try:
        shutil.copytree(staging, fallback)
        _replace_with_retry(fallback, job_dir)
    finally:
        shutil.rmtree(fallback, ignore_errors=True)
        shutil.rmtree(staging, ignore_errors=True)


def export_job(
    job_dir: Path,
    source_docx: Path,
    items: list[dict],
    question_rows: list[dict],
    metadata: dict,
    job_id: str,
    shard_size_bytes: int | None = None,
) -> dict:
    """Export a completed v2 job and atomically publish its directory.

    ``shard_size_bytes`` is accepted temporarily for existing callers and is
    ignored because v2 exports never contain shards.
    """
    del shard_size_bytes
    _validate_job_id(job_id)
    if not isinstance(items, list) or not isinstance(question_rows, list):
        raise TypeError("items and question_rows must be lists")
    if len(question_rows) != len(items):
        raise ValueError("question_rows must contain exactly one row per item")
    metadata_copy = _validate_metadata(metadata)

    job_dir = Path(job_dir)
    source_docx = Path(source_docx)
    if not job_dir.name or job_dir.name in {".", ".."}:
        raise ValueError("job_dir must identify a job directory")
    if job_dir.exists():
        raise FileExistsError(f"job directory already exists: {job_dir}")
    if not source_docx.is_file():
        raise FileNotFoundError(f"source DOCX does not exist: {source_docx}")
    if source_docx.suffix.lower() != ".docx":
        raise ValueError("source_docx must have a .docx extension")
    if job_dir.resolve(strict=False) == source_docx.resolve():
        raise ValueError("job_dir and source_docx must be different paths")

    source_data = source_docx.read_bytes()
    source_metadata = {
        "filename": source_docx.name,
        "sha256": _sha256(source_data),
        "size_bytes": len(source_data),
    }
    created_at = datetime.now(timezone.utc).isoformat(timespec="microseconds").replace(
        "+00:00", "Z"
    )

    assets: dict[str, bytes] = {}
    asset_names_by_hash: dict[str, str] = {}
    recordset: list[dict[str, Any]] = []
    next_question_id = 1
    for index, (item, row) in enumerate(zip(items, question_rows)):
        answer_id = index + 1
        _validate_item(item, answer_id)
        question_texts = _aligned_questions(item, row, answer_id)
        questions = []
        for text in question_texts:
            questions.append(
                _question_record(next_question_id, answer_id, text, metadata_copy)
            )
            next_question_id += 1

        answer_html = _extract_answer_html(
            item["fragment_html"],
            assets,
            asset_names_by_hash,
            metadata_copy["image_mode"],
        )
        answers_to_ar = metadata_copy["answers_to"] == "AR"
        recordset.append(
            {
                "ID": answer_id,
                "PRODUCT": metadata_copy["product"],
                "CONSOLE_CODE": metadata_copy["console"],
                "SUB_CONSOLE_CODE": metadata_copy["subconsole"],
                "COUNTRY_CODE": 0,
                "INST_CODE": 0,
                "BANK_MAP_CODE": "0",
                "ANSWER_TEXT_AR": answer_html if answers_to_ar else None,
                "CREATED_AT": created_at,
                "ANSWER_TEXT_OTH": None if answers_to_ar else answer_html,
                "LANG_ID": metadata_copy["lang"],
                "questions": questions,
            }
        )

    result = {"recordset": recordset}
    parent = job_dir.parent
    parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{job_dir.name}.tmp-", dir=parent))
    try:
        source_path = staging / "source" / "original.docx"
        complete_path = staging / "complete" / "result.json"
        source_path.parent.mkdir(parents=True, exist_ok=True)
        complete_path.parent.mkdir(parents=True, exist_ok=True)
        source_path.write_bytes(source_data)
        complete_path.write_bytes(_json_bytes(result))

        asset_paths: list[Path] = []
        if assets:
            asset_dir = staging / "assets"
            asset_dir.mkdir(parents=True, exist_ok=True)
            for filename in sorted(assets):
                path = asset_dir / filename
                path.write_bytes(assets[filename])
                asset_paths.append(path)

        artifacts = [
            _artifact(staging, source_path, "source"),
            _artifact(staging, complete_path, "complete", len(recordset)),
        ]
        artifacts.extend(_artifact(staging, path, "asset") for path in asset_paths)
        manifest = {
            "schema_version": SCHEMA_VERSION,
            "job_id": job_id,
            "status": "available",
            "id_scope": "job",
            "created_at": created_at,
            "product": metadata_copy["product"],
            "metadata": metadata_copy,
            "source": source_metadata,
            "counts": {
                "answers": len(recordset),
                "questions": next_question_id - 1,
                "assets": len(asset_paths),
                "artifacts": len(artifacts),
            },
            "artifacts": artifacts,
        }
        (staging / "manifest.json").write_bytes(_json_bytes(manifest))
        _publish_staging(staging, job_dir)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise

    return result


def create_job_bundle(job_dir: Path) -> Path:
    """Create an atomic ZIP bundle containing a completed exported job."""
    job_dir = Path(job_dir)
    if not job_dir.is_dir():
        raise FileNotFoundError(f"job directory does not exist: {job_dir}")

    manifest_path = job_dir / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"job manifest does not exist: {manifest_path}")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        job_id = manifest["package_id"] if manifest.get("format") == "pio-chatbot-faq" else manifest["job_id"]
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        raise ValueError("job manifest does not contain a valid job_id") from exc
    _validate_job_id(job_id)

    bundle_path = job_dir.parent / f"{job_id}.zip"
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{job_id}.tmp-", suffix=".zip", dir=job_dir.parent
    )
    os.close(descriptor)
    temporary_path = Path(temporary_name)
    try:
        with zipfile.ZipFile(
            temporary_path, "w", compression=zipfile.ZIP_DEFLATED
        ) as archive:
            paths = sorted(
                job_dir.rglob("*"),
                key=lambda path: path.relative_to(job_dir).as_posix(),
            )
            for path in paths:
                if path.is_symlink():
                    raise ValueError(f"job bundle cannot contain symbolic links: {path}")
                if not path.is_file():
                    continue
                if path.resolve() == bundle_path.resolve(strict=False):
                    continue
                relative_path = path.relative_to(job_dir).as_posix()
                archive_path = (
                    relative_path if manifest.get("format") == "pio-chatbot-faq"
                    else f"{job_id}/{relative_path}"
                )
                archive.write(path, arcname=archive_path)
        os.replace(temporary_path, bundle_path)
    except BaseException:
        temporary_path.unlink(missing_ok=True)
        raise
    return bundle_path
