import json
from unittest.mock import Mock, patch

import pytest

from src.results.metadata import (
    METADATA_HEADER, metadata_path, read_bundle_metadata, write_bundle_metadata,
)
from src.results.publisher import PublicationError, publish_bundle, retry_spool, spool_bundle


def test_metadata_is_bound_to_the_exact_bundle(tmp_path):
    bundle = tmp_path / "job.zip"
    bundle.write_bytes(b"zip")
    write_bundle_metadata(bundle, 2, True)
    metadata = read_bundle_metadata(bundle)
    assert metadata["source_language"] == 2
    assert metadata["content_languages"] == [1, 2]
    assert metadata["translation_status"] == "complete"
    bundle.write_bytes(b"changed")
    with pytest.raises(ValueError, match="does not match"):
        read_bundle_metadata(bundle)
    with pytest.raises(PublicationError, match="invalid compilation metadata"):
        publish_bundle(bundle, "http://results", "secret")


def test_spool_preserves_metadata_for_retry_and_cleans_both_after_publication(tmp_path):
    bundle = tmp_path / "job.zip"
    bundle.write_bytes(b"zip")
    write_bundle_metadata(bundle, 1, True)
    expected = read_bundle_metadata(bundle)
    spooled = spool_bundle(bundle, tmp_path / "spool")
    assert read_bundle_metadata(spooled) == expected
    offline = Mock(status_code=503, json=lambda: {"error": {"message": "offline"}})
    with patch("src.results.publisher.requests.post", return_value=offline):
        assert retry_spool(spooled.parent, "http://results", "secret")[0]["status"] == "pending"
    assert spooled.exists() and metadata_path(spooled).exists()
    online = Mock(status_code=201, json=lambda: {"job_id": "job"})
    with patch("src.results.publisher.requests.post", return_value=online) as post:
        assert retry_spool(spooled.parent, "http://results", "secret")[0]["status"] == "published"
        assert json.loads(post.call_args.kwargs["headers"][METADATA_HEADER]) == expected
    assert not spooled.exists() and not metadata_path(spooled).exists()
    # Source artifacts are never deleted by spooling/retry.
    assert bundle.exists() and metadata_path(bundle).exists()


def test_invalid_metadata_does_not_enter_the_spool(tmp_path):
    bundle = tmp_path / "job.zip"
    bundle.write_bytes(b"zip")
    write_bundle_metadata(bundle, 2, False)
    bundle.write_bytes(b"tampered")
    with pytest.raises(ValueError):
        spool_bundle(bundle, tmp_path / "spool")
    assert not list((tmp_path / "spool").iterdir())


def test_failed_spool_pair_commit_leaves_no_publishable_zip(tmp_path):
    bundle = tmp_path / "job.zip"
    bundle.write_bytes(b"zip")
    write_bundle_metadata(bundle, 2, True)
    import os
    original = os.replace

    def replace(source, destination):
        if str(destination).endswith(".zip"):
            raise OSError("failed ZIP commit")
        return original(source, destination)

    with patch("src.results.publisher.os.replace", side_effect=replace):
        with pytest.raises(OSError):
            spool_bundle(bundle, tmp_path / "spool")
    assert not list((tmp_path / "spool").iterdir())


def test_spool_is_idempotent_but_does_not_overwrite_other_work(tmp_path):
    bundle = tmp_path / "job.zip"
    bundle.write_bytes(b"zip")
    write_bundle_metadata(bundle, 2, True)
    destination = spool_bundle(bundle, tmp_path / "spool")
    assert spool_bundle(bundle, destination.parent) == destination
    bundle.write_bytes(b"different zip")
    write_bundle_metadata(bundle, 2, True)
    with pytest.raises(OSError, match="Refusing to replace"):
        spool_bundle(bundle, destination.parent)
    assert destination.read_bytes() == b"zip"
    assert read_bundle_metadata(destination)["source_language"] == 2


def test_term_approval_audit_survives_spooling_and_is_bound_to_the_bundle(tmp_path):
    bundle = tmp_path / "job.zip"
    bundle.write_bytes(b"zip")
    terminology = {"source_sha256": "a" * 64, "approved_terms": ["FutureDesk Collections®"], "policy": "user_approved"}
    write_bundle_metadata(bundle, 2, True, terminology=terminology)
    spooled = spool_bundle(bundle, tmp_path / "spool")
    assert read_bundle_metadata(spooled)["terminology"] == terminology
    assert len(metadata_path(spooled).read_bytes()) < 4096


@pytest.mark.parametrize("change", [{"policy": "auto_approved"}, {"source_sha256": "bad"}, {"approved_terms": []}, {"approved_terms": ["<script>"]}])
def test_term_audit_is_validated(tmp_path, change):
    bundle = tmp_path / "job.zip"
    bundle.write_bytes(b"zip")
    terminology = {"source_sha256": "a" * 64, "approved_terms": ["FutureDesk®"], "policy": "user_approved"} | change
    with pytest.raises(ValueError):
        write_bundle_metadata(bundle, 2, True, terminology=terminology)
