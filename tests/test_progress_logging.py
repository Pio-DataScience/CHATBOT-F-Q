import logging
from unittest.mock import Mock, patch

import pytest
import requests

from hybrid_helpers import compile_fixture
from src.faq.questions import generate_questions_for_items
from src.llm.client import LMClient, LLMEmptyResponseError
from src.llm.structured import ModelResponseError, request_json
from src.translation import LocalModelFallback, TranslationError, translation_rules


ITEMS = [{"slug": f"section_{i}", "heading": "Example topic", "level": 1,
          "fragment_html": '<div class="faq-a"><p>Use this feature.</p></div>'} for i in (1, 2)]
GOOD = '{"alternatives":["How do I use this feature?"]}'


@pytest.mark.parametrize("native, calls", [(False, 2), (True, 4)])
def test_single_and_native_batches_show_planned_progress_and_final_rates(caplog, native, calls):
    caplog.set_level(logging.INFO)
    client = Mock()
    client.chat.side_effect = [GOOD] + ['invalid model output'] * (calls - 1)
    rows = generate_questions_for_items(ITEMS, client, qmin=1, source_lang=2, native_source=native)
    assert len(rows[0]["alternatives"]) == 1 and not rows[1]["alternatives"]
    assert "Total items planned: 2 | Initial model calls planned: 2" in caplog.text
    assert "Processing item 1/2: section_1" in caplog.text
    assert "Item 1/2 completed | Success: 1 | Failed: 0 | Rate: 100.0%" in caplog.text
    assert "Item 2/2 completed | Success: 1 | Failed: 1 | Rate: 50.0%" in caplog.text
    assert "Total items processed: 2 | Planned: 2 | Remaining: 0" in caplog.text
    assert "Successful: 1 (50.0%) | Failed: 1 (50.0%)" in caplog.text
    assert f"Question model calls: {calls}" in caplog.text
    assert "QUESTION GENERATION COMPLETED" in caplog.text
    if native:
        assert "attempt 3/3 failed: invalid_model_json" in caplog.text


def test_recovered_attempts_do_not_count_as_failed_sections(caplog):
    caplog.set_level(logging.INFO)
    client = Mock()
    client.chat.side_effect = [LLMEmptyResponseError("Response truncated (token limit)"), GOOD]
    generate_questions_for_items(ITEMS[:1], client, qmin=1, source_lang=2, native_source=True)
    assert "model_truncated" in caplog.text
    assert "Success: 1 | Failed: 0 | Rate: 100.0% | Recovered: 1 | Model calls: 2" in caplog.text
    assert "Recovered after retry: 1" in caplog.text


@pytest.mark.parametrize("native", [False, True])
def test_empty_batches_have_zero_counts_without_division_by_zero(caplog, native):
    caplog.set_level(logging.INFO)
    client = Mock()
    assert generate_questions_for_items([], client, source_lang=2, native_source=native) == []
    client.chat.assert_not_called()
    assert "Total items planned: 0" in caplog.text
    assert "Successful: 0 (0.0%) | Failed: 0 (0.0%)" in caplog.text


@pytest.mark.parametrize("native", [False, True])
def test_strict_failure_logs_partial_summary_before_raising(caplog, native):
    caplog.set_level(logging.INFO)
    client = Mock()
    client.chat.return_value = 'invalid model output'
    with pytest.raises(ValueError):
        generate_questions_for_items(ITEMS, client, qmin=1, source_lang=2, native_source=native, strict=True)
    assert "QUESTION GENERATION STOPPED" in caplog.text
    assert "Total items processed: 1 | Planned: 2 | Remaining: 1" in caplog.text
    assert "Success: 0 | Failed: 1 | Rate: 0.0%" in caplog.text


def payload(content=GOOD, finish="stop"):
    return Mock(status_code=200, json=lambda: {"choices": [{"finish_reason": finish, "message": {"content": content}}],
                                             "usage": {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30}})


def test_http_attempts_and_batch_deltas_include_transport_retries_without_double_counting(caplog):
    caplog.set_level(logging.INFO)
    client = LMClient(max_retries=2, retry_delay=0)
    with patch("src.llm.client.requests.post", side_effect=[requests.Timeout(), payload(), payload()]):
        generate_questions_for_items(ITEMS[:1], client, qmin=1, source_lang=2, native_source=True)
        assert client.request_stats == {"requests": 2, "complete_payloads": 1, "failed_requests": 1}
        assert "Batch HTTP attempts: 2 | Complete payloads: 1 | Failed requests: 1 | Client retries: 1" in caplog.text
        assert "Client HTTP totals | Requests: 2 | Complete payloads: 1 | Failed requests: 1 | Payload rate: 50.0%" in caplog.text
        assert "Recovered after retry: 1" in caplog.text
        caplog.clear()
        generate_questions_for_items(ITEMS[:1], client, qmin=1, source_lang=2, native_source=True)
    assert "Batch HTTP attempts: 1 | Complete payloads: 1 | Failed requests: 0 | Client retries: 0" in caplog.text
    assert client.request_stats["requests"] == 3


def test_payload_metadata_and_usage_do_not_log_document_content_at_info(caplog):
    caplog.set_level(logging.INFO)
    secret = 'CONFIDENTIAL_SOURCE_VALUE'
    client = LMClient(max_retries=1)
    with patch("src.llm.client.requests.post", return_value=payload('{"translation":"' + secret + '"}')):
        client.chat([{"role": "user", "content": secret}], max_tokens=999)
    assert "max_tokens=999" in caplog.text
    assert "HTTP: 200 | finish_reason: stop | Characters:" in caplog.text
    assert "Token usage - prompt: 10, completion: 20, total: 30" in caplog.text
    assert secret not in caplog.text


def test_structured_model_path_logs_payload_details_and_categorized_failures(caplog):
    caplog.set_level(logging.INFO)
    secret = 'CONFIDENTIAL_SOURCE_VALUE'
    with patch("src.llm.structured.requests.post", return_value=payload('{"translation":"' + secret + '"}')):
        assert request_json("http://localhost:1234/v1", "test", [], max_tokens=321)["translation"] == secret
    assert "LM Studio JSON request started | max_tokens=321" in caplog.text
    assert "LM Studio JSON payload received | HTTP: 200 | finish_reason: stop" in caplog.text
    assert "Token usage - prompt: 10, completion: 20, total: 30" in caplog.text
    assert secret not in caplog.text
    with patch("src.llm.structured.requests.post", return_value=payload("partial", "length")):
        with pytest.raises(ModelResponseError):
            request_json("http://localhost:1234/v1", "test", [])
    assert "Code: model_truncated" in caplog.text


def test_fallback_totals_separate_recovered_segments_from_failed_attempts(caplog):
    caplog.set_level(logging.INFO)
    fallback = LocalModelFallback("http://localhost:1234/v1", "test")
    with patch("src.translation.request_json", side_effect=[
        {"translation": "English"}, {"translation": "ترجمة عربية"},
        {"translation": "English"}, {"translation": "English"},
    ]):
        fallback.translate("Private source", 2, 1, translation_rules())
        with pytest.raises(TranslationError):
            fallback.translate("Private source", 2, 1, translation_rules())
    assert "Segments processed: 1 | Success: 1 | Failed: 0 | Rate: 100.0% | Recovered: 1 | Model calls: 2" in caplog.text
    assert "Segments processed: 2 | Success: 1 | Failed: 1 | Rate: 50.0% | Recovered: 1 | Model calls: 4" in caplog.text
    assert "language_validation" in caplog.text
    assert "Private source" not in caplog.text


def test_hybrid_plan_and_union_progress_cover_both_originals_and_gaps(caplog, tmp_path):
    caplog.set_level(logging.INFO)
    result, _ = compile_fixture(tmp_path, extra=True)
    assert result["success"]
    assert "Source sections: 4 | Matched pairs: 1 | Unmatched: 2 | Intents: 3" in caplog.text
    assert "Initial question model calls planned: 0" in caplog.text
    assert "Translation units planned: 2" in caplog.text
    assert "Hybrid intent 3/3 completed | Success: 3 | Failed: 0 | Rate: 100.0%" in caplog.text


def test_hybrid_failure_totals_use_intents_not_source_sections(caplog, tmp_path):
    caplog.set_level(logging.INFO)
    def unavailable(lang):
        raise TranslationError("Translation unavailable")
    result, _ = compile_fixture(tmp_path, extra=True, translator_factory=unavailable)
    assert not result["success"]
    assert "HYBRID SECTION PROCESSING COMPLETED | Intents: 3 | Success: 1 | Failed: 2 | Rate: 33.3%" in caplog.text
    assert "Stage: translation | Language:" in caplog.text
    assert "Code: translation_unavailable" in caplog.text
