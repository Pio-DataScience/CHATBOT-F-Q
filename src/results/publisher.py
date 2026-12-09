"""Publish result bundles and retain failed publications for retry."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path

import requests

from .metadata import METADATA_HEADER, bundle_sha256, metadata_path, read_bundle_metadata
from .report import read_report, report_path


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
        metadata = read_bundle_metadata(bundle_path)
        processing_report = read_report(bundle_path, metadata)
        if metadata is not None:
            headers[METADATA_HEADER] = json.dumps(metadata, separators=(",", ":"))
    except (OSError, ValueError) as exc:
        raise PublicationError("Cannot publish bundle with invalid compilation metadata") from exc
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
        if processing_report is None:
            return payload
    elif response.status_code == 409:
        payload = {"job_id": bundle_path.stem, "status": "already_published"}
        if processing_report is None:
            return payload
    else:
        payload_error = payload
        payload = None

    if payload is not None and processing_report is not None:
        try:
            report_response = requests.post(
                f"{service_url.rstrip('/')}/api/v1/jobs/{bundle_path.stem}/processing-report",
                data=processing_report,
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"}, timeout=timeout,
            )
            if report_response.status_code != 200:
                raise PublicationError(f"processing report publication failed (HTTP {report_response.status_code}); retry will retain both sidecars")
        except requests.RequestException as exc:
            raise PublicationError(_safe_error(f"could not publish processing report: {exc}", token)) from exc
        return payload

    message = None
    if isinstance(payload_error, dict):
        error = payload_error.get("error")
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
    metadata = read_bundle_metadata(bundle_path)
    processing_report = read_report(bundle_path, metadata)
    if destination.exists():
        if bundle_sha256(destination) == bundle_sha256(bundle_path) and read_bundle_metadata(destination) == metadata:
            if read_report(destination, metadata) != processing_report:
                raise OSError("Spool processing report does not match the source")
            return destination
        raise OSError("Refusing to replace a different bundle or metadata in the spool")

    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{bundle_path.name}.tmp-", dir=spool_dir
    )
    temporary_path = Path(temporary_name)
    metadata_destination = metadata_path(destination)
    metadata_temporary = None
    metadata_published = False
    report_temporary = None
    report_published = False
    try:
        # Validate the pair before copying. Commit the sidecar before the ZIP:
        # retry_spool only discovers ZIPs, and checks their bound hash again.
        with os.fdopen(descriptor, "wb") as target:
            descriptor = None
            with bundle_path.open("rb") as source:
                shutil.copyfileobj(source, target)
                target.flush()
                os.fsync(target.fileno())
        if metadata is not None:
            fd, name = tempfile.mkstemp(prefix=f".{destination.stem}.metadata-", dir=spool_dir)
            metadata_temporary = Path(name)
            with os.fdopen(fd, "w", encoding="utf-8") as target:
                json.dump(metadata, target, separators=(",", ":"))
                target.flush()
                os.fsync(target.fileno())
            os.replace(metadata_temporary, metadata_destination)
            metadata_published = True
        elif metadata_destination.exists():
            raise OSError("A metadata sidecar already exists for this spool entry")
        if processing_report is not None:
            fd, name = tempfile.mkstemp(prefix=f".{destination.stem}.report-", dir=spool_dir)
            report_temporary = Path(name)
            with os.fdopen(fd, "wb") as target:
                target.write(processing_report)
                target.flush()
                os.fsync(target.fileno())
            os.replace(report_temporary, report_path(destination))
            report_published = True
        elif report_path(destination).exists():
            raise OSError("A processing report already exists for this spool entry")
        os.replace(temporary_path, destination)
    except BaseException:
        try:
            if descriptor is not None:
                os.close(descriptor)
        except OSError:
            pass
        temporary_path.unlink(missing_ok=True)
        if metadata_temporary is not None:
            metadata_temporary.unlink(missing_ok=True)
        if metadata_published and not destination.exists():
            metadata_destination.unlink(missing_ok=True)
        if report_temporary is not None:
            report_temporary.unlink(missing_ok=True)
        if report_published and not destination.exists():
            report_path(destination).unlink(missing_ok=True)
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
            metadata_path(bundle).unlink(missing_ok=True)
            report_path(bundle).unlink(missing_ok=True)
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
