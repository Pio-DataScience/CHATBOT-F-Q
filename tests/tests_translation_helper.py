"""Small deterministic translator used by integration tests (no model/network)."""

from src.translation import Translator


class FakeEngine:
    def __init__(self, target):
        self.target = target

    def translate(self, value):
        return "ترجمة" if self.target == 1 else "Translation"


def fake_translator(lang):
    translator = Translator.__new__(Translator)
    translator.source_lang = lang
    translator.target_lang = 3 - lang
    translator._translator = FakeEngine(3 - lang)
    translator._cache = {}
    return translator
