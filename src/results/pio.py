"""Portable PIO intent packages (independent of database connections and IDs)."""

from __future__ import annotations

import json
import re
import shutil
import tempfile
import uuid
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path

from bs4 import BeautifulSoup

from .exporter import (
    _aligned_questions,
    _extract_answer_html,
    _json_bytes,
    _publish_staging,
    _sha256,
    _validate_item,
    _validate_job_id,
)


PIO_FORMAT = "pio-chatbot-faq"
PIO_CATALOG_VERSION = "pio-chatbot-faq/1"
PIO_STATUSES = ("ACTIVE", "DRAFT", "INACTIVE")
PIO_ASSET_RE = re.compile(r"assets/([0-9a-f]{64})\.(avif|bmp|gif|ico|jpg|png|svg|tiff|webp)")
HEX32_RE = re.compile(r"[0-9a-f]{32}")
HEX64_RE = re.compile(r"[0-9a-f]{64}")


def _text(value, label, maximum=None):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be non-empty text")
    if maximum is not None and len(value) > maximum:
        raise ValueError(f"{label} must not exceed {maximum} characters")
    return value


def _integer(value, label):
    if type(value) is not int or value < 0:
        raise ValueError(f"{label} must be a non-negative integer")
    return value


def pio_options(
    *, filename, package_name=None, package_version=None, created_by=None,
    package_database="oracle", country_code=None, inst_code=None,
    bank_map_code=None, intent_status="ACTIVE",
):
    """Validate user inputs before expensive compilation; never invent tenant IDs."""
    if package_database not in ("oracle", "sql_server"):
        raise ValueError("package_database must be oracle or sql_server")
    if intent_status not in PIO_STATUSES:
        raise ValueError("intent_status must be ACTIVE, DRAFT or INACTIVE")
    creator = _text(created_by, "created_by", 100).strip()
    bank = _text(bank_map_code, "bank_map_code", 50).strip()
    if len(creator.encode("utf-8")) > 100 or len(bank.encode("utf-8")) > 50:
        raise ValueError("created_by or bank_map_code exceeds its database byte limit")
    return {
        "name": _text(package_name or Path(filename).stem, "package_name").strip(),
        "version": _text(package_version or datetime.now().strftime("%Y.%m.%d"), "package_version").strip(),
        "created_by": creator,
        "source": {
            "database": package_database,
            "schema": "UNI_REPOS" if package_database == "oracle" else "",
            "country_code": _integer(country_code, "country_code"),
            "inst_code": _integer(inst_code, "inst_code"),
            "bank_map_code": bank,
        },
        "intent_status": intent_status,
    }


def validate_manifest(manifest):
    required = {"format", "format_version", "package_id", "name", "version", "created_at", "created_by", "source", "statuses", "counts", "files"}
    if not isinstance(manifest, dict) or set(manifest) != required:
        raise ValueError("PIO manifest fields do not match format version 1")
    if manifest["format"] != PIO_FORMAT or type(manifest["format_version"]) is not int or manifest["format_version"] != 1:
        raise ValueError("unsupported PIO format/version")
    if not isinstance(manifest["package_id"], str) or not HEX32_RE.fullmatch(manifest["package_id"]):
        raise ValueError("package_id must contain 32 lowercase hexadecimal characters")
    for field in ("name", "version", "created_by", "created_at"):
        _text(manifest[field], field)
    try:
        if "T" not in manifest["created_at"]:
            raise ValueError("missing timestamp time component")
        datetime.fromisoformat(manifest["created_at"].replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("created_at must be an ISO-8601 timestamp") from exc
    source = manifest["source"]
    if not isinstance(source, dict) or set(source) != {"database", "schema", "country_code", "inst_code", "bank_map_code"}:
        raise ValueError("invalid PIO source fields")
    pio_options(
        filename="package.docx", created_by=manifest["created_by"],
        package_database=source["database"], country_code=source["country_code"],
        inst_code=source["inst_code"], bank_map_code=source["bank_map_code"],
    )
    if source["schema"] != ("UNI_REPOS" if source["database"] == "oracle" else ""):
        raise ValueError("source.schema does not match source.database")
    statuses = manifest["statuses"]
    if not isinstance(statuses, list) or not statuses or any(not isinstance(s, str) or s not in PIO_STATUSES for s in statuses) or len(set(statuses)) != len(statuses):
        raise ValueError("statuses must list distinct supported intent statuses")
    counts = manifest["counts"]
    if not isinstance(counts, dict) or set(counts) != {"intents", "phrases", "answers", "assets"}:
        raise ValueError("invalid PIO counts fields")
    for key, value in counts.items():
        _integer(value, f"counts.{key}")
    files = manifest["files"]
    if not isinstance(files, dict) or "intents.jsonl" not in files:
        raise ValueError("files must declare intents.jsonl")
    for path, entry in files.items():
        if path != "intents.jsonl" and not PIO_ASSET_RE.fullmatch(path):
            raise ValueError("files contains an unsupported PIO path")
        if not isinstance(entry, dict) or set(entry) != {"sha256", "size"}:
            raise ValueError("invalid PIO file inventory entry")
        if not isinstance(entry["sha256"], str) or not HEX64_RE.fullmatch(entry["sha256"]):
            raise ValueError("invalid file SHA-256")
        _integer(entry["size"], "file size")
        if path != "intents.jsonl" and PIO_ASSET_RE.fullmatch(path).group(1) != entry["sha256"]:
            raise ValueError("asset filename must match its SHA-256")
    if counts["assets"] != len(files) - 1:
        raise ValueError("counts.assets does not match files")


class _Images(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hashes = set()

    def handle_starttag(self, tag, attrs):
        if tag not in ("img", "source"):
            return
        if any(name == "srcset" for name, _ in attrs):
            raise ValueError("PIO images must not use srcset")
        if tag != "img":
            return
        sources = [v for k, v in attrs if k == "src"]
        if len(sources) != 1 or not isinstance(sources[0], str) or not re.fullmatch(r"cb-asset-sha:[0-9a-f]{64}", sources[0]):
            raise ValueError("PIO images must use cb-asset-sha:<sha256>")
        self.hashes.add(sources[0].split(":", 1)[1])


def validate_intents(intents, manifest):
    """Check topics, language variants, portable keys, counts and image joins."""
    keys, references = set(), set()
    phrase_count = answer_count = 0
    expected = {"key", "title", "title_en", "category", "status", "console_code", "sub_console_code", "phrases", "answers"}
    for intent in intents:
        if not isinstance(intent, dict) or set(intent) != expected:
            raise ValueError("invalid intent fields")
        key = intent["key"]
        if not isinstance(key, str) or not HEX32_RE.fullmatch(key) or key in keys:
            raise ValueError("intent keys must be unique 32-character lowercase hexadecimal strings")
        keys.add(key)
        _text(intent["title"], "title", 500)
        for field, maximum in (("title_en", 500), ("category", 200)):
            if intent[field] is not None:
                _text(intent[field], field, maximum)
        if not isinstance(intent["status"], str) or intent["status"] not in manifest["statuses"]:
            raise ValueError("intent status is not declared in manifest")
        for field in ("console_code", "sub_console_code"):
            _integer(intent[field], field)
        if not isinstance(intent["phrases"], list) or not isinstance(intent["answers"], dict):
            raise ValueError("phrases must be an array and answers a language map")
        for phrase in intent["phrases"]:
            if not isinstance(phrase, dict) or set(phrase) != {"lang", "text"} or type(phrase["lang"]) is not int or phrase["lang"] not in (1, 2):
                raise ValueError("phrases must contain lang (1 or 2) and text")
            _text(phrase["text"], "phrase text", 1000)
            phrase_count += 1
        for lang, answer in intent["answers"].items():
            if lang not in ("1", "2") or not isinstance(answer, str):
                raise ValueError("answers must map language IDs 1 or 2 to HTML strings")
            parser = _Images()
            parser.feed(answer)
            parser.close()
            references.update(parser.hashes)
            answer_count += 1
    available = {entry["sha256"] for path, entry in manifest["files"].items() if path != "intents.jsonl"}
    if not references <= available:
        raise ValueError("answer references an undeclared image")
    actual = {"intents": len(keys), "phrases": phrase_count, "answers": answer_count, "assets": len(manifest["files"]) - 1}
    if actual != manifest["counts"]:
        raise ValueError("PIO counts do not match intents.jsonl")


def export_pio_job(job_dir, source_docx, items, question_rows, metadata, job_id, options, *, translator=None):
    """Export only the exact portable files; source DOCX stays outside this format."""
    _validate_job_id(job_id)
    if not HEX32_RE.fullmatch(job_id):
        raise ValueError("PIO job_id must contain 32 lowercase hexadecimal characters")
    job_dir, source_docx = Path(job_dir), Path(source_docx)
    if job_dir.name != job_id or job_dir.exists():
        raise ValueError("PIO job directory must be new and named after package_id")
    if not source_docx.is_file() or source_docx.suffix.lower() != ".docx":
        raise ValueError("source must be an existing DOCX")
    if not isinstance(items, list) or not isinstance(question_rows, list) or len(items) != len(question_rows):
        raise ValueError("each item must have an aligned question row")
    lang = metadata.get("lang")
    if type(lang) is not int or lang not in (1, 2):
        raise ValueError("PIO language must be 1 (Arabic) or 2 (English)")
    assets, asset_names, intents = {}, {}, []
    for order, (item, row) in enumerate(zip(items, question_rows), 1):
        _validate_item(item, order)
        texts = _aligned_questions(item, row, order)
        answer = _extract_answer_html(item["fragment_html"], assets, asset_names, "assets")
        soup = BeautifulSoup(answer, "html.parser")
        for image in soup.find_all("img"):
            image["src"] = "cb-asset-sha:" + Path(image["src"]).stem
        intents.append({
            "key": uuid.uuid4().hex, "title": item["heading"],
            "title_en": item["heading"] if lang == 2 else None,
            "category": None, "status": options["intent_status"],
            "console_code": metadata["console"], "sub_console_code": metadata["subconsole"],
            "phrases": [{"lang": lang, "text": text} for text in texts],
            "answers": {str(lang): str(soup)},
        })
    if translator is not None:
        if translator.source_lang != lang:
            raise ValueError("translation direction does not match the document language")
        from src.translation import add_translations

        add_translations(intents, translator)
    publish_pio_intents(job_dir, job_id, intents, assets, options)
    return intents


def publish_pio_intents(job_dir, job_id, intents, assets, options):
    """Shared atomic writer for single-source and hybrid bilingual intents."""
    job_dir = Path(job_dir)
    if not HEX32_RE.fullmatch(job_id) or job_dir.name != job_id or job_dir.exists():
        raise ValueError("PIO job directory must be new and named after package_id")
    payload = "".join(json.dumps(intent, ensure_ascii=False, allow_nan=False) + "\n" for intent in intents).encode("utf-8")
    files = {"intents.jsonl": payload, **{f"assets/{name}": data for name, data in assets.items()}}
    manifest = {
        "format": PIO_FORMAT, "format_version": 1, "package_id": job_id,
        "name": options["name"], "version": options["version"],
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "created_by": options["created_by"], "source": options["source"],
        "statuses": list(PIO_STATUSES),
        "counts": {"intents": len(intents), "phrases": sum(len(i["phrases"]) for i in intents), "answers": sum(len(i["answers"]) for i in intents), "assets": len(assets)},
        "files": {path: {"sha256": _sha256(data), "size": len(data)} for path, data in files.items()},
    }
    validate_manifest(manifest)
    validate_intents(intents, manifest)
    job_dir.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{job_dir.name}.tmp-", dir=job_dir.parent))
    try:
        for relative, data in files.items():
            path = staging / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        (staging / "manifest.json").write_bytes(_json_bytes(manifest))
        _publish_staging(staging, job_dir)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
