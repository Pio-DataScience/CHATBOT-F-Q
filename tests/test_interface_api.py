from pathlib import Path
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import interface_api
import src.products as products_module
from src.db.product_options import ProductOptionsError
from src.translation import TranslationError
from terms_helpers import docx_bytes


def test_hybrid_preview_extracts_both_originals_without_translation_models(tmp_path):
    from hybrid_helpers import write_docx
    en = write_docx(tmp_path / "en.docx", [(1, "Account Overview", "English content"), (7, "Query Method", "Query")])
    ar = write_docx(tmp_path / "ar.docx", [(1, "حساب Account Overview", "المحتوى العربي")])
    with patch("interface_api.check_translation_ready", side_effect=AssertionError("Not needed")):
        with TestClient(interface_api.app) as client:
            response = client.post("/hybrid/preview", files={"english_file": (en.name, en.read_bytes()), "arabic_file": (ar.name, ar.read_bytes())})
    assert response.status_code == 200, response.text
    data = response.json()
    assert set(data["document_hashes"]) == {"1", "2"}
    assert sum(len(d["sections"]) for d in data["documents"]) == 3
    assert len(data["matches"]) == 1


def _run_hybrid_cli(command, **kwargs):
    from main import main
    from hybrid_helpers import fake_translator
    with patch("main.validate_selection", return_value={"console": {}}), patch("src.faq.hybrid.Translator", side_effect=lambda lang, **opts: fake_translator(lang)):
        return SimpleNamespace(returncode=main(command[2:]))


def test_hybrid_compile_api_spools_report_metadata_and_zip_without_eager_model_checks(tmp_path, monkeypatch):
    from hybrid_helpers import write_docx
    from src.results.metadata import read_bundle_metadata
    from src.results.report import read_report, report_path
    monkeypatch.setattr(interface_api, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(interface_api, "RESULTS_PUBLISH_TOKEN", "")
    en = write_docx(tmp_path / "en.docx", [(1, "Account Overview", "English original"), (2, "Exclusive Operation", "Only English")])
    ar = write_docx(tmp_path / "ar.docx", [(1, "حساب Account Overview", "الأصل العربي")])
    form = FORM | {"processing_mode": "hybrid", "output_format": "pio", "created_by": "Author", "country_code": "400", "inst_code": "1", "bank_map_code": "CAP"}
    with patch("interface_api.subprocess.run", side_effect=_run_hybrid_cli), patch("interface_api.check_translation_ready", side_effect=AssertionError("Not needed eagerly")):
        with TestClient(interface_api.app) as client:
            response = client.post("/compile", data=form, files={"english_file": (en.name, en.read_bytes()), "arabic_file": (ar.name, ar.read_bytes())})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["compilation_mode"] == "hybrid"
    assert body["summary"]["source_sections"] == 3
    assert body["summary"]["unmatched_intents"] == 1
    bundle = tmp_path / "output" / "spool" / f"{body['job_id']}.zip"
    assert bundle.exists() and report_path(bundle).exists()
    assert read_report(bundle, read_bundle_metadata(bundle))
    assert not (tmp_path / "output" / "work" / body["job_id"]).exists()


def test_hybrid_api_failed_generation_retains_all_sections_and_returns_actionable_report(tmp_path, monkeypatch):
    from hybrid_helpers import write_docx
    from main import main
    monkeypatch.setattr(interface_api, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(interface_api, "RESULTS_PUBLISH_TOKEN", "")
    en = write_docx(tmp_path / "en.docx", [(1, "Only English", "English answer")])
    form = FORM | {"processing_mode": "hybrid", "output_format": "pio", "created_by": "Author", "country_code": "400", "inst_code": "1", "bank_map_code": "CAP"}

    def run(command, **kwargs):
        with patch("main.validate_selection", return_value={"console": {}}), patch("src.faq.hybrid.Translator", side_effect=TranslationError("Model unavailable")):
            return SimpleNamespace(returncode=main(command[2:]))
    with patch("interface_api.subprocess.run", side_effect=run), patch("interface_api.publish_bundle") as publish:
        with TestClient(interface_api.app) as client:
            response = client.post("/compile", data=form, files={"english_file": (en.name, en.read_bytes())})
    assert response.status_code == 422, response.text
    body = response.json()
    assert body["processing_report"]["summary"]["all_source_sections_accounted_for"] is True
    assert body["processing_report"]["sections"][0]["answers"]["1"]["origin"] == "translation_failed"
    assert (tmp_path / "output" / "failed" / f"{body['job_id']}.processing.json").exists()
    publish.assert_not_called()


def test_hybrid_api_rejects_stale_review_without_starting_compilation(tmp_path):
    from hybrid_helpers import write_docx
    en = write_docx(tmp_path / "en.docx", [(1, "Only English", "English")])
    form = FORM | {"processing_mode": "hybrid", "output_format": "pio", "created_by": "Author", "country_code": "400", "inst_code": "1", "bank_map_code": "CAP", "hybrid_document_hashes": '{"2":"old"}'}
    with patch("interface_api.subprocess.run") as run:
        with TestClient(interface_api.app) as client:
            response = client.post("/compile", data=form, files={"english_file": (en.name, en.read_bytes())})
    assert response.status_code == 400
    run.assert_not_called()


@pytest.mark.parametrize("interruption, expected_status", [("timeout", 504), ("unexpected_exit", 500)])
def test_hybrid_api_retains_inventory_checkpoint_after_interruption(tmp_path, monkeypatch, interruption, expected_status):
    import subprocess
    from hybrid_helpers import write_docx
    from main import main
    monkeypatch.setattr(interface_api, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(interface_api, "RESULTS_PUBLISH_TOKEN", "")
    en = write_docx(tmp_path / "en.docx", [(1, "First topic", "First answer"), (2, "Second topic", "Second answer")])
    form = FORM | {"processing_mode": "hybrid", "output_format": "pio", "created_by": "Author", "country_code": "400", "inst_code": "1", "bank_map_code": "CAP"}
    def run(command, **kwargs):
        with patch("main.validate_selection", return_value={"console": {}}), patch("src.faq.hybrid.Translator", side_effect=KeyboardInterrupt):
            try:
                main(command[2:])
            except KeyboardInterrupt:
                if interruption == "timeout":
                    raise subprocess.TimeoutExpired(command, timeout=3600)
                return SimpleNamespace(returncode=1)
        raise AssertionError("Test compiler was not interrupted")
    with patch("interface_api.subprocess.run", side_effect=run), patch("interface_api.publish_bundle") as publish:
        with TestClient(interface_api.app) as client:
            response = client.post("/compile", data=form, files={"english_file": (en.name, en.read_bytes())})
    assert response.status_code == expected_status, response.text
    body = response.json()
    report = body["processing_report"]
    assert report["status"] == "interrupted"
    assert len(report["sections"]) == 2
    assert all(row["answers"]["1"]["origin"] == "pending_translation" for row in report["sections"])
    retained = tmp_path / "output" / "failed" / f"{body['job_id']}.processing.json"
    assert json.loads(retained.read_text(encoding="utf-8")) == report
    assert not list((tmp_path / "output" / "jobs").glob("*.zip"))
    publish.assert_not_called()


FORM = {
    "product": "BANKBI",
    "console_id": "2002",
    "sub_console_id": "32",
    "lang": "2",
    "answers_to": "OTH",
    "gen_questions": "false",
}


@pytest.mark.parametrize("hybrid", [True, False])
def test_background_submission_accepts_valid_upload_without_waiting_or_checking_argos(tmp_path, monkeypatch, hybrid):
    from hybrid_helpers import write_docx
    monkeypatch.setattr(interface_api, "PROJECT_ROOT", tmp_path)
    source = write_docx(tmp_path / "manual.docx", [(1, "Example", "Original answer")])
    form = FORM | {"background": "true", "translate": str(not hybrid).lower(), "processing_mode": "hybrid" if hybrid else "single",
                   "output_format": "pio", "created_by": "Author", "country_code": "400", "inst_code": "1", "bank_map_code": "CAP"}
    slot = "english_file" if hybrid else "file"
    with patch("interface_api.post_snapshot", return_value=False), patch("interface_api.check_translation_ready") as ready, patch("interface_api.subprocess.run") as run:
        response = TestClient(interface_api.app).post("/compile", data=form, files={slot: (source.name, source.read_bytes())})
    assert response.status_code == 202, response.text
    job_id = response.json()["job_id"]
    assert response.json()["portal_url"].endswith(f"/results/{job_id}")
    directory = tmp_path / "output" / "compilations" / job_id
    job = json.loads((directory / "request.json").read_text(encoding="utf-8"))
    assert "--portal-preview" in job["command"] and "--english-in" in job["command"]
    assert next((directory / "inputs").rglob("*.docx")).read_bytes() == source.read_bytes()
    ready.assert_not_called()
    run.assert_not_called()
    invalid = TestClient(interface_api.app).post("/compile", data=form, files={slot: ("invalid.docx", b"not zip")})
    assert invalid.status_code == 400


@pytest.mark.parametrize("fail", [True, False])
def test_background_worker_retries_publication_without_recompiling(tmp_path, monkeypatch, fail):
    from src.compilation_queue import CompilationWorker
    from hybrid_helpers import write_docx, fake_translator
    from main import main
    monkeypatch.setattr(interface_api, "PROJECT_ROOT", tmp_path)
    source = write_docx(tmp_path / "manual.docx", [(1, "Example", "Original answer")])
    form = FORM | {"background": "true", "processing_mode": "hybrid", "output_format": "pio", "created_by": "Author", "country_code": "400", "inst_code": "1", "bank_map_code": "CAP"}
    with patch("interface_api.post_snapshot", return_value=False):
        response = TestClient(interface_api.app).post("/compile", data=form, files={"english_file": (source.name, source.read_bytes())})
    assert response.status_code == 202
    directory = tmp_path / "output" / "compilations" / response.json()["job_id"]
    worker = CompilationWorker(tmp_path, "http://results.test", "test-token")

    def model(lang, **kwargs):
        if fail:
            raise TranslationError("Model unavailable")
        return fake_translator(lang)

    class Process:
        def __init__(self, command, **kwargs):
            with patch("main.validate_selection", return_value={"console": {}}), patch("src.faq.hybrid.Translator", side_effect=model):
                self.returncode = main(command[2:])
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def poll(self):
            return self.returncode

    from src.results.publisher import PublicationError
    publish_results = [PublicationError("offline"), {}] if not fail else None
    with patch("src.compilation_queue.subprocess.Popen", side_effect=Process) as run, patch("src.compilation_queue.publish_bundle", side_effect=publish_results) as publish, patch("src.compilation_queue.post_snapshot", side_effect=[True, False, True] if fail else None) as post:
        worker.run_job(directory)
        outcome = json.loads((directory / "outcome.json").read_text(encoding="utf-8"))
        if fail:
            assert outcome["status"] == "partial"
            assert outcome["rows"][0]["answers"] == {"2": "Original answer"}
            assert not list(directory.rglob("*.zip"))
        else:
            assert Path(outcome["bundle"]).is_file()
        worker.run_job(directory)
        assert run.call_count == 1
        assert publish.call_count == (0 if fail else 2)
    assert directory.exists() == fail


def test_worker_restarts_once_on_windows_file_conflict_and_retains_interrupted_report(tmp_path):
    import uuid
    from contextlib import nullcontext
    from src.compilation_queue import CompilationWorker, queue_path
    from src.results.compilation import validate_snapshot, write_snapshot
    from hybrid_helpers import compile_fixture

    result, _ = compile_fixture(tmp_path)
    checkpoint = result["report"]
    job_id = checkpoint["job_id"]
    checkpoint.update(status="processing", bundle_sha256=None)
    worker = CompilationWorker(tmp_path, "http://results.test", "test-token")
    directory = queue_path(worker.queue / job_id)
    inputs = directory / "inputs"
    inputs.mkdir(parents=True)
    write_snapshot(directory / "request.json", {"filename": "example.docx", "command": ["compiler", "--out", "unused", "--jobs-dir", "unused"]})

    def interrupted_process(command, **kwargs):
        work = Path(command[command.index("--out") + 1])
        work.mkdir(parents=True)
        write_snapshot(work / "processing_report.json", checkpoint)
        write_snapshot(work / "compilation_error.json", {"code": "windows_file_conflict", "detail": "Windows denied an update"})
        process = SimpleNamespace(returncode=2, poll=lambda: 2)
        return nullcontext(process)

    publications = []
    def post(url, token, snapshot, **kwargs):
        publications.append(validate_snapshot(snapshot, job_id))
        return True

    with patch("src.compilation_queue.subprocess.Popen", side_effect=interrupted_process) as run, patch("src.compilation_queue.post_snapshot", side_effect=post):
        worker.run_job(directory)
        assert inputs.exists() and not (directory / "outcome.json").exists()
        worker.run_job(directory)
    assert run.call_count == 2 and directory.exists()
    assert publications[-1]["status"] == "failed"
    report_path = tmp_path / "output" / "failed" / f"{job_id}.processing.json"
    assert json.loads(report_path.read_text(encoding="utf-8")) == publications[-1]["report"]
    assert publications[-1]["report"]["status"] == "interrupted"


@pytest.fixture(autouse=True)
def oracle_product_options(monkeypatch):
    bankbi_consoles = [
        {
            "id": 1002,
            "console_code": 1,
            "utility_code": 2,
            "desc_eng": "ETL Management Center",
            "desc_nat": "ETL",
        },
        {
            "id": 2002,
            "console_code": 2,
            "utility_code": 2,
            "desc_eng": "Engines Utilities",
            "desc_nat": "Engines",
        },
    ]
    bankbi_subconsoles = {
        1002: [
            {
                "id": 3,
                "console_id": 1002,
                "console_code": 1,
                "utility_code": 2,
                "desc_eng": "Scheduling",
                "desc_nat": "Scheduling",
            }
        ],
        2002: [
            {
                "id": 32,
                "console_id": 2002,
                "console_code": 2,
                "utility_code": 2,
                "desc_eng": "Risk Appetite",
                "desc_nat": "Risk Appetite",
            }
        ],
    }
    bpm_consoles = [
        {
            "id": 1,
            "desc_eng": "Collection Suite",
            "desc_nat": "Collection Suite",
        },
        {
            "id": 6,
            "desc_eng": "Cheques Management",
            "desc_nat": "Cheques Management",
        },
    ]
    bpm_subconsoles = {
        1: [
            {
                "id": 3,
                "console_id": 1,
                "desc_eng": "Remedial",
                "desc_nat": "Remedial",
            }
        ],
        6: [],
    }
    monkeypatch.setattr(
        products_module,
        "fetch_oracle_consoles",
        lambda source: [
            dict(item)
            for item in (
                bankbi_consoles
                if source["adapter"] == "pio_utilities"
                else bpm_consoles
            )
        ],
    )
    monkeypatch.setattr(
        products_module,
        "fetch_oracle_subconsoles",
        lambda source, console_id: [
            dict(item)
            for item in (
                bankbi_subconsoles
                if source["adapter"] == "pio_utilities"
                else bpm_subconsoles
            ).get(console_id, [])
        ],
    )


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


def _compile(client, form=FORM):
    return client.post(
        "/compile",
        data=form,
        files={"file": ("manual.docx", b"PK\x03\x04source", "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
    )


def test_term_analysis_is_document_bound_offline_and_does_not_compile():
    source = docx_bytes("Use the FutureDesk Collections® application.", "Add Flag")
    with patch("interface_api.subprocess.run") as run, patch("src.terminology.request_json") as model:
        with TestClient(interface_api.app) as client:
            response = client.post("/translation/terms", files={"file": ("manual.docx", source)})
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["document_sha256"] == hashlib.sha256(source).hexdigest()
    assert "FutureDesk Collections®" in [item["text"] for item in data["candidates"]]
    assert "approved_terms" not in data
    run.assert_not_called()
    model.assert_not_called()


def test_term_analysis_ai_failure_keeps_manual_and_offline_review_available():
    from src.llm.structured import ModelResponseError

    source = docx_bytes("Use FutureDesk®.")
    with patch("src.terminology.request_json", side_effect=ModelResponseError("model request timed out")):
        with TestClient(interface_api.app) as client:
            response = client.post("/translation/terms", files={"file": ("manual.docx", source)}, data={"use_ai": "true"})
    assert response.status_code == 200
    assert response.json()["warnings"]
    assert response.json()["candidates"]


def test_term_analysis_rejects_invalid_and_oversized_uploads(monkeypatch):
    with TestClient(interface_api.app) as client:
        assert client.post("/translation/terms", files={"file": ("manual.txt", b"text")}).status_code == 400
        assert client.post("/translation/terms", files={"file": ("manual.docx", b"invalid")}).status_code == 400
        monkeypatch.setattr(interface_api, "MAX_DOCX_BYTES", 2)
        assert client.post("/translation/terms", files={"file": ("manual.docx", b"toolarge")}).status_code == 413


def test_compile_passes_only_explicit_reviewed_names_and_audits_them(tmp_path, monkeypatch):
    from src.results.metadata import read_bundle_metadata

    monkeypatch.setattr(interface_api, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(interface_api, "RESULTS_PUBLISH_TOKEN", "")
    source = docx_bytes("Use the FutureDesk Collections® application.")
    digest = hashlib.sha256(source).hexdigest()
    form = FORM | {
        "output_format": "pio", "translate": "true", "created_by": "Author", "country_code": "400", "inst_code": "1", "bank_map_code": "CAP",
        "preserve_terms": json.dumps(["FutureDesk Collections®"]), "terminology_document_sha256": digest,
    }
    captured = []

    def run(command, **kwargs):
        terms_file = Path(command[command.index("--preserve-terms-file") + 1])
        captured.extend(json.loads(terms_file.read_text(encoding="utf-8")))
        return _successful_subprocess(command, **kwargs)

    with patch("interface_api.check_translation_ready"), patch("interface_api.subprocess.run", side_effect=run):
        with TestClient(interface_api.app) as client:
            response = client.post("/compile", data=form, files={"file": ("manual.docx", source)})
    assert response.status_code == 200, response.text
    assert captured == ["FutureDesk Collections®"]
    bundle = tmp_path / "output" / "spool" / f"{response.json()['job_id']}.zip"
    assert read_bundle_metadata(bundle)["terminology"] == {
        "source_sha256": digest, "approved_terms": captured, "policy": "user_approved",
    }


@pytest.mark.parametrize("change", [
    {"terminology_document_sha256": "0" * 64},
    {"terminology_document_sha256": ""},
    {"preserve_terms": '["NotInThisDocument"]'},
    {"preserve_terms": '"not an array"'},
    {"preserve_terms": "bad JSON"},
    {"translate": "false"},
])
def test_compile_rejects_stale_invalid_or_unrequested_name_approval(change):
    source = docx_bytes("Use FutureDesk®.")
    form = FORM | {
        "output_format": "pio", "translate": "true", "created_by": "Author", "country_code": "400", "inst_code": "1", "bank_map_code": "CAP",
        "preserve_terms": '["FutureDesk®"]', "terminology_document_sha256": hashlib.sha256(source).hexdigest(),
    } | change
    with patch("interface_api.check_translation_ready"), patch("interface_api.subprocess.run") as run:
        with TestClient(interface_api.app) as client:
            response = client.post("/compile", data=form, files={"file": ("manual.docx", source)})
    assert response.status_code == 400, response.text
    run.assert_not_called()


@pytest.mark.parametrize("database,status", [("oracle", "ACTIVE"), ("sql_server", "DRAFT"), ("oracle", "INACTIVE")])
def test_compile_pio_options_and_forced_binary_assets(tmp_path, monkeypatch, database, status):
    monkeypatch.setattr(interface_api, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(interface_api, "RESULTS_PUBLISH_TOKEN", "")
    form = FORM | {
        "output_format": "pio", "image_mode": "base64",
        "package_database": database, "created_by": "Test author",
        "country_code": "400", "inst_code": "1", "bank_map_code": "CAP",
    }
    if status != "ACTIVE":
        form["intent_status"] = status
    with patch("interface_api.subprocess.run", side_effect=_successful_subprocess) as run:
        with TestClient(interface_api.app) as client:
            response = _compile(client, form)
    assert response.status_code == 200
    assert response.json()["image_mode"] == "assets"
    assert response.json()["output_format"] == "pio"
    command = run.call_args.args[0]
    for flag, expected in (
        ("--output-format", "pio"), ("--image-mode", "assets"),
        ("--package-database", database), ("--intent-status", status),
        ("--package-name", "manual"), ("--created-by", "Test author"),
        ("--country-code", "400"), ("--inst-code", "1"), ("--bank-map-code", "CAP"),
    ):
        assert command[command.index(flag) + 1] == expected


@pytest.mark.parametrize("change", [
    {"created_by": ""}, {"country_code": ""}, {"inst_code": "-1"},
    {"bank_map_code": ""}, {"package_database": "unknown"}, {"intent_status": "unknown"},
    {"lang": "1", "answers_to": "OTH"}, {"output_format": "unknown"},
])
def test_compile_pio_rejects_invalid_metadata_before_subprocess(change):
    form = FORM | {"output_format": "pio", "created_by": "Author", "country_code": "400", "inst_code": "1", "bank_map_code": "CAP"} | change
    with patch("interface_api.subprocess.run") as run:
        with TestClient(interface_api.app) as client:
            response = _compile(client, form)
    assert response.status_code in (400, 422)
    run.assert_not_called()


def test_translation_flag_and_readiness_fail_closed(tmp_path, monkeypatch):
    monkeypatch.setattr(interface_api, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(interface_api, "RESULTS_PUBLISH_TOKEN", "")
    form = FORM | {"output_format": "pio", "translate": "true", "created_by": "Author", "country_code": "400", "inst_code": "1", "bank_map_code": "CAP"}
    with TestClient(interface_api.app) as client:
        with patch("interface_api.check_translation_ready", side_effect=TranslationError("Model not installed")), patch("interface_api.subprocess.run") as run:
            response = _compile(client, form)
            assert response.status_code == 503
            assert "Model not installed" in response.json()["detail"]
            run.assert_not_called()
        with patch("interface_api.check_translation_ready") as check, patch("interface_api.subprocess.run", side_effect=_successful_subprocess) as run:
            response = _compile(client, form)
            assert response.status_code == 200
            assert response.json()["translated"] is True
            assert response.json()["source_language"] == 2
            assert response.json()["content_languages"] == [1, 2]
            assert response.json()["translation_status"] == "complete"
            from src.results.metadata import read_bundle_metadata
            spool = tmp_path / "output" / "spool" / f"{response.json()['job_id']}.zip"
            assert read_bundle_metadata(spool)["source_language"] == 2
            check.assert_called_once_with(2)
            assert "--translate" in run.call_args.args[0]
            assert run.call_args.args[0][run.call_args.args[0].index("--translation-fallback") + 1] == "none"
        with patch("interface_api.subprocess.run") as run:
            response = _compile(client, FORM | {"translate": "true"})
            assert response.status_code == 400
            run.assert_not_called()


def test_compile_passes_explicit_local_model_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr(interface_api, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(interface_api, "RESULTS_PUBLISH_TOKEN", "")
    form = FORM | {
        "output_format": "pio", "translate": "true", "translation_fallback": "lmstudio",
        "created_by": "Author", "country_code": "400", "inst_code": "1", "bank_map_code": "CAP",
        "lm_base": "http://localhost:1234/v1", "lm_model": "local-translation-model",
    }
    with patch("interface_api.check_translation_ready"), patch("interface_api.subprocess.run", side_effect=_successful_subprocess) as run:
        with TestClient(interface_api.app) as client:
            assert _compile(client, form).status_code == 200
    command = run.call_args.args[0]
    assert command[command.index("--translation-fallback") + 1] == "lmstudio"
    assert command[command.index("--lm-model") + 1] == "local-translation-model"


@pytest.mark.parametrize("change", [
    {"translation_fallback": "cloud"}, {"translation_fallback": "lmstudio", "translate": "false"},
])
def test_compile_rejects_invalid_or_unrequested_fallback(change):
    with patch("interface_api.subprocess.run") as run:
        with TestClient(interface_api.app) as client:
            response = _compile(client, FORM | change)
    assert response.status_code == 400
    run.assert_not_called()


def test_translation_runtime_failure_returns_clear_error_and_never_publishes(tmp_path, monkeypatch):
    monkeypatch.setattr(interface_api, "PROJECT_ROOT", tmp_path)
    form = FORM | {"output_format": "pio", "translate": "true", "created_by": "Author", "country_code": "400", "inst_code": "1", "bank_map_code": "CAP"}

    def failed(command, **kwargs):
        work = Path(command[command.index("--out") + 1])
        work.mkdir(parents=True)
        (work / "compilation_error.json").write_text('{"detail":"Translated phrase exceeds field limit"}')
        return SimpleNamespace(returncode=2)

    with patch("interface_api.check_translation_ready"), patch("interface_api.subprocess.run", side_effect=failed), patch("interface_api.publish_bundle") as publish:
        with TestClient(interface_api.app) as client:
            response = _compile(client, form)
    assert response.status_code == 422
    assert response.json()["detail"] == "Translated phrase exceeds field limit"
    publish.assert_not_called()


def test_translation_status_does_not_change_compiler_health():
    status = {"directions": {"en-ar": {"ready": False, "error": "Model unavailable"}}}
    with patch("interface_api.translation_status", return_value=status):
        with TestClient(interface_api.app) as client:
            assert client.get("/translation/status").json() == status
            assert client.get("/health").status_code == 200


def test_static_product_console_and_subconsole_options():
    with TestClient(interface_api.app) as client:
        products_response = client.get("/options/product")
        consoles_response = client.get("/options/console/BANKBI")
        subconsoles_response = client.get("/options/subconsole/BANKBI/2002")
        bpm_response = client.get("/options/console/BPM")
        bpm_subconsoles = client.get("/options/subconsole/BPM/1")
        bpm_without_subconsoles = client.get("/options/subconsole/BPM/6")
        health_response = client.get("/health")

    assert products_response.status_code == 200
    products = {item["id"]: item for item in products_response.json()["products"]}
    assert products["BANKBI"]["enabled"] is True
    assert products["BANKBI"]["options_source"] == "oracle"
    assert products["BPM"]["enabled"] is True
    assert products["BPM"]["disabled_reason"] is None
    assert [item["id"] for item in consoles_response.json()["consoles"]] == [
        1002,
        2002,
    ]
    assert consoles_response.json()["consoles"][1]["console_code"] == 2
    assert consoles_response.json()["consoles"][1]["utility_code"] == 2
    assert [item["id"] for item in subconsoles_response.json()["subconsoles"]] == [32]
    assert bpm_response.json()["product"]["enabled"] is True
    assert [item["id"] for item in bpm_response.json()["consoles"]] == [1, 6]
    assert "console_code" not in bpm_response.json()["consoles"][0]
    assert [item["id"] for item in bpm_subconsoles.json()["subconsoles"]] == [3]
    assert bpm_without_subconsoles.json()["subconsoles"] == []
    assert health_response.json() == {"status": "healthy", "compiler": "ready"}


def test_compile_rejects_unknown_and_mismatched_product_selections():
    cases = [
        ({**FORM, "product": "OTHER"}, 404, "unknown product"),
        ({**FORM, "sub_console_id": "3"}, 400, "does not belong"),
        ({**FORM, "image_mode": "other"}, 400, "image_mode"),
        (
            {
                **FORM,
                "product": "BPM",
                "console_id": "1",
                "sub_console_id": "0",
            },
            400,
            "does not belong",
        ),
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


def test_bankbi_options_health_and_compile_fail_closed_when_oracle_is_unavailable(
    monkeypatch,
):
    def unavailable(_source):
        raise ProductOptionsError("database unavailable")

    monkeypatch.setattr(products_module, "fetch_oracle_consoles", unavailable)
    with (
        patch("interface_api.subprocess.run") as run,
        TestClient(interface_api.app) as client,
    ):
        products = client.get("/options/product")
        consoles = client.get("/options/console/BANKBI")
        health = client.get("/health")
        compile_response = _compile(client)

    assert products.status_code == 200
    assert consoles.status_code == 503
    assert consoles.json()["detail"] == (
        "BANKBI console options are unavailable: database unavailable"
    )
    assert health.status_code == 503
    assert health.json()["status"] == "unhealthy"
    assert health.json()["error"] == (
        "BANKBI console options are unavailable: database unavailable"
    )
    assert compile_response.status_code == 503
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
    assert command[command.index("--console") + 1] == "2002"
    assert command[command.index("--sub-console") + 1] == "32"
    assert command[command.index("--image-mode") + 1] == "assets"
    assert "--country" not in command
    assert "--inst" not in command
    assert "--bank-map" not in command
    assert "--shard-size-mb" not in command
    assert not (tmp_path / "output" / "work" / body["job_id"]).exists()
    assert not (tmp_path / "output" / "jobs" / body["job_id"]).exists()
    assert not (tmp_path / "output" / "jobs" / f"{body['job_id']}.zip").exists()


def test_compile_accepts_bpm_direct_console_and_zero_subconsole(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(interface_api, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(interface_api, "RESULTS_PUBLISH_TOKEN", "")
    commands = []

    def successful_subprocess(command, **kwargs):
        commands.append(command)
        return _successful_subprocess(command, **kwargs)

    form = {
        **FORM,
        "product": "BPM",
        "console_id": "6",
        "sub_console_id": "0",
        "image_mode": "base64",
    }
    with (
        patch("interface_api.subprocess.run", side_effect=successful_subprocess),
        TestClient(interface_api.app) as client,
    ):
        response = _compile(client, form)

    assert response.status_code == 200
    command = commands[0]
    assert command[command.index("--product") + 1] == "BPM"
    assert command[command.index("--console") + 1] == "6"
    assert command[command.index("--sub-console") + 1] == "0"
    assert command[command.index("--image-mode") + 1] == "base64"
    assert response.json()["image_mode"] == "base64"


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
