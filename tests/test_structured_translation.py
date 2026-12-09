import json
from unittest.mock import Mock, patch

import pytest
import requests

from src.llm.structured import ModelResponseError, request_json
from src.translation import LocalModelFallback, TranslationError, translation_rules


def response(content, finish="stop", **message):
    return Mock(json=lambda: {"choices": [{"finish_reason": finish, "message": {"content": content, **message}}]})


@pytest.mark.parametrize("content", [
    '{"translation":"تعديل"}',
    '\n\n```json\n{"translation":"تعديل"}\n```\n',
    '<think></think>\n{"translation":"تعديل"}',
])
def test_only_structured_final_content_is_parsed(content):
    with patch("src.llm.structured.requests.post", return_value=response(content, reasoning_content="Reasoning is not the final answer")):
        assert request_json("http://localhost:1234/v1", "qwen", []) == {"translation": "تعديل"}


@pytest.mark.parametrize("error,category", [
    (requests.ConnectionError("confidential document content"), "could not be reached"),
    (requests.Timeout("confidential document content"), "timed out"),
    (requests.HTTPError("confidential document content", response=Mock(status_code=400)), "HTTP 400"),
])
def test_transport_diagnostics_do_not_include_request_content(error, category):
    with patch("src.llm.structured.requests.post", side_effect=error):
        with pytest.raises(ModelResponseError, match=category) as exc:
            request_json("http://localhost:1234/v1", "qwen", [])
    assert "confidential" not in str(exc.value)


@pytest.mark.parametrize("result,category", [
    (response('{"translation":"تعديل"}', "length"), "truncated"),
    (response("", reasoning_content="Lots of thinking"), "reasoning-only"),
    (response("<think>unfinished"), "unfinished reasoning"),
    (response('some prose {"translation":"تعديل"}'), "invalid JSON"),
    (response('{"translation":"تعديل"}', "content_filter"), "did not complete"),
])
def test_invalid_or_incomplete_model_answers_have_specific_errors(result, category):
    with patch("src.llm.structured.requests.post", return_value=result):
        with pytest.raises(ModelResponseError, match=category):
            request_json("http://localhost:1234/v1", "qwen", [])


def test_retry_feedback_explains_validation_failure_without_exempting_english(caplog):
    bad = response(json.dumps({"translation": "نص Collection®"}))
    with patch("src.llm.structured.requests.post", return_value=bad) as post:
        with pytest.raises(TranslationError, match="untranslated English text in Arabic output"):
            LocalModelFallback("http://localhost:1234/v1", "qwen/qwen3-8b").translate("secret source", 2, 1, translation_rules())
    assert post.call_count == 2
    messages = post.call_args.kwargs["json"]["messages"]
    assert "/no_think" in messages[0]["content"]
    assert "untranslated English" in messages[-1]["content"]
    assert "secret source" not in caplog.text
    assert "Collection" not in caplog.text
