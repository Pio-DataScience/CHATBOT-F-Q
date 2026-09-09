import os
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from src.results.publisher import (
    PublicationError,
    publish_bundle,
    retry_spool,
    spool_bundle,
)


def response(status_code, payload):
    result = Mock()
    result.status_code = status_code
    result.json.return_value = payload
    return result


def test_publish_streams_zip_with_authentication(tmp_path: Path):
    bundle = tmp_path / "job-1.zip"
    bundle.write_bytes(b"PK\x03\x04bundle-data")
    captured = {}

    def post(url, **kwargs):
        captured["url"] = url
        captured["body_type"] = type(kwargs["data"])
        captured["body"] = kwargs["data"].read()
        captured["headers"] = kwargs["headers"]
        captured["timeout"] = kwargs["timeout"]
        return response(201, {"job_id": "job-1", "status": "available"})

    with patch("src.results.publisher.requests.post", side_effect=post):
        result = publish_bundle(bundle, "http://results.example/", "secret", timeout=12)

    assert result == {"job_id": "job-1", "status": "available"}
    assert captured["url"] == "http://results.example/api/v1/jobs/import"
    assert captured["body_type"] is not bytes
    assert captured["body"] == bundle.read_bytes()
    assert captured["headers"] == {
        "Authorization": "Bearer secret",
        "Content-Type": "application/zip",
    }
    assert captured["timeout"] == 12


def test_duplicate_publish_is_idempotent_success(tmp_path: Path):
    bundle = tmp_path / "same-job.zip"
    bundle.write_bytes(b"zip")
    duplicate = response(
        409, {"error": {"code": "duplicate_job", "message": "already exists"}}
    )

    with patch("src.results.publisher.requests.post", return_value=duplicate):
        result = publish_bundle(bundle, "http://results.example", "secret")

    assert result == {"job_id": "same-job", "status": "already_published"}


def test_failed_spool_copy_is_atomic(tmp_path: Path):
    bundle = tmp_path / "job.zip"
    bundle.write_bytes(b"complete bundle")
    spool = tmp_path / "spool"

    with patch(
        "src.results.publisher.shutil.copyfileobj",
        side_effect=OSError("disk write failed"),
    ):
        with pytest.raises(OSError, match="disk write failed"):
            spool_bundle(bundle, spool)

    assert bundle.read_bytes() == b"complete bundle"
    assert list(spool.iterdir()) == []


def test_retry_spool_removes_successes_and_retains_failures(tmp_path: Path):
    spool = tmp_path / "spool"
    spool.mkdir()
    first = spool / "b-oldest.zip"
    second = spool / "a-second.zip"
    third = spool / "c-second.zip"
    for bundle in (first, second, third):
        bundle.write_bytes(bundle.name.encode())
    os.utime(first, ns=(1_000, 1_000))
    os.utime(second, ns=(2_000, 2_000))
    os.utime(third, ns=(2_000, 2_000))

    calls = []

    def publish(bundle, service_url, token):
        calls.append(bundle.name)
        if bundle == second:
            raise PublicationError("service unavailable")
        return {"job_id": bundle.stem, "status": "available"}

    with patch("src.results.publisher.publish_bundle", side_effect=publish):
        statuses = retry_spool(spool, "http://results.example", "secret")

    assert calls == ["b-oldest.zip", "a-second.zip", "c-second.zip"]
    assert [status["status"] for status in statuses] == [
        "published",
        "pending",
        "published",
    ]
    assert not first.exists()
    assert second.exists()
    assert not third.exists()
