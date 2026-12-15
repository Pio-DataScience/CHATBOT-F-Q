"""FastAPI backend for FAQ document compilation and result publication."""

import json
import hashlib
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
import zipfile
from datetime import datetime
from contextlib import asynccontextmanager
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from src.products import (
    ProductConfigError,
    ProductDataSourceError,
    ProductDisabledError,
    ProductNotFoundError,
    ProductSelectionError,
    get_consoles,
    get_product,
    get_subconsoles,
    list_products,
    load_product_config,
    validate_selection,
)
from src.results.publisher import (
    PublicationError,
    publish_bundle,
    retry_spool,
    spool_bundle,
)
from src.results.pio import pio_options
from src.compilation_queue import CompilationWorker, post_snapshot, queue_path
from src.results.compilation import write_snapshot
from src.translation import check_translation_ready, translation_status, TranslationError
from src.results.metadata import metadata_path, read_bundle_metadata, write_bundle_metadata
from src.results.report import MAX_REPORT_BYTES, report_path, write_json
from src.terminology import document_text, suggest_terms, validate_terms, validate_terms_in_text


PROJECT_ROOT = Path(__file__).resolve().parent
load_dotenv(PROJECT_ROOT / ".env")

log_dir = PROJECT_ROOT / "logs"
log_dir.mkdir(exist_ok=True)
log_filename = f"api_{datetime.now().strftime('%Y-%m-%d')}.log"
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    handlers=[
        logging.FileHandler(log_dir / log_filename, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
logger = logging.getLogger(__name__)

@asynccontextmanager
async def lifespan(_app):
    worker = CompilationWorker(PROJECT_ROOT, RESULTS_SERVICE_URL, RESULTS_PUBLISH_TOKEN)
    worker.thread.start()
    try:
        yield
    finally:
        worker.stop.set()
        await run_in_threadpool(worker.thread.join, 20)


app = FastAPI(title="FAQ Compilation API", version="1.0.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

RESULTS_SERVICE_URL = os.getenv("RESULTS_SERVICE_URL", "http://localhost:8100").rstrip("/")
RESULTS_PUBLIC_URL = os.getenv("RESULTS_PUBLIC_URL", RESULTS_SERVICE_URL).rstrip("/")
RESULTS_PUBLISH_TOKEN = os.getenv("RESULTS_PUBLISH_TOKEN", "")
MAX_DOCX_BYTES = int(os.getenv("MAX_DOCX_BYTES", str(100 * 1024 * 1024)))
UPLOAD_CHUNK_BYTES = 1024 * 1024


def _raise_product_http_error(exc: Exception) -> None:
    if isinstance(exc, ProductConfigError):
        raise HTTPException(
            status_code=503, detail="Product configuration is unavailable"
        ) from exc
    if isinstance(exc, ProductDataSourceError):
        logger.error("Product options are unavailable: %s", exc)
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if isinstance(exc, ProductNotFoundError):
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if isinstance(exc, ProductDisabledError):
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if isinstance(exc, ProductSelectionError):
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    raise exc


def _product_option_state(product: dict) -> dict:
    return {
        "id": product["id"],
        "name": product["name"],
        "enabled": product["enabled"],
        "disabled_reason": product["disabled_reason"],
        "options_source": product["options_source"]["type"],
    }


async def _save_upload(file, destination):
    size, digest = 0, hashlib.sha256()
    with destination.open("wb") as target:
        while chunk := await file.read(UPLOAD_CHUNK_BYTES):
            size += len(chunk)
            if size > MAX_DOCX_BYTES:
                raise HTTPException(status_code=413, detail=f"DOCX exceeds the {MAX_DOCX_BYTES // (1024 * 1024)} MiB limit")
            digest.update(chunk)
            target.write(chunk)
    return size, digest.hexdigest()


@app.post("/translation/terms")
async def analyze_translation_terms(
    file: UploadFile = File(...), use_ai: bool = Form(default=False),
    lm_base: str = Form(default="http://localhost:1234/v1"), lm_model: str = Form(default=""),
):
    """Suggest names from this upload. Suggestions never authorize preservation."""
    try:
        name = Path((file.filename or "").replace("\\", "/")).name
        if not name or Path(name).suffix.lower() != ".docx":
            raise HTTPException(status_code=400, detail="Only DOCX files are supported")
        with tempfile.TemporaryDirectory(prefix="faq-terms-") as temporary:
            source = Path(temporary) / name
            _, digest = await _save_upload(file, source)
            text = await run_in_threadpool(document_text, source)
            suggestions = await run_in_threadpool(suggest_terms, text, base_url=lm_base, model=lm_model, use_ai=use_ai)
            return {"document_sha256": digest, **suggestions}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        await file.close()


async def _save_hybrid_inputs(english_file, arabic_file, temporary):
    paths, hashes = {}, {}
    for lang, upload in ((2, english_file), (1, arabic_file)):
        if upload is None:
            continue
        name = Path((upload.filename or "").replace("\\", "/")).name
        if not name or Path(name).suffix.lower() != ".docx":
            raise HTTPException(status_code=400, detail="Hybrid originals must be DOCX files")
        path = Path(temporary) / str(lang) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        _, hashes[str(lang)] = await _save_upload(upload, path)
        paths[lang] = path
    if not paths:
        raise HTTPException(status_code=400, detail="Upload an English and/or Arabic original document")
    return paths, hashes


def _retain_hybrid_checkpoint(work_dir, job_id, status):
    """Keep an atomic source inventory even if the compiler exits unexpectedly."""
    if work_dir is None:
        return None
    checkpoint = Path(work_dir) / "processing_report.json"
    if not checkpoint.is_file() or checkpoint.stat().st_size > MAX_REPORT_BYTES:
        return None
    report = json.loads(checkpoint.read_text(encoding="utf-8"))
    if not isinstance(report, dict) or report.get("job_id") != job_id:
        raise ValueError("Hybrid checkpoint identity does not match this job")
    report["status"] = status
    write_json(PROJECT_ROOT / "output" / "failed" / f"{job_id}.processing.json", report)
    return report


@app.post("/hybrid/preview")
async def preview_hybrid(
    english_file: UploadFile | None = File(default=None), arabic_file: UploadFile | None = File(default=None),
    use_ai: bool = Form(default=False), lm_base: str = Form(default="http://localhost:1234/v1"), lm_model: str = Form(default=""),
):
    from src.faq.documents import extract_document
    from src.faq.alignment import preview_alignment
    try:
        with tempfile.TemporaryDirectory(prefix="faq-hybrid-preview-") as temporary:
            paths, _ = await _save_hybrid_inputs(english_file, arabic_file, temporary)
            documents = [await run_in_threadpool(extract_document, path, lang) for lang, path in sorted(paths.items())]
            return await run_in_threadpool(preview_alignment, documents, use_ai=use_ai, base_url=lm_base, model=lm_model)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        for upload in (english_file, arabic_file):
            if upload is not None:
                await upload.close()


@app.get("/")
async def root():
    return {
        "message": "FAQ Compilation API",
        "endpoints": {
            "product_options": "/options/product",
            "console_options": "/options/console/{product}",
            "subconsole_options": "/options/subconsole/{product}/{console_id}",
            "compile_document": "/compile",
            "translation_terms": "/translation/terms",
        },
    }


@app.get("/options/product")
async def get_product_options():
    try:
        return {"products": list_products()}
    except ProductConfigError as exc:
        _raise_product_http_error(exc)


@app.get("/options/console/{product}")
async def get_console_options(product: str):
    try:
        product_details = get_product(product)
        consoles = []
        for console in get_consoles(product):
            option = {
                "id": console["id"],
                "desc_eng": console["desc_eng"],
                "desc_nat": console["desc_nat"],
            }
            for field in ("console_code", "utility_code"):
                if field in console:
                    option[field] = console[field]
            consoles.append(option)
        return {"product": _product_option_state(product_details), "consoles": consoles}
    except (ProductConfigError, ProductDataSourceError, ProductNotFoundError) as exc:
        _raise_product_http_error(exc)


@app.get("/options/subconsole/{product}/{console_id}")
async def get_subconsole_options(product: str, console_id: int):
    try:
        product_details = get_product(product)
        if not product_details["enabled"]:
            return {
                "product": _product_option_state(product_details),
                "console_id": console_id,
                "subconsoles": [],
            }
        subconsoles = get_subconsoles(product, console_id)
        return {
            "product": _product_option_state(product_details),
            "console_id": console_id,
            "subconsoles": subconsoles,
        }
    except (
        ProductConfigError,
        ProductDataSourceError,
        ProductNotFoundError,
        ProductSelectionError,
    ) as exc:
        _raise_product_http_error(exc)


@app.post("/compile")
async def compile_document(
    file: UploadFile | None = File(default=None),
    english_file: UploadFile | None = File(default=None),
    arabic_file: UploadFile | None = File(default=None),
    processing_mode: str = Form(default="single"),
    background: bool = Form(default=False),
    alignment_review: str = Form(default=""),
    hybrid_document_hashes: str = Form(default="{}"),
    product: str = Form(...),
    console_id: int = Form(...),
    sub_console_id: int = Form(...),
    lang: int | None = Form(default=None),
    answers_to: str | None = Form(default=None),
    image_mode: str = Form(default="assets"),
    output_format: str = Form(default="v2"),
    translate: bool = Form(default=False),
    translation_fallback: str = Form(default="none"),
    translation_backend: str | None = Form(default=None),
    preserve_terms: str = Form(default="[]"),
    terminology_document_sha256: str | None = Form(default=None),
    package_database: str = Form(default="oracle"),
    package_name: str | None = Form(default=None),
    package_version: str | None = Form(default=None),
    created_by: str | None = Form(default=None),
    country_code: int | None = Form(default=None),
    inst_code: int | None = Form(default=None),
    bank_map_code: str | None = Form(default=None),
    intent_status: str = Form(default="ACTIVE"),
    gen_questions: bool = Form(default=False),
    lm_base: str = Form(default="http://localhost:1234/v1"),
    lm_model: str = Form(default=""),
    qmin: int = Form(default=3),
    qmax: int = Form(default=8),
    q_max_words: int = Form(default=12),
):
    """Compile an uploaded DOCX and publish or spool its exported result."""
    temp_dir = None
    work_dir = None
    job_dir = None
    bundle_path = None
    artifacts_secured = False
    queued_dir = None
    queued = False
    uploads = [u for u in (file, english_file, arabic_file) if u is not None]
    hybrid = processing_mode == "hybrid"
    try:
        backend = translation_backend or os.getenv("TRANSLATION_BACKEND", "argos")
        translation_base = os.getenv("TRANSLATION_BASE_URL", "http://localhost:1234/v1")
        translation_model = os.getenv("TRANSLATION_MODEL", "")
        argos_mode = os.getenv("TRANSLATION_ARGOS_MODE", "off")
        if backend not in {"argos", "translategemma"} or argos_mode not in {"off", "diagnostic", "fallback"}:
            raise HTTPException(status_code=400, detail="Invalid translation backend configuration")
        if (translate or hybrid) and backend == "translategemma":
            if not hybrid and (not translation_model.strip() or not translation_base.startswith(("http://", "https://"))):
                raise HTTPException(status_code=503, detail="Configure TRANSLATION_MODEL and TRANSLATION_BASE_URL on the compiler")
            if translation_fallback != "none":
                raise HTTPException(status_code=400, detail="Legacy LM Studio fallback cannot be combined with TranslateGemma")
        if processing_mode not in {"single", "hybrid"}:
            raise HTTPException(status_code=400, detail="processing_mode must be single or hybrid")
        if hybrid:
            if file is not None or not (english_file or arabic_file) or output_format != "pio":
                raise HTTPException(status_code=400, detail="Hybrid mode requires PIO output and English/Arabic input slots, not the single-file slot")
            file = english_file if english_file is not None else arabic_file
            lang = 2 if english_file is not None else 1
            answers_to = "OTH" if lang == 2 else "AR"
        elif english_file is not None or arabic_file is not None or alignment_review:
            raise HTTPException(status_code=400, detail="Paired inputs/alignment require hybrid mode")
        if file is None or lang is None or answers_to is None:
            raise HTTPException(status_code=400, detail="A document, source language and answer target are required")
        try:
            validate_selection(product, console_id, sub_console_id)
        except (
            ProductConfigError,
            ProductDataSourceError,
            ProductNotFoundError,
            ProductDisabledError,
            ProductSelectionError,
        ) as exc:
            _raise_product_http_error(exc)

        safe_filename = Path((file.filename or "").replace("\\", "/")).name
        if not safe_filename or Path(safe_filename).suffix.lower() != ".docx":
            raise HTTPException(status_code=400, detail="Only DOCX files are supported")
        if qmin <= 0 or qmax <= 0 or q_max_words <= 0:
            raise HTTPException(status_code=400, detail="Question settings must be positive")
        if qmin > qmax:
            raise HTTPException(status_code=400, detail="qmin must not exceed qmax")
        if answers_to not in {"AR", "OTH"}:
            raise HTTPException(status_code=400, detail="answers_to must be AR or OTH")
        if image_mode not in {"assets", "base64"}:
            raise HTTPException(
                status_code=400, detail="image_mode must be assets or base64"
            )
        if output_format not in {"v2", "pio"}:
            raise HTTPException(status_code=400, detail="output_format must be v2 or pio")
        if translate and output_format != "pio":
            raise HTTPException(status_code=400, detail="Translation is supported only for PIO packages")
        if background and not (hybrid or translate):
            raise HTTPException(status_code=400, detail="Background compilation currently supports bilingual PIO jobs")
        if translation_fallback not in {"none", "lmstudio"} or (translation_fallback != "none" and not (translate or hybrid)):
            raise HTTPException(status_code=400, detail="translation_fallback must be none, or lmstudio with translate=true")
        try:
            if len(preserve_terms) > 10000:
                raise ValueError("Approved names exceed the per-upload size limit")
            approved_terms = validate_terms(json.loads(preserve_terms))
            if approved_terms and not hybrid and (not translate or not terminology_document_sha256):
                raise ValueError("Approved names require translation and the SHA-256 of the reviewed document")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc) if not isinstance(exc, json.JSONDecodeError) else "preserve_terms must be a JSON array of approved names") from exc
        options = None
        if output_format == "pio":
            try:
                options = pio_options(
                    filename=safe_filename, package_name=package_name,
                    package_version=package_version, created_by=created_by,
                    package_database=package_database, country_code=country_code,
                    inst_code=inst_code, bank_map_code=bank_map_code,
                    intent_status=intent_status,
                )
                if (lang, answers_to) not in ((1, "AR"), (2, "OTH")):
                    raise ValueError("PIO language/answer target must be 1/AR or 2/OTH")
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            image_mode = "assets"
        if translate and not hybrid and not background and backend == "argos":
            try:
                check_translation_ready(lang)
            except TranslationError as exc:
                raise HTTPException(status_code=503, detail=str(exc)) from exc

        job_id = uuid.uuid4().hex
        if background:
            queued_dir = queue_path(PROJECT_ROOT / "output" / "compilations" / job_id)
            temp_dir = queued_dir / "inputs"
            temp_dir.mkdir(parents=True, exist_ok=False)
        else:
            temp_dir = Path(tempfile.mkdtemp(prefix=f"faq-{job_id}-"))
        reviewed = None
        if hybrid:
            hybrid_paths, source_hashes = await _save_hybrid_inputs(english_file, arabic_file, temp_dir)
            source_path = hybrid_paths[lang]
            source_digest = source_hashes[str(lang)]
            size = sum(p.stat().st_size for p in hybrid_paths.values())
            try:
                expected_hashes = json.loads(hybrid_document_hashes)
                if (approved_terms or expected_hashes) and expected_hashes != source_hashes:
                    raise ValueError("Documents changed after review; review the current English/Arabic files")
                if len(alignment_review) > 2 * 1024 * 1024:
                    raise ValueError("Alignment review is too large")
                reviewed = json.loads(alignment_review) if alignment_review else None
                if reviewed is not None and (not isinstance(reviewed, dict) or reviewed.get("document_hashes") != source_hashes):
                    raise ValueError("Alignment review does not match these documents")
            except ValueError as exc:
                raise HTTPException(status_code=400, detail="Invalid or stale hybrid review: " + str(exc)) from exc
        else:
            source_path = temp_dir / safe_filename
            size, source_digest = await _save_upload(file, source_path)
        if not hybrid and terminology_document_sha256 and terminology_document_sha256 != source_digest:
            raise HTTPException(status_code=400, detail="The document changed after terminology review; review names for the current upload")
        if approved_terms:
            try:
                validate_terms_in_text(approved_terms, "\n".join(document_text(p) for p in hybrid_paths.values()) if hybrid else document_text(source_path))
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        if background:
            for original in (hybrid_paths.values() if hybrid else (source_path,)):
                try:
                    with zipfile.ZipFile(original) as archive:
                        archive.getinfo("[Content_Types].xml")
                        archive.getinfo("word/document.xml")
                except (zipfile.BadZipFile, KeyError) as exc:
                    raise HTTPException(status_code=400, detail="Upload is not a supported Word DOCX document") from exc
        logger.info("Received DOCX for job %s (%d bytes)", job_id, size)

        work_dir = PROJECT_ROOT / "output" / "work" / job_id
        jobs_dir = PROJECT_ROOT / "output" / "jobs"
        job_dir = jobs_dir / job_id
        command = [
            sys.executable,
            str(PROJECT_ROOT / "main.py"),
            "--in",
            str(source_path),
            "--out",
            str(work_dir),
            "--mode",
            "concat",
            "--job-id",
            job_id,
            "--jobs-dir",
            str(jobs_dir),
            "--product",
            product,
            "--lang",
            str(lang),
            "--console",
            str(console_id),
            "--sub-console",
            str(sub_console_id),
            "--answers-to",
            answers_to,
            "--image-mode",
            image_mode,
            "--lm-base",
            lm_base,
            "--lm-model",
            lm_model,
            "--qmin",
            str(qmin),
            "--qmax",
            str(qmax),
            "--q-max-words",
            str(q_max_words),
        ]
        if gen_questions:
            command.append("--gen-questions")
        if hybrid:
            command.extend(["--processing-mode", "hybrid", "--translation-fallback", translation_fallback])
            for source_lang, path in hybrid_paths.items():
                command.extend(["--english-in" if source_lang == 2 else "--arabic-in", str(path)])
            if reviewed is not None:
                alignment_file = temp_dir / "alignment-review.json"
                alignment_file.write_text(json.dumps(reviewed), encoding="utf-8")
                command.extend(["--alignment-file", str(alignment_file)])
        elif translate and background:
            # The union compiler handles a single original as well, keeping
            # the same source language and explicit name approvals.
            command.extend(["--processing-mode", "hybrid", "--translation-fallback", translation_fallback,
                            "--english-in" if lang == 2 else "--arabic-in", str(source_path)])
        elif translate:
            command.append("--translate")
            command.extend(["--translation-fallback", translation_fallback])
        if hybrid or translate:
            command.extend(["--translation-backend", backend, "--translation-base", translation_base,
                            "--translation-model", translation_model, "--translation-argos-mode", argos_mode if backend == "translategemma" else "off"])
        if approved_terms:
            terms_file = temp_dir / "approved-names.json"
            terms_file.write_text(json.dumps(approved_terms, ensure_ascii=False), encoding="utf-8")
            command.extend(["--preserve-terms-file", str(terms_file)])
        command.extend(["--output-format", output_format])
        if options is not None:
            for flag, value in (
                ("--package-name", options["name"]),
                ("--package-version", options["version"]),
                ("--created-by", options["created_by"]),
                ("--package-database", options["source"]["database"]),
                ("--country-code", options["source"]["country_code"]),
                ("--inst-code", options["source"]["inst_code"]),
                ("--bank-map-code", options["source"]["bank_map_code"]),
                ("--intent-status", options["intent_status"]),
            ):
                command.extend([flag, str(value)])

        if background:
            if len(safe_filename) > 255:
                raise HTTPException(status_code=400, detail="Document filename is too long")
            command.append("--portal-preview")
            snapshot = {"job_id": job_id, "filename": safe_filename, "status": "queued", "message": "Compilation is queued."}
            write_snapshot(queued_dir / "request.json", {"command": command, "filename": safe_filename})
            queued = True
            # The request is committed even if the portal is temporarily offline.
            await run_in_threadpool(post_snapshot, RESULTS_SERVICE_URL, RESULTS_PUBLISH_TOKEN, snapshot, timeout=(2, 3))
            return JSONResponse(status_code=202, content={"job_id": job_id, "status": "queued",
                                "portal_url": f"{RESULTS_PUBLIC_URL}/results/{job_id}"})

        logger.info("Starting compilation for job %s", job_id)
        result = subprocess.run(command, cwd=PROJECT_ROOT, timeout=3600)
        if result.returncode != 0:
            logger.error("Compilation failed for job %s with code %d", job_id, result.returncode)
            error_file = work_dir / "compilation_error.json"
            if error_file.is_file():
                try:
                    detail = json.loads(error_file.read_text(encoding="utf-8")).get("detail")
                    if isinstance(detail, str) and detail:
                        if hybrid:
                            failed_report = _retain_hybrid_checkpoint(work_dir, job_id, "failed")
                            if failed_report is not None:
                                return JSONResponse(status_code=422, content={"detail": detail[:500], "job_id": job_id, "processing_report": failed_report})
                        raise HTTPException(status_code=422, detail=detail[:500])
                except (OSError, ValueError):
                    pass
            if hybrid:
                checkpoint = _retain_hybrid_checkpoint(work_dir, job_id, "interrupted")
                if checkpoint is not None:
                    return JSONResponse(status_code=500, content={"detail": "Hybrid compiler exited unexpectedly; source coverage report retained for retry", "job_id": job_id, "processing_report": checkpoint})
            raise HTTPException(status_code=500, detail="Document compilation failed")

        bundle_path = jobs_dir / f"{job_id}.zip"
        if not bundle_path.is_file():
            raise HTTPException(status_code=500, detail="Compilation did not produce a result bundle")
        if output_format == "pio" and not hybrid:
            terminology = {"source_sha256": source_digest, "approved_terms": approved_terms, "policy": "user_approved"} if approved_terms else None
            write_bundle_metadata(bundle_path, lang, translate, terminology=terminology)
        hybrid_metadata = read_bundle_metadata(bundle_path) if hybrid else None
        processing_report = json.loads(report_path(bundle_path).read_text(encoding="utf-8")) if hybrid else None

        spool_dir = PROJECT_ROOT / "output" / "spool"
        publication_status = "pending"
        message = "Compilation completed; publication is queued for retry."
        if RESULTS_PUBLISH_TOKEN:
            retry_statuses = retry_spool(
                spool_dir, RESULTS_SERVICE_URL, RESULTS_PUBLISH_TOKEN
            )
            if retry_statuses:
                logger.info("Retried %d pending result bundles", len(retry_statuses))
            try:
                publish_bundle(
                    bundle_path, RESULTS_SERVICE_URL, RESULTS_PUBLISH_TOKEN
                )
                publication_status = "published"
                message = "Document compiled and published successfully."
                artifacts_secured = True
            except PublicationError as exc:
                logger.warning("Publication failed for job %s: %s", job_id, exc)
                try:
                    spool_bundle(bundle_path, spool_dir)
                    artifacts_secured = True
                except OSError as spool_exc:
                    logger.error("Could not spool job %s: %s", job_id, spool_exc)
                    raise HTTPException(
                        status_code=500,
                        detail="Compilation succeeded, but publication could not be queued",
                    ) from spool_exc
        else:
            logger.info("Publication token is not configured; spooling job %s", job_id)
            try:
                spool_bundle(bundle_path, spool_dir)
                artifacts_secured = True
            except OSError as exc:
                logger.error("Could not spool job %s: %s", job_id, exc)
                raise HTTPException(
                    status_code=500,
                    detail="Compilation succeeded, but publication could not be queued",
                ) from exc

        response = {
            "status": "success",
            "message": message,
            "job_id": job_id,
            "publication_status": publication_status,
            "image_mode": image_mode,
            "output_format": output_format,
            "translated": translate,
            "source_language": lang,
            "content_languages": [1, 2] if translate else [lang],
            "translation_requested": translate,
            "translation_status": "complete" if translate else "not_requested",
        }
        if publication_status == "published":
            response["portal_url"] = f"{RESULTS_PUBLIC_URL}/results/{job_id}"
        if hybrid:
            response.update({k: hybrid_metadata[k] for k in ("source_language", "source_languages", "content_languages", "translation_requested", "translation_status", "compilation_mode", "summary")})
            response["translated"] = hybrid_metadata["translation_requested"]
            response["processing_report"] = processing_report
        return response
    except HTTPException:
        raise
    except subprocess.TimeoutExpired as exc:
        logger.error("Compilation timed out")
        if hybrid and work_dir is not None:
            report = _retain_hybrid_checkpoint(work_dir, job_id, "interrupted")
            if report is not None:
                return JSONResponse(status_code=504, content={"detail": "Hybrid compilation timed out; source coverage report retained for retry", "job_id": report["job_id"], "processing_report": report})
        raise HTTPException(status_code=504, detail="Compilation timed out") from exc
    except Exception as exc:
        logger.exception("Compilation error")
        raise HTTPException(status_code=500, detail="Compilation error") from exc
    finally:
        try:
            for upload in uploads:
                await upload.close()
        except Exception as exc:
            logger.warning("Could not close uploaded file: %s", exc)
        if queued_dir is not None and not queued:
            shutil.rmtree(queued_dir, ignore_errors=True)
        elif temp_dir is not None and not queued:
            shutil.rmtree(temp_dir, ignore_errors=True)
        if work_dir is not None:
            shutil.rmtree(work_dir, ignore_errors=True)
        if artifacts_secured:
            if job_dir is not None:
                shutil.rmtree(job_dir, ignore_errors=True)
            if bundle_path is not None:
                bundle_path.unlink(missing_ok=True)
                metadata_path(bundle_path).unlink(missing_ok=True)
                report_path(bundle_path).unlink(missing_ok=True)


@app.get("/translation/status")
async def get_translation_status():
    """Optional model readiness; ordinary compiler health does not require Argos."""
    return translation_status()


@app.get("/translation/config")
async def get_translation_config():
    backend = os.getenv("TRANSLATION_BACKEND", "argos")
    model = os.getenv("TRANSLATION_MODEL", "")
    base = os.getenv("TRANSLATION_BASE_URL", "http://localhost:1234/v1")
    return {"backend": backend, "model": model, "base_url": base,
            "argos_mode": os.getenv("TRANSLATION_ARGOS_MODE", "off"),
            "configured": bool(model.strip()) if backend == "translategemma" else backend == "argos",
            "readiness": "not_checked"}


@app.get("/translation/readiness")
async def translation_readiness():
    """Explicit check only; ordinary health and source-only jobs remain independent."""
    import requests
    backend = os.getenv("TRANSLATION_BACKEND", "argos")
    if backend == "argos":
        return {"backend": backend, **translation_status()}
    model = os.getenv("TRANSLATION_MODEL", "").strip()
    base = os.getenv("TRANSLATION_BASE_URL", "http://localhost:1234/v1").rstrip("/")
    if backend != "translategemma" or not model or not base.startswith(("http://", "https://")):
        return {"backend": backend, "ready": False, "error": "Translation model or endpoint is not configured"}
    def check():
        try:
            response = requests.get(base + "/models", timeout=(3, 5))
            response.raise_for_status()
            data = response.json()
            ids = [item.get("id") for item in data.get("data", []) if isinstance(item, dict)]
            return {"backend": backend, "model": model, "ready": model in ids,
                    "template_verified": False}
        except (requests.RequestException, ValueError, AttributeError):
            return {"backend": backend, "model": model, "ready": False, "error": "Translation endpoint unavailable"}
    return await run_in_threadpool(check)


@app.get("/health")
async def health_check():
    """Verify that configured product sources are usable."""
    try:
        config = load_product_config()
        for product in config["products"]:
            if product["enabled"] and product["options_source"]["type"] == "oracle":
                get_consoles(product["id"])
        return {"status": "healthy", "compiler": "ready"}
    except (ProductConfigError, ProductDataSourceError) as exc:
        logger.exception("Compiler health check failed")
        return JSONResponse(
            status_code=503,
            content={
                "status": "unhealthy",
                "compiler": "not ready",
                "error": str(exc),
            },
        )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("interface_api:app", host="0.0.0.0", port=8000, reload=False)
