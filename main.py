import argparse
import json
import logging
import os
import sys
import uuid
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv

from src.faq.splitter import split_into_faq_items
from src.io.docx_to_html import convert_docx_to_html
from src.products import ProductError, validate_selection
from src.results.exporter import create_job_bundle, export_job
from src.results.pio import export_pio_job, pio_options
from src.results.metadata import bundle_sha256, write_bundle_metadata
from src.terminology import html_text, validate_terms, validate_terms_in_text
from src.translation import LocalModelFallback, Translator, TranslationError
from src.utils.atomic import is_windows_file_conflict
from src.utils.files import ensure_dir, write_text


load_dotenv()


def positive_int(value):
    value = int(value)
    if value <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return value


def build_parser():
    p = argparse.ArgumentParser("DOCX to FAQ JSON job export")
    p.add_argument("--in", dest="docx", default="EN_doc.docx", help="Input DOCX")
    p.add_argument("--processing-mode", choices=["single", "hybrid"], default="single")
    p.add_argument("--english-in", help="English original DOCX for hybrid mode")
    p.add_argument("--arabic-in", help="Arabic original DOCX for hybrid mode")
    p.add_argument("--alignment-file", help="JSON document_hashes/matches explicitly reviewed for hybrid mode")
    p.add_argument("--portal-preview", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--section-checkpoints", help=argparse.SUPPRESS)
    p.add_argument("--out", dest="outdir", default="out", help="Work output folder")
    p.add_argument(
        "--mode",
        choices=["concat", "files"],
        default="concat",
        help="concat=single fragments file, files=one file per section",
    )
    p.add_argument("--log", default="INFO")

    p.add_argument("--gen-questions", action="store_true")
    p.add_argument("--lm-base", default="http://localhost:1234/v1")
    p.add_argument("--lm-model", default="")
    p.add_argument("--qmin", type=positive_int, default=3)
    p.add_argument("--qmax", type=positive_int, default=8)
    p.add_argument("--q-max-words", type=positive_int, default=12)
    p.add_argument(
        "--q-out",
        default=None,
        help="Diagnostic questions JSONL (default: <out>/questions.jsonl)",
    )
    p.add_argument("--limit", type=positive_int, default=None)

    p.add_argument("--product", choices=["BANKBI", "BPM"], default="BANKBI")
    p.add_argument("--lang", type=int, default=2)
    p.add_argument("--console", type=int, required=True)
    p.add_argument("--sub-console", type=int, required=True)
    p.add_argument("--answers-to", choices=["AR", "OTH"], default="OTH")
    p.add_argument(
        "--image-mode",
        choices=["assets", "base64"],
        default="assets",
        help="Store images as package assets or inline Base64 data URIs",
    )

    p.add_argument("--job-id", default=None, help="Job identifier (default: UUID hex)")
    p.add_argument("--output-format", choices=["v2", "pio"], default="v2")
    p.add_argument("--translate", action="store_true", help="Include English and Arabic using offline Argos v1 models (PIO only)")
    p.add_argument("--translation-fallback", choices=["none", "lmstudio"], default="none", help="Opt in to the configured --lm-base/--lm-model for failed translation segments")
    p.add_argument("--translation-backend", choices=["argos", "translategemma"], default=os.getenv("TRANSLATION_BACKEND", "argos"))
    p.add_argument("--translation-base", default=os.getenv("TRANSLATION_BASE_URL", "http://localhost:1234/v1"))
    p.add_argument("--translation-model", default=os.getenv("TRANSLATION_MODEL", ""))
    p.add_argument("--translation-argos-mode", choices=["off", "diagnostic", "fallback"], default=os.getenv("TRANSLATION_ARGOS_MODE", "off"))
    p.add_argument("--preserve-terms-file", help="UTF-8 JSON array of names explicitly approved for this document only")
    p.add_argument("--package-database", choices=["oracle", "sql_server"], default="oracle")
    p.add_argument("--package-name", default=None)
    p.add_argument("--package-version", default=None)
    p.add_argument("--created-by", default=None)
    p.add_argument("--country-code", type=int, default=None)
    p.add_argument("--inst-code", type=int, default=None)
    p.add_argument("--bank-map-code", default=None)
    p.add_argument("--intent-status", choices=["ACTIVE", "DRAFT", "INACTIVE"], default="ACTIVE")
    p.add_argument("--jobs-dir", default="output/jobs", help="Export jobs directory")
    return p


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    hybrid = args.processing_mode == "hybrid"
    if hybrid:
        if args.output_format != "pio" or not (args.english_in or args.arabic_in):
            parser.error("Hybrid mode requires PIO output and at least one original-language DOCX")
        if args.limit is not None:
            parser.error("Hybrid mode does not support --limit: every source section must be accounted for")
        args.docx = args.english_in or args.arabic_in
        args.lang = 2 if args.english_in else 1
        args.answers_to = "OTH" if args.lang == 2 else "AR"
    elif args.english_in or args.arabic_in or args.alignment_file:
        parser.error("Original-language inputs/alignment require --processing-mode hybrid")
    if args.qmin > args.qmax:
        parser.error("--qmin must be less than or equal to --qmax")
    if args.translate and args.output_format != "pio":
        parser.error("--translate is supported only with --output-format pio")
    if args.translation_fallback != "none" and not (args.translate or hybrid):
        parser.error("--translation-fallback requires --translate")
    if (args.translate or hybrid) and args.translation_backend == "translategemma":
        if not args.translation_model.strip():
            parser.error("TranslateGemma requires an exact --translation-model or TRANSLATION_MODEL")
        if args.translation_fallback != "none":
            parser.error("Legacy --translation-fallback cannot be combined with TranslateGemma; use --translation-argos-mode")
    if args.translation_backend == "argos" and args.translation_argos_mode != "off":
        parser.error("--translation-argos-mode requires TranslateGemma")
    approved_terms = []
    if args.preserve_terms_file:
        if not (args.translate or hybrid):
            parser.error("--preserve-terms-file requires --translate")
        try:
            terms_path = Path(args.preserve_terms_file)
            if terms_path.stat().st_size > 10000:
                raise ValueError("Approved names file exceeds its size limit")
            approved_terms = validate_terms(json.loads(terms_path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            parser.error("Cannot read approved names: provide a valid, bounded JSON array of short names")
    options = None
    if args.output_format == "pio":
        try:
            options = pio_options(
                filename=args.docx, package_name=args.package_name,
                package_version=args.package_version, created_by=args.created_by,
                package_database=args.package_database, country_code=args.country_code,
                inst_code=args.inst_code, bank_map_code=args.bank_map_code,
                intent_status=args.intent_status,
            )
            if (args.lang, args.answers_to) not in ((1, "AR"), (2, "OTH")):
                raise ValueError("PIO language/answer target must be 1/AR or 2/OTH")
        except ValueError as exc:
            parser.error(str(exc))
        args.image_mode = "assets"
    try:
        selection = validate_selection(args.product, args.console, args.sub_console)
    except ProductError as exc:
        parser.error(str(exc))

    log_level = getattr(logging, args.log.upper(), logging.INFO)
    log_format = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
    log_dir = Path("logs")
    log_dir.mkdir(exist_ok=True)
    log_filename = f"faq_processing_{datetime.now().strftime('%Y-%m-%d')}.log"
    logging.basicConfig(
        level=log_level,
        format=log_format,
        handlers=[
            logging.FileHandler(log_dir / log_filename, encoding="utf-8"),
            logging.StreamHandler(sys.stdout),
        ],
    )
    logger = logging.getLogger(__name__)

    docx_path = Path(args.docx)
    outdir = Path(args.outdir)
    job_id = args.job_id or uuid.uuid4().hex
    job_dir = Path(args.jobs_dir) / job_id
    q_out = Path(args.q_out) if args.q_out else outdir / "questions.jsonl"

    logger.info("Starting FAQ processing pipeline")
    logger.info("Input file: %s", docx_path)
    logger.info("Work output directory: %s", outdir)
    logger.info("Job ID: %s", job_id)
    ensure_dir(outdir)

    def compilation_failure(exc):
        logger.error("Compilation failed: %s", exc)
        detail = {"detail": str(exc)}
        if is_windows_file_conflict(exc):
            detail["code"] = "windows_file_conflict"
        (outdir / "compilation_error.json").write_text(
            json.dumps(detail, ensure_ascii=False), encoding="utf-8"
        )
        return 2

    if hybrid:
        from src.faq.hybrid import compile_hybrid
        try:
            alignment = None
            if args.alignment_file:
                path = Path(args.alignment_file)
                if path.stat().st_size > 2 * 1024 * 1024:
                    raise ValueError("Alignment file is too large")
                alignment = json.loads(path.read_text(encoding="utf-8"))
            result = compile_hybrid(
                paths={lang: Path(path) for lang, path in ((1, args.arabic_in), (2, args.english_in)) if path},
                work_dir=outdir, job_dir=job_dir, job_id=job_id, options=options,
                console=args.console, subconsole=args.sub_console, gen_questions=args.gen_questions,
                lm_base=args.lm_base, lm_model=args.lm_model, qmin=args.qmin, qmax=args.qmax,
                q_max_words=args.q_max_words, translation_fallback=args.translation_fallback,
                preserve_terms=approved_terms, alignment=alignment, portal_preview=args.portal_preview,
                checkpoint_dir=args.section_checkpoints,
                translation_backend=args.translation_backend, translation_base=args.translation_base,
                translation_model=args.translation_model, translation_argos_mode=args.translation_argos_mode,
            )
            if not result["success"]:
                return compilation_failure(result["detail"])
            logger.info("Hybrid compilation completed: %s", result["report"]["summary"])
            return 0
        except (OSError, ValueError, TranslationError) as exc:
            return compilation_failure(exc)

    translator = None
    if args.translate:
        try:
            translator_options = {"preserve_terms": approved_terms} if approved_terms else {}
            if args.translation_backend != "argos":
                translator_options.update(backend=args.translation_backend, translation_base=args.translation_base,
                                          translation_model=args.translation_model, argos_mode=args.translation_argos_mode)
            if args.translation_fallback == "lmstudio":
                translator_options["fallback"] = LocalModelFallback(args.lm_base, args.lm_model)
            translator = Translator(args.lang, **translator_options)
        except TranslationError as exc:
            return compilation_failure(exc)

    logger.info("Converting DOCX to HTML: %s", docx_path)
    html = convert_docx_to_html(docx_path)
    logger.info("Converted DOCX to HTML (%d characters)", len(html))
    if approved_terms:
        try:
            validate_terms_in_text(approved_terms, html_text(html))
        except ValueError as exc:
            return compilation_failure(exc)

    items = split_into_faq_items(html)
    if args.output_format == "pio" and not items:
        return compilation_failure("The document contains no supported headings; no intent package was generated.")
    for source_order, item in enumerate(items, 1):
        item["source_order"] = source_order
    logger.info("Split document into %d FAQ items", len(items))

    if args.mode == "concat":
        out = outdir / "faq_fragments.html"
        write_text(out, "\n\n".join(item["fragment_html"] for item in items))
        logger.info("Wrote %s", out)
    else:
        for item in items:
            write_text(outdir / f"{item['slug']}.html", item["fragment_html"])
        logger.info("Wrote %d fragment files to %s", len(items), outdir)

    qrows = [
        {
            "slug": item["slug"],
            "heading": item["heading"],
            "level": item["level"],
            "alternatives": [],
            "source_order": source_order,
        }
        for source_order, item in enumerate(items, 1)
    ]
    if args.gen_questions:
        from src.faq.questions import generate_questions_for_items
        from src.llm.client import LMClient

        logger.info(
            "Generating %d-%d questions per section with model %s",
            args.qmin,
            args.qmax,
            args.lm_model or "(default)",
        )
        try:
            generated_rows = generate_questions_for_items(
                items,
                LMClient(base_url=args.lm_base, model=args.lm_model),
                qmin=args.qmin,
                qmax=args.qmax,
                max_words=args.q_max_words,
                limit=args.limit,
                source_lang=args.lang,
                strict=args.translate,
                preserve_terms=approved_terms,
            )
        except ValueError as exc:
            return compilation_failure(exc)
        for index, generated_row in enumerate(generated_rows):
            if index >= len(qrows):
                break
            qrows[index] = {
                **qrows[index],
                **generated_row,
                "source_order": index + 1,
            }

    diagnostic = "\n".join(json.dumps(row, ensure_ascii=False) for row in qrows)
    write_text(q_out, diagnostic)
    logger.info("Wrote diagnostic questions to %s", q_out)

    metadata = {
        "product": args.product,
        "lang": args.lang,
        "console": args.console,
        "subconsole": args.sub_console,
        "answers_to": args.answers_to,
        "image_mode": args.image_mode,
        "processing_mode": args.mode,
        "generate_questions": args.gen_questions,
        "model": args.lm_model,
        "model_base_url": args.lm_base,
        "question_min": args.qmin,
        "question_max": args.qmax,
        "question_max_words": args.q_max_words,
        "question_limit": args.limit,
    }
    if "console_code" in selection["console"]:
        metadata.update(
            {
                "pio_console_code": selection["console"]["console_code"],
                "pio_utility_code": selection["console"]["utility_code"],
                "pio_sub_utility_code": args.sub_console,
            }
        )
    if args.output_format == "pio":
        try:
            export_pio_job(job_dir, docx_path, items, qrows, metadata, job_id, options, translator=translator)
        except (TranslationError, ValueError) as exc:
            return compilation_failure(exc)
    else:
        export_job(job_dir, docx_path, items, qrows, metadata, job_id)
    bundle_path = create_job_bundle(job_dir)
    if args.output_format == "pio":
        terminology = {"source_sha256": bundle_sha256(docx_path), "approved_terms": approved_terms, "policy": "user_approved"} if approved_terms else None
        write_bundle_metadata(Path(bundle_path), args.lang, args.translate, terminology=terminology)

    logger.info("FAQ processing pipeline completed successfully")
    logger.info("Job ID: %s", job_id)
    logger.info("Job directory: %s", job_dir)
    logger.info("Job bundle: %s", bundle_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
