"""Stable, content-free categories for processing diagnostics and recovery."""


def failure_code(message):
    text = str(message).lower()
    for needles, code in (
        (("numeric facts changed",), "numeric_validation"),
        (("truncat", "token limit", "max_tokens"), "model_truncated"),
        (("timed out", "timeout"), "model_timeout"),
        (("could not be reached", "connection"), "model_unreachable"),
        (("http",), "model_http_error"),
        (("placeholder",), "protected_term_corruption"),
        (("untranslated", "requested language", "source language", "foreign-language", "native-language"), "language_validation"),
        (("json", "response structure"), "invalid_model_json"),
        (("too few", "insufficient"), "insufficient_questions"),
        (("empty", "no prose"), "empty_model_output"),
        (("field limit", "at most", "exceeds"), "field_limit"),
        (("unavailable", "not installed", "could not load"), "translation_unavailable"),
    ):
        if any(needle in text for needle in needles):
            return code
    return "processing_failed"
