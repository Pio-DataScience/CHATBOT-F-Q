"""Small JSON-only model client with content-free error diagnostics."""

import json
import logging
import re
from time import perf_counter

import requests

logger = logging.getLogger(__name__)


class ModelResponseError(RuntimeError):
    pass


def request_json(base_url, model, messages, *, max_tokens=1500):
    started = perf_counter()
    logger.info("LM Studio JSON request started | max_tokens=%d", max_tokens)
    try:
        data = _request_json(base_url, model, messages, max_tokens=max_tokens)
        logger.info("LM Studio JSON parsed successfully; task-specific validation follows")
        return data
    except ModelResponseError as exc:
        from src.processing_errors import failure_code
        logger.warning("LM Studio JSON request failed | Code: %s", failure_code(exc))
        raise
    finally:
        logger.info("LM Studio JSON request elapsed: %.2fs", perf_counter() - started)


def _request_json(base_url, model, messages, *, max_tokens):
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
        payload = response.json()
        choice = payload["choices"][0]
        if not isinstance(choice, dict):
            raise TypeError()
        finish = choice.get("finish_reason")
        message = choice.get("message", {})
        content = message.get("content") if isinstance(message, dict) else None
        logger.info("LM Studio JSON payload received | HTTP: %s | finish_reason: %s | Characters: %d",
                    response.status_code, finish, len(content) if isinstance(content, str) else 0)
        usage = payload.get("usage")
        if isinstance(usage, dict):
            logger.info("Token usage - prompt: %s, completion: %s, total: %s",
                        usage.get("prompt_tokens", "unknown"), usage.get("completion_tokens", "unknown"), usage.get("total_tokens", "unknown"))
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
