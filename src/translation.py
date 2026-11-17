"""Optional, offline Argos v1 translation for bilingual PIO packages."""

from __future__ import annotations

import importlib
import importlib.util
import json
import logging
import os
import re
import threading
from functools import lru_cache
from pathlib import Path

from bs4 import BeautifulSoup, Comment, NavigableString


PROJECT_ROOT = Path(__file__).resolve().parents[1]
LANGUAGES = {1: "ar", 2: "en"}
MODEL_VERSION = "1.0"
MAX_CHUNK_CHARS = 400
_LOAD_LOCK = threading.Lock()


class TranslationError(RuntimeError):
    """Translation cannot safely produce a complete bilingual package."""


def packages_dir() -> Path:
    configured = os.getenv("ARGOS_PACKAGES_DIR", "").strip()
    path = Path(configured).expanduser() if configured else PROJECT_ROOT / "models" / "argos"
    return path.resolve()


def _model(source: str, target: str) -> Path:
    directory = packages_dir()
    try:
        metadata_files = sorted(directory.glob("*/metadata.json"))
    except OSError as exc:
        raise TranslationError("Cannot read the Argos model folder. Check ARGOS_PACKAGES_DIR and service permissions.") from exc
    for metadata in metadata_files:
        try:
            data = json.loads(metadata.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        if (data.get("from_code"), data.get("to_code"), str(data.get("package_version"))) == (source, target, MODEL_VERSION):
            model = metadata.parent
            if (model / "model" / "model.bin").is_file() and (model / "sentencepiece.model").is_file():
                return model
    raise TranslationError(
        f"Argos {source}->{target} model v{MODEL_VERSION} is not installed or is incomplete. "
        "Run setup_argos.py and check ARGOS_PACKAGES_DIR."
    )


def check_translation_ready(lang: int) -> Path:
    if type(lang) is not int or lang not in LANGUAGES:
        raise TranslationError("Translation requires language 1 (Arabic) or 2 (English)")
    if importlib.util.find_spec("argostranslate") is None:
        raise TranslationError("Argos is not installed. Install requirements-translation.txt, then run setup_argos.py.")
    return _model(LANGUAGES[lang], LANGUAGES[3 - lang])


def translation_status() -> dict:
    directions = {}
    for lang in (2, 1):
        name = f"{LANGUAGES[lang]}-{LANGUAGES[3 - lang]}"
        try:
            check_translation_ready(lang)
            directions[name] = {"ready": True, "model_version": MODEL_VERSION}
        except TranslationError as exc:
            directions[name] = {"ready": False, "error": str(exc)}
    return {"directions": directions}


def _chunks(text: str) -> list[str]:
    """Bound input without dropping any characters or splitting a word silently."""
    pieces = []
    while len(text) > MAX_CHUNK_CHARS:
        window = text[:MAX_CHUNK_CHARS]
        boundaries = list(re.finditer(r"[.!?؟؛]\s+|\n+", window))
        end = boundaries[-1].end() if boundaries else window.rfind(" ")
        if end <= 0:
            raise TranslationError("A translation segment contains a word longer than the supported chunk limit.")
        pieces.append(text[:end])
        text = text[end:]
    if text:
        pieces.append(text)
    return pieces


class _OfflineSentencizer:
    def split_sentences(self, text):
        # Argos normally loads a second NLP model for sentence splitting. Our
        # bounded text-node chunks need no downloads or auxiliary NLP models.
        return [text] if text.strip() else []


@lru_cache(maxsize=4)
def _load_model(model_path: str):
    with _LOAD_LOCK:
        try:
            # Set before importing Argos: optional global SPAcy/MiniSBD settings
            # must not trigger network downloads in the compiler process.
            os.environ["ARGOS_PACKAGES_DIR"] = str(packages_dir())
            os.environ["ARGOS_CHUNK_TYPE"] = "ARGOSTRANSLATE"
            package_module = importlib.import_module("argostranslate.package")
            translate_module = importlib.import_module("argostranslate.translate")
            # Argos logs entire source/translated paragraphs at INFO. Keep
            # document content out of normal compiler logs.
            logging.getLogger("argostranslate.utils").setLevel(logging.WARNING)
            package = package_module.Package(Path(model_path))
            source = translate_module.Language(package.from_code, package.from_name)
            target = translate_module.Language(package.to_code, package.to_name)
            translator = translate_module.PackageTranslation(source, target, package)
            translator.sentencizer = _OfflineSentencizer()
            # Warm the native runtime before DOCX conversion or AI generation.
            translator.translate("Hello." if package.from_code == "en" else "مرحبا.")
            return translator
        except Exception as exc:
            raise TranslationError("Argos could not load the installed model/runtime. Check translation dependencies and model files.") from exc


class Translator:
    def __init__(self, source_lang: int):
        model = check_translation_ready(source_lang)
        self.source_lang = source_lang
        self.target_lang = 3 - source_lang
        self._translator = _load_model(str(model))
        self._cache = {}

    def text(self, value: str) -> str:
        if not isinstance(value, str):
            raise TranslationError("Translation input must be text")
        # Whitespace, numeric values and standalone URLs are not prose.
        if not value.strip() or not any(c.isalpha() for c in value) or re.fullmatch(r"\s*(?:https?://|mailto:)\S+\s*", value):
            return value
        output = []
        for chunk in _chunks(value):
            match = re.fullmatch(r"(\s*)(.*?)(\s*)", chunk, re.DOTALL)
            leading, core, trailing = match.groups()
            if not core:
                output.append(chunk)
                continue
            if core not in self._cache:
                try:
                    result = self._translator.translate(core)
                except Exception as exc:
                    raise TranslationError("Argos translation failed; no bilingual package was published.") from exc
                if not isinstance(result, str) or not result.strip():
                    raise TranslationError("Argos returned an empty translation for non-empty text.")
                if len(self._cache) >= 4096:
                    self._cache.clear()
                self._cache[core] = result.strip()
            output.append(leading + self._cache[core] + trailing)
        return "".join(output)

    def html(self, value: str) -> str:
        soup = BeautifulSoup(value, "html.parser")
        for node in list(soup.find_all(string=True)):
            if not isinstance(node, NavigableString) or isinstance(node, Comment):
                continue
            if any(
                parent.name in {"script", "style", "code", "pre", "kbd", "samp"}
                or parent.get("translate") == "no"
                or "notranslate" in parent.get("class", [])
                for parent in node.parents if parent.name
            ):
                continue
            node.replace_with(self.text(str(node)))
        for element in soup.find_all(attrs={"dir": True}):
            element["dir"] = "rtl" if self.target_lang == 1 else "ltr"
        for element in soup.find_all(attrs={"lang": True}):
            element["lang"] = LANGUAGES[self.target_lang]
        root = soup.select_one("div.faq-a")
        if root is not None:
            root["dir"] = "rtl" if self.target_lang == 1 else "ltr"
            root["lang"] = LANGUAGES[self.target_lang]
        return str(soup)


def add_translations(intents: list[dict], translator: Translator) -> None:
    """Add the second language under existing keys; never create new intents."""
    source, target = translator.source_lang, translator.target_lang

    def bounded(value, maximum, label):
        result = translator.text(value)
        if not isinstance(result, str) or not result.strip() or len(result) > maximum:
            raise TranslationError(f"Translated {label} must be non-empty and at most {maximum} characters; no text was truncated.")
        return result

    for intent in intents:
        heading = intent["title"]
        translated_heading = bounded(heading, 500, "title")
        intent["title"] = translated_heading if target == 1 else heading
        intent["title_en"] = heading if source == 2 else translated_heading
        original_phrases = list(intent["phrases"])
        for phrase in original_phrases:
            intent["phrases"].append({
                "lang": target,
                "text": bounded(phrase["text"], 1000, "phrase"),
            })
        intent["answers"][str(target)] = translator.html(intent["answers"][str(source)])
