"""Bounded term evidence from original documents, not a product-name registry.

An English document is NOT a whitelist of its words. Automatic protection is
limited to short labels embedded in Arabic prose and syntactically marked
identifiers. Ambiguous English names remain explicit-review suggestions.
"""

import re

from src.terminology import html_text, suggest_terms


MAX_DOCUMENT_TERMS = 200
LATIN_RUN = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z][A-Za-z0-9]*(?:[ \t]*[-./][ \t]*[A-Za-z0-9]+)*(?:[ \t]+[A-Za-z][A-Za-z0-9]*(?:[ \t]*[-./][ \t]*[A-Za-z0-9]+)*)*")
ARABIC = re.compile(r"[\u0621-\u064a\u066e-\u06d3]")


def build_document_terms(documents):
    found, warnings = {}, []

    def add(value, reason, doc, section):
        value = " ".join(value.strip().split())
        if not value or len(value) > 100 or len(value.split()) > 4 or value in found:
            return
        if len(found) == MAX_DOCUMENT_TERMS:
            if not warnings:
                warnings.append("Automatic term evidence limit reached; review additional names manually.")
            return
        found[value] = {"text": value, "reason": reason, "source_language": doc["lang"], "source_section_id": section["id"]}

    for doc in documents:
        for section in doc["sections"]:
            text = section["heading"] + "\n" + html_text(section["fragment_html"])
            for line in text.splitlines():
                # Do not mine English paragraphs, TOCs or entire sentences as
                # exempt prose merely because they occur in the Arabic file.
                if doc["lang"] == 1 and len(ARABIC.findall(line)) >= 8:
                    for match in LATIN_RUN.finditer(line):
                        label = match.group()
                        latin_letters = sum(c.isalpha() for c in label)
                        words = re.findall(r"[A-Za-z][A-Za-z0-9]*", label)
                        label_spelling = all(w[0].isupper() or w in {"to", "of", "and", "for"} for w in words)
                        if len(words) <= 3 and label_spelling and latin_letters <= len(ARABIC.findall(line)):
                            add(label, "short_label_in_arabic_original", doc, section)
                # Parenthesized codes, assignment values and date formats are
                # typed source evidence; capitalization alone is never enough.
                for match in re.finditer(r"\(([A-Z][A-Z0-9]{1,9})\)|=\s*([A-Z][A-Z0-9]{1,9})(?![A-Za-z0-9])|\b([DMY]{2,4}(?:[/.-][DMY]{2,4}){1,2})\b|[-–—]\s+([A-Z][A-Z0-9]{1,9})(?=\s*(?:$|[.,;]))", line):
                    add(next(g for g in match.groups() if g), "source_code_notation", doc, section)
            # Function/operator lists must have a nearby explanatory context.
            for match in re.finditer(r"\b(?:functions?|logical operators?)\b", text, re.I):
                context = text[match.start():match.end() + 240]
                lists = re.findall(r"(?<!\w)[A-Z]{2,8}(?:\s*[,/]\s*[A-Z]{2,8})+(?:\s*,?\s*(?:or|and)\s+[A-Z]{2,8})?", context)
                if re.match(r"logical operators?", context, re.I):
                    lists.extend(re.findall(r'["“‘\']([A-Z]{2,8})\.?["”’\']', context))
                for code_list in lists:
                    for code in re.findall(r"(?<!\w)[A-Z]{2,8}(?!\w)", code_list):
                        add(code, "source_function_or_operator_list", doc, section)
            for match in re.finditer(r"(?<!\w)[A-Z][a-z]+(?:[A-Z][A-Za-z0-9]*)+(?!\w)", text):
                add(match.group(), "source_identifier_spelling", doc, section)
            # Reuse existing offline evidence, but never auto-accept mere
            # repeated spelling or an AI suggestion as an approved name.
            for candidate in suggest_terms(text)["candidates"]:
                if not ARABIC.search(candidate["text"]) and candidate["reason"].startswith(("Trademark-marked", "Name introduced", "Product/application")):
                    add(candidate["text"], "source_name_context", doc, section)
    return {"policy": "source_grounded/1", "terms": list(found.values()), "warnings": warnings}
