from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

import interface_api


FORM = {
    "console_id": "10",
    "sub_console_id": "20",
    "country": "400",
    "inst": "1",
    "lang": "2",
    "answers_to": "OTH",
    "gen_questions": "false",
}


def _successful_subprocess(command, **_kwargs):
    job_id = command[command.index("--job-id") + 1]
    jobs_dir = Path(command[command.index("--jobs-dir") + 1])
    work_dir = Path(command[command.index("--out") + 1])
    (jobs_dir / job_id).mkdir(parents=True)
    work_dir.mkdir(parents=True)
    (work_dir / "diagnostic.txt").write_text("temporary", encoding="utf-8")
    (jobs_dir / job_id / "manifest.json").write_text("{}", encoding="utf-8")
    (jobs_dir / f"{job_id}.zip").write_bytes(b"PK\x03\x04result")
    return SimpleNamespace(returncode=0)


def _compile(client):
    return client.post(
        "/compile",
        data=FORM,
        files={"file": ("manual.docx", b"PK\x03\x04source", "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
    )


def test_compile_publishes_and_cleans_local_job(tmp_path, monkeypatch):
    monkeypatch.setattr(interface_api, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(interface_api, "RESULTS_PUBLISH_TOKEN", "publisher-token")
    monkeypatch.setattr(interface_api, "RESULTS_PUBLIC_URL", "http://results.example")

    with (
        patch("interface_api.subprocess.run", side_effect=_successful_subprocess),
        patch("interface_api.retry_spool", return_value=[]),
        patch("interface_api.publish_bundle", return_value={"status": "available"}),
        TestClient(interface_api.app) as client,
    ):
        response = _compile(client)

    assert response.status_code == 200
    body = response.json()
    assert body["publication_status"] == "published"
    assert body["portal_url"] == f"http://results.example/results/{body['job_id']}"
    assert not (tmp_path / "output" / "work" / body["job_id"]).exists()
    assert not (tmp_path / "output" / "jobs" / body["job_id"]).exists()
    assert not (tmp_path / "output" / "jobs" / f"{body['job_id']}.zip").exists()


def test_compile_without_token_spools_then_cleans_export(tmp_path, monkeypatch):
    monkeypatch.setattr(interface_api, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(interface_api, "RESULTS_PUBLISH_TOKEN", "")

    with (
        patch("interface_api.subprocess.run", side_effect=_successful_subprocess),
        TestClient(interface_api.app) as client,
    ):
        response = _compile(client)

    assert response.status_code == 200
    body = response.json()
    assert body["publication_status"] == "pending"
    assert (tmp_path / "output" / "spool" / f"{body['job_id']}.zip").is_file()
    assert not (tmp_path / "output" / "jobs" / body["job_id"]).exists()
    assert not (tmp_path / "output" / "jobs" / f"{body['job_id']}.zip").exists()
