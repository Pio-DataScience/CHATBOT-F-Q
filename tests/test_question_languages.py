from unittest.mock import Mock

import pytest

from src.faq.questions import generate_questions_for_items
from src.llm.prompts import build_question_messages


ITEMS = [{"slug": "example", "heading": "SMS", "level": 2, "fragment_html": '<div class="faq-a"><p>رسالة للعميل</p></div>'}]


def test_question_prompt_uses_explicit_source_language_even_for_acronym_heading():
    messages = build_question_messages("SMS", "mixed context", source_lang=1)
    assert "Write every question in Arabic" in messages[0]["content"]


def test_requested_bilingual_questions_fail_closed_if_source_language_is_wrong():
    client = Mock()
    client.chat.return_value = '{"alternatives":["How do I send a message?"]}'
    with pytest.raises(ValueError, match="Requested question generation failed"):
        generate_questions_for_items(ITEMS, client, qmin=1, source_lang=1, strict=True)
    rows = generate_questions_for_items(ITEMS, client, qmin=1, source_lang=1)
    assert rows[0]["alternatives"] == []


def test_requested_bilingual_questions_succeed_with_explicit_source_language():
    client = Mock()
    client.chat.return_value = '{"alternatives":["كيف أرسل رسالة؟"]}'
    rows = generate_questions_for_items(ITEMS, client, qmin=1, source_lang=1, strict=True)
    assert rows[0]["alternatives"] == ["كيف أرسل رسالة؟"]


def test_source_language_questions_allow_only_user_approved_names():
    client = Mock()
    client.chat.return_value = '{"alternatives":["كيف أستخدم NovaFlow Pro؟"]}'
    rows = generate_questions_for_items(ITEMS, client, qmin=1, source_lang=1, strict=True, preserve_terms=["NovaFlow Pro"])
    assert rows[0]["alternatives"] == ["كيف أستخدم NovaFlow Pro؟"]
    with pytest.raises(ValueError):
        generate_questions_for_items(ITEMS, client, qmin=1, source_lang=1, strict=True)
