"""Union-of-sources bilingual compilation with translation only for gaps."""

import copy
import hashlib
import json
import logging
import re
import shutil
import uuid
from pathlib import Path

from bs4 import BeautifulSoup

from src.document_terms import build_document_terms
from src.faq.alignment import automatic_matches, build_units, validate_alignment
from src.faq.documents import extract_document
from src.faq.questions import generate_questions_for_items
from src.llm.client import LMClient
from src.results.exporter import _extract_answer_html, create_job_bundle
from src.results.compilation import preview_rows, validate_snapshot, write_snapshot
from src.results.metadata import bundle_sha256, metadata_path, write_hybrid_metadata
from src.results.pio import publish_pio_intents
from src.results.report import REPORT_FORMAT, report_path, validate_report, write_json
from src.terminology import html_text, validate_terms, validate_terms_in_text
from src.translation import LocalModelFallback, Translator, TranslationError, add_translations

logger = logging.getLogger(__name__)


def compile_hybrid(*, paths, work_dir, job_dir, job_id, options, console, subconsole,
                   gen_questions=False, lm_base="http://localhost:1234/v1", lm_model="",
                   qmin=3, qmax=8, q_max_words=12, translation_fallback="none",
                   preserve_terms=(), alignment=None, translator_factory=None, portal_preview=False, checkpoint_dir=None,
                   translation_backend="argos", translation_base="", translation_model="", translation_argos_mode="off"):
    work_dir, job_dir = Path(work_dir), Path(job_dir)
    if not re.fullmatch(r"[0-9a-f]{32}", job_id) or job_dir.name != job_id or job_dir.exists() or any(
        job_dir.with_suffix(suffix).exists() for suffix in (".zip", ".metadata.json", ".processing.json")
    ):
        raise ValueError("Hybrid job directory must be new and named after a 32-character package ID")
    work_dir.mkdir(parents=True, exist_ok=True)
    documents = [extract_document(path, lang) for lang, path in sorted(paths.items()) if path]
    approved_terms = validate_terms(list(preserve_terms))
    validate_terms_in_text(approved_terms, "\n".join(html_text(s["fragment_html"]) for d in documents for s in d["sections"]))
    document_terms = build_document_terms(documents)
    matches = validate_alignment(alignment, documents) if alignment is not None else automatic_matches(documents)
    units = build_units(documents, matches)
    checkpoint = None
    if checkpoint_dir:
        identity = ["hybrid-checkpoint/2", job_id, [(d["lang"], d["sha256"]) for d in documents], matches,
                    options, console, subconsole, gen_questions, lm_base, lm_model, qmin, qmax, q_max_words,
                    translation_fallback, translation_backend, translation_base, translation_model, translation_argos_mode,
                    "translation-validation/2", approved_terms, document_terms]
        digest = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
        checkpoint = Path(checkpoint_dir) / digest
        checkpoint.mkdir(parents=True, exist_ok=True)

    def load_accepted(key):
        if checkpoint:
            try:
                return json.loads((checkpoint / f"{key}.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
        return None

    def save_accepted(key, value):
        if checkpoint:
            write_snapshot(checkpoint / f"{key}.json", value)
    source_count = sum(len(d["sections"]) for d in documents)
    eligible = {d["lang"]: sum(not s["empty"] for s in d["sections"]) for d in documents}
    initial_questions = sum(eligible.values()) if gen_questions else 0
    logger.info("HYBRID PROCESSING PLAN | Job: %s | Source sections: %d | Matched pairs: %d | Unmatched: %d | Intents: %d",
                job_id, source_count, len(matches), len(units) - len(matches), len(units))
    logger.info("Initial question model calls planned: %d | Arabic eligible sections: %d | English eligible sections: %d | Enabled: %s",
                initial_questions, eligible.get(1, 0), eligible.get(2, 0), gen_questions)
    logger.info("Translation units planned: %d; exact local-model request count depends on Argos, caching and retries.", len(units) - len(matches))
    report = {
        "format": REPORT_FORMAT, "job_id": job_id, "bundle_sha256": None, "status": "processing",
        "mode": "hybrid", "documents": [{k: d[k] for k in ("lang", "filename", "sha256", "extraction")} | {
            "sections": [{k: s[k] for k in ("id", "number", "heading", "level", "parent_id", "paragraph")} for s in d["sections"]]
        } for d in documents],
        "terminology": {"approved_terms": approved_terms, "policy": "user_approved", "source_grounded": document_terms},
        "sections": [],
    }
    present_languages = {d["lang"] for d in documents}
    for unit in units:
        source_lang = int(next(iter(unit["sources"])))
        answers = {lang: {"origin": "document", "source_section_id": s["id"], "engines": []} for lang, s in unit["sources"].items()}
        if len(answers) == 1:
            target = 3 - source_lang
            answers[str(target)] = {"origin": "pending_translation", "from_language": source_lang, "engines": [],
                                    "missing_source": "document_not_supplied" if target not in present_languages else "no_confirmed_counterpart"}
        warnings = []
        for lang, source in unit["sources"].items():
            if source["empty"]:
                warnings.append(f"Language {lang}: empty source/container heading; no answer text was invented")
            if lang == "1" and not any("\u0600" <= c <= "\u06ff" for c in source["heading"]):
                warnings.append("Arabic document contains an English-only heading; original source retained")
        identity = ",".join(s["id"] for s in unit["sources"].values())
        report["sections"].append({
            "intent_key": uuid.uuid5(uuid.UUID(job_id), identity).hex if checkpoint else uuid.uuid4().hex,
            "status": "pending", "alignment": unit["alignment"],
            "sources": {lang: {k: s[k] for k in ("id", "number", "heading", "level")} for lang, s in unit["sources"].items()},
            "answers": answers, "warnings": warnings, "errors": [], "diagnostics": [],
        })
    diagnostic = work_dir / "processing_report.json"
    write_json(diagnostic, report)
    question_rows, question_diagnostics = {}, {}
    if gen_questions:
        client = LMClient(base_url=lm_base, model=lm_model)
        question_success = question_failed = 0
        for document_index, doc in enumerate(documents, 1):
            nonempty = [s for s in doc["sections"] if not s["empty"]]
            logger.info("Hybrid question batch %d/%d | Language: %s | Eligible: %d | Empty/container sections skipped: %d",
                        document_index, len(documents), "Arabic" if doc["lang"] == 1 else "English", len(nonempty), len(doc["sections"]) - len(nonempty))
            def collect_question(row):
                if len(row["alternatives"]) >= qmin:
                    save_accepted("q-" + row["slug"].replace(":", "-"), row)
            restored, remaining = [], []
            for section in nonempty:
                saved = load_accepted("q-" + section["id"].replace(":", "-"))
                if saved:
                    restored.append(saved)
                else:
                    remaining.append(section)
            if restored:
                logger.info("Reusing %d validated question section(s) from this job", len(restored))
            rows = restored + generate_questions_for_items(remaining, client, qmin=qmin, qmax=qmax, max_words=q_max_words,
                                                          source_lang=doc["lang"], strict=False, preserve_terms=approved_terms,
                                                          native_source=True, on_result=collect_question if checkpoint else None)
            question_rows.update({row["slug"]: row["alternatives"] for row in rows})
            question_diagnostics.update({row["slug"]: row.get("diagnostics", {}) for row in rows})
            question_success += sum(len(row["alternatives"]) >= qmin for row in rows)
            question_failed += sum(len(row["alternatives"]) < qmin for row in rows)
            processed = question_success + question_failed
            logger.info("Hybrid question totals | Processed: %d/%d | Success: %d | Failed: %d | Rate: %.1f%%",
                        processed, initial_questions, question_success, question_failed, question_success / processed * 100 if processed else 0)
    write_json(work_dir / "hybrid_questions.json", question_rows)
    translators, translator_errors = {}, {}

    def get_translator(lang):
        if lang in translator_errors:
            raise TranslationError(translator_errors[lang])
        if lang not in translators:
            try:
                if translator_factory is not None:
                    translators[lang] = translator_factory(lang)
                else:
                    fallback = LocalModelFallback(lm_base, lm_model) if translation_fallback == "lmstudio" else None
                    kwargs = {"fallback": fallback, "preserve_terms": approved_terms, "allow_model_unavailable": fallback is not None}
                    if translation_backend != "argos":
                        kwargs.update(backend=translation_backend, translation_base=translation_base,
                                      translation_model=translation_model, argos_mode=translation_argos_mode)
                    translators[lang] = Translator(lang, **kwargs)
                if hasattr(translators[lang], "set_document_terms"):
                    translators[lang].set_document_terms([term["text"] for term in document_terms["terms"]])
                if translation_backend == "translategemma" and hasattr(translators[lang], "set_name_checker"):
                    translators[lang].set_name_checker(lm_base, lm_model)
            except TranslationError as exc:
                translator_errors[lang] = str(exc)
                raise
        return translators[lang]

    intents, assets, asset_names = [], {}, {}
    failed_so_far = 0
    for unit_index, (unit, row) in enumerate(zip(units, report["sections"]), 1):
        logger.info("Processing hybrid intent %d/%d | Key: %s | Alignment: %s", unit_index, len(units), row["intent_key"], row["alignment"])
        native_answers, phrases = {}, []
        for lang, source in unit["sources"].items():
            alternatives = question_rows.get(source["id"], [])
            if source["id"] in question_diagnostics:
                detail = question_diagnostics[source["id"]]
                row["diagnostics"].append({"stage": "questions", "language": int(lang), "source_section_id": source["id"], **detail})
                if detail.get("status") == "complete" and len(detail.get("attempts", [])) > 1:
                    row["warnings"].append(f"Language {lang}: question generation recovered after a targeted retry")
            if gen_questions and not source["empty"] and len(alternatives) < qmin:
                code = question_diagnostics.get(source["id"], {}).get("code", "insufficient_questions")
                row["errors"].append(f"Language {lang}: requested question generation failed ({code}); retry required")
            texts = list(dict.fromkeys([source["heading"], *alternatives]))
            if any(not isinstance(t, str) or not t.strip() or len(t) > 1000 for t in texts) or len(source["heading"]) > 500:
                row["errors"].append(f"Language {lang}: source heading/question exceeds the export field limit")
            phrases.extend({"lang": int(lang), "text": t} for t in texts)
            try:
                answer = _extract_answer_html(source["fragment_html"], assets, asset_names, "assets")
                soup = BeautifulSoup(answer, "html.parser")
                for image in soup.find_all("img"):
                    image["src"] = "cb-asset-sha:" + Path(image["src"]).stem
                native_answers[lang] = str(soup)
            except ValueError as exc:
                row["errors"].append(f"Language {lang}: source answer extraction failed: {exc}")
        source_lang = int(next(iter(unit["sources"])))
        heading = unit["sources"][str(source_lang)]["heading"]
        intent = {"key": row["intent_key"], "title": unit["sources"].get("1", {"heading": heading})["heading"],
                  "title_en": unit["sources"]["2"]["heading"] if "2" in unit["sources"] else None,
                  "category": None, "status": options["intent_status"], "console_code": console,
                  "sub_console_code": subconsole, "phrases": phrases, "answers": native_answers}
        if len(unit["sources"]) == 1 and len(native_answers) == 1:
            target = str(3 - source_lang)
            cache_key = "t-" + row["intent_key"]
            fingerprint = hashlib.sha256(json.dumps(intent, sort_keys=True).encode()).hexdigest() if checkpoint else None
            try:
                saved = load_accepted(cache_key)
                if saved and saved["fingerprint"] == fingerprint:
                    intent = saved["intent"]
                    engines, preserved, recoveries = saved["engines"], saved["preserved"], saved["recoveries"]
                    logger.info("Reusing validated translation for intent %s", row["intent_key"])
                else:
                    tr = get_translator(source_lang)
                    if hasattr(tr, "reset_trace"):
                        tr.reset_trace()
                    candidate = copy.deepcopy(intent)
                    add_translations([candidate], tr)
                    intent = candidate
                    engines = getattr(tr, "trace_engines", [])
                    preserved = getattr(tr, "trace_terms", [])
                    recoveries = getattr(tr, "trace_recoveries", [])
                    save_accepted(cache_key, {"fingerprint": fingerprint, "intent": intent, "engines": engines,
                                              "preserved": preserved, "recoveries": recoveries})
                row["answers"][target].update(origin="translated", engines=engines)
                if "translategemma" in engines:
                    row["answers"][target]["model"] = translation_model
                if preserved:
                    row["answers"][target]["preserved_terms"] = preserved
                    row["warnings"].append(f"Language {target}: source-grounded, approved or context-classified terms intentionally retained; see preserved_terms")
                if recoveries:
                    row["diagnostics"].append({"stage": "translation", "language": int(target), "status": "recovered", "attempts": recoveries})
                if "local_model" in row["answers"][target]["engines"]:
                    row["answers"][target]["model"] = lm_model
            except TranslationError as exc:
                row["answers"][target].update(origin="translation_failed", error=str(exc))
                detail = {"stage": "translation", "language": int(target), "status": "failed", "code": exc.code, **exc.diagnostics}
                row["diagnostics"].append(detail)
                row["answers"][target]["error_code"] = exc.code
                row["errors"].append(f"Language {target}: {exc}")
        elif len(unit["sources"]) == 1:
            row["answers"][str(3 - source_lang)].update(origin="translation_failed", error="Source answer could not be extracted")
        row["status"] = "failed" if row["errors"] else "complete"
        failed_so_far += int(row["status"] == "failed")
        logger.info("Hybrid intent %d/%d completed | Success: %d | Failed: %d | Rate: %.1f%%",
                    unit_index, len(units), unit_index - failed_so_far, failed_so_far,
                    (unit_index - failed_so_far) / unit_index * 100)
        for error in row["diagnostics"]:
            if error.get("status") == "failed":
                logger.warning("Hybrid intent %s | Stage: %s | Language: %s | Code: %s | Location: %s",
                               row["intent_key"], error.get("stage"), error.get("language"), error.get("code"), error.get("location", "section"))
        intents.append(intent)
        for translator in translators.values():
            if hasattr(translator, "_metrics"):
                logger.info("Translation metrics | %s", json.dumps(translator._metrics, sort_keys=True))
        write_json(diagnostic, report)
    failed = sum(s["status"] == "failed" for s in report["sections"])
    report["status"] = "failed" if failed else "complete"
    logger.info("HYBRID SECTION PROCESSING COMPLETED | Intents: %d | Success: %d | Failed: %d | Rate: %.1f%%",
                len(units), len(units) - failed, failed, (len(units) - failed) / len(units) * 100 if units else 0)
    report["summary"] = {
        "source_sections": sum(len(d["sections"]) for d in documents), "intents": len(units),
        "matched_intents": len(matches), "unmatched_intents": sum(len(u["sources"]) == 1 for u in units),
        "failed_intents": failed, "all_source_sections_accounted_for": True,
    }
    validate_report(report, job_id=job_id, complete=not failed)
    write_json(diagnostic, report)
    if failed:
        if portal_preview:
            # A diagnostic preview is not a PIO export. Never include a
            # rejected translation or an invalid generated phrase in it.
            rows = preview_rows(intents)
            for row in rows:
                row["phrases"] = [p for p in row["phrases"] if p["text"].strip() and len(p["text"]) <= 1000]
            preview = {"job_id": job_id, "status": "partial", "filename": documents[-1]["filename"],
                       "message": f"{failed} section(s) have unavailable or incomplete content. No complete bilingual ZIP was published.",
                       "report": report, "rows": rows}
            validate_snapshot(preview, job_id)
            write_snapshot(work_dir / "portal-preview.json", preview)
        return {"success": False, "report": report, "detail": f"Hybrid compilation has {failed} failed section(s). Every source section is accounted for; retry the failed generation/translation. No partial bilingual package was published."}
    bundle = job_dir.with_suffix(".zip")
    job_published = False
    try:
        publish_pio_intents(job_dir, job_id, intents, assets, options)
        job_published = True
        bundle = create_job_bundle(job_dir)
        report["bundle_sha256"] = bundle_sha256(bundle)
        write_json(diagnostic, report)
        descriptor = write_json(report_path(bundle), report)
        write_hybrid_metadata(bundle, documents, report, descriptor)
    except BaseException:
        # These paths were checked absent up front and created by this job.
        # Never leave an apparently publishable ZIP without its bound sidecars.
        bundle.unlink(missing_ok=True)
        report_path(bundle).unlink(missing_ok=True)
        metadata_path(bundle).unlink(missing_ok=True)
        if job_published:
            shutil.rmtree(job_dir)
        report.update(status="failed", bundle_sha256=None, output_error="Package assembly did not finish; retry required")
        try:
            write_json(diagnostic, report)
        except (OSError, ValueError):
            pass  # Preserve the original failure if storage is unavailable.
        raise
    return {"success": True, "report": report, "bundle": bundle}
