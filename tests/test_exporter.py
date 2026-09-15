import base64
import hashlib
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from src.results import create_job_bundle, export_job


ANSWER_KEYS = [
    "ID",
    "PRODUCT",
    "CONSOLE_CODE",
    "SUB_CONSOLE_CODE",
    "COUNTRY_CODE",
    "INST_CODE",
    "BANK_MAP_CODE",
    "ANSWER_TEXT_AR",
    "CREATED_AT",
    "ANSWER_TEXT_OTH",
    "LANG_ID",
    "questions",
]
QUESTION_KEYS = [
    "ID",
    "PRODUCT",
    "COUNTRY_CODE",
    "INST_CODE",
    "LANG_ID",
    "CONSOLE_CODE",
    "SUB_CONSOLE_CODE",
    "BANK_MAP_CODE",
    "QUESTION_TEXT",
    "VECTOR_CSV",
    "HIT_COUNT",
    "ANSWER_ID",
]


class ExporterTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)
        self.source = self.root / "Policy Source.docx"
        self.source_bytes = b"PK\x03\x04exact-source-bytes\x00\xff"
        self.source.write_bytes(self.source_bytes)
        self.metadata = {
            "product": "BANKBI",
            "console": 10,
            "subconsole": 20,
            "lang": 2,
            "answers_to": "OTH",
            "country": 999,
            "institution": 888,
            "bank_map": "ignored",
            "processing_mode": "concat",
            "generate_questions": True,
            "model": None,
        }

    def tearDown(self):
        self.temporary_directory.cleanup()

    @staticmethod
    def fragment(heading, answer):
        return (
            '<section class="faq-item">'
            f'<h2 class="faq-q">{heading}</h2>'
            f'<div class="faq-a">{answer}</div>'
            "</section>"
        )

    def item(self, slug="one", heading="First heading", level=2, answer="Answer"):
        return {
            "slug": slug,
            "level": level,
            "heading": heading,
            "fragment_html": self.fragment(heading, answer),
        }

    @staticmethod
    def row(item, alternatives=None, source_order=None):
        row = {
            "slug": item["slug"],
            "heading": item["heading"],
            "level": item["level"],
            "alternatives": alternatives or [],
        }
        if source_order is not None:
            row["source_order"] = source_order
        return row

    def test_v2_shape_ids_languages_assets_manifest_and_zip(self):
        image_bytes = b"\x89PNG\r\n\x1a\nshared-image"
        image_uri = "data:image/png;base64," + base64.b64encode(image_bytes).decode()
        items = [
            self.item(
                "duplicate",
                "First heading",
                2,
                f'<p>First answer</p><img src="{image_uri}">',
            ),
            self.item(
                "duplicate",
                "عنوان ثان",
                3,
                f'<p>إجابة ثانية</p><img alt="shared" src="{image_uri}">',
            ),
        ]
        rows = [
            self.row(items[0], ["First alternative?"]),
            self.row(items[1], ["بديل ثان؟", "Another second?"]),
        ]
        job_dir = self.root / "job-directory"

        result = export_job(
            job_dir,
            self.source,
            items,
            rows,
            self.metadata,
            "job-001",
            1,
        )

        self.assertEqual(list(result), ["recordset"])
        self.assertEqual(
            json.loads((job_dir / "complete" / "result.json").read_text("utf-8")),
            result,
        )
        answers = result["recordset"]
        self.assertEqual([answer["ID"] for answer in answers], [1, 2])
        self.assertEqual([list(answer) for answer in answers], [ANSWER_KEYS, ANSWER_KEYS])
        self.assertEqual(
            [question["ID"] for answer in answers for question in answer["questions"]],
            [1, 2, 3, 4, 5],
        )
        self.assertEqual(
            [question["ANSWER_ID"] for answer in answers for question in answer["questions"]],
            [1, 1, 2, 2, 2],
        )
        self.assertTrue(
            all(
                list(question) == QUESTION_KEYS
                for answer in answers
                for question in answer["questions"]
            )
        )
        self.assertEqual(
            [question["QUESTION_TEXT"] for question in answers[0]["questions"]],
            ["First heading", "First alternative?"],
        )
        self.assertEqual(
            [question["QUESTION_TEXT"] for question in answers[1]["questions"]],
            ["عنوان ثان", "بديل ثان؟", "Another second?"],
        )
        self.assertEqual({answer["CREATED_AT"] for answer in answers}, {answers[0]["CREATED_AT"]})
        self.assertTrue(answers[0]["CREATED_AT"].endswith("Z"))
        for answer in answers:
            self.assertIsNone(answer["ANSWER_TEXT_AR"])
            self.assertIsInstance(answer["ANSWER_TEXT_OTH"], str)
            self.assertEqual(answer["COUNTRY_CODE"], 0)
            self.assertEqual(answer["INST_CODE"], 0)
            self.assertEqual(answer["BANK_MAP_CODE"], "0")
            for question in answer["questions"]:
                self.assertEqual(question["COUNTRY_CODE"], 0)
                self.assertEqual(question["INST_CODE"], 0)
                self.assertEqual(question["BANK_MAP_CODE"], "0")
                self.assertEqual(question["VECTOR_CSV"], "0")
                self.assertEqual(question["HIT_COUNT"], 0)

        image_hash = hashlib.sha256(image_bytes).hexdigest()
        expected_asset = f"assets/{image_hash}.png"
        self.assertIn(expected_asset, answers[0]["ANSWER_TEXT_OTH"])
        self.assertIn(expected_asset, answers[1]["ANSWER_TEXT_OTH"])
        self.assertNotIn("data:image", answers[0]["ANSWER_TEXT_OTH"])
        self.assertEqual((job_dir / expected_asset).read_bytes(), image_bytes)
        self.assertEqual(len(list((job_dir / "assets").iterdir())), 1)
        self.assertFalse((job_dir / "shards").exists())

        manifest = json.loads((job_dir / "manifest.json").read_text("utf-8"))
        self.assertEqual(manifest["schema_version"], "2.0")
        self.assertEqual(manifest["status"], "available")
        self.assertEqual(manifest["id_scope"], "job")
        self.assertEqual(manifest["product"], "BANKBI")
        self.assertEqual(
            manifest["metadata"], self.metadata | {"image_mode": "assets"}
        )
        self.assertEqual(manifest["created_at"], answers[0]["CREATED_AT"])
        self.assertEqual(
            manifest["source"],
            {
                "filename": self.source.name,
                "sha256": hashlib.sha256(self.source_bytes).hexdigest(),
                "size_bytes": len(self.source_bytes),
            },
        )
        self.assertEqual(
            manifest["counts"],
            {"answers": 2, "questions": 5, "assets": 1, "artifacts": 3},
        )
        self.assertEqual(
            [artifact["type"] for artifact in manifest["artifacts"]],
            ["source", "complete", "asset"],
        )
        complete_artifact = manifest["artifacts"][1]
        self.assertEqual(complete_artifact["records"], 2)
        for artifact in manifest["artifacts"]:
            data = (job_dir / artifact["path"]).read_bytes()
            self.assertEqual(artifact["size_bytes"], len(data))
            self.assertEqual(artifact["sha256"], hashlib.sha256(data).hexdigest())
            self.assertNotIn("\\", artifact["path"])

        bundle = create_job_bundle(job_dir)
        with zipfile.ZipFile(bundle) as archive:
            expected_names = {
                f"job-001/{path.relative_to(job_dir).as_posix()}"
                for path in job_dir.rglob("*")
                if path.is_file()
            }
            self.assertEqual(set(archive.namelist()), expected_names)
            self.assertEqual(
                archive.read("job-001/source/original.docx"), self.source_bytes
            )

    def test_inline_base64_mode_keeps_images_in_json_and_omits_assets(self):
        image_bytes = b"\x89PNG\r\n\x1a\ninline-image"
        image_uri = "data:image/png;base64," + base64.b64encode(image_bytes).decode()
        item = self.item(answer=f'<p>Inline</p><img src="{image_uri}">')
        job_dir = self.root / "inline-base64"

        result = export_job(
            job_dir,
            self.source,
            [item],
            [self.row(item)],
            self.metadata | {"image_mode": "base64"},
            "inline-base64",
        )

        answer_html = result["recordset"][0]["ANSWER_TEXT_OTH"]
        encoded = answer_html.split("data:image/png;base64,", 1)[1].split('"', 1)[0]
        self.assertEqual(base64.b64decode(encoded), image_bytes)
        self.assertFalse((job_dir / "assets").exists())
        manifest = json.loads((job_dir / "manifest.json").read_text("utf-8"))
        self.assertEqual(manifest["metadata"]["image_mode"], "base64")
        self.assertEqual(manifest["counts"]["assets"], 0)
        self.assertEqual(manifest["counts"]["artifacts"], 2)
        self.assertEqual(
            [artifact["type"] for artifact in manifest["artifacts"]],
            ["source", "complete"],
        )

        bundle = create_job_bundle(job_dir)
        with zipfile.ZipFile(bundle) as archive:
            self.assertFalse(
                any(name.startswith("inline-base64/assets/") for name in archive.namelist())
            )

    def test_ar_answer_column_and_bpm_product(self):
        metadata = self.metadata | {
            "product": "BPM",
            "console": 1,
            "subconsole": 1,
            "answers_to": "AR",
            "lang": 1,
        }
        item = self.item(answer="<p>إجابة</p>")
        answer = export_job(
            self.root / "arabic", self.source, [item], [self.row(item)], metadata, "arabic"
        )["recordset"][0]
        self.assertIn("إجابة", answer["ANSWER_TEXT_AR"])
        self.assertIsNone(answer["ANSWER_TEXT_OTH"])
        self.assertEqual(answer["PRODUCT"], "BPM")
        self.assertEqual(answer["CONSOLE_CODE"], 1)
        self.assertEqual(answer["SUB_CONSOLE_CODE"], 1)
        self.assertEqual(answer["questions"][0]["PRODUCT"], "BPM")
        self.assertEqual(answer["questions"][0]["CONSOLE_CODE"], 1)
        self.assertEqual(answer["questions"][0]["SUB_CONSOLE_CODE"], 1)

    def test_rows_require_exact_positional_alignment_and_optional_source_order(self):
        first = self.item("same", "First", 2)
        second = self.item("same", "Second", 3)
        first["source_order"] = 1
        second["source_order"] = 2
        rows = [self.row(first, source_order=1), self.row(second, source_order=2)]
        result = export_job(
            self.root / "aligned", self.source, [first, second], rows, self.metadata, "aligned"
        )
        self.assertEqual(len(result["recordset"]), 2)

        bad_cases = [
            rows[:1],
            [rows[1], rows[0]],
            [rows[0] | {"heading": "wrong"}, rows[1]],
            [rows[0] | {"level": 3}, rows[1]],
            [rows[0] | {"source_order": 2}, rows[1]],
        ]
        for index, bad_rows in enumerate(bad_cases):
            with self.subTest(index=index), self.assertRaises(ValueError):
                export_job(
                    self.root / f"misaligned-{index}",
                    self.source,
                    [first, second],
                    bad_rows,
                    self.metadata,
                    f"misaligned-{index}",
                )

    def test_validates_metadata_questions_and_image_allowlist(self):
        item = self.item()
        row = self.row(item)
        invalid_metadata = [
            self.metadata | {"product": "OTHER"},
            self.metadata | {"answers_to": "EN"},
            self.metadata | {"image_mode": "other"},
            self.metadata | {"console": "10"},
            self.metadata | {"process": {"nested": True}},
        ]
        missing = dict(self.metadata)
        del missing["product"]
        invalid_metadata.append(missing)
        for index, metadata in enumerate(invalid_metadata):
            with self.subTest(index=index), self.assertRaises((TypeError, ValueError)):
                export_job(
                    self.root / f"bad-metadata-{index}",
                    self.source,
                    [item],
                    [row],
                    metadata,
                    f"bad-metadata-{index}",
                )

        with self.assertRaises(ValueError):
            export_job(
                self.root / "long-question",
                self.source,
                [item],
                [self.row(item, ["x" * 1001])],
                self.metadata,
                "long-question",
            )

        invalid_images = [
            '<img src="data:image/x-unsafe;base64,YQ==">',
            '<img src="data:image/png,not-base64">',
            '<img src="https://example.test/image.png">',
            "<img>",
        ]
        for index, image in enumerate(invalid_images):
            unsafe = self.item(answer=image)
            with self.subTest(image=index), self.assertRaises(ValueError):
                export_job(
                    self.root / f"unsafe-image-{index}",
                    self.source,
                    [unsafe],
                    [self.row(unsafe)],
                    self.metadata,
                    f"unsafe-image-{index}",
                )

    def test_finalization_retries_permission_errors_without_partial_job(self):
        item = self.item()
        job_dir = self.root / "windows-retry"
        original_replace = Path.replace
        attempts = 0

        def flaky_replace(path, target):
            nonlocal attempts
            if Path(target) == job_dir:
                attempts += 1
                if attempts < 3:
                    self.assertFalse(job_dir.exists())
                    raise PermissionError("temporarily locked")
            return original_replace(path, target)

        with patch.object(Path, "replace", flaky_replace), patch(
            "src.results.exporter.time.sleep"
        ) as sleep:
            export_job(
                job_dir,
                self.source,
                [item],
                [self.row(item)],
                self.metadata,
                "windows-retry",
            )

        self.assertEqual(attempts, 3)
        self.assertEqual(sleep.call_count, 2)
        self.assertTrue((job_dir / "manifest.json").is_file())
        self.assertFalse(any(self.root.glob(".windows-retry.tmp-*")))
        self.assertFalse(any(self.root.glob(".windows-retry.publish-*")))

    def test_finalization_copies_to_unique_sibling_after_retries_exhausted(self):
        item = self.item()
        job_dir = self.root / "windows-fallback"
        original_replace = Path.replace
        staging_attempts = 0

        def locked_staging_replace(path, target):
            nonlocal staging_attempts
            if Path(path).name.startswith(".windows-fallback.tmp-"):
                staging_attempts += 1
                self.assertFalse(job_dir.exists())
                raise PermissionError("staging directory remains locked")
            return original_replace(path, target)

        with patch.object(Path, "replace", locked_staging_replace), patch(
            "src.results.exporter.time.sleep"
        ) as sleep:
            export_job(
                job_dir,
                self.source,
                [item],
                [self.row(item)],
                self.metadata,
                "windows-fallback",
            )

        self.assertEqual(staging_attempts, 4)
        self.assertEqual(sleep.call_count, 3)
        self.assertTrue((job_dir / "complete" / "result.json").is_file())
        self.assertFalse(any(self.root.glob(".windows-fallback.tmp-*")))
        self.assertFalse(any(self.root.glob(".windows-fallback.publish-*")))


if __name__ == "__main__":
    unittest.main()
