"""Language checks for generated questions grounded in an original document."""

import re
import logging
import unicodedata

from src.llm.progress import QuestionProgress

logger = logging.getLogger(__name__)


def native_question_issue(value, lang, source):
    own_script, other_script = ("ARABIC", "LATIN") if lang == 1 else ("LATIN", "ARABIC")
    if not any(own_script in unicodedata.name(c, "") for c in value if c.isalpha()):
        return "Generated question does not contain native-language prose"
    # Source identifiers are permitted in native questions only. This never
    # grants a new exception to the machine-translation validator.
    # Normalize identifier spelling/case and separate adjacent Arabic/Latin
    # runs (e.g. المسمىChecker); do not grant exceptions to foreign sentences.
    source_words = {w.casefold() for w in re.findall(r"[A-Za-z]+|[\u0621-\u064a\u066e-\u06d3]+", unicodedata.normalize("NFKC", source))}
    for word in re.findall(r"[^\W\d_]+", value, re.UNICODE):
        parts = re.findall(r"[A-Za-z]+|[\u0621-\u064a\u066e-\u06d3]+", unicodedata.normalize("NFKC", word))
        if any(other_script in unicodedata.name(c, "") for c in word) and any(p.casefold() not in source_words for p in parts):
            return "Generated question introduced foreign-language text absent from its source"
    if lang == 1 and any(len(run.split()) > 4 for run in re.findall(r"[A-Za-z]+(?:\s+[A-Za-z]+)*", value)):
        return "Generated question contains foreign-language prose rather than a short source identifier"
    if lang == 1:
        for run in re.findall(r"[A-Za-z]+(?:\s+[A-Za-z]+)*", value):
            if len(run.split()) > 1 and any(not w[0].isupper() and w not in {"to", "of", "and", "for"} for w in run.split()):
                return "Generated question contains foreign-language prose rather than a short source identifier"
    return None


def generate_native_questions(items, client, *, qmin, qmax, max_words, source_lang, preserve_terms=(), strict=False, on_result=None):
    """Recover only failed questions, preserving accepted alternatives per item."""
    from src.faq.questions import extract_answer_html, html_to_compact_text
    from src.llm.prompts import build_question_messages
    from src.llm.structured import ModelResponseError, parse_json_content
    from src.processing_errors import failure_code

    rows = []
    progress = QuestionProgress(logger, len(items), client, source_lang=source_lang, mode="hybrid/native")
    logger.info("Parameters: qmin=%d, qmax=%d, max_words=%d | Validation attempts per item: up to 3", qmin, qmax, max_words)
    for item in items:
        progress.start_item(item["slug"])
        source = html_to_compact_text(extract_answer_html(item["fragment_html"]), max_chars=18000)
        messages = build_question_messages(item["heading"], source, qmin, qmax, max_words,
                                          source_lang=source_lang, preserve_terms=preserve_terms, native_source=True)
        alternatives, attempts = [], []
        budget = max(512, min(4096, qmax * max_words * 6 + 128))
        for attempt in range(1, 4):
            code = "insufficient_questions"
            try:
                progress.model_call(attempt, 3, budget)
                content = client.chat(messages, max_tokens=budget)
                data = parse_json_content(content)
                if not isinstance(data, dict) or set(data) != {"alternatives"} or not isinstance(data["alternatives"], list) or any(not isinstance(q, str) for q in data["alternatives"]):
                    raise ModelResponseError("Question JSON must contain only an alternatives string array")
                for value in data["alternatives"][:qmax]:
                    question = " ".join(value.split())
                    if not question or len(question.split()) > max_words or len(question) > 999:
                        continue
                    if native_question_issue(question, source_lang, item["heading"] + "\n" + source):
                        code = "language_validation"
                        continue
                    if not question.endswith(("?", "؟")):
                        question += "؟" if source_lang == 1 else "?"
                    if question.casefold() not in {q.casefold() for q in alternatives}:
                        alternatives.append(question)
                alternatives = alternatives[:qmax]
                if len(alternatives) >= qmin:
                    attempts.append({"attempt": attempt, "code": "accepted", "max_tokens": budget})
                    break
            except Exception as exc:
                # Store categories, not raw server errors/document/model text.
                code = failure_code(exc)
            attempts.append({"attempt": attempt, "code": code, "max_tokens": budget})
            logger.warning("Question section %s attempt %d/3 failed: %s | Accepted alternatives: %d/%d",
                           item["slug"], attempt, code, len(alternatives), qmin)
            if code == "model_truncated":
                budget = min(8192, budget * 2)
            if code in {"model_unreachable", "model_http_error", "model_timeout"}:
                break  # LMClient already retries transport errors internally.
            if attempt == 3:
                break
            messages.append({"role": "user", "content": (
                f"Previous attempt failed validation: {code}. Return only complete JSON with an alternatives array. "
                f"Write {qmin}-{qmax} distinct questions in {'Arabic' if source_lang == 1 else 'English'}, "
                f"at most {max_words} words each. Keep only identifiers from this source. "
                "Do not repeat accepted alternatives: " + repr(alternatives) + " /no_think"
            )})
        complete = len(alternatives) >= qmin
        diagnostic = {"status": "complete" if complete else "failed", "attempts": attempts,
                      "code": "accepted" if complete else attempts[-1]["code"]}
        logger.info("Question section %s: %s (%d attempt(s)) | Alternatives: %d",
                    item["slug"], diagnostic["status"], len(attempts), len(alternatives))
        progress.record(complete, attempts=len(attempts))
        if strict and not complete:
            progress.finish(stopped=True)
            raise ValueError(f"Requested question generation failed ({diagnostic['code']}); retry required")
        row = {"slug": item["slug"], "heading": item["heading"], "level": item["level"],
               "alternatives": alternatives, "diagnostics": diagnostic}
        rows.append(row)
        if on_result:
            on_result(row)
    progress.finish()
    return rows
