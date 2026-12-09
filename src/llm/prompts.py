# src/llm/prompts.py
import json

def build_question_messages(heading: str, answer_html: str, qmin=3,
                            qmax=8, max_words=12, source_lang=None, preserve_terms=(), native_source=False):
    """
    Build messages for LLM to generate alternative FAQ questions.
    
    Optimized for non-reasoning models like Qwen3-14B that output JSON directly.
    """
    sys = (
        "You are a precise JSON generator. "
        f"Output ONLY valid JSON: {{\"alternatives\": [\"q1\", \"q2\", ...]}} with {qmin}-{qmax} questions. "
        f"Each question ≤ {max_words} words. "
        "NO thinking, NO markdown, NO text before/after JSON. "
        "ALWAYS close arrays ] and objects } properly."
    )
    if source_lang in (1, 2):
        sys += f" Write every question in {'Arabic' if source_lang == 1 else 'English'}, regardless of the language of the heading."
    if preserve_terms:
        sys += " Keep these user-approved document names unchanged, but translate all surrounding prose: " + json.dumps(list(preserve_terms), ensure_ascii=False)
    if native_source:
        sys += " Use only facts in this original-language source. Do not write answers or borrow facts from another version. Interface/product identifiers already in this source may stay as written, but the question's prose must use the requested language."
    sys += " /no_think"
    user = (
        f"Base question: \"{heading}\"\n\n"
        f"Context:\n{answer_html[:5000] if native_source else answer_html[:500]}...\n\n"
        "Create alternative phrasings of the base question. "
        f"Rules: same meaning, different wording, ≤{max_words} words, "
        "add ? if needed, match language.\n\n"
        "Output ONLY JSON now:"
    )
    return [{"role": "system", "content": sys},
            {"role": "user", "content": user}]
