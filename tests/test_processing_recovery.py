import json
import uuid
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from hybrid_helpers import compile_fixture, fake_translator, write_docx
from src.document_terms import build_document_terms
from src.faq.documents import extract_document
from src.faq.hybrid import compile_hybrid
from src.faq.native import native_question_issue
from src.faq.questions import generate_questions_for_items
from src.llm.client import LMClient, LLMEmptyResponseError
from src.llm.structured import ModelResponseError
from src.results.report import validate_report
from src.results.pio import pio_options
from src.terminology import PLACEHOLDER_RE
from src.translation import LocalModelFallback, TranslationError, add_translations, translation_rules


def document(lang, text):
    return {"lang": lang, "sections": [{"id": f"{lang}:p000001", "heading": "موضوع" if lang == 1 else "Example topic",
                                        "fragment_html": '<div class="faq-a"><p>' + text + '</p></div>'}]}


def test_terms_need_typed_or_mixed_language_evidence_not_english_source_membership():
    policy = build_document_terms([
        document(1, "يمكن تصدير البيانات بصيغة Excel مع حماية اسم Bank - BPM داخل النظام."),
        document(2, "SAVE all records. Export all reports to Excel. Loans (LAA). Mortgage Type = OPIC. Date format DD/MM/YYYY. Functions: MIN, MAX, SUM or COUNT. Use logical operators ‘AND’ / ‘OR.’ Upload from OnBase. Name - EN."),
    ])
    terms = {t["text"] for t in policy["terms"]}
    assert {"Excel", "Bank - BPM", "LAA", "OPIC", "DD/MM/YYYY", "MIN", "MAX", "SUM", "COUNT", "AND", "OR", "OnBase", "EN"} <= terms
    assert not terms & {"Bank", "SAVE", "Export", "records", "all", "reports", "Functions", "Upload"}
    assert all(t["source_section_id"] in {"1:p000001", "2:p000001"} for t in policy["terms"])


def test_english_paragraphs_in_arabic_document_are_not_whitelisted():
    terms = build_document_terms([document(1, "شرح عربي قصير. This English paragraph must be translated completely without omissions.\nوهذا شرح كامل Do not save داخل النظام.")])["terms"]
    assert not terms


def test_automatic_terms_mask_exact_spans_but_not_whole_english_sentences():
    tr = fake_translator(2)
    tr.set_document_terms(["Excel", "Bank - BPM"])
    output = tr.text("Export to Excel in Bank - BPM.")
    assert "Excel" in output and "Bank - BPM" in output
    assert tr.trace_terms == ["Bank - BPM", "Excel"]
    # Even if EVERY word occurs in the original, an unchanged sentence fails.
    tr._translator.translate = lambda text: text
    with pytest.raises(TranslationError) as error:
        tr.text("Keep this English sentence unchanged in Excel.")
    assert error.value.code == "language_validation"
    assert "Keep" in error.value.diagnostics["residual_tokens"]


def test_preserved_multinode_name_does_not_exempt_its_components_elsewhere():
    tr = fake_translator(2)
    tr.set_document_terms(["NovaFlow Collections"])
    original = '<div class="faq-a"><p>Open <b>NovaFlow</b> Collections.</p><p>Review Collections</p></div>'
    result = tr.html(original)
    assert '<b>NovaFlow</b> Collections' in result
    assert 'Review Collections' not in result
    assert 'Collections</p>' not in result


def test_placeholder_corruption_is_not_accepted_by_new_term_policy():
    tr = fake_translator(2)
    tr.set_document_terms(["OnBase"])
    tr._translator.translate = lambda text: "نص عربي دون الاسم"
    with pytest.raises(TranslationError) as error:
        tr.text("Upload to OnBase")
    assert error.value.code == "protected_term_corruption"
    assert not tr._cache


def test_truncation_increases_response_budget_and_keeps_previous_failure_categories():
    fallback = LocalModelFallback("http://localhost:1234/v1", "test")
    with patch("src.translation.request_json", side_effect=[
        ModelResponseError("model output was truncated (token limit)"),
        {"translation": "عرض English"},
        {"translation": "نص عربي كامل"},
    ]) as request:
        assert fallback.translate("Original English text", 2, 1, translation_rules()) == "نص عربي كامل"
    assert [c.kwargs["max_tokens"] for c in request.call_args_list] == [1500, 3000, 3000]
    assert [a["code"] for a in fallback.last_attempts] == ["model_truncated", "language_validation", "accepted"]
    assert fallback.last_attempts[1]["residual_tokens"] == ["English"]


def test_permanent_truncation_stops_at_three_attempts_and_never_salvages_partial_json():
    fallback = LocalModelFallback("http://localhost:1234/v1", "test")
    with patch("src.translation.request_json", side_effect=ModelResponseError("model output was truncated (token limit)")) as request:
        with pytest.raises(TranslationError) as error:
            fallback.translate("Original text", 2, 1, translation_rules())
    assert error.value.code == "model_truncated"
    assert [c.kwargs["max_tokens"] for c in request.call_args_list] == [1500, 3000, 6000]
    assert len(error.value.diagnostics["attempts"]) == 3


def test_error_locations_survive_all_translation_context_wrappers():
    tr = fake_translator(2)
    tr._translator.translate = lambda text: text
    intent = {"title": "Add Flag", "phrases": [], "answers": {"2": '<div class="faq-a"><p>Untranslated English</p></div>'}}
    with pytest.raises(TranslationError) as error:
        add_translations([intent], tr)
    assert error.value.code == "language_validation"
    assert "Answer text node 1" in error.value.diagnostics["location"]
    assert "Translated answer" in error.value.diagnostics["location"]


ITEMS = [{"slug": "1:p000001", "heading": "آلية عمل Maker /Checker", "level": 1,
          "fragment_html": '<div class="faq-a">يجب أن يوافق المستخدم المسمىChecker على تعديل السجل.</div>'}]


def test_native_questions_retry_json_and_preserve_accepted_questions_only():
    client = Mock()
    client.chat.side_effect = [
        '{"alternatives":["كيف يعمل Maker؟", "How does it work?"]}',
        '{"alternatives":["كيف يعمل Maker؟", "كيف يوافق Checker؟"]}',
    ]
    rows = generate_questions_for_items(ITEMS, client, qmin=2, qmax=3, source_lang=1, native_source=True)
    assert rows[0]["alternatives"] == ["كيف يعمل Maker؟", "كيف يوافق Checker؟"]
    assert rows[0]["diagnostics"]["status"] == "complete"
    assert client.chat.call_count == 2
    assert rows[0]["diagnostics"]["attempts"][0]["code"] == "language_validation"


def test_native_questions_recover_from_truncation_and_malformed_json():
    client = Mock()
    client.chat.side_effect = [
        LLMEmptyResponseError("Response truncated (token limit)"),
        '{"alternatives":["كيف يعمل Maker؟"',
        '{"alternatives":["كيف يعمل Maker؟"]}',
    ]
    rows = generate_questions_for_items(ITEMS, client, qmin=1, source_lang=1, native_source=True)
    assert rows[0]["diagnostics"]["status"] == "complete"
    assert [e["code"] for e in rows[0]["diagnostics"]["attempts"]] == ["model_truncated", "invalid_model_json", "accepted"]
    assert client.chat.call_args_list[1].kwargs["max_tokens"] > client.chat.call_args_list[0].kwargs["max_tokens"]


def test_failed_native_questions_keep_specific_diagnostics_not_raw_model_content():
    client = Mock()
    client.chat.return_value = 'private malformed model content'
    row = generate_questions_for_items(ITEMS, client, qmin=1, source_lang=1, native_source=True)[0]
    assert row["diagnostics"]["code"] == "invalid_model_json"
    assert len(row["diagnostics"]["attempts"]) == 3
    assert "private" not in json.dumps(row["diagnostics"])


def test_native_identifier_normalization_does_not_allow_english_question_prose():
    assert native_question_issue("كيف يعمل checker؟", 1, "اسم الدور المسمىChecker") is None
    assert native_question_issue("How does Checker work?", 1, "الدور Checker")
    assert native_question_issue("كيف How does Checker work؟", 1, "يقول المصدر How does Checker work")
    assert native_question_issue("كيف يعمل Invented؟", 1, "الدور Checker")


def test_lmclient_rejects_truncation_even_if_nonempty_content_is_valid_json():
    client = LMClient(max_retries=1)
    response = Mock()
    response.json.return_value = {"choices": [{"finish_reason": "length", "message": {"content": '{"alternatives":["A question?"]}'}}]}
    with patch("src.llm.client.requests.post", return_value=response):
        with pytest.raises(LLMEmptyResponseError, match="truncated"):
            client._make_request("http://localhost/test", {}, 1)
        with pytest.raises(LLMEmptyResponseError, match="truncated"):
            client.chat([])


def test_hybrid_failure_report_has_codes_locations_and_question_attempts(tmp_path):
    with patch("src.faq.hybrid.LMClient") as client:
        client.return_value.chat.return_value = '{"bad":[]}'
        result, _ = compile_fixture(tmp_path, gen_questions=True, qmin=1)
    assert not result["success"]
    section = result["report"]["sections"][0]
    assert all(d["code"] == "invalid_model_json" for d in section["diagnostics"])
    assert all(len(d["attempts"]) == 3 for d in section["diagnostics"])
    assert result["report"]["terminology"]["source_grounded"]["policy"] == "source_grounded/1"


def test_hybrid_terms_are_bound_and_visible_without_changing_pio_schema(tmp_path):
    # This fixture pairs both sources; term evidence still remains auditable.
    result, _ = compile_fixture(tmp_path)
    report = result["report"]
    invalid = json.loads(json.dumps(report))
    invalid["terminology"]["source_grounded"]["terms"] = [
        {"text": "Excel", "reason": "short_label_in_arabic_original", "source_language": 1, "source_section_id": "1:p999999"}
    ]
    with pytest.raises(ValueError, match="bound"):
        validate_report(invalid, job_id=report["job_id"], complete=True)


def test_successful_translation_reports_preserved_terms_without_extra_pio_fields(tmp_path):
    source = write_docx(tmp_path / "coded.docx", [(1, "Mortgage Type = OPIC", "Select Mortgage Type = OPIC to continue.")])
    job = uuid.uuid4().hex
    result = compile_hybrid(paths={2: source}, work_dir=tmp_path / "work", job_dir=tmp_path / "jobs" / job,
                            job_id=job, options=pio_options(filename=source.name, created_by="Test", country_code=1, inst_code=1, bank_map_code="TEST"),
                            console=1, subconsole=0, translator_factory=fake_translator)
    assert result["success"]
    row = result["report"]["sections"][0]
    assert row["answers"]["1"]["preserved_terms"] == ["OPIC"]
    assert any("intentionally retained" in warning for warning in row["warnings"])
    intent = json.loads((result["bundle"].with_suffix("") / "intents.jsonl").read_text(encoding="utf-8"))
    assert "OPIC" in intent["title"] and "OPIC" in intent["answers"]["1"]
    assert "preserved_terms" not in intent and "diagnostics" not in intent


def test_user_collection_sources_supply_real_term_evidence_without_a_registry():
    root = Path(__file__).resolve().parents[1]
    files = [(1, "BANK-BPM® User Manual- Collection and Remedial-AR.docx"),
             (2, "BANK-BPM® User Manual-Collection and Remedial - EN.docx")]
    if any(not (root / "word-docs" / name).exists() for _, name in files):
        pytest.skip("User manuals are not repository fixtures")
    documents = [extract_document(root / "word-docs" / name, lang) for lang, name in files]
    terms = {term["text"] for term in build_document_terms(documents)["terms"]}
    assert {"Excel", "Word", "Maker", "Checker", "PTP", "WF Studies Status", "OPIC", "OnBase", "AND", "OR", "DD/MM/YYYY", "MIN", "COUNT"} <= terms
    assert not terms & {"Bank", "Prerequisites", "Export all reports", "إن نظام Banks-BPM®"}
