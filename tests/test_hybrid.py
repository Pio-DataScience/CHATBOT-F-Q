import copy
import json
import io
import uuid
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from hybrid_helpers import PNG, compile_fixture, fake_translator, write_docx
from src.faq.alignment import automatic_matches, build_units, preview_alignment, validate_alignment
from src.faq.documents import extract_document
from src.faq.hybrid import compile_hybrid
from src.faq.native import native_question_issue
from src.results.metadata import read_bundle_metadata
from src.results.pio import pio_options
from src.results.report import answer_label, read_report, report_path, validate_report
from src.translation import TranslationError


def test_extractor_keeps_level_seven_numbering_toc_boundaries_and_original_file(tmp_path):
    path = write_docx(tmp_path / "source.docx", [(1, "Main topic", "Main answer"), (6, "Assignment", "Parent"), (7, "Query Builder Method", "Query answer"), (7, "Selection Criteria", "Criteria answer")])
    original = path.read_bytes()
    doc = extract_document(path, 2)
    assert len(doc["sections"]) == 4
    assert [s["level"] for s in doc["sections"]] == [1, 6, 7, 7]
    assert doc["sections"][2]["number"] == "1.1.1.1.1.1.1"
    assert "Query answer" not in doc["sections"][1]["fragment_html"]
    assert "Cached table" not in "".join(s["fragment_html"] for s in doc["sections"])
    assert "Cover information" not in doc["sections"][0]["fragment_html"]
    assert path.read_bytes() == original


def test_same_section_numbers_never_pair_different_actions(tmp_path):
    en = extract_document(write_docx(tmp_path / "en.docx", [(1, "Edit Parameter", "Edit operation")]), 2)
    ar = extract_document(write_docx(tmp_path / "ar.docx", [(1, "حذف Delete Parameter", "حذف المعلمة")]), 1)
    assert en["sections"][0]["number"] == ar["sections"][0]["number"]
    assert automatic_matches([en, ar]) == []
    assert len(build_units([en, ar], [])) == 2


@pytest.mark.parametrize("label", ["Credit Parameter", "Delete Edit Parameter", "Edit Parameter Query Builder"])
def test_partial_or_extended_labels_require_review_instead_of_an_automatic_match(tmp_path, label):
    en = extract_document(write_docx(tmp_path / "en.docx", [(1, "Edit Parameter", "Edit operation")]), 2)
    ar = extract_document(write_docx(tmp_path / "ar.docx", [(1, "موضوع " + label, "عملية")]), 1)
    assert automatic_matches([en, ar]) == []


def test_unstructured_documents_are_kept_whole_instead_of_discarded(tmp_path):
    source = write_docx(tmp_path / "unstructured.docx", [])
    doc = extract_document(source, 2)
    assert len(doc["sections"]) == 1
    assert "Cover information" in doc["sections"][0]["fragment_html"]
    assert doc["sections"][0]["id"] == "2:p000000"
    assert "whole document" in doc["extraction"]["warning"]


def test_valid_docx_without_a_styles_part_is_retained(tmp_path):
    source = write_docx(tmp_path / "no-styles.docx", [])
    output = io.BytesIO()
    with zipfile.ZipFile(source) as original, zipfile.ZipFile(output, "w") as archive:
        for info in original.infolist():
            if info.filename != "word/styles.xml":
                archive.writestr(info, original.read(info.filename))
    source.write_bytes(output.getvalue())
    assert "Cover information" in extract_document(source, 2)["sections"][0]["fragment_html"]


def test_repeated_names_use_parent_context_instead_of_global_title_matching(tmp_path):
    en = extract_document(write_docx(tmp_path / "en.docx", [(1, "Account Scenarios", ""), (2, "Define Master Group", "Accounts"), (1, "Deal Scenarios", ""), (2, "Define Master Group", "Deals")]), 2)
    ar = extract_document(write_docx(tmp_path / "ar.docx", [(1, "حساب Account Scenarios", ""), (2, "مجموعة Define Master Group", "حساب"), (1, "صفقة Deal Scenarios", ""), (2, "مجموعة Define Master Group", "صفقة")]), 1)
    matches = automatic_matches([en, ar])
    assert len(matches) == 4
    for m in matches:
        e = next(s for s in en["sections"] if s["id"] == m["english_id"])
        a = next(s for s in ar["sections"] if s["id"] == m["arabic_id"])
        assert e["source_order"] == a["source_order"]


def test_review_is_hash_bound_one_to_one_and_cannot_drop_unmatched_sections(tmp_path):
    en = extract_document(write_docx(tmp_path / "en.docx", [(1, "Main topic", "One"), (2, "Second topic", "Two")]), 2)
    ar = extract_document(write_docx(tmp_path / "ar.docx", [(1, "موضوع", "واحد")]), 1)
    review = {"document_hashes": {"1": ar["sha256"], "2": en["sha256"]}, "matches": [{"english_id": en["sections"][0]["id"], "arabic_id": ar["sections"][0]["id"]}]}
    matches = validate_alignment(review, [en, ar])
    units = build_units([en, ar], matches)
    assert len(units) == 2 and sum(len(u["sources"]) for u in units) == 3
    stale = copy.deepcopy(review)
    stale["document_hashes"]["1"] = "a" * 64
    with pytest.raises(ValueError, match="changed"):
        validate_alignment(stale, [en, ar])
    duplicate = copy.deepcopy(review)
    duplicate["matches"] *= 2
    with pytest.raises(ValueError, match="repeated"):
        validate_alignment(duplicate, [en, ar])


def test_matched_native_answers_skip_translation_entirely_and_share_identical_images(tmp_path):
    factory = Mock(side_effect=AssertionError("No translation must run for matched originals"))
    result, _ = compile_fixture(tmp_path, translator_factory=factory, image=PNG)
    assert result["success"]
    factory.assert_not_called()
    intents = [json.loads(line) for line in (result["bundle"].with_suffix("") / "intents.jsonl").read_text(encoding="utf-8").splitlines()]
    assert "Original English answer" in intents[0]["answers"]["2"]
    assert "الإجابة العربية الأصلية" in intents[0]["answers"]["1"]
    manifest = json.loads((result["bundle"].with_suffix("") / "manifest.json").read_text())
    assert manifest["counts"]["assets"] == 1
    metadata = read_bundle_metadata(result["bundle"])
    assert metadata["source_languages"] == [1, 2] and metadata["source_language"] is None
    assert metadata["translation_requested"] is False
    assert read_report(result["bundle"], metadata)


def test_unmatched_sections_in_both_directions_are_translated_and_flagged(tmp_path):
    result, _ = compile_fixture(tmp_path, extra=True)
    report = result["report"]
    assert result["success"] and report["summary"]["source_sections"] == 4
    assert report["summary"]["matched_intents"] == 1
    assert report["summary"]["unmatched_intents"] == 2
    assert len(report["sections"]) == 3
    assert sum(len(r["sources"]) for r in report["sections"]) == 4
    generated = [a for row in report["sections"] for a in row["answers"].values() if a["origin"] == "translated"]
    assert {a["from_language"] for a in generated} == {1, 2}
    assert all(a["missing_source"] == "no_confirmed_counterpart" for a in generated)
    assert all(a["engines"] for a in generated)


def test_each_original_retains_its_own_distinct_images(tmp_path):
    result, _ = compile_fixture(tmp_path, image=PNG, arabic_image=PNG + b"arabic-original")
    assert result["success"]
    exported = result["bundle"].with_suffix("")
    manifest = json.loads((exported / "manifest.json").read_text())
    assert manifest["counts"]["assets"] == 2
    intent = json.loads((exported / "intents.jsonl").read_text(encoding="utf-8").strip())
    from bs4 import BeautifulSoup
    refs = {lang: BeautifulSoup(answer, "html.parser").find("img")["src"] for lang, answer in intent["answers"].items()}
    assert refs["1"] != refs["2"]
    assert (exported / "assets" / (refs["1"].split(":")[1] + ".png")).read_bytes() == PNG + b"arabic-original"
    assert (exported / "assets" / (refs["2"].split(":")[1] + ".png")).read_bytes() == PNG


def test_source_answer_extraction_failure_never_turns_a_matched_original_into_a_translation(tmp_path):
    from src.results.exporter import _extract_answer_html
    def extract(fragment, *args):
        if "الإجابة العربية الأصلية" in fragment:
            raise ValueError("Invalid source image")
        return _extract_answer_html(fragment, *args)
    factory = Mock(side_effect=fake_translator)
    with patch("src.faq.hybrid._extract_answer_html", side_effect=extract):
        result, _ = compile_fixture(tmp_path, extra=True, translator_factory=factory)
    assert not result["success"]
    report = result["report"]
    assert report["summary"]["source_sections"] == 4
    assert report["summary"]["failed_intents"] == 1
    assert "source answer extraction failed" in report["sections"][0]["errors"][0]
    assert report["sections"][0]["answers"]["1"]["origin"] == "document"
    assert factory.call_count == 2  # only the two genuinely unpaired sections
    assert not list((tmp_path / "jobs").glob("*.zip"))


def test_native_question_generation_uses_each_original_and_blocks_failed_requested_questions(tmp_path):
    with patch("src.faq.hybrid.LMClient") as client:
        client.return_value.chat.return_value = '{"alternatives":["How do I use this?"]}'
        result, _ = compile_fixture(tmp_path, gen_questions=True, qmin=1)
    assert not result["success"]
    assert client.return_value.chat.call_count == 4  # three Arabic recovery attempts, one successful English request
    prompts = [json.dumps(call.args[0], ensure_ascii=False) for call in client.return_value.chat.call_args_list]
    assert any("الإجابة العربية الأصلية" in p and "Original English answer" not in p for p in prompts)
    assert any("Original English answer" in p and "الإجابة العربية الأصلية" not in p for p in prompts)
    assert "requested question generation failed" in result["report"]["sections"][0]["errors"][0]
    assert not list((tmp_path / "jobs").glob("*.zip"))


def test_matched_native_questions_are_generated_independently_without_translation(tmp_path):
    def chat(messages, **kwargs):
        arabic = "الإجابة العربية الأصلية" in json.dumps(messages, ensure_ascii=False)
        return json.dumps({"alternatives": ["كيف يمكنني فتح الحساب؟" if arabic else "How do I open the account?"]}, ensure_ascii=False)
    factory = Mock(side_effect=AssertionError("Matched native questions need no translation"))
    with patch("src.faq.hybrid.LMClient") as client:
        client.return_value.chat.side_effect = chat
        result, _ = compile_fixture(tmp_path, gen_questions=True, qmin=1, translator_factory=factory)
    assert result["success"]
    factory.assert_not_called()
    intent = json.loads((result["bundle"].with_suffix("") / "intents.jsonl").read_text(encoding="utf-8").strip())
    assert {"lang": 1, "text": "كيف يمكنني فتح الحساب؟"} in intent["phrases"]
    assert {"lang": 2, "text": "How do I open the account?"} in intent["phrases"]


def test_failed_metadata_write_removes_new_zip_and_sidecars(tmp_path):
    with patch("src.faq.hybrid.write_hybrid_metadata", side_effect=ValueError("Invalid metadata")):
        with pytest.raises(ValueError, match="Invalid metadata"):
            compile_fixture(tmp_path)
    assert list((tmp_path / "jobs").iterdir()) == []
    checkpoint = json.loads((tmp_path / "work" / "processing_report.json").read_text(encoding="utf-8"))
    assert checkpoint["status"] == "failed" and checkpoint["bundle_sha256"] is None


def test_one_document_is_valid_and_indicator_does_not_claim_missing_section_in_absent_file(tmp_path):
    result, _ = compile_fixture(tmp_path, paired=False)
    target = result["report"]["sections"][0]["answers"]["1"]
    assert result["success"] and target["missing_source"] == "document_not_supplied"
    assert "document not supplied" in answer_label(target, 1)


def test_failed_translations_keep_every_section_visible_without_a_partial_zip(tmp_path):
    def factory(lang):
        raise TranslationError("Model unavailable for testing")
    result, _ = compile_fixture(tmp_path, extra=True, translator_factory=factory)
    assert not result["success"]
    report = result["report"]
    assert report["summary"]["failed_intents"] == 2
    assert report["summary"]["all_source_sections_accounted_for"] is True
    assert sum(len(r["sources"]) for r in report["sections"]) == 4
    assert len(list((tmp_path / "jobs").glob("*.zip"))) == 0
    assert (tmp_path / "work" / "processing_report.json").exists()
    assert all("retry required" in answer_label(a, lang) for r in report["sections"] for lang, a in r["answers"].items() if a["origin"] == "translation_failed")


def test_same_background_job_reuses_validated_sections_and_reprocesses_only_failed_ones(tmp_path):
    source = write_docx(tmp_path / "manual.docx", [(1, "First topic", "First answer"), (1, "Second topic", "Second answer")])
    job_id = uuid.uuid4().hex
    options = pio_options(filename=source.name, created_by="Test", country_code=1, inst_code=1, bank_map_code="TEST")
    settings = dict(paths={2: source}, job_id=job_id, options=options, console=1, subconsole=0,
                    gen_questions=True, qmin=1, checkpoint_dir=tmp_path / "accepted", portal_preview=True)

    def run(attempt, fail):
        translator = fake_translator(2)
        initial = translator._translator.translate
        def translate(text):
            if fail and "Second" in text:
                return text
            return initial(text)
        translator._translator.translate = Mock(side_effect=translate)
        with patch("src.faq.hybrid.LMClient") as model:
            model.return_value.chat.return_value = '{"alternatives":["How do I use this feature?"]}'
            result = compile_hybrid(**settings, work_dir=tmp_path / attempt / "work", job_dir=tmp_path / attempt / job_id,
                                    translator_factory=lambda lang: translator)
        return result, model.return_value.chat.call_count, translator._translator.translate.call_args_list

    first, question_calls, _ = run("first", True)
    assert not first["success"] and first["report"]["summary"]["failed_intents"] == 1 and question_calls == 2
    continued, question_calls, text_calls = run("second", False)
    assert continued["success"] and question_calls == 0
    assert text_calls and all("First" not in call.args[0] for call in text_calls)
    assert [r["intent_key"] for r in first["report"]["sections"]] == [r["intent_key"] for r in continued["report"]["sections"]]


def test_report_checks_cannot_claim_complete_after_dropping_source_sections(tmp_path):
    result, _ = compile_fixture(tmp_path, extra=True)
    report = copy.deepcopy(result["report"])
    report["sections"].pop()
    with pytest.raises(ValueError, match="every source section"):
        validate_report(report, job_id=report["job_id"], complete=True)


def test_report_rejects_invented_missing_source_reason_and_summary(tmp_path):
    result, _ = compile_fixture(tmp_path, paired=False)
    report = copy.deepcopy(result["report"])
    report["sections"][0]["answers"]["1"]["missing_source"] = "no_confirmed_counterpart"
    with pytest.raises(ValueError, match="reason"):
        validate_report(report, job_id=report["job_id"], complete=True)
    report = copy.deepcopy(result["report"])
    report["summary"]["matched_intents"] = 1
    with pytest.raises(ValueError, match="summary"):
        validate_report(report, job_id=report["job_id"], complete=True)


def test_native_question_prose_can_retain_identifiers_only_from_its_own_source():
    assert native_question_issue("كيف أستخدم NovaFlow؟", 1, "استخدم NovaFlow") is None
    assert native_question_issue("How to use NovaFlow?", 1, "استخدم NovaFlow")
    assert native_question_issue("كيف أستخدم InventedProduct؟", 1, "استخدم NovaFlow")


def test_qwen_fallback_can_run_without_argos_only_when_explicitly_enabled():
    from src.translation import Translator
    fallback = Mock()
    fallback.translate.return_value = "نص مترجم"
    with patch("src.translation.check_translation_ready", side_effect=TranslationError("Argos unavailable")):
        tr = Translator(2, fallback=fallback, allow_model_unavailable=True)
        assert tr.text("English prose") == "نص مترجم"
        with pytest.raises(TranslationError):
            Translator(2, fallback=fallback)


def test_lgm_sources_have_no_heading_loss_and_no_number_only_action_pairings():
    root = Path(__file__).resolve().parents[1]
    en_path = root / "word-docs" / "Interface User Manual-Bank-BI-Group Management (LGM).docx"
    ar_path = root / "word-docs" / "Interface User Manual-Bank-BI-Group Management (LGM)-AR.docx"
    if not en_path.exists() or not ar_path.exists():
        pytest.skip("User-provided LGM manuals are not part of the repository")
    docs = [extract_document(en_path, 2), extract_document(ar_path, 1)]
    assert [len(d["sections"]) for d in docs] == [41, 47]
    assert all(7 in d["extraction"]["heading_levels"] for d in docs)
    matches = automatic_matches(docs)
    units = build_units(docs, matches)
    assert sum(len(u["sources"]) for u in units) == 88
    for unit in units:
        if len(unit["sources"]) == 2 and unit["sources"]["2"]["heading"] == "Create New Scenario (Dictionary)":
            assert unit["sources"]["1"]["number"] == "1.2.3"
