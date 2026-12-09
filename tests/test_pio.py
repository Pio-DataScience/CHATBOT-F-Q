import base64
import hashlib
import json
import uuid
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

from main import main
from src.results.exporter import create_job_bundle
from src.results.pio import (
    export_pio_job, pio_options, validate_manifest, validate_intents,
)


@pytest.fixture
def pio_input(tmp_path):
    source = tmp_path / "Example.docx"
    source.write_bytes(b"PK-test-document")
    image = b"\x89PNG\r\n\x1a\nexample"
    # Uppercase media type, a header parameter and payload whitespace must
    # normalize to the original binary bytes rather than Base64 text files.
    encoded = base64.b64encode(image).decode()
    uri = "data:IMAGE/PNG;charset=utf-8;BASE64," + encoded[:8] + "\n" + encoded[8:]
    items = [
        {"slug": "same-heading", "heading": "Example topic", "level": 2,
         "fragment_html": f'<div class="faq-a"><p>Answer</p><img src="{uri}"><img src="{uri}"></div>'},
        {"slug": "same-heading", "heading": "Example topic", "level": 2,
         "fragment_html": "<div class='faq-a'><p>Second answer</p></div>"},
    ]
    rows = [{**{key: item[key] for key in ("slug", "heading", "level")}, "alternatives": ["How does this work?"]} for item in items]
    metadata = {"console": 2002, "subconsole": 32, "lang": 2}
    options = pio_options(filename=source.name, created_by="Author", country_code=400, inst_code=1, bank_map_code="CAP")
    return source, items, rows, metadata, options, image


@pytest.mark.parametrize("database", ["oracle", "sql_server"])
@pytest.mark.parametrize("status", ["ACTIVE", "DRAFT", "INACTIVE"])
def test_pio_export_exact_shape_and_binary_assets(tmp_path, pio_input, database, status):
    source, items, rows, metadata, options, image = pio_input
    options = pio_options(filename=source.name, created_by="Author", country_code=400, inst_code=1, bank_map_code="CAP", package_database=database, intent_status=status)
    job_id = uuid.uuid4().hex
    root = tmp_path / job_id
    intents = export_pio_job(root, source, items, rows, metadata, job_id, options)
    manifest = json.loads((root / "manifest.json").read_text("utf-8"))
    assert manifest["format"] == "pio-chatbot-faq"
    assert manifest["format_version"] == 1
    assert manifest["name"] == "Example"
    assert manifest["source"] == {"database": database, "schema": "UNI_REPOS" if database == "oracle" else "", "country_code": 400, "inst_code": 1, "bank_map_code": "CAP"}
    assert manifest["counts"] == {"intents": 2, "phrases": 4, "answers": 2, "assets": 1}
    assert [i["status"] for i in intents] == [status, status]
    assert len({i["key"] for i in intents}) == 2  # duplicate headings are distinct
    assert intents[0]["title_en"] == "Example topic"
    digest = hashlib.sha256(image).hexdigest()
    assert f'cb-asset-sha:{digest}' in intents[0]["answers"]["2"]
    assert "base64," not in intents[0]["answers"]["2"]
    assert (root / f"assets/{digest}.png").read_bytes() == image
    assert not (root / "source").exists()
    assert not (root / "complete").exists()
    assert [json.loads(line) for line in (root / "intents.jsonl").read_text("utf-8").splitlines()] == intents
    for path, entry in manifest["files"].items():
        payload = (root / path).read_bytes()
        assert entry == {"sha256": hashlib.sha256(payload).hexdigest(), "size": len(payload)}
    validate_manifest(manifest)
    validate_intents(intents, manifest)
    with zipfile.ZipFile(create_job_bundle(root)) as archive:
        assert set(archive.namelist()) == {"manifest.json", *manifest["files"]}


def test_recompiling_produces_fresh_keys_and_arabic_mapping(tmp_path, pio_input):
    source, items, rows, metadata, options, _ = pio_input
    metadata["lang"] = 1
    outputs = []
    for _ in range(2):
        job_id = uuid.uuid4().hex
        outputs.append(export_pio_job(tmp_path / job_id, source, items, rows, metadata, job_id, options))
    assert {i["key"] for i in outputs[0]}.isdisjoint(i["key"] for i in outputs[1])
    assert outputs[0][0]["title_en"] is None
    assert set(outputs[0][0]["answers"]) == {"1"}
    assert outputs[0][0]["phrases"][0]["lang"] == 1


def test_pio_without_images_omits_asset_directory(tmp_path, pio_input):
    source, items, rows, metadata, options, _ = pio_input
    items[0]["fragment_html"] = "<div class='faq-a'><p>Text only</p></div>"
    job_id = uuid.uuid4().hex
    root = tmp_path / job_id
    export_pio_job(root, source, items, rows, metadata, job_id, options)
    manifest = json.loads((root / "manifest.json").read_text("utf-8"))
    assert manifest["counts"]["assets"] == 0
    assert set(manifest["files"]) == {"intents.jsonl"}
    assert not (root / "assets").exists()


@pytest.mark.parametrize("lang", [1, 2])
def test_bilingual_export_has_correct_counts_and_one_set_of_assets(tmp_path, pio_input, lang):
    from tests_translation_helper import fake_translator

    source, items, rows, metadata, options, _ = pio_input
    metadata["lang"] = lang
    job_id = uuid.uuid4().hex
    root = tmp_path / job_id
    intents = export_pio_job(root, source, items, rows, metadata, job_id, options, translator=fake_translator(lang))
    manifest = json.loads((root / "manifest.json").read_text("utf-8"))
    assert manifest["counts"] == {"intents": 2, "phrases": 8, "answers": 4, "assets": 1}
    assert all(set(intent["answers"]) == {"1", "2"} for intent in intents)
    validate_intents(intents, manifest)
    with zipfile.ZipFile(create_job_bundle(root)) as archive:
        assert "manifest.json" in archive.namelist()
        assert "intents.jsonl" in archive.namelist()


def test_failed_translation_does_not_publish_a_partial_job(tmp_path, pio_input):
    from src.translation import TranslationError
    from tests_translation_helper import fake_translator

    source, items, rows, metadata, options, _ = pio_input
    job_id = uuid.uuid4().hex
    tr = fake_translator(2)
    with patch.object(tr, "html", side_effect=TranslationError("model failure")):
        with pytest.raises(TranslationError):
            export_pio_job(tmp_path / job_id, source, items, rows, metadata, job_id, options, translator=tr)
    assert not (tmp_path / job_id).exists()
    assert not (tmp_path / f"{job_id}.zip").exists()


def test_cli_missing_tenant_rejected_before_lookup_or_conversion():
    with patch("main.validate_selection") as lookup, patch("main.convert_docx_to_html") as convert:
        with pytest.raises(SystemExit) as exc:
            main(["--console", "2002", "--sub-console", "32", "--output-format", "pio"])
    assert exc.value.code == 2
    lookup.assert_not_called()
    convert.assert_not_called()


@pytest.mark.parametrize("change", [
    {"created_by": ""}, {"country_code": None}, {"country_code": True},
    {"inst_code": -1}, {"bank_map_code": ""}, {"package_database": "other"},
    {"intent_status": "other"},
])
def test_pio_input_validation(change):
    arguments = dict(filename="manual.docx", created_by="Author", country_code=400, inst_code=1, bank_map_code="CAP")
    with pytest.raises(ValueError):
        pio_options(**(arguments | change))


def test_cli_selects_pio_and_forces_assets(tmp_path, pio_input):
    source, items, _, _, _, _ = pio_input
    with (
        patch("main.validate_selection", return_value={"console": {}}),
        patch("main.convert_docx_to_html", return_value="unused"),
        patch("main.split_into_faq_items", return_value=items),
    ):
        job_id = uuid.uuid4().hex
        assert main([
            "--in", str(source), "--out", str(tmp_path / "work"),
            "--jobs-dir", str(tmp_path / "jobs"), "--job-id", job_id,
            "--console", "2002", "--sub-console", "32", "--output-format", "pio",
            "--image-mode", "base64", "--created-by", "Author", "--country-code", "400",
            "--inst-code", "1", "--bank-map-code", "CAP", "--intent-status", "DRAFT",
        ]) == 0
    manifest = json.loads((tmp_path / "jobs" / job_id / "manifest.json").read_text("utf-8"))
    assert manifest["counts"]["assets"] == 1
    assert b'"status": "DRAFT"' in (tmp_path / "jobs" / job_id / "intents.jsonl").read_bytes()


def test_cli_translation_rejects_v2_and_preflights_before_conversion(tmp_path):
    from src.translation import TranslationError

    with patch("main.validate_selection") as lookup:
        with pytest.raises(SystemExit):
            main(["--console", "1", "--sub-console", "1", "--translate"])
        lookup.assert_not_called()
    with (
        patch("main.validate_selection", return_value={"console": {}}),
        patch("main.Translator", side_effect=TranslationError("Model unavailable")),
        patch("main.convert_docx_to_html") as convert,
    ):
        result = main([
            "--console", "1", "--sub-console", "1", "--translate", "--output-format", "pio",
            "--created-by", "Author", "--country-code", "400", "--inst-code", "1",
            "--bank-map-code", "CAP", "--out", str(tmp_path / "work"),
        ])
    assert result == 2
    convert.assert_not_called()
    assert "Model unavailable" in (tmp_path / "work/compilation_error.json").read_text()


def test_cli_translation_exports_both_languages(tmp_path, pio_input):
    from tests_translation_helper import fake_translator

    source, items, _, _, _, _ = pio_input
    job_id = uuid.uuid4().hex
    with (
        patch("main.validate_selection", return_value={"console": {}}),
        patch("main.Translator", return_value=fake_translator(2)) as translation,
        patch("main.convert_docx_to_html", return_value="unused"),
        patch("main.split_into_faq_items", return_value=items),
    ):
        assert main([
            "--in", str(source), "--out", str(tmp_path / "work"),
            "--jobs-dir", str(tmp_path / "jobs"), "--job-id", job_id,
            "--console", "2002", "--sub-console", "32", "--output-format", "pio",
            "--translate", "--created-by", "Author", "--country-code", "400",
            "--inst-code", "1", "--bank-map-code", "CAP",
        ]) == 0
    translation.assert_called_once_with(2)
    with zipfile.ZipFile(tmp_path / "jobs" / f"{job_id}.zip") as archive:
        manifest = json.loads(archive.read("manifest.json"))
        assert manifest["counts"] == {"intents": 2, "phrases": 4, "answers": 4, "assets": 1}


def test_cli_does_not_claim_complete_language_output_for_a_document_without_headings(tmp_path, pio_input):
    source, _, _, _, _, _ = pio_input
    job_id = uuid.uuid4().hex
    with patch("main.validate_selection", return_value={"console": {}}), patch("main.convert_docx_to_html", return_value="<p>No headings</p>"):
        result = main([
            "--in", str(source), "--out", str(tmp_path / "work"),
            "--jobs-dir", str(tmp_path / "jobs"), "--job-id", job_id,
            "--console", "2002", "--sub-console", "32", "--output-format", "pio",
            "--created-by", "Author", "--country-code", "400", "--inst-code", "1", "--bank-map-code", "CAP",
        ])
    assert result == 2
    assert "no supported headings" in (tmp_path / "work/compilation_error.json").read_text()
    assert not (tmp_path / "jobs" / f"{job_id}.zip").exists()


def test_cli_names_are_source_bound_protected_and_audited_without_changing_pio_v1(tmp_path, pio_input):
    from src.results.metadata import bundle_sha256, read_bundle_metadata
    from src.terminology import PLACEHOLDER_RE
    from tests_translation_helper import fake_translator

    source, *_ = pio_input
    terms_file = tmp_path / "names.json"
    terms_file.write_text('["FutureDesk Pro"]', encoding="utf-8")
    tr = fake_translator(2)
    tr._preserve_terms = ["FutureDesk Pro"]
    tr._translator.translate = lambda value: "افتح " + " ".join(PLACEHOLDER_RE.findall(value))
    job_id = uuid.uuid4().hex
    args = [
        "--in", str(source), "--out", str(tmp_path / "work"), "--jobs-dir", str(tmp_path / "jobs"),
        "--job-id", job_id, "--console", "2002", "--sub-console", "32", "--output-format", "pio", "--translate",
        "--created-by", "Author", "--country-code", "400", "--inst-code", "1", "--bank-map-code", "CAP",
        "--preserve-terms-file", str(terms_file),
    ]
    with patch("main.validate_selection", return_value={"console": {}}), patch("main.Translator", return_value=tr) as constructor, patch("main.convert_docx_to_html", return_value="<h1>FutureDesk Pro</h1><p>Open FutureDesk Pro</p>"):
        assert main(args) == 0
    constructor.assert_called_once_with(2, preserve_terms=["FutureDesk Pro"])
    bundle = tmp_path / "jobs" / f"{job_id}.zip"
    metadata = read_bundle_metadata(bundle)
    assert metadata["terminology"] == {"source_sha256": bundle_sha256(source), "approved_terms": ["FutureDesk Pro"], "policy": "user_approved"}
    with zipfile.ZipFile(bundle) as archive:
        assert set(archive.namelist()) == {"manifest.json", "intents.jsonl"}
        intent = json.loads(archive.read("intents.jsonl"))
        assert "افتح FutureDesk Pro" in intent["answers"]["1"]
    terms_file.write_text('["NotInTheDocument"]', encoding="utf-8")
    args[args.index("--job-id") + 1] = uuid.uuid4().hex
    with patch("main.validate_selection", return_value={"console": {}}), patch("main.Translator", return_value=tr), patch("main.convert_docx_to_html", return_value="<h1>FutureDesk Pro</h1>"):
        assert main(args) == 2
    assert "not found" in (tmp_path / "work/compilation_error.json").read_text()


def test_new_schemas_and_supplied_sample(pio_input, tmp_path):
    jsonschema = pytest.importorskip("jsonschema")
    schema_dir = Path(__file__).resolve().parents[1] / "schemas"
    schemas = [json.loads((schema_dir / name).read_text("utf-8")) for name in ("pio-manifest-v1.schema.json", "pio-intent-v1.schema.json")]
    for schema in schemas:
        jsonschema.Draft202012Validator.check_schema(schema)
    source, items, rows, metadata, options, _ = pio_input
    job_id = uuid.uuid4().hex
    export_pio_job(tmp_path / job_id, source, items, rows, metadata, job_id, options)
    roots = [tmp_path / job_id]
    supplied = schema_dir.parent / "FAQ_CAP_2026.11.15 (1)"
    if supplied.exists():
        roots.append(supplied)
    for root in roots:
        manifest = json.loads((root / "manifest.json").read_text("utf-8"))
        intents = [json.loads(line) for line in (root / "intents.jsonl").read_text("utf-8").splitlines()]
        validate_manifest(manifest)
        validate_intents(intents, manifest)
        jsonschema.validate(manifest, schemas[0])
        for intent in intents:
            jsonschema.validate(intent, schemas[1])
