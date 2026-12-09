"""Catalog-only compilation provenance, kept outside portable PIO v1 ZIPs."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from pathlib import Path

from src.terminology import validate_terms


METADATA_HEADER = "X-Compilation-Metadata"


def bundle_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def metadata_path(bundle: Path) -> Path:
    return bundle.with_suffix(".metadata.json")


def validate_metadata(value: dict, job_id: str, sha256: str) -> dict:
    expected = {"job_id", "bundle_sha256", "source_language", "content_languages", "translation_requested", "translation_status"}
    if not isinstance(value, dict) or set(value) - {"terminology"} != expected:
        raise ValueError("Invalid compilation metadata fields")
    if value["job_id"] != job_id or value["bundle_sha256"] != sha256:
        raise ValueError("Compilation metadata does not match this bundle")
    source = value["source_language"]
    translated = value["translation_requested"]
    if type(source) is not int or source not in (1, 2) or type(translated) is not bool:
        raise ValueError("Invalid compilation source language or translation flag")
    languages = value["content_languages"]
    expected_languages = [1, 2] if translated else [source]
    if not isinstance(languages, list) or any(type(v) is not int for v in languages) or languages != expected_languages:
        raise ValueError("Compilation content languages do not match the request")
    if value["translation_status"] != ("complete" if translated else "not_requested"):
        raise ValueError("Invalid compilation translation status")
    if "terminology" in value:
        terminology = value["terminology"]
        if not translated or not isinstance(terminology, dict) or set(terminology) != {"source_sha256", "approved_terms", "policy"}:
            raise ValueError("Invalid compilation terminology metadata")
        if not isinstance(terminology["source_sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", terminology["source_sha256"]) or terminology["policy"] != "user_approved":
            raise ValueError("Invalid terminology document binding or approval policy")
        terms = validate_terms(terminology["approved_terms"])
        if not terms or terms != terminology["approved_terms"]:
            raise ValueError("Compilation approved names must be non-empty, normalized and distinct")
    return value


def write_bundle_metadata(bundle: Path, source: int, translated: bool, *, terminology=None) -> Path:
    value = {
        "job_id": bundle.stem, "bundle_sha256": bundle_sha256(bundle),
        "source_language": source, "content_languages": [1, 2] if translated else [source],
        "translation_requested": translated,
        "translation_status": "complete" if translated else "not_requested",
    }
    if terminology is not None:
        value["terminology"] = terminology
    validate_metadata(value, bundle.stem, value["bundle_sha256"])
    destination = metadata_path(bundle)
    fd, name = tempfile.mkstemp(prefix=f".{destination.name}.", dir=bundle.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as target:
            json.dump(value, target, separators=(",", ":"))
            target.flush()
            os.fsync(target.fileno())
        os.replace(name, destination)
    finally:
        Path(name).unlink(missing_ok=True)
    return destination


def read_bundle_metadata(bundle: Path) -> dict | None:
    path = metadata_path(bundle)
    if not path.exists():
        return None
    if path.stat().st_size > 4096:
        raise ValueError("Compilation metadata exceeds its size limit")
    return validate_metadata(json.loads(path.read_text(encoding="utf-8")), bundle.stem, bundle_sha256(bundle))
