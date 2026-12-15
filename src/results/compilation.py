"""Out-of-band status/preview contract; never an importable PIO package."""

import json
import os
import re
import tempfile
from pathlib import Path

from bs4 import BeautifulSoup

from src.results.report import validate_report
from src.utils.atomic import replace_with_retry


JOB_ID = re.compile(r"[0-9a-f]{32}")
MAX_SNAPSHOT_BYTES = 32 * 1024 * 1024
STATUSES = {"queued", "processing", "publishing", "partial", "failed"}


def write_snapshot(path, value):
    path = Path(path)
    body = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    if len(body) > MAX_SNAPSHOT_BYTES:
        raise ValueError("Compilation snapshot exceeds the preview size limit")
    fd, name = tempfile.mkstemp(dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(body)
            file.flush()
            os.fsync(file.fileno())
        replace_with_retry(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def preview_rows(intents):
    rows = []
    for intent in intents:
        answers = {}
        for lang, markup in intent["answers"].items():
            soup = BeautifulSoup(markup, "html.parser")
            for image in soup.find_all("img"):
                image.replace_with(" [Image from source document] ")
            answers[lang] = soup.get_text(" ", strip=True)
        rows.append({"key": intent["key"], "answers": answers, "phrases": intent["phrases"]})
    return rows


def validate_snapshot(value, job_id):
    if not JOB_ID.fullmatch(job_id) or not isinstance(value, dict) or value.get("job_id") != job_id:
        raise ValueError("Invalid compilation identity")
    status = value.get("status")
    filename = value.get("filename")
    message = value.get("message")
    if not isinstance(status, str) or status not in STATUSES or not isinstance(filename, str) or not 0 < len(filename) <= 255 or not isinstance(message, str) or len(message) > 500:
        raise ValueError("Invalid compilation status")
    allowed = {"job_id", "status", "filename", "message"}
    if "progress" in value:
        allowed.add("progress")
        progress = value["progress"]
        if not isinstance(progress, dict) or set(progress) != {"processed", "total"} or any(type(n) is not int for n in progress.values()) or not 0 <= progress["processed"] <= progress["total"]:
            raise ValueError("Invalid compilation progress")
    if status == "failed" and "report" in value:
        allowed.add("report")
        report = validate_report(value["report"], job_id=job_id)
        if report.get("status") != "interrupted" or report.get("bundle_sha256") is not None:
            raise ValueError("Failed compilation requires an interrupted, unbundled checkpoint")
    if status == "partial":
        allowed |= {"report", "rows"}
        rows, report = value.get("rows"), value.get("report")
        if not isinstance(report, dict) or report.get("status") != "failed" or report.get("bundle_sha256") is not None or not isinstance(rows, list):
            raise ValueError("Preview requires a failed, unbundled processing report")
        if any(not isinstance(r, dict) or not isinstance(r.get("key"), str) for r in rows):
            raise ValueError("Invalid preview sections")
        validate_report(report, job_id=job_id, intent_keys=[r["key"] for r in rows])
        if len(rows) != len(report["sections"]) or not any(s["status"] == "failed" for s in report["sections"]):
            raise ValueError("Invalid preview coverage")
        for row, section in zip(rows, report["sections"]):
            if set(row) != {"key", "answers", "phrases"} or row["key"] != section["intent_key"]:
                raise ValueError("Unexpected preview section")
            if section["status"] not in {"complete", "failed"} or not isinstance(section.get("errors"), list) or any(not isinstance(error, str) for error in section["errors"]) or any(not isinstance(s.get("heading"), str) for s in section["sources"].values()):
                raise ValueError("Preview section was not processed")
            answers = row["answers"]
            if not isinstance(answers, dict) or any(lang not in {"1", "2"} or not isinstance(answer, str) or section["answers"][lang]["origin"] not in {"translated", "document"} for lang, answer in answers.items()):
                raise ValueError("Preview includes an unvalidated answer")
            if any(a["origin"] == "translated" and lang not in answers for lang, a in section["answers"].items()):
                raise ValueError("Preview missing an accepted translation")
            if not isinstance(row["phrases"], list) or any(not isinstance(p, dict) or set(p) != {"lang", "text"} or type(p["lang"]) is not int or p["lang"] not in (1, 2) or not isinstance(p["text"], str) or not p["text"].strip() or len(p["text"]) > 1000 or section["answers"][str(p["lang"])]["origin"] not in {"translated", "document"} for p in row["phrases"]):
                raise ValueError("Invalid preview phrases")
    if set(value) != allowed:
        raise ValueError("Unexpected compilation fields")
    return value
