# Results Contract

## Compatibility

The current schema version is `1.0`. Consumers must check `schema_version` and reject unsupported major versions. New optional fields may be added without changing the major version; existing fields will not be renamed or removed within version 1.x.

Machine-readable schemas are available at `schemas/result-v1.0.schema.json` and `schemas/manifest-v1.0.schema.json`.

`complete/result.json` is canonical. All shards are derived views of its ordered `sections` array.

## Complete Result

```json
{
  "schema_version": "1.0",
  "job": {
    "id": "32-character-job-id",
    "created_at": "2026-09-09T10:30:00.000000Z",
    "source": {
      "filename": "manual.docx",
      "sha256": "hexadecimal-sha256",
      "size_bytes": 125000
    },
    "metadata": {
      "country": 400,
      "institution": 1,
      "language": 2,
      "console": 10,
      "subconsole": 20,
      "bank_map": "",
      "answers_to": "OTH"
    }
  },
  "sections": [
    {
      "section_id": "sec-login",
      "order": 1,
      "slug": "sec-login",
      "heading": "How do I log in?",
      "heading_level": 2,
      "answer": {
        "html": "<div class=\"faq-a\"><p>Use your credentials.</p></div>",
        "text": "Use your credentials."
      },
      "questions": [
        {"type": "heading", "text": "How do I log in?"},
        {"type": "generated", "text": "What are the login steps?"}
      ]
    }
  ]
}
```

Guarantees:

- `job.id` is unique within the service.
- `section_id` is unique within a job, including when source headings produce duplicate slugs.
- `order` is one-based and preserves source document order.
- A heading question always exists, even when LLM generation is disabled or fails.
- Asset paths in answer HTML are relative to the job root, such as `assets/<sha256>.png`.
- JSON is UTF-8 and retains non-ASCII text.

## Manifest

`manifest.json` is the package inventory. Every file except the manifest itself is declared under `artifacts` with:

- `type`
- Relative POSIX `path`
- `size_bytes`
- `sha256`
- Optional `records`

The results service validates the package layout, declared inventory, sizes, and checksums before publishing it.

## Machine API

Create a read token with:

```powershell
python -m results_service.cli create-token consumer --scope read
```

Send it as a bearer token:

```http
Authorization: Bearer rs_generated_token
```

Available endpoints:

```text
GET /api/v1/jobs?page=1&page_size=20
GET /api/v1/jobs/{job_id}
GET /api/v1/jobs/{job_id}/manifest
GET /api/v1/jobs/{job_id}/sections
GET /api/v1/jobs/{job_id}/sections/{section_id}
GET /api/v1/jobs/{job_id}/artifacts/{artifact_id}
GET /api/v1/jobs/{job_id}/bundle
```

Job listing filters include `q`, `filename`, `job_id`, `date_from`, `date_to`, `language`, `console`, and `subconsole`. `page_size` must be between 1 and 100.

Example:

```powershell
$headers = @{ Authorization = "Bearer rs_generated_token" }
Invoke-RestMethod -Headers $headers -Uri "http://server:8100/api/v1/jobs?page_size=50"
```

Consumers should record the job ID and artifact checksum after successful ingestion so retries do not create duplicate downstream records.
