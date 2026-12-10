"""Small JSON-only model client with content-free error diagnostics."""

import json
import re

import requests


class ModelResponseError(RuntimeError):
    pass


def request_json(base_url, model, messages, *, max_tokens=1500):
    try:
        response = requests.post(
            f"{base_url.rstrip('/')}/chat/completions",
            json={"model": model, "messages": messages, "temperature": 0, "max_tokens": max_tokens},
            timeout=(10, 120),
        )
        response.raise_for_status()
    except requests.Timeout:
        raise ModelResponseError("model request timed out") from None
    except requests.ConnectionError:
        raise ModelResponseError("model endpoint could not be reached") from None
    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else "unknown"
        raise ModelResponseError(f"model endpoint returned HTTP {status}") from None
    except requests.RequestException:
        raise ModelResponseError("model request failed") from None
    try:
        choice = response.json()["choices"][0]
        if not isinstance(choice, dict):
            raise TypeError()
        finish = choice.get("finish_reason")
        if finish == "length":
            raise ModelResponseError("model output was truncated (token limit)")
        if finish not in (None, "stop"):
            raise ModelResponseError("model did not complete its response")
        content = choice["message"]["content"]
        if not isinstance(content, str) or not content.strip():
            raise ModelResponseError("model returned empty content (possibly a reasoning-only response)")
        return parse_json_content(content)
    except ModelResponseError:
        raise
    except (ValueError, KeyError, IndexError, TypeError):
        raise ModelResponseError("model returned invalid JSON or an invalid response structure") from None


def parse_json_content(content):
    """Parse completed content only; never repair partial JSON into success."""
    if not isinstance(content, str) or not content.strip():
        raise ModelResponseError("model returned empty content")
    content = content.strip()
    if content.startswith("<think>"):
        end = content.find("</think>")
        if end == -1:
            raise ModelResponseError("model returned unfinished reasoning instead of JSON")
        content = content[end + len("</think>"):].strip()
    fenced = re.fullmatch(r"```(?:json)?\s*\n?(.*?)\n?```", content, re.DOTALL | re.IGNORECASE)
    if fenced:
        content = fenced.group(1).strip()
    try:
        return json.loads(content)
    except ValueError:
        raise ModelResponseError("model returned invalid JSON or an invalid response structure") from None
