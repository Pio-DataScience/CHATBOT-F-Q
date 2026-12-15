"""Bound, out-of-band hybrid processing reports (never inside PIO v1 ZIPs)."""

import hashlib
import json
import os
import re
import tempfile
from pathlib import Path

from src.utils.atomic import replace_with_retry


REPORT_FORMAT = "faq-hybrid-processing/1"
MAX_REPORT_BYTES = 8 * 1024 * 1024


def report_path(bundle):
    return Path(bundle).with_suffix(".processing.json")


def write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2).encode("utf-8")
    if len(encoded) > MAX_REPORT_BYTES:
        raise ValueError("Processing report exceeds its size limit")
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as target:
            target.write(encoded)
            target.flush()
            os.fsync(target.fileno())
        replace_with_retry(name, path)
    finally:
        Path(name).unlink(missing_ok=True)
    return {"sha256": hashlib.sha256(encoded).hexdigest(), "size": len(encoded)}


def validate_report(report, *, job_id, bundle_sha256=None, intent_keys=None, complete=False):
    if not isinstance(report, dict) or report.get("format") != REPORT_FORMAT or report.get("job_id") != job_id:
        raise ValueError("Processing report identity/format does not match this job")
    if bundle_sha256 is not None and report.get("bundle_sha256") != bundle_sha256:
        raise ValueError("Processing report does not match this ZIP")
    if complete and report.get("status") != "complete":
        raise ValueError("A failed/incomplete processing report cannot be published")
    documents = report.get("documents")
    rows = report.get("sections")
    if not isinstance(documents, list) or not 1 <= len(documents) <= 2 or not isinstance(rows, list) or not rows:
        raise ValueError("Processing report must account for its source documents and sections")
    source_ids, langs, inventory_by_id = set(), set(), {}
    for doc in documents:
        if not isinstance(doc, dict) or type(doc.get("lang")) is not int or doc["lang"] not in (1, 2) or doc["lang"] in langs:
            raise ValueError("Processing report has invalid source languages")
        langs.add(doc["lang"])
        if not isinstance(doc.get("sha256"), str) or not re.fullmatch(r"[0-9a-f]{64}", doc["sha256"]):
            raise ValueError("Processing report has an invalid document hash")
        inventory = doc.get("sections")
        if not isinstance(inventory, list) or not inventory:
            raise ValueError("Processing report is missing its source inventory")
        for section in inventory:
            key = section.get("id") if isinstance(section, dict) else None
            if not isinstance(key, str) or not re.fullmatch(str(doc["lang"]) + r":p\d{6,}", key) or key in source_ids:
                raise ValueError("Processing report has duplicate/invalid source sections")
            source_ids.add(key)
            inventory_by_id[key] = section
    terminology = report.get("terminology", {})
    automatic = terminology.get("source_grounded") if isinstance(terminology, dict) else None
    if automatic is not None:
        from src.document_terms import MAX_DOCUMENT_TERMS
        if not isinstance(automatic, dict) or set(automatic) != {"policy", "terms", "warnings"} or automatic["policy"] != "source_grounded/1" or not isinstance(automatic["terms"], list) or len(automatic["terms"]) > MAX_DOCUMENT_TERMS:
            raise ValueError("Invalid source-grounded terminology audit")
        if not isinstance(automatic["warnings"], list) or any(not isinstance(w, str) or len(w) > 500 for w in automatic["warnings"]):
            raise ValueError("Invalid source-grounded terminology warnings")
        for term in automatic["terms"]:
            if not isinstance(term, dict) or set(term) != {"text", "reason", "source_language", "source_section_id"}:
                raise ValueError("Invalid source-grounded term evidence")
            if not isinstance(term["text"], str) or not term["text"].strip() or len(term["text"]) > 100 or len(term["text"].split()) > 4:
                raise ValueError("Source-grounded terms must be bounded identifiers/labels")
            if term["reason"] not in {"short_label_in_arabic_original", "source_code_notation", "source_function_or_operator_list", "source_identifier_spelling", "source_name_context"}:
                raise ValueError("Unknown source-grounded term evidence policy")
            if type(term["source_language"]) is not int or term["source_language"] not in langs or not isinstance(term["source_section_id"], str) or term["source_section_id"] not in source_ids or not term["source_section_id"].startswith(str(term["source_language"]) + ":"):
                raise ValueError("Source-grounded term evidence is not bound to a source section")
    seen, keys = set(), set()
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("intent_key"), str) or not re.fullmatch(r"[0-9a-f]{32}", row["intent_key"]) or row["intent_key"] in keys:
            raise ValueError("Processing report has duplicate/invalid intent keys")
        keys.add(row["intent_key"])
        sources = row.get("sources")
        answers = row.get("answers")
        if not isinstance(sources, dict) or not sources or not isinstance(answers, dict) or set(answers) != {"1", "2"}:
            raise ValueError("Processing report must describe both answer origins")
        for lang, source in sources.items():
            key = source.get("id") if isinstance(source, dict) else None
            if lang not in ("1", "2") or not isinstance(key, str) or key not in source_ids or key in seen or not key.startswith(lang + ":"):
                raise ValueError("Processing report omitted, reused or misassigned a source section")
            seen.add(key)
            if any(source.get(field) != inventory_by_id[key].get(field) for field in ("heading", "number", "level")):
                raise ValueError("Processing report source details do not match the document inventory")
        for lang, answer in answers.items():
            if not isinstance(answer, dict):
                raise ValueError("Invalid answer provenance")
            origin = answer.get("origin")
            engines = answer.get("engines")
            if not isinstance(engines, list) or any(not isinstance(e, str) or e not in {"argos", "local_model", "glossary", "translategemma"} for e in engines):
                raise ValueError("Invalid translation engine provenance")
            if lang in sources:
                if origin != "document" or answer.get("source_section_id") != sources[lang]["id"]:
                    raise ValueError("Original answer provenance does not match its source")
            else:
                if origin not in ("translated", "translation_failed", "pending_translation") or type(answer.get("from_language")) is not int or answer["from_language"] not in [int(k) for k in sources]:
                    raise ValueError("Missing-language answer must identify its translation source")
                reason = "document_not_supplied" if int(lang) not in langs else "no_confirmed_counterpart"
                if answer.get("missing_source") != reason:
                    raise ValueError("Missing-language reason does not match supplied documents")
            if complete and origin not in ("document", "translated"):
                raise ValueError("Untranslated answers cannot be declared complete")
        if complete and row.get("status") != "complete":
            raise ValueError("A failed section cannot be declared complete")
    if seen != source_ids:
        raise ValueError("Processing report does not cover every source section exactly once")
    if intent_keys is not None and keys != set(intent_keys):
        raise ValueError("Processing report does not match the exported intents")
    if complete:
        matched = sum(len(row["sources"]) == 2 for row in rows)
        expected_summary = {
            "source_sections": len(source_ids), "intents": len(rows), "matched_intents": matched,
            "unmatched_intents": len(rows) - matched, "failed_intents": 0, "all_source_sections_accounted_for": True,
        }
        summary = report.get("summary")
        if summary != expected_summary or any(type(summary[k]) is not type(v) for k, v in expected_summary.items()):
            raise ValueError("Processing report summary does not match source coverage")
    return report


def read_report(bundle, metadata):
    descriptor = metadata.get("processing_report") if metadata else None
    if descriptor is None:
        return None
    path = report_path(bundle)
    if not path.is_file() or path.stat().st_size > MAX_REPORT_BYTES:
        raise ValueError("Processing report sidecar is missing or too large")
    content = path.read_bytes()
    if len(content) != descriptor["size"] or hashlib.sha256(content).hexdigest() != descriptor["sha256"]:
        raise ValueError("Processing report checksum/size does not match its metadata")
    validate_report(json.loads(content), job_id=metadata["job_id"], bundle_sha256=metadata["bundle_sha256"], complete=True)
    return content


def answer_label(provenance, lang):
    name = "Arabic" if str(lang) == "1" else "English"
    if provenance.get("origin") == "document":
        return f"{name} original source"
    reason = "document not supplied" if provenance.get("missing_source") == "document_not_supplied" else "no confirmed matching section in supplied document"
    if provenance.get("origin") == "translation_failed":
        return f"{name}: {reason} — translation failed, retry required"
    if provenance.get("origin") == "pending_translation":
        return f"{name}: {reason} — translation pending, not published"
    retained = " (source terms retained)" if provenance.get("preserved_terms") else ""
    return f"{name}: {reason} — machine-translated{retained}"
