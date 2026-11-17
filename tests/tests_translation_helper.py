"""Small deterministic translator used by integration tests (no model/network)."""

from src.translation import Translator


class FakeEngine:
    def translate(self, value):
        return "Translated " + value


def fake_translator(lang):
    translator = Translator.__new__(Translator)
    translator.source_lang = lang
    translator.target_lang = 3 - lang
    translator._translator = FakeEngine()
    translator._cache = {}
    return translator
