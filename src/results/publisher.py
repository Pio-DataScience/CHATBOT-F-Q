"""Publish result bundles and retain failed publications for retry."""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

import requests


class PublicationError(RuntimeError):
    """Raised when a result bundle cannot be accepted by the results service."""


def _safe_error(message: str, token: str) -> str:
    return message.replace(token, "[redacted]") if token else message


def publish_bundle(
    bundle_path, service_url, token, timeout=3600
) -> dict:
    """Stream a ZIP bundle to the results service."""
    bundle_path = Path(bundle_path)
    if not bundle_path.is_file():
        raise PublicationError(f"bundle does not exist: {bundle_path}")

    endpoint = f"{service_url.rstrip('/')}/api/v1/jobs/import"
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/zip",
    }
    try:
        with bundle_path.open("rb") as bundle:
            response = requests.post(
                endpoint,
                data=bundle,
                headers=headers,
                timeout=timeout,
            )
    except (OSError, requests.RequestException) as exc:
        raise PublicationError(
            _safe_error(f"could not publish bundle: {exc}", token)
        ) from exc

    try:
        payload = response.json()
    except ValueError as exc:
        raise PublicationError(
            f"results service returned HTTP {response.status_code} with invalid JSON"
        ) from exc

    if response.status_code == 201:
        if not isinstance(payload, dict):
            raise PublicationError("results service returned an invalid success response")
        return payload

    if response.status_code == 409:
        return {"job_id": bundle_path.stem, "status": "already_published"}

    message = None
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict):
            message = error.get("message")
        elif isinstance(error, str):
            message = error
    detail = f": {message}" if isinstance(message, str) and message else ""
    raise PublicationError(
        _safe_error(
            f"results service rejected the bundle with HTTP {response.status_code}{detail}",
            token,
        )
    )


def spool_bundle(bundle_path, spool_dir) -> Path:
    """Atomically copy a bundle into the publication spool."""
    bundle_path = Path(bundle_path)
    spool_dir = Path(spool_dir)
    if not bundle_path.is_file():
        raise FileNotFoundError(f"bundle does not exist: {bundle_path}")
    spool_dir.mkdir(parents=True, exist_ok=True)
    destination = spool_dir / bundle_path.name

    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{bundle_path.name}.tmp-", dir=spool_dir
    )
    temporary_path = Path(temporary_name)
    try:
        with bundle_path.open("rb") as source, os.fdopen(descriptor, "wb") as target:
            shutil.copyfileobj(source, target)
            target.flush()
            os.fsync(target.fileno())
        os.replace(temporary_path, destination)
    except BaseException:
        try:
            os.close(descriptor)
        except OSError:
            pass
        temporary_path.unlink(missing_ok=True)
        raise
    return destination


def retry_spool(spool_dir, service_url, token) -> list[dict]:
    """Retry spooled ZIP files in deterministic oldest/name order."""
    spool_dir = Path(spool_dir)
    if not spool_dir.exists():
        return []

    bundles = sorted(
        (path for path in spool_dir.iterdir() if path.is_file() and path.suffix.lower() == ".zip"),
        key=lambda path: (path.stat().st_mtime_ns, path.name),
    )
    statuses = []
    for bundle in bundles:
        try:
            result = publish_bundle(bundle, service_url, token)
            bundle.unlink()
            statuses.append(
                {"bundle": bundle.name, "status": "published", "result": result}
            )
        except Exception as exc:
            statuses.append(
                {
                    "bundle": bundle.name,
                    "status": "pending",
                    "error": _safe_error(str(exc), token),
                }
            )
    return statuses
