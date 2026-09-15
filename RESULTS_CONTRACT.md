# Results Contract

## Compatibility

The compiler emits schema version `2.0`. Consumers must read `manifest.json`, check `schema_version`, and reject unsupported major versions. The results service continues to accept and expose previously produced `1.0` jobs.

Machine-readable schemas are available at:

- `schemas/result-v2.0.schema.json`
- `schemas/manifest-v2.0.schema.json`
- `schemas/result-v1.0.schema.json` and `schemas/manifest-v1.0.schema.json` for legacy jobs

## Package Layout

Each ZIP contains exactly one top-level job directory:

```text
<job-id>/
  manifest.json
  source/original.docx
  complete/result.json
  assets/<sha256>.<extension>  # Assets mode only
```

The `assets/` directory is omitted in Base64 mode and in Assets mode when the document has no images. Version 2 has no section or size shards. Every file except `manifest.json` is declared as an artifact.

## Complete Result

`complete/result.json` is UTF-8 JSON whose root contains exactly `recordset`:

```json
{
  "recordset": [
    {
      "ID": 1,
      "PRODUCT": "BANKBI",
      "CONSOLE_CODE": 1,
      "SUB_CONSOLE_CODE": 1,
      "COUNTRY_CODE": 0,
      "INST_CODE": 0,
      "BANK_MAP_CODE": "0",
      "ANSWER_TEXT_AR": null,
      "CREATED_AT": "2026-09-14T10:30:00.000000Z",
      "ANSWER_TEXT_OTH": "<div class=\"faq-a\"><p>Use your credentials.</p></div>",
      "LANG_ID": 2,
      "questions": [
        {
          "ID": 1,
          "PRODUCT": "BANKBI",
          "COUNTRY_CODE": 0,
          "INST_CODE": 0,
          "LANG_ID": 2,
          "CONSOLE_CODE": 1,
          "SUB_CONSOLE_CODE": 1,
          "BANK_MAP_CODE": "0",
          "QUESTION_TEXT": "How do I log in?",
          "VECTOR_CSV": "0",
          "HIT_COUNT": 0,
          "ANSWER_ID": 1
        }
      ]
    }
  ]
}
```

Contract guarantees:

- Answer and question IDs are unique, one-based, and sequential within a job.
- Each question's `ANSWER_ID` equals its parent answer's `ID`.
- `PRODUCT`, `LANG_ID`, `CONSOLE_CODE`, and `SUB_CONSOLE_CODE` match the manifest metadata in every row.
- `COUNTRY_CODE` and `INST_CODE` are integer `0`; `BANK_MAP_CODE` and `VECTOR_CSV` are string `"0"`; `HIT_COUNT` is integer `0`.
- `ANSWER_TEXT_AR` is populated only when `metadata.answers_to` is `AR`; otherwise `ANSWER_TEXT_OTH` is populated.
- Every answer has at least its source heading as a question. Generated alternatives follow it in source order.
- `QUESTION_TEXT` is at most 1000 characters.
- `metadata.image_mode="assets"` requires answer image sources to be declared relative assets such as `assets/<sha256>.png`.
- `metadata.image_mode="base64"` requires answer image sources to be valid `data:image/<type>;base64,...` values and prohibits asset artifacts.
- Remote image URLs are invalid in both image modes.
- Manifests without `metadata.image_mode` are interpreted as `assets` for compatibility with earlier v2 packages.

Supported product values are `BANKBI` and `BPM`. Both products are enabled and validate their console relationships against their configured Oracle tables before compilation.

For Oracle-backed BANKBI options, `CONSOLE_CODE` is the numeric encoding of the `PIO_UTILITIES` composite key:

```text
CONSOLE_CODE = PIO_UTILITIES.CONSOLE_CODE * 1000 + PIO_UTILITIES.UTILITIY_CODE
SUB_CONSOLE_CODE = PIO_SUB_UTILITIES.SUB_UTILITIY_CODE
```

The original PIO values are also retained in manifest metadata as `pio_console_code`, `pio_utility_code`, and `pio_sub_utility_code`.

For BPM, the table IDs map directly to result dimensions:

```text
CONSOLE_CODE = PIO_CONSOLE.ID
SUB_CONSOLE_CODE = PIO_SUB_CONSOLE.ID
```

When a BPM console has no `PIO_SUB_CONSOLE` rows, the selected and exported `SUB_CONSOLE_CODE` is `0`.

## Manifest

`manifest.json` contains:

- `schema_version`: `"2.0"`
- `job_id`: the path-safe job identifier and ZIP root directory
- `status`: `"available"`
- `id_scope`: `"job"`
- `created_at`: UTC ISO-8601 timestamp ending in `Z`
- `product`: `BANKBI` or `BPM`
- `metadata`: product, console, subconsole, language, answer target, `image_mode`, and scalar processing metadata
- `source`: original filename, byte size, and SHA-256
- `counts`: answers, questions, assets, and artifacts
- `artifacts`: exactly one source artifact, one complete artifact, and zero or more asset artifacts

The results service validates the ZIP layout, file inventory, dimensions, IDs, joins, counts, sizes, checksums, timestamps, answer columns, and asset references before making a job available.

`metadata.image_mode` is either `assets` or `base64`. In Base64 mode, `counts.assets` is `0`, no artifact has type `asset`, and the canonical `complete/result.json` retains the complete Base64 image data. Portal HTML-source previews redact the payload for display only; downloads and authenticated API responses are unchanged.

## Machine API

Create a read token with:

```powershell
python -m results_service.cli create-token consumer --scope read
```

Send it as a bearer token:

```http
Authorization: Bearer rs_generated_token
```

Catalog and download endpoints support both schema versions:

```text
GET /api/v1/jobs?page=1&page_size=20
GET /api/v1/jobs/{job_id}
GET /api/v1/jobs/{job_id}/manifest
GET /api/v1/jobs/{job_id}/artifacts/{artifact_id}
GET /api/v1/jobs/{job_id}/bundle
```

Version 2 result endpoints:

```text
GET /api/v2/jobs/{job_id}/recordset
GET /api/v2/jobs/{job_id}/answers/{answer_id}
GET /api/v2/jobs/{job_id}/assets/{sha256}.{extension}
```

The asset endpoint applies only to jobs whose image mode produced asset artifacts.

Legacy version 1 section endpoints remain available only for v1 jobs:

```text
GET /api/v1/jobs/{job_id}/sections
GET /api/v1/jobs/{job_id}/sections/{section_id}
```

Job listing filters include `q`, `filename`, `job_id`, `date_from`, `date_to`, `language`, `product`, `console`, and `subconsole`. `page_size` must be between 1 and 100.

Consumers should record the job ID and artifact checksum after successful ingestion so retries do not create duplicate downstream records.
