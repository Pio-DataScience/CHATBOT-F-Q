"""Create self-contained, content-addressed JSON job exports."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import shutil
import tempfile
import unicodedata
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup


SCHEMA_VERSION = "1.0"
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


def _safe_slug(value: str, order: int) -> str:
    normalized = unicodedata.normalize("NFKC", value)
    safe = re.sub(r"[^\w-]+", "-", normalized, flags=re.UNICODE)
    safe = re.sub(r"-+", "-", safe).strip(" .-_")
    safe = safe[:100].rstrip(" .")
    if not safe or safe.upper() in _WINDOWS_RESERVED_NAMES:
        return f"section-{order:06d}"
    return safe


def _image_extension(media_type: str) -> str:
    media_type = media_type.lower()
    if media_type in _IMAGE_EXTENSIONS:
        return _IMAGE_EXTENSIONS[media_type]
    subtype = media_type.partition("/")[2].removeprefix("x-").split("+", 1)[0]
    extension = re.sub(r"[^a-z0-9]", "", subtype)[:12]
    return extension or "bin"


def _data_uri_image(src: str) -> tuple[str, bytes] | None:
    if not src.lower().startswith("data:image/"):
        return None

    header, separator, encoded = src.partition(",")
    if not separator:
        raise ValueError("image data URI has no payload")

    header_parts = [part.strip() for part in header[5:].split(";")]
    media_type = header_parts[0].lower()
    if "base64" not in {part.lower() for part in header_parts[1:]}:
        return None

    compact_payload = re.sub(r"\s+", "", encoded)
    try:
        data = base64.b64decode(compact_payload, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("invalid base64 image data URI") from exc
    return _image_extension(media_type), data


def _extract_answer(
    fragment_html: str,
    assets: dict[str, bytes],
    asset_names_by_hash: dict[str, str],
) -> dict[str, str]:
    soup = BeautifulSoup(fragment_html, "html.parser")
    answer = soup.select_one("div.faq-a")
    root = answer if answer is not None else soup

    for image in root.find_all("img"):
        src = image.get("src")
        if not isinstance(src, str):
            continue
        decoded = _data_uri_image(src)
        if decoded is None:
            continue

        extension, data = decoded
        digest = _sha256(data)
        filename = asset_names_by_hash.get(digest)
        if filename is None:
            filename = f"{digest}.{extension}"
            asset_names_by_hash[digest] = filename
            assets[filename] = data
        image["src"] = f"assets/{filename}"

    answer_html = str(root)
    answer_text = re.sub(r"\s+", " ", root.get_text(" ", strip=True)).strip()
    return {"html": answer_html, "text": answer_text}


def _validate_item(item: dict[str, Any], order: int) -> None:
    if not isinstance(item, dict):
        raise TypeError(f"item {order} must be a dictionary")
    for key in ("slug", "heading", "fragment_html"):
        if not isinstance(item.get(key), str):
            raise TypeError(f"item {order} field {key!r} must be a string")
    if not isinstance(item.get("level"), int) or isinstance(item.get("level"), bool):
        raise TypeError(f"item {order} field 'level' must be an integer")


def _questions_for_item(
    item: dict[str, Any], question_rows: list[dict[str, Any]], index: int
) -> list[dict[str, str]]:
    if index >= len(question_rows):
        heading = item["heading"]
        alternatives: list[Any] = []
    else:
        row = question_rows[index]
        if not isinstance(row, dict):
            raise TypeError(f"question row {index + 1} must be a dictionary")
        heading = row.get("heading", item["heading"])
        alternatives = row.get("alternatives", [])
        if not isinstance(heading, str):
            raise TypeError(
                f"question row {index + 1} field 'heading' must be a string"
            )
        if not isinstance(alternatives, list):
            raise TypeError(
                f"question row {index + 1} field 'alternatives' must be a list"
            )

    questions = [{"type": "heading", "text": heading}]
    for alternative in alternatives:
        if not isinstance(alternative, str):
            raise TypeError(
                f"question row {index + 1} alternatives must contain strings"
            )
        questions.append({"type": "generated", "text": alternative})
    return questions


def _unique_section_id(slug: str, used_ids: set[str]) -> str:
    base = slug or "section"
    candidate = base
    occurrence = 2
    while candidate in used_ids:
        candidate = f"{base}-{occurrence}"
        occurrence += 1
    used_ids.add(candidate)
    return candidate


def _size_shard(part: int, sections: list[dict[str, Any]], oversized: bool) -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "part": part,
        "oversized": oversized,
        "sections": sections,
    }


def _nested_section_size(section: dict[str, Any]) -> int:
    text = json.dumps(section, ensure_ascii=False, allow_nan=False, indent=2)
    # Sections are nested two indentation levels inside the shard's array.
    return len(text.encode("utf-8")) + (4 * len(text.splitlines()))


def _size_shard_byte_size(
    part: int, nested_section_sizes: list[int], oversized: bool = False
) -> int:
    empty_size = len(_json_bytes(_size_shard(part, [], oversized)))
    if not nested_section_sizes:
        return empty_size
    # Replacing [] with a multiline array adds four framing bytes, plus a
    # comma and newline between each pair of pre-indented section documents.
    return (
        empty_size
        + 4
        + sum(nested_section_sizes)
        + (2 * (len(nested_section_sizes) - 1))
    )


def _pack_size_shards(
    sections: list[dict[str, Any]], shard_size_bytes: int
) -> list[dict[str, Any]]:
    shards: list[dict[str, Any]] = []
    current: list[dict[str, Any]] = []
    current_sizes: list[int] = []
    part = 1

    for section in sections:
        section_size = _nested_section_size(section)
        candidate = current + [section]
        candidate_sizes = current_sizes + [section_size]
        if _size_shard_byte_size(part, candidate_sizes) <= shard_size_bytes:
            current = candidate
            current_sizes = candidate_sizes
            continue

        if current:
            shards.append(_size_shard(part, current, False))
            part += 1

        if _size_shard_byte_size(part, [section_size]) > shard_size_bytes:
            shards.append(_size_shard(part, [section], True))
            part += 1
            current = []
            current_sizes = []
        else:
            current = [section]
            current_sizes = [section_size]

    if current:
        shards.append(_size_shard(part, current, False))
    return shards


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


def export_job(
    job_dir: Path,
    source_docx: Path,
    items: list[dict],
    question_rows: list[dict],
    metadata: dict,
    job_id: str,
    shard_size_bytes: int = 10 * 1024 * 1024,
) -> dict:
    """Export a completed job and atomically publish its immutable directory."""
    _validate_job_id(job_id)
    if not isinstance(shard_size_bytes, int) or isinstance(shard_size_bytes, bool):
        raise TypeError("shard_size_bytes must be an integer")
    if shard_size_bytes <= 0:
        raise ValueError("shard_size_bytes must be positive")
    if not isinstance(items, list) or not isinstance(question_rows, list):
        raise TypeError("items and question_rows must be lists")
    if not isinstance(metadata, dict):
        raise TypeError("metadata must be a dictionary")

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

    # A JSON round trip validates the metadata and isolates the exported value
    # from later caller mutation.
    metadata_copy = json.loads(_json_bytes(metadata).decode("utf-8"))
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
    sections: list[dict[str, Any]] = []
    used_section_ids: set[str] = set()
    for index, item in enumerate(items):
        order = index + 1
        _validate_item(item, order)
        sections.append(
            {
                "section_id": _unique_section_id(item["slug"], used_section_ids),
                "order": order,
                "slug": item["slug"],
                "heading": item["heading"],
                "heading_level": item["level"],
                "answer": _extract_answer(
                    item["fragment_html"], assets, asset_names_by_hash
                ),
                "questions": _questions_for_item(item, question_rows, index),
            }
        )

    result = {
        "schema_version": SCHEMA_VERSION,
        "job": {
            "id": job_id,
            "created_at": created_at,
            "source": source_metadata,
            "metadata": metadata_copy,
        },
        "sections": sections,
    }
    size_shards = _pack_size_shards(sections, shard_size_bytes)

    parent = job_dir.parent
    parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{job_dir.name}.tmp-", dir=parent))
    try:
        source_path = staging / "source" / "original.docx"
        complete_path = staging / "complete" / "result.json"
        section_dir = staging / "shards" / "sections"
        size_dir = staging / "shards" / "size"
        asset_dir = staging / "assets"
        for directory in (source_path.parent, complete_path.parent, section_dir, size_dir):
            directory.mkdir(parents=True, exist_ok=True)

        source_path.write_bytes(source_data)
        complete_path.write_bytes(_json_bytes(result))

        section_paths: list[Path] = []
        for section in sections:
            safe_slug = _safe_slug(section["slug"], section["order"])
            path = section_dir / f"{section['order']:06d}-{safe_slug}.json"
            path.write_bytes(_json_bytes(section))
            section_paths.append(path)

        size_paths: list[Path] = []
        for shard in size_shards:
            path = size_dir / f"part-{shard['part']:04d}.json"
            path.write_bytes(_json_bytes(shard))
            size_paths.append(path)

        asset_paths: list[Path] = []
        if assets:
            asset_dir.mkdir(parents=True, exist_ok=True)
            for filename in sorted(assets):
                path = asset_dir / filename
                path.write_bytes(assets[filename])
                asset_paths.append(path)

        artifacts = [
            _artifact(staging, source_path, "source"),
            _artifact(staging, complete_path, "complete", len(sections)),
        ]
        artifacts.extend(
            _artifact(staging, path, "section", 1) for path in section_paths
        )
        artifacts.extend(
            _artifact(
                staging,
                path,
                "size",
                len(size_shards[index]["sections"]),
            )
            for index, path in enumerate(size_paths)
        )
        artifacts.extend(_artifact(staging, path, "asset") for path in asset_paths)

        manifest = {
            "schema_version": SCHEMA_VERSION,
            "job_id": job_id,
            "status": "available",
            "created_at": created_at,
            "source": source_metadata,
            "counts": {
                "sections": len(sections),
                "questions": sum(len(section["questions"]) for section in sections),
                "assets": len(asset_paths),
                "section_shards": len(section_paths),
                "size_shards": len(size_paths),
                "artifacts": len(artifacts),
            },
            "artifacts": artifacts,
        }
        (staging / "manifest.json").write_bytes(_json_bytes(manifest))
        staging.replace(job_dir)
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
        job_id = manifest["job_id"]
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
                archive.write(path, arcname=f"{job_id}/{relative_path}")
        os.replace(temporary_path, bundle_path)
    except BaseException:
        temporary_path.unlink(missing_ok=True)
        raise
    return bundle_path
