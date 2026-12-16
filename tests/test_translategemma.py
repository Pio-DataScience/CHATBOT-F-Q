"""Run on the GPU test machine; all HTTP/model interactions here are mocked."""

from unittest.mock import Mock, patch

import pytest
import requests

from src.translategemma import TranslateGemma, TranslateGemmaError
from src.translation import Translator, TranslationError


def response(content="ترجمة عربية", *, model="exact-model", finish="stop"):
    return Mock(json=lambda: {"model": model, "choices": [{"finish_reason": finish, "message": {"content": content}}]})


def test_native_template_and_exact_identifier():
    with patch("src.translategemma.requests.post", return_value=response()) as post:
        assert TranslateGemma("http://localhost:1234/v1", "exact-model").translate("Hello", "en", "ar") == "ترجمة عربية"
    body = post.call_args.kwargs["json"]
    assert body["model"] == "exact-model" and body["temperature"] == 0
    assert body["messages"] == [{"role": "user", "content": [{"type": "text", "source_lang_code": "en", "target_lang_code": "ar", "text": "Hello"}]}]


@pytest.mark.parametrize("reply,code", [(response(finish="length"), "model_truncated"),
                                      (response(model="other"), "model_id_mismatch"),
                                      (response(content=""), "empty_model_output"),
                                      (response(content="<think>reasoning"), "empty_model_output")])
def test_invalid_responses_never_accepted(reply, code):
    with patch("src.translategemma.requests.post", return_value=reply):
        with pytest.raises(TranslateGemmaError) as error:
            TranslateGemma("http://localhost:1234/v1", "exact-model").translate("text", "en", "ar")
    assert error.value.code == code


@pytest.mark.parametrize("error,code", [(requests.Timeout(), "model_timeout"), (requests.ConnectionError(), "model_unreachable"),
                                      (requests.HTTPError(), "model_http_error")])
def test_transport_errors_are_categorized(error, code):
    with patch("src.translategemma.requests.post", side_effect=error):
        with pytest.raises(TranslateGemmaError) as failure:
            TranslateGemma("http://localhost:1234/v1", "exact-model").translate("secret", "en", "ar")
    assert failure.value.code == code and "secret" not in str(failure.value)


def test_gemma_primary_never_loads_argos_when_off_and_caches_only_valid_output():
    with patch("src.translation.check_translation_ready", side_effect=AssertionError("Argos must not load")):
        tr = Translator(2, backend="translategemma", translation_base="http://localhost:1234/v1", translation_model="exact-model")
        with patch.object(tr._translator, "translate", return_value="ترجمة عربية") as model:
            assert tr.text("English text") == "ترجمة عربية"
            assert tr.text("English text") == "ترجمة عربية"
            assert model.call_count == 1
        assert tr.trace_engines == ["translategemma"]
        with patch.object(tr._translator, "translate", return_value="English text"):
            with pytest.raises(TranslationError):
                tr.text("Other English text")
        assert len(tr._cache) == 1


def test_diagnostic_disagreement_does_not_veto_primary():
    tr = Translator(2, backend="translategemma", translation_base="http://localhost:1234/v1", translation_model="exact-model", argos_mode="diagnostic")
    with patch.object(tr._translator, "translate", return_value="ترجمة عربية"), patch.object(tr, "_get_argos", return_value=Mock(translate=lambda text: "English")):
        assert tr.text("English text") == "ترجمة عربية"
    assert tr.trace_recoveries[-1]["code"] == "argos_diagnostic_disagreement"


def test_fallback_only_after_primary_failure_and_is_traced():
    tr = Translator(2, backend="translategemma", translation_base="http://localhost:1234/v1", translation_model="exact-model", argos_mode="fallback")
    with patch.object(tr._translator, "translate", side_effect=TranslateGemmaError("model_unreachable")), patch.object(tr, "_get_argos", return_value=Mock(translate=lambda text: "ترجمة عربية")):
        assert tr.text("English text") == "ترجمة عربية"
    assert tr.trace_engines == ["argos"]
    assert tr.trace_recoveries[-1]["code"] == "translategemma_failed_argos_fallback"


def test_numeric_changes_and_missing_placeholders_are_rejected():
    tr = Translator(2, backend="translategemma", translation_base="http://localhost:1234/v1", translation_model="exact-model", preserve_terms=["NovaFlow"])
    with patch.object(tr._translator, "translate", return_value="افتح الحساب بقيمة ٦"):
        with pytest.raises(TranslationError):
            tr.text("Open NovaFlow account for 5")
    assert not tr._cache


def test_gemma_failure_reports_bounded_residual_tokens():
    tr = Translator(2, backend="translategemma", translation_base="http://localhost:1234/v1", translation_model="exact-model")
    with patch.object(tr._translator, "translate", return_value="افتح NovaProduct"):
        with pytest.raises(TranslationError) as error:
            tr.text("Open the product")
    assert error.value.code == "language_validation"
    assert error.value.diagnostics["residual_tokens"] == ["NovaProduct"]


def test_gemma_numeric_failure_reports_counts_not_values():
    tr = Translator(2, backend="translategemma", translation_base="http://localhost:1234/v1", translation_model="exact-model")
    with patch.object(tr._translator, "translate", return_value="القيمة ٦"):
        with pytest.raises(TranslationError) as error:
            tr.text("Value 5")
    assert error.value.code == "numeric_validation"
    assert error.value.diagnostics == {"source_number_count": 1, "translated_number_count": 1}


def test_contextual_name_check_retains_exact_source_phrase():
    tr = Translator(2, backend="translategemma", translation_base="http://localhost:1234/v1", translation_model="exact-model")
    tr.set_name_checker("http://localhost:1234/v1", "question-model")
    with patch.object(tr._translator, "translate", return_value="افتح NovaProduct"), patch("src.translation.request_json", return_value={"retain": True}) as check:
        assert tr.text("Open NovaProduct") == "افتح NovaProduct"
        assert tr.text("Open NovaProduct") == "افتح NovaProduct"
    assert check.call_count == 1
    assert tr.trace_terms == ["NovaProduct"]
    assert tr._metrics["cache_hits"] == 1


def test_contextual_name_check_cannot_accept_invented_or_mixed_script():
    tr = Translator(2, backend="translategemma", translation_base="http://localhost:1234/v1", translation_model="exact-model")
    tr.set_name_checker("http://localhost:1234/v1", "question-model")
    with patch.object(tr._translator, "translate", return_value="افتح Invented"), patch("src.translation.request_json", return_value={"retain": True}) as check:
        with pytest.raises(TranslationError):
            tr.text("Open NovaProduct")
    check.assert_not_called()


def test_contextual_name_check_rejects_ambiguous_decision():
    tr = Translator(2, backend="translategemma", translation_base="http://localhost:1234/v1", translation_model="exact-model")
    tr.set_name_checker("http://localhost:1234/v1", "question-model")
    with patch.object(tr._translator, "translate", return_value="افتح NovaProduct"), patch("src.translation.request_json", return_value={"retain": "yes"}):
        with pytest.raises(TranslationError):
            tr.text("Open NovaProduct")


def test_truncation_recovery_is_bounded():
    tr = Translator(2, backend="translategemma", translation_base="http://localhost:1234/v1", translation_model="exact-model")
    with patch.object(tr._translator, "translate", side_effect=TranslateGemmaError("model_truncated")) as model:
        with pytest.raises(TranslationError) as error:
            tr.text("English text")
    assert error.value.code == "model_truncated"
    assert [call.kwargs["max_tokens"] for call in model.call_args_list] == [1500, 3000, 6000]


def test_checkpoint_identity_changes_when_backend_changes(tmp_path):
    import uuid
    from hybrid_helpers import fake_translator, write_docx
    from src.faq.hybrid import compile_hybrid
    from src.results.pio import pio_options
    source = write_docx(tmp_path / "manual.docx", [(1, "First topic", "Original answer")])
    job = uuid.uuid4().hex
    base = dict(paths={2: source}, job_id=job, options=pio_options(filename=source.name, created_by="Test", country_code=1, inst_code=1, bank_map_code="TEST"),
                console=1, subconsole=0, checkpoint_dir=tmp_path / "checkpoint", translator_factory=fake_translator)
    first = compile_hybrid(**base, work_dir=tmp_path / "a" / "work", job_dir=tmp_path / "a" / job)
    second = compile_hybrid(**base, work_dir=tmp_path / "b" / "work", job_dir=tmp_path / "b" / job,
                            translation_backend="translategemma", translation_base="http://localhost:1234/v1", translation_model="exact-model")
    assert first["success"] and second["success"]
    assert len(list((tmp_path / "checkpoint").iterdir())) == 2
