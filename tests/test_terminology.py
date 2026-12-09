import zipfile
from unittest.mock import Mock, patch

import pytest
from bs4 import BeautifulSoup

from src.terminology import (
    PLACEHOLDER_RE, document_text, html_name_spans, html_text, mask_terms,
    placeholder_issue, restore_terms, suggest_terms, validate_terms, validate_terms_in_text,
)
from src.translation import Translator, TranslationError, language_issue_for_terms
from terms_helpers import docx_bytes


def translator(terms=(), lang=2):
    tr = Translator.__new__(Translator)
    tr.source_lang, tr.target_lang = lang, 3 - lang
    tr._cache = {}
    tr._preserve_terms = list(terms)
    tr._translator = Mock()
    tr._translator.translate.side_effect = lambda text: "نص مترجم " + " ".join(PLACEHOLDER_RE.findall(text))
    return tr


def test_offline_suggestions_find_unregistered_names_but_do_not_approve_labels():
    text = 'Use the NovaBank Collections® application. Add Flag. Save. Edit. NewFlow is an identifier. NewFlow connects services.'
    with patch("src.terminology.request_json") as model:
        result = suggest_terms(text)
    model.assert_not_called()
    candidates = {item["text"] for item in result["candidates"]}
    assert "NovaBank Collections®" in candidates
    assert "NewFlow" in candidates
    assert not candidates & {"Add Flag", "Save", "Edit"}
    assert "approved_terms" not in result
    assert all(item["context"] and item["occurrences"] >= 1 for item in result["candidates"])


def test_ai_suggestions_are_opt_in_and_must_be_evidenced_by_source_text():
    text = "The product is called ‘not a matching quote’. The document mentions نظام سداد برو and NovaFlow."
    with patch("src.terminology.request_json", return_value={"terms": ["نظام سداد برو", "NovaFlow", "InventedName"]}) as model:
        result = suggest_terms(text, use_ai=True, base_url="http://localhost:1234/v1", model="qwen/qwen3-8b")
    names = [item["text"] for item in result["candidates"]]
    assert "نظام سداد برو" in names and "NovaFlow" in names
    assert "InventedName" not in names
    assert "/no_think" in model.call_args.args[2][0]["content"]
    assert "approved_terms" not in result


def test_failed_ai_analysis_still_returns_offline_candidates():
    from src.llm.structured import ModelResponseError

    with patch("src.terminology.request_json", side_effect=ModelResponseError("model endpoint could not be reached")):
        result = suggest_terms("Use NovaFlow®.", use_ai=True)
    assert result["candidates"] and result["warnings"]


@pytest.mark.parametrize("terms", ["Brand", [""], ["<script>"], ["A sentence?"], ["line\nbreak"], ["x" * 121], ["name"] * 101, [123], ["اسم" * 39 + str(i) for i in range(4)]])
def test_approval_input_is_bounded_and_not_markup_or_sentences(terms):
    with pytest.raises(ValueError):
        validate_terms(terms)


def test_approval_is_normalized_and_requires_an_exact_source_occurrence():
    assert validate_terms(["  NovaFlow  Pro ", "NovaFlow Pro"]) == ["NovaFlow Pro"]
    validate_terms_in_text(["NovaFlow Pro"], "Use NovaFlow\nPro.")
    with pytest.raises(ValueError, match="not found"):
        validate_terms_in_text(["Nova"], "NovaFlow is available")


def test_docx_analysis_reads_bounded_text_without_images(tmp_path):
    source = tmp_path / "source.docx"
    source.write_bytes(docx_bytes("NovaFlow®", "Add Flag"))
    assert document_text(source) == "NovaFlow®\nAdd Flag"
    with patch("src.terminology.MAX_XML_BYTES", 1):
        with pytest.raises(ValueError, match="analysis limit"):
            document_text(source)
    source.write_bytes(b"invalid")
    with pytest.raises(ValueError, match="Cannot analyze"):
        document_text(source)


def test_source_validation_includes_readable_attributes_without_breaking_inline_names(tmp_path):
    source = tmp_path / "source.docx"
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("word/document.xml", '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"><w:body><w:p><w:r><w:t>Instructions</w:t></w:r><wp:docPr descr="FutureDesk Collections®"/></w:p></w:body></w:document>')
    validate_terms_in_text(["FutureDesk Collections®"], document_text(source))
    converted = '<p>FutureDesk <strong title="Diagram">Collections®</strong></p><img alt="OtherProduct" src="asset.png">'
    validate_terms_in_text(["FutureDesk Collections®", "OtherProduct"], html_text(converted))


def test_placeholder_protection_is_exact_case_sensitive_and_longest_first():
    original = "NovaFlow Pro and NovaFlow Pro. NovaFlow Proton is not the same name."
    masked, mapping = mask_terms(original, ["NovaFlow Pro"])
    assert len(mapping) == 2
    assert "NovaFlow Proton" in masked
    assert "NovaFlow Pro and" not in masked
    assert restore_terms(masked, mapping) == original
    assert placeholder_issue(masked, mapping) is None
    for corrupted in [masked + next(iter(mapping)), masked.replace(next(iter(mapping)), "lost"), masked + "__TERM_1234567890abcdef_9__"]:
        assert placeholder_issue(corrupted, mapping)


def test_names_are_protected_per_occurrence_and_cache_does_not_leak_exemptions():
    tr = translator(["New Collections®"])
    result = tr.text("Open New Collections®")
    assert "New Collections®" in result and "Open" not in result
    assert "New Collections®" not in tr._translator.translate.call_args.args[0]
    assert tr.text("Open New Collections®") == result
    assert tr._translator.translate.call_count == 1
    with patch.object(tr._translator, "translate", return_value="Collections"):
        with pytest.raises(TranslationError):
            tr.text("Collections")
    unapproved = translator()
    with patch.object(unapproved._translator, "translate", side_effect=lambda value: value):
        with pytest.raises(TranslationError):
            unapproved.text("New Collections®")


@pytest.mark.parametrize("failure", ["missing", "duplicated", "invented", "malformed"])
def test_corrupt_name_placeholders_are_not_published_or_cached(failure):
    tr = translator(["NovaFlow Pro"])

    def engine(value):
        token = PLACEHOLDER_RE.findall(value)[0]
        return {
            "missing": "افتح المنتج", "duplicated": f"افتح {token} {token}",
            "invented": f"افتح {token} __TERM_1234567890abcdef_99__",
            "malformed": "افتح " + token.lower(),
        }[failure]

    tr._translator.translate.side_effect = engine
    with pytest.raises(TranslationError, match="placeholder"):
        tr.text("Open NovaFlow Pro")
    assert tr._cache == {}


def test_fallback_gets_masked_names_and_cannot_declare_new_exemptions():
    tr = translator(["NovaFlow Pro"])
    tr._translator.translate.side_effect = lambda value: value
    tr._fallback = Mock()
    tr._fallback.translate.side_effect = lambda value, *_args: "افتح " + " ".join(PLACEHOLDER_RE.findall(value))
    assert tr.text("Open NovaFlow Pro") == "افتح NovaFlow Pro"
    assert "NovaFlow Pro" not in tr._fallback.translate.call_args.args[0]
    tr._fallback.translate.side_effect = lambda value, *_args: "افتح UnapprovedName " + " ".join(PLACEHOLDER_RE.findall(value))
    with pytest.raises(TranslationError, match="invalid target-language"):
        tr.text("View NovaFlow Pro")


def test_full_name_spanning_inline_formatting_is_preserved_without_exempting_other_words():
    tr = translator(["NovaBank Collection®"])
    source = '<div class="faq-a"><p>Open NovaBank <strong>Collection®</strong> now.</p><p>Collection</p><img src="cb-asset-sha:abc" alt="NovaBank Collection®"></div>'
    result = BeautifulSoup(tr.html(source), "html.parser")
    assert result.strong.text == "Collection®"
    assert "NovaBank" in result.p.text
    assert result.find_all("p")[1].text.strip() == "نص مترجم"
    assert result.img["alt"] == "NovaBank Collection®"
    assert result.img["src"] == "cb-asset-sha:abc"
    assert not PLACEHOLDER_RE.search(str(result))


def test_names_do_not_match_across_blocks_breaks_or_protected_content():
    for source in ["<p>NovaBank</p><p> Collection®</p>", "<p>NovaBank<br> Collection®</p>", "<p>NovaBank<code>Secret</code> Collection®</p>"]:
        assert html_name_spans(BeautifulSoup(source, "html.parser"), ["NovaBank Collection®"]) == {}


def test_arabic_names_can_be_preserved_when_translating_to_english():
    tr = translator(["سداد برو"], lang=1)
    tr._translator.translate.side_effect = lambda text: "Open " + " ".join(PLACEHOLDER_RE.findall(text))
    assert tr.text("افتح سداد برو") == "Open سداد برو"
    assert language_issue_for_terms("كيف أفتح NovaFlow Pro؟", 1, ["NovaFlow Pro"]) is None
    assert language_issue_for_terms("كيف Open NovaFlow Pro؟", 1, ["NovaFlow Pro"])
