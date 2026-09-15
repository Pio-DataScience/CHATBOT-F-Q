from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

import interface_api


FORM = {
    "product": "BANKBI",
    "console_id": "1",
    "sub_console_id": "2",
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


def test_static_product_console_and_subconsole_options():
    with TestClient(interface_api.app) as client:
        products_response = client.get("/options/product")
        consoles_response = client.get("/options/console/BANKBI")
        subconsoles_response = client.get("/options/subconsole/BANKBI/3")
        bpm_response = client.get("/options/console/BPM")
        health_response = client.get("/health")

    assert products_response.status_code == 200
    products = {item["id"]: item for item in products_response.json()["products"]}
    assert products["BANKBI"]["enabled"] is True
    assert products["BPM"]["enabled"] is False
    assert products["BPM"]["disabled_reason"]
    assert [item["id"] for item in consoles_response.json()["consoles"]] == list(
        range(1, 9)
    )
    assert [item["id"] for item in subconsoles_response.json()["subconsoles"]] == [
        6,
        9,
    ]
    assert bpm_response.json()["product"]["enabled"] is False
    assert bpm_response.json()["consoles"] == []
    assert health_response.json() == {"status": "healthy", "compiler": "ready"}


def test_compile_rejects_disabled_unknown_and_mismatched_product_selections():
    cases = [
        ({**FORM, "product": "BPM"}, 409, "not available"),
        ({**FORM, "product": "OTHER"}, 404, "unknown product"),
        ({**FORM, "sub_console_id": "4"}, 400, "does not belong"),
    ]
    with (
        patch("interface_api.subprocess.run") as run,
        TestClient(interface_api.app) as client,
    ):
        for form, status_code, detail in cases:
            response = client.post(
                "/compile",
                data=form,
                files={"file": ("manual.docx", b"PK\x03\x04source")},
            )
            assert response.status_code == status_code
            assert detail in response.json()["detail"]

    run.assert_not_called()


def test_compile_publishes_and_cleans_local_job(tmp_path, monkeypatch):
    monkeypatch.setattr(interface_api, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(interface_api, "RESULTS_PUBLISH_TOKEN", "publisher-token")
    monkeypatch.setattr(interface_api, "RESULTS_PUBLIC_URL", "http://results.example")

    commands = []

    def successful_subprocess(command, **kwargs):
        commands.append(command)
        return _successful_subprocess(command, **kwargs)

    with (
        patch("interface_api.subprocess.run", side_effect=successful_subprocess),
        patch("interface_api.retry_spool", return_value=[]),
        patch("interface_api.publish_bundle", return_value={"status": "available"}),
        TestClient(interface_api.app) as client,
    ):
        response = _compile(client)

    assert response.status_code == 200
    body = response.json()
    assert body["publication_status"] == "published"
    assert body["portal_url"] == f"http://results.example/results/{body['job_id']}"
    command = commands[0]
    assert command[command.index("--product") + 1] == "BANKBI"
    assert "--country" not in command
    assert "--inst" not in command
    assert "--bank-map" not in command
    assert "--shard-size-mb" not in command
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
