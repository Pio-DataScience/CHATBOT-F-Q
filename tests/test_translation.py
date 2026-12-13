import hashlib
import importlib.util
import json
import warnings
import zipfile
from unittest.mock import patch

import pytest
from bs4 import BeautifulSoup

from setup_argos import install_model
from src.translation import (
    MAX_CHUNK_CHARS, Translator, TranslationError, _chunks,
    LocalModelFallback, add_translations, check_translation_ready, translation_status,
)


class Engine:
    def __init__(self, target=1):
        self.calls = []
        self.target = target

    def translate(self, value):
        self.calls.append(value)
        return "ترجمة" if self.target == 1 else "Translation"


def translator(lang=2, engine=None):
    result = Translator.__new__(Translator)
    result.source_lang = lang
    result.target_lang = 3 - lang
    result._translator = engine or Engine(3 - lang)
    result._cache = {}
    return result


def test_html_translation_preserves_structure_images_links_and_protected_text():
    original = (
        '<div class="faq-a" dir="auto" lang="en"><p>Open <strong>Settings</strong>.</p>'
        '<table><tr><td>Account</td><td>123</td></tr></table>'
        '<a href="https://example.test/a?x=1&amp;y=2">Documentation</a>'
        '<img src="cb-asset-sha:' + "a" * 64 + '" alt="Screenshot">'
        '<code>SELECT * FROM X</code><pre>Code block</pre><span translate="no">BANKBI</span>'
        '<span class="notranslate">BPM</span><!-- comment -->'
        '<style>.x { color: red; }</style></div>'
    )
    tr = translator()
    result = BeautifulSoup(tr.html(original), "html.parser")
    before = BeautifulSoup(original, "html.parser")
    assert [t.name for t in result.find_all()] == [t.name for t in before.find_all()]
    assert result.img["src"] == before.img["src"]
    assert result.img["alt"] == "ترجمة"
    assert result.a["href"] == before.a["href"]
    assert result.code.text == before.code.text
    assert result.pre.text == before.pre.text
    assert result.style.string == before.style.string
    assert result.select_one('[translate="no"]').text == "BANKBI"
    assert result.select_one(".notranslate").text == "BPM"
    assert result.div["dir"] == "rtl" and result.div["lang"] == "ar"
    assert result.strong.text == "ترجمة"
    assert "comment" not in tr._translator.calls
    assert "123" not in tr._translator.calls


def test_reverse_translation_sets_ltr_and_retains_whitespace_and_cache():
    tr = translator(1)
    assert tr.text("  مرحبا\n") == "  Translation\n"
    assert tr.text("مرحبا") == "Translation"
    assert tr._translator.calls == ["مرحبا"]
    assert tr.text("https://example.test/path") == "https://example.test/path"
    result = BeautifulSoup(tr.html('<div class="faq-a" dir="rtl">مرحبا</div>'), "html.parser")
    assert result.div["dir"] == "ltr" and result.div["lang"] == "en"


def test_long_text_chunks_are_bounded_and_lossless():
    original = ("An example sentence. " * 100) + "\n" + ("word " * 300)
    chunks = _chunks(original)
    assert "".join(chunks) == original
    assert all(0 < len(chunk) <= MAX_CHUNK_CHARS for chunk in chunks)
    tr = translator()
    assert tr.text(original).strip()
    assert set(tr._translator.calls) == {chunk.strip() for chunk in chunks}
    assert all(len(value) <= MAX_CHUNK_CHARS for value in tr._translator.calls)
    with pytest.raises(TranslationError):
        tr.text("x" * (MAX_CHUNK_CHARS + 1))


@pytest.mark.parametrize("result", [None, "", "   "])
def test_empty_translation_fails_instead_of_falling_back(result):
    with patch.object(Engine, "translate", return_value=result):
        with pytest.raises(TranslationError):
            translator().text("Non-empty source")


def test_engine_failure_does_not_leak_source_in_error():
    with patch.object(Engine, "translate", side_effect=RuntimeError("secret source")):
        with pytest.raises(TranslationError) as exc:
            translator().text("secret source")
    assert "secret source" not in str(exc.value)


@pytest.mark.parametrize("result", [
    "How to view all requests and tasks centrally?",
    "عرض all requests", "...", "123", "SMS",
])
def test_untranslated_partial_and_nonprose_results_are_rejected_before_cache(result):
    tr = translator()
    with patch.object(tr._translator, "translate", return_value=result):
        with pytest.raises(TranslationError, match="validation failed"):
            tr.text("How to view all requests and tasks centrally?")
    assert tr._cache == {}


def test_argos_recovery_leaves_opaque_terms_out_of_clause_model_inputs():
    from src.terminology import PLACEHOLDER_RE
    tr = translator()
    tr._argos_recovery = True
    tr.reset_trace()
    tr.set_document_terms(["OnBase"])
    def engine(text):
        if PLACEHOLDER_RE.search(text):
            return "فقدان الاسم"
        return {"Upload to": "ارفع إلى", "and keep 5 copies.": "واحتفظ بـ ٥ نسخ."}[text]
    with patch.object(tr._translator, "translate", side_effect=engine):
        assert tr.text("Upload to OnBase and keep 5 copies.") == "ارفع إلى OnBase واحتفظ بـ ٥ نسخ."
    assert tr.trace_engines == ["argos"]
    assert tr.trace_terms == ["OnBase"]
    assert tr.trace_recoveries[0]["code"] == "argos_clause_recovery"


def test_auto_terms_do_not_protect_partial_title_case_labels_even_across_inline_tags():
    tr = translator()
    tr.set_document_terms(["Legal", "Flag"])
    assert tr.text("Broken Flag") == "ترجمة"
    result = tr.html('<div class="faq-a"><b>Legal</b> Fees</div>')
    assert 'Legal' not in result and '<b>' in result
    assert tr.text("Flag") == "Flag"


def test_acronym_plural_is_allowed_but_ordinary_english_and_numeric_changes_are_not():
    tr = translator()
    tr._argos_recovery = True
    tr.reset_trace()
    with patch.object(tr._translator, "translate", return_value="صدّر ٥ ملفات PDFs"):
        assert tr.text("Export 5 PDF files") == "صدّر ٥ ملفات PDFs"
    with patch.object(tr._translator, "translate", return_value="صدّر ٦ ملفات PDFs"):
        with pytest.raises(TranslationError) as error:
            tr.text("Save 5 PDF files")
    assert error.value.code == "numeric_validation"
    with patch.object(tr._translator, "translate", return_value="صدّر PDFwhatever"):
        with pytest.raises(TranslationError) as error:
            tr.text("Export documents")
    assert error.value.code == "language_validation"


def test_glossary_and_approved_identifiers_do_not_need_a_fallback():
    tr = translator()
    assert tr.text("Add Flag") == "إضافة علامة"
    assert tr.text("General Features") == "الميزات العامة"
    assert tr.text("SMS / CIF 123") == "SMS / CIF 123"
    assert tr.text("مرحبا SMS") == "مرحبا SMS"
    assert tr._translator.calls == []
    # Capitalization is not an exemption for arbitrary labels.
    with patch.object(tr._translator, "translate", return_value="UNTRANSLATED"):
        with pytest.raises(TranslationError):
            tr.text("UNTRANSLATED")


def test_fallback_is_revalidated_and_only_valid_output_is_cached():
    from unittest.mock import Mock

    tr = translator()
    tr._fallback = Mock()
    tr._fallback.translate.return_value = "عرض جميع الطلبات والمهام مركزيا؟"
    source = "How to view all requests and tasks centrally?"
    with patch.object(tr._translator, "translate", return_value=source):
        first = tr.text(source)
        assert tr.text(source) == first
    assert tr._fallback.translate.call_count == 1
    assert tr._cache[source] == first
    tr._cache.clear()
    tr._fallback.translate.return_value = "عرض all requests"
    with patch.object(tr._translator, "translate", return_value=source):
        with pytest.raises(TranslationError, match="Fallback returned invalid"):
            tr.text(source)
    assert not tr._cache


def test_reverse_translation_rejects_residual_arabic():
    tr = translator(1)
    with patch.object(tr._translator, "translate", return_value="View الطلبات"):
        with pytest.raises(TranslationError):
            tr.text("عرض الطلبات")


def test_human_readable_attributes_translate_but_protected_attributes_do_not():
    tr = translator()
    original = '<div class="faq-a"><img src="cb-asset-sha:abc" alt="Screenshot" title="Diagram" aria-label="Preview"><span translate="no" title="Keep this">Keep this</span></div>'
    result = BeautifulSoup(tr.html(original), "html.parser")
    assert result.img["src"] == "cb-asset-sha:abc"
    assert all(result.img[key] == "ترجمة" for key in ("alt", "title", "aria-label"))
    assert result.span["title"] == "Keep this" and result.span.text == "Keep this"


def test_local_model_fallback_accepts_short_labels_and_retries_invalid_output():
    from unittest.mock import Mock
    from src.translation import translation_rules

    def response(text, finish="stop"):
        return Mock(json=lambda: {"choices": [{"finish_reason": finish, "message": {"content": text}}]})

    fallback = LocalModelFallback("http://localhost:1234/v1", "test-model")
    with patch("src.llm.structured.requests.post", side_effect=[
        response('{"translation":"Edit"}'), response('{"translation":"تعديل"}'),
    ]) as post:
        assert fallback.translate("Edit", 2, 1, translation_rules()) == "تعديل"
    assert post.call_count == 2
    assert post.call_args.args[0] == "http://localhost:1234/v1/chat/completions"
    assert post.call_args.kwargs["json"]["model"] == "test-model"
    with patch("src.llm.structured.requests.post", return_value=response('{"translation":"تعديل"}', "length")):
        with pytest.raises(TranslationError, match="fallback failed"):
            fallback.translate("Edit", 2, 1, translation_rules())


def test_custom_glossary_is_validated(monkeypatch, tmp_path):
    from src.translation import translation_rules

    path = tmp_path / "glossary.json"
    path.write_text('{"preserve": [], "en-ar": {"Example": "مثال"}, "ar-en": {}}', encoding="utf-8")
    monkeypatch.setenv("TRANSLATION_GLOSSARY_PATH", str(path))
    assert translator().text("Example") == "مثال"
    monkeypatch.setenv("TRANSLATION_GLOSSARY_PATH", str(tmp_path / "missing.json"))
    with pytest.raises(TranslationError, match="glossary"):
        translation_rules()


@pytest.mark.parametrize("lang", [1, 2])
def test_bilingual_intents_retain_keys_originals_status_and_asset_references(lang):
    heading = "Original heading" if lang == 2 else "العنوان الأصلي"
    phrase = "Question?" if lang == 2 else "سؤال؟"
    answer = "Answer" if lang == 2 else "إجابة"
    intent = {"key": "a" * 32, "title": heading, "title_en": None,
              "status": "DRAFT", "phrases": [{"lang": lang, "text": phrase}],
              "answers": {str(lang): '<div class="faq-a">' + answer + '<img src="cb-asset-sha:' + "b" * 64 + '"></div>'}}
    original_answer = intent["answers"][str(lang)]
    add_translations([intent], translator(lang))
    assert intent["key"] == "a" * 32 and intent["status"] == "DRAFT"
    assert intent["answers"][str(lang)] == original_answer
    assert set(intent["answers"]) == {"1", "2"}
    assert intent["phrases"][0] == {"lang": lang, "text": phrase}
    assert intent["phrases"][1]["lang"] == 3 - lang
    assert "cb-asset-sha:" + "b" * 64 in intent["answers"][str(3 - lang)]
    assert intent["title_en"] == ("Original heading" if lang == 2 else "Translation")


def test_translation_does_not_truncate_overlong_fields():
    tr = translator()
    with patch.object(tr, "text", return_value="x" * 501):
        with pytest.raises(TranslationError, match="no text was truncated"):
            add_translations([{"title": "Title"}], tr)


def test_readiness_is_optional_and_offline(tmp_path, monkeypatch):
    monkeypatch.setenv("ARGOS_PACKAGES_DIR", str(tmp_path))
    with patch.object(importlib.util, "find_spec", return_value=None):
        status = translation_status()
    assert not status["directions"]["en-ar"]["ready"]
    assert "not installed" in status["directions"]["en-ar"]["error"]
    with patch.object(importlib.util, "find_spec", return_value=object()):
        with pytest.raises(TranslationError, match="incomplete"):
            check_translation_ready(2)
        model = tmp_path / "en_ar"
        (model / "model").mkdir(parents=True)
        (model / "metadata.json").write_text(json.dumps({"from_code": "en", "to_code": "ar", "package_version": "1.0"}))
        (model / "model/model.bin").write_bytes(b"model")
        (model / "sentencepiece.model").write_bytes(b"tokens")
        with patch("src.translation._load_model", return_value=Engine()):
            assert Translator(2).target_lang == 1
        assert check_translation_ready(2) == model
        with pytest.raises(TranslationError):
            check_translation_ready(True)


def model_archive(tmp_path, extra=None):
    archive = tmp_path / "model.argosmodel"
    metadata = {"from_code": "en", "to_code": "ar", "package_version": "1.0"}
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr("en_ar/metadata.json", json.dumps(metadata))
        output.writestr("en_ar/model/model.bin", b"model")
        output.writestr("en_ar/sentencepiece.model", b"tokens")
        if extra:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", UserWarning)
                output.writestr(extra, b"unsafe")
    entry = metadata | {"filename": archive.name, "sha256": hashlib.sha256(archive.read_bytes()).hexdigest()}
    destination = tmp_path / "models"
    destination.mkdir()
    return archive, entry, destination


def test_model_setup_checks_hash_and_preserves_existing_installations(tmp_path):
    archive, entry, destination = model_archive(tmp_path)
    with pytest.raises(ValueError, match="Checksum"):
        install_model(archive, entry | {"sha256": "0" * 64}, destination)
    assert not (destination / "en_ar").exists()
    install_model(archive, entry, destination)
    install_model(archive, entry, destination)  # idempotent verified install
    (destination / "en_ar/.archive-sha256").unlink()
    with pytest.raises(ValueError, match="will not overwrite"):
        install_model(archive, entry, destination)


@pytest.mark.parametrize("extra", ["../outside", "en_ar/../../outside", "other/file", "en_ar/metadata.json"])
def test_model_setup_rejects_unsafe_archive_layout(tmp_path, extra):
    archive, entry, destination = model_archive(tmp_path, extra)
    with pytest.raises(ValueError):
        install_model(archive, entry, destination)
    assert not (destination / "en_ar").exists()
