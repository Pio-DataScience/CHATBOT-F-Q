import base64
import hashlib
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from src.results import create_job_bundle, export_job


def json_bytes(value):
    return (
        json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2) + "\n"
    ).encode("utf-8")


def size_shard(part, sections, oversized=False):
    return {
        "schema_version": "1.0",
        "part": part,
        "oversized": oversized,
        "sections": sections,
    }


class ExporterTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)
        self.source = self.root / "Policy Source.docx"
        self.source_bytes = b"PK\x03\x04exact-source-bytes\x00\xff"
        self.source.write_bytes(self.source_bytes)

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

    def test_complete_export_assets_manifest_and_zip(self):
        image_bytes = b"\x89PNG\r\n\x1a\nshared-image"
        encoded_image = base64.b64encode(image_bytes).decode("ascii")
        image_uri = f"data:image/png;base64,{encoded_image}"
        items = [
            {
                "slug": "same/../unsafe",
                "level": 2,
                "heading": "First heading",
                "fragment_html": self.fragment(
                    "First heading", f'<p>First answer</p><img src="{image_uri}">'
                ),
            },
            {
                "slug": "same/../unsafe",
                "level": 3,
                "heading": "عنوان ثان",
                "fragment_html": self.fragment(
                    "عنوان ثان",
                    f'<p>إجابة ثانية</p><img alt="shared" src="{image_uri}">',
                ),
            },
        ]
        question_rows = [
            {
                "slug": "same/../unsafe",
                "heading": "Question for first",
                "level": 2,
                "alternatives": ["First alternative?"],
            },
            {
                "slug": "same/../unsafe",
                "heading": "سؤال للثاني",
                "level": 3,
                "alternatives": ["بديل ثان؟", "Another second?"],
            },
        ]
        metadata = {"language": "mixed", "owner": "FAQ team"}
        job_dir = self.root / "job-directory"

        result = export_job(
            job_dir,
            self.source,
            items,
            question_rows,
            metadata,
            "job-001",
        )

        self.assertEqual(result["schema_version"], "1.0")
        self.assertEqual(result["job"]["id"], "job-001")
        self.assertEqual(result["job"]["metadata"], metadata)
        self.assertTrue(result["job"]["created_at"].endswith("Z"))
        self.assertEqual(result["job"]["source"]["filename"], self.source.name)
        self.assertEqual(result["job"]["source"]["size_bytes"], len(self.source_bytes))
        self.assertEqual(
            result["job"]["source"]["sha256"],
            hashlib.sha256(self.source_bytes).hexdigest(),
        )
        self.assertEqual((job_dir / "source" / "original.docx").read_bytes(), self.source_bytes)
        self.assertEqual(
            json.loads((job_dir / "complete" / "result.json").read_text("utf-8")),
            result,
        )

        sections = result["sections"]
        self.assertEqual([section["order"] for section in sections], [1, 2])
        self.assertEqual([section["slug"] for section in sections], [items[0]["slug"]] * 2)
        self.assertEqual([section["heading_level"] for section in sections], [2, 3])
        self.assertNotEqual(sections[0]["section_id"], sections[1]["section_id"])
        self.assertEqual(
            sections[0]["questions"],
            [
                {"type": "heading", "text": "Question for first"},
                {"type": "generated", "text": "First alternative?"},
            ],
        )
        self.assertEqual(sections[1]["questions"][0]["text"], "سؤال للثاني")
        self.assertEqual(
            [question["type"] for question in sections[1]["questions"]],
            ["heading", "generated", "generated"],
        )
        self.assertEqual(sections[0]["answer"]["text"], "First answer")
        self.assertEqual(sections[1]["answer"]["text"], "إجابة ثانية")

        image_hash = hashlib.sha256(image_bytes).hexdigest()
        expected_asset = f"assets/{image_hash}.png"
        self.assertIn(expected_asset, sections[0]["answer"]["html"])
        self.assertIn(expected_asset, sections[1]["answer"]["html"])
        self.assertNotIn("data:image", sections[0]["answer"]["html"])
        self.assertEqual((job_dir / expected_asset).read_bytes(), image_bytes)
        self.assertEqual(len(list((job_dir / "assets").iterdir())), 1)

        section_paths = sorted((job_dir / "shards" / "sections").iterdir())
        self.assertEqual(len(section_paths), 2)
        self.assertEqual(section_paths[0].name, "000001-same-unsafe.json")
        self.assertEqual(json.loads(section_paths[0].read_text("utf-8")), sections[0])
        self.assertEqual(json.loads(section_paths[1].read_text("utf-8")), sections[1])

        manifest = json.loads((job_dir / "manifest.json").read_text("utf-8"))
        self.assertEqual(manifest["status"], "available")
        self.assertEqual(manifest["counts"]["sections"], 2)
        self.assertEqual(manifest["counts"]["questions"], 5)
        self.assertEqual(manifest["counts"]["assets"], 1)
        artifact_paths = {artifact["path"] for artifact in manifest["artifacts"]}
        self.assertNotIn("manifest.json", artifact_paths)
        self.assertIn("source/original.docx", artifact_paths)
        self.assertIn("complete/result.json", artifact_paths)
        self.assertIn(expected_asset, artifact_paths)
        self.assertEqual(
            len(manifest["artifacts"]), manifest["counts"]["artifacts"]
        )
        for artifact in manifest["artifacts"]:
            artifact_path = job_dir / Path(artifact["path"])
            data = artifact_path.read_bytes()
            self.assertEqual(artifact["size_bytes"], len(data))
            self.assertEqual(artifact["sha256"], hashlib.sha256(data).hexdigest())
            self.assertNotIn("\\", artifact["path"])

        bundle = create_job_bundle(job_dir)
        self.assertEqual(bundle, self.root / "job-001.zip")
        first_bundle_bytes = bundle.read_bytes()
        bundle = create_job_bundle(job_dir)
        self.assertTrue(bundle.is_file())
        self.assertGreater(len(first_bundle_bytes), 0)
        with zipfile.ZipFile(bundle) as archive:
            names = archive.namelist()
            expected_names = {
                f"job-001/{path.relative_to(job_dir).as_posix()}"
                for path in job_dir.rglob("*")
                if path.is_file()
            }
            self.assertEqual(set(names), expected_names)
            self.assertTrue(all(name.startswith("job-001/") for name in names))
            self.assertFalse(any(name.endswith(".zip") for name in names))
            self.assertEqual(
                archive.read("job-001/source/original.docx"), self.source_bytes
            )

    def test_size_shards_use_exact_serialized_size_and_preserve_sections(self):
        items = [
            {
                "slug": f"section-{index}",
                "level": 1,
                "heading": f"Heading {index}",
                "fragment_html": self.fragment(
                    f"Heading {index}", f"<p>Answer {index} with content</p>"
                ),
            }
            for index in range(1, 4)
        ]
        rows = [
            {
                "slug": item["slug"],
                "heading": item["heading"],
                "level": 1,
                "alternatives": [f"Alternative {index}?"],
            }
            for index, item in enumerate(items, 1)
        ]

        baseline = export_job(
            self.root / "baseline", self.source, items, rows, {}, "baseline"
        )
        limit = len(json_bytes(size_shard(1, baseline["sections"][:2])))
        self.assertGreater(
            len(json_bytes(size_shard(1, baseline["sections"]))), limit
        )
        self.assertLessEqual(
            len(json_bytes(size_shard(2, baseline["sections"][2:]))), limit
        )

        job_dir = self.root / "sized"
        result = export_job(
            job_dir,
            self.source,
            items,
            rows,
            {},
            "sized",
            shard_size_bytes=limit,
        )
        shard_paths = sorted((job_dir / "shards" / "size").iterdir())
        self.assertEqual([path.name for path in shard_paths], ["part-0001.json", "part-0002.json"])
        shards = [json.loads(path.read_text("utf-8")) for path in shard_paths]
        self.assertEqual([len(shard["sections"]) for shard in shards], [2, 1])
        self.assertEqual(
            [section for shard in shards for section in shard["sections"]],
            result["sections"],
        )
        self.assertTrue(all(not shard["oversized"] for shard in shards))
        self.assertTrue(all(path.stat().st_size <= limit for path in shard_paths))

    def test_single_section_over_limit_is_marked_oversized(self):
        item = {
            "slug": "large",
            "level": 1,
            "heading": "Large",
            "fragment_html": self.fragment("Large", f"<p>{'x' * 2000}</p>"),
        }
        row = {
            "slug": "large",
            "heading": "Large?",
            "level": 1,
            "alternatives": [],
        }
        baseline = export_job(
            self.root / "large-baseline",
            self.source,
            [item],
            [row],
            {},
            "large-baseline",
        )
        normal_size = len(json_bytes(size_shard(1, baseline["sections"])))
        limit = normal_size - 10

        job_dir = self.root / "large-limited"
        export_job(
            job_dir,
            self.source,
            [item],
            [row],
            {},
            "large-limited",
            shard_size_bytes=limit,
        )
        shard_path = job_dir / "shards" / "size" / "part-0001.json"
        shard = json.loads(shard_path.read_text("utf-8"))
        self.assertTrue(shard["oversized"])
        self.assertEqual(len(shard["sections"]), 1)
        self.assertGreater(shard_path.stat().st_size, limit)

    def test_rejects_unsafe_or_mutating_destinations_and_invalid_limits(self):
        item = {
            "slug": "one",
            "level": 1,
            "heading": "One",
            "fragment_html": self.fragment("One", "Answer"),
        }
        with self.assertRaises(ValueError):
            export_job(
                self.root / "bad-id", self.source, [item], [], {}, "../bad"
            )
        with self.assertRaises(ValueError):
            export_job(
                self.root / "bad-size",
                self.source,
                [item],
                [],
                {},
                "bad-size",
                shard_size_bytes=0,
            )

        existing = self.root / "existing"
        existing.mkdir()
        with self.assertRaises(FileExistsError):
            export_job(existing, self.source, [item], [], {}, "existing")


if __name__ == "__main__":
    unittest.main()
