import json
from unittest.mock import Mock, patch

import pytest

from hybrid_helpers import compile_fixture
from src.results.metadata import metadata_path, read_bundle_metadata
from src.results.publisher import PublicationError, publish_bundle, retry_spool, spool_bundle
from src.results.report import read_report, report_path


def response(code):
    return Mock(status_code=code, json=lambda: {"status": "available"} if code in (200, 201) else {"error": {"message": "offline"}})


def test_hybrid_publication_retries_report_after_zip_already_exists(tmp_path):
    result, _ = compile_fixture(tmp_path)
    bundle = result["bundle"]
    with patch("src.results.publisher.requests.post", side_effect=[response(201), response(503)]):
        with pytest.raises(PublicationError, match="processing report publication failed"):
            publish_bundle(bundle, "http://results", "secret")
    spooled = spool_bundle(bundle, tmp_path / "spool")
    assert read_report(spooled, read_bundle_metadata(spooled)) == report_path(bundle).read_bytes()
    with patch("src.results.publisher.requests.post", side_effect=[response(409), response(200)]) as post:
        assert retry_spool(spooled.parent, "http://results", "secret")[0]["status"] == "published"
    assert post.call_count == 2
    assert post.call_args.args[0].endswith(f"/{bundle.stem}/processing-report")
    assert not spooled.exists() and not metadata_path(spooled).exists() and not report_path(spooled).exists()


def test_tampered_or_missing_report_cannot_be_published_or_spooled(tmp_path):
    result, _ = compile_fixture(tmp_path)
    bundle = result["bundle"]
    report_path(bundle).write_text('{}')
    with patch("src.results.publisher.requests.post") as post:
        with pytest.raises(PublicationError, match="invalid compilation metadata"):
            publish_bundle(bundle, "http://results", "secret")
    post.assert_not_called()
    with pytest.raises(ValueError, match="checksum"):
        spool_bundle(bundle, tmp_path / "spool")


def test_spool_pair_commit_failure_rolls_back_the_report_too(tmp_path):
    import os
    result, _ = compile_fixture(tmp_path)
    original = os.replace
    def replace(source, destination):
        if str(destination).endswith('.zip'):
            raise OSError("Cannot commit zip")
        return original(source, destination)
    with patch("src.results.publisher.os.replace", side_effect=replace):
        with pytest.raises(OSError):
            spool_bundle(result["bundle"], tmp_path / "spool")
    assert list((tmp_path / "spool").iterdir()) == []
