"""Language checks for generated questions grounded in an original document."""

import re
import unicodedata


def native_question_issue(value, lang, source):
    own_script, other_script = ("ARABIC", "LATIN") if lang == 1 else ("LATIN", "ARABIC")
    if not any(own_script in unicodedata.name(c, "") for c in value if c.isalpha()):
        return "Generated question does not contain native-language prose"
    # Source identifiers are permitted in native questions only. This never
    # grants a new exception to the machine-translation validator.
    source_words = set(re.findall(r"[^\W\d_]+", source, re.UNICODE))
    for word in re.findall(r"[^\W\d_]+", value, re.UNICODE):
        if any(other_script in unicodedata.name(c, "") for c in word) and word not in source_words:
            return "Generated question introduced foreign-language text absent from its source"
    return None
