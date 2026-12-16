"""TranslateGemma-specific OpenAI-compatible transport, independent of questions."""

import requests


class TranslateGemmaError(RuntimeError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


class TranslateGemma:
    def __init__(self, base_url, model):
        if not isinstance(base_url, str) or not base_url.startswith(("http://", "https://")):
            raise ValueError("TranslateGemma requires an HTTP(S) translation endpoint")
        if not isinstance(model, str) or not model.strip():
            raise ValueError("TRANSLATION_MODEL must be the exact LM Studio model identifier")
        self.base_url, self.model = base_url.rstrip("/"), model.strip()

    def translate(self, text, source, target, *, max_tokens=1500):
        
        prompt = (
            f"Translate the following text exactly from "
            f"{'English' if source == 'en' else 'Arabic'} "
            f"to {'Arabic' if target == 'ar' else 'English'}.\n"
            "Return only the translated text. "
            "Do not copy or repeat the source text.\n\n"
            f"{text}"
        )

        payload = {
            "model": self.model,
            "temperature": 0,
            "max_tokens": max_tokens,
            "messages": [
                {"role": "user", "content": prompt},
            ],
        }
        try:
            response = requests.post(self.base_url + "/chat/completions", json=payload, timeout=(10, 120))
            response.raise_for_status()
        except requests.Timeout:
            raise TranslateGemmaError("model_timeout") from None
        except requests.ConnectionError:
            raise TranslateGemmaError("model_unreachable") from None
        except requests.HTTPError:
            raise TranslateGemmaError("model_http_error") from None
        except requests.RequestException:
            raise TranslateGemmaError("processing_failed") from None
        try:
            value = response.json()
            if value.get("model") != self.model:
                raise TranslateGemmaError("model_id_mismatch")
            choice = value["choices"][0]
            if choice.get("finish_reason") == "length":
                raise TranslateGemmaError("model_truncated")
            if choice.get("finish_reason") not in (None, "stop"):
                raise TranslateGemmaError("processing_failed")
            content = choice["message"].get("content")
            if not isinstance(content, str) or not content.strip() or content.lstrip().startswith(("<think>", "```", "{")):
                raise TranslateGemmaError("empty_model_output")
            return content.strip()
        except TranslateGemmaError:
            raise
        except (ValueError, KeyError, TypeError, IndexError, AttributeError):
            raise TranslateGemmaError("invalid_model_response") from None
