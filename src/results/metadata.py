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
    if isinstance(value, dict) and value.get("compilation_mode") == "hybrid":
        return _validate_hybrid_metadata(value, job_id, sha256)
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


def _validate_hybrid_metadata(value, job_id, sha256):
    expected = {"job_id", "bundle_sha256", "source_language", "source_languages", "content_languages", "translation_requested", "translation_status", "compilation_mode", "source_documents", "processing_report", "summary"}
    if set(value) != expected or value["job_id"] != job_id or value["bundle_sha256"] != sha256:
        raise ValueError("Hybrid compilation metadata does not match this bundle")
    docs = value["source_documents"]
    if not isinstance(docs, list) or not 1 <= len(docs) <= 2:
        raise ValueError("Hybrid metadata requires one or two source documents")
    langs = []
    for doc in docs:
        if not isinstance(doc, dict) or set(doc) != {"lang", "filename", "sha256", "sections_count"}:
            raise ValueError("Invalid hybrid source document metadata")
        if type(doc["lang"]) is not int or doc["lang"] not in (1, 2) or doc["lang"] in langs:
            raise ValueError("Invalid hybrid source languages")
        langs.append(doc["lang"])
        if not isinstance(doc["filename"], str) or not doc["filename"].strip() or len(doc["filename"]) > 255:
            raise ValueError("Invalid hybrid source filename")
        if not isinstance(doc["sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", doc["sha256"]) or type(doc["sections_count"]) is not int or doc["sections_count"] <= 0:
            raise ValueError("Invalid hybrid source hash/count")
    langs.sort()
    if not isinstance(value["source_languages"], list) or any(type(lang) is not int for lang in value["source_languages"]) or not isinstance(value["content_languages"], list) or any(type(lang) is not int for lang in value["content_languages"]):
        raise ValueError("Hybrid language IDs must be integers")
    if len(langs) == 1 and type(value["source_language"]) is not int:
        raise ValueError("Hybrid single-original language must be an integer")
    if value["source_languages"] != langs or value["source_language"] != (langs[0] if len(langs) == 1 else None) or value["content_languages"] != [1, 2]:
        raise ValueError("Hybrid language provenance is inconsistent")
    translated = value["translation_requested"]
    if type(translated) is not bool or value["translation_status"] != ("complete" if translated else "not_requested"):
        raise ValueError("Hybrid translation status is inconsistent")
    descriptor = value["processing_report"]
    from .report import MAX_REPORT_BYTES
    if not isinstance(descriptor, dict) or set(descriptor) != {"sha256", "size"} or not isinstance(descriptor["sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", descriptor["sha256"]) or type(descriptor["size"]) is not int or not 0 < descriptor["size"] <= MAX_REPORT_BYTES:
        raise ValueError("Invalid processing report descriptor")
    summary = value["summary"]
    fields = {"source_sections", "intents", "matched_intents", "unmatched_intents", "failed_intents", "all_source_sections_accounted_for"}
    if not isinstance(summary, dict) or set(summary) != fields or summary["all_source_sections_accounted_for"] is not True:
        raise ValueError("Invalid hybrid coverage summary")
    if any(type(summary[k]) is not int or summary[k] < 0 for k in fields - {"all_source_sections_accounted_for"}):
        raise ValueError("Invalid hybrid summary counts")
    if summary["failed_intents"] or summary["intents"] != summary["matched_intents"] + summary["unmatched_intents"] or summary["source_sections"] != 2 * summary["matched_intents"] + summary["unmatched_intents"] or summary["source_sections"] != sum(d["sections_count"] for d in docs) or translated != (summary["unmatched_intents"] > 0):
        raise ValueError("Hybrid summary must cover every source section without failures")
    return value


def write_hybrid_metadata(bundle, documents, report, descriptor):
    langs = sorted(d["lang"] for d in documents)
    translated = report["summary"]["unmatched_intents"] > 0
    value = {
        "job_id": bundle.stem, "bundle_sha256": bundle_sha256(bundle), "compilation_mode": "hybrid",
        "source_language": langs[0] if len(langs) == 1 else None, "source_languages": langs, "content_languages": [1, 2],
        "translation_requested": translated, "translation_status": "complete" if translated else "not_requested",
        "source_documents": [{k: d[k] for k in ("lang", "filename", "sha256")} | {"sections_count": len(d["sections"])} for d in documents],
        "processing_report": descriptor, "summary": report["summary"],
    }
    validate_metadata(value, bundle.stem, value["bundle_sha256"])
    # Keep only the small descriptor/provenance in the existing HTTP header.
    if len(json.dumps(value)) > 4096:
        raise ValueError("Hybrid metadata exceeds the publication header limit")
    from .report import write_json
    write_json(metadata_path(bundle), value)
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
