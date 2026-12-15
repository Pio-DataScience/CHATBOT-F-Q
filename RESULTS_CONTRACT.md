# Results Contract

## Compatibility

Optional `TRANSLATION_BACKEND=translategemma` selects a dedicated local translation endpoint (`TRANSLATION_BASE_URL`, `TRANSLATION_MODEL`) independently of question-model parameters. Its configured model identifier must match the model returned by LM Studio; the native TranslateGemma structured content template and plain-text output require deployment verification. `TRANSLATION_ARGOS_MODE=off|diagnostic|fallback` controls optional Argos use. Diagnostics are non-vetoing and do not certify meaning; fallback output is independently validated. The external hybrid report may include engine `translategemma` and the exact model ID. Existing PIO manifest and intent formats do not change. The durable background command and section-cache identity include backend, endpoint, model, Argos mode and validation-policy version. Prior Argos checkpoints are not reused as TranslateGemma output.

The compiler defaults to schema version `2.0` and additionally supports selectable PIO intent packages. Consumers must inspect `manifest.json`: PIO packages declare `format="pio-chatbot-faq"` and `format_version=1`; existing packages declare `schema_version`. These version namespaces are independent. The results service continues to accept and expose previously produced `1.0` and `2.0` jobs.

Machine-readable schemas are available at:

- `schemas/result-v2.0.schema.json`
- `schemas/manifest-v2.0.schema.json`
- `schemas/result-v1.0.schema.json` and `schemas/manifest-v1.0.schema.json` for legacy jobs
- `schemas/pio-manifest-v1.schema.json` and `schemas/pio-intent-v1.schema.json` for portable PIO packages

## PIO Intent Package (Additional Format)

```text
<package-id>.zip (contents at ZIP root)
  manifest.json
  intents.jsonl
  assets/<sha256>.<extension>
```

`intents.jsonl` is UTF-8 JSON Lines: one complete intent object per line, not a JSON array or a `recordset` wrapper.

New PIO ZIPs have no wrapper directory. The importer also accepts previously generated single-directory PIO archives. Mixed layouts and undeclared files are rejected. Flat archives are supported only for PIO; v1/v2 still require their original wrapper directory. Package identity comes from `manifest.package_id`, not a folder name.

```json
{"key":"0123456789abcdef0123456789abcdef","title":"Example topic","title_en":"Example topic","category":null,"status":"ACTIVE","console_code":6,"sub_console_code":0,"phrases":[{"lang":2,"text":"Example topic"},{"lang":2,"text":"How does this work?"}],"answers":{"2":"<div class=\"faq-a\"><p>Answer</p></div>"}}
```

### Intent Mapping

- In single-document mode, one document heading becomes one intent. Repeated headings remain separate intents. Hybrid mode uses a union of both outlines as described below.
- `key` is a fresh 32-character lowercase hexadecimal UUID for each compilation. It maps to `PIO_CHATBOT_INTENT.INTENT_KEY`, not the numeric primary key.
- Without translation, `title` is the heading (non-empty, at most 500 characters). English documents also populate `title_en` with that heading; Arabic documents leave `title_en` null. With optional translation, `title` contains Arabic and `title_en` contains English, retaining the original heading in its corresponding language field. Cross-document merging is available only in explicit hybrid mode.
- `category` defaults to null. `status` defaults to `ACTIVE` but can be selected as `DRAFT` or `INACTIVE` for the compilation.
- `console_code` and `sub_console_code` retain the validated product selection, including existing BANKBI composite-code encoding and BPM sub-console `0` behaviour.
- `phrases` contains the heading followed by generated alternatives, each with numeric `lang` and non-empty `text` of at most 1000 characters. It maps to `PIO_CHATBOT_PHRASE`.
- `answers` maps string language IDs (`"1"` Arabic, `"2"` English) to answer HTML. It maps to `PIO_CHATBOT_INTENT_ANSWER`; its unique `(INTENT_ID, LANG_ID)` relationship allows one answer per language, not several unrelated same-language answers under an intent.
- No numeric IDs, foreign keys, legacy IDs, embeddings or database audit columns are exported. The receiving importer assigns/resolves them. This system only publishes files; it does not insert into business tables.

### Images

Images are decoded to ordinary binary files and deduplicated by SHA-256. Every image `src` is `cb-asset-sha:<64-character lowercase SHA-256>` and resolves to a declared `assets/<sha256>.<extension>` file. The target table is `PIO_CHATBOT_ASSET` (singular). The importer maps each portable hash reference to the stored asset. Base64, remote image URLs, relative image sources and undeclared image references are rejected in this format. The assets directory is omitted when empty.

### PIO Manifest

The manifest has exactly these fields:

- `format`: `"pio-chatbot-faq"`; `format_version`: integer `1`.
- `package_id`: fresh 32-character lowercase hexadecimal UUID; generated ZIP filenames use this ID, but there is no wrapper directory inside new PIO ZIPs.
- `name`: editable, defaults to the uploaded filename stem.
- `version`: editable, defaults to compilation date `YYYY.MM.DD`.
- `created_at`: ISO-8601 timestamp; generated timestamps use UTC with `Z`. Sample-compatible timestamps without an offset are also accepted on import.
- `created_by`: required user input (at most 100 UTF-8 bytes).
- `source`: `{database, schema, country_code, inst_code, bank_map_code}`. The database is `oracle` with schema `UNI_REPOS`, or `sql_server` with schema `""`. Country and institution are explicitly supplied non-negative integers; bank-map is required non-empty text (at most 50 UTF-8 bytes). No tenant defaults are invented.
- `statuses`: supported intent statuses (`ACTIVE`, `DRAFT`, `INACTIVE`); each intent's selected status must be included.
- `counts`: exact `intents`, `phrases`, language-specific `answers`, and binary `assets` counts.
- `files`: maps `intents.jsonl` and asset paths to `{sha256, size}`; sizes are UTF-8/binary byte lengths. The manifest does not list itself.

Unlike v2, `source` is database/tenant provenance, not DOCX provenance. There is no original DOCX or extra processing file in the portable package. Internal catalog fields do not add fields to the exported manifest. The package database selector changes export metadata only; Oracle-backed product lookups remain unchanged. SQL Server connectivity, code remapping and the receiving importer's dialect handling are not implemented here.

### Publication and Read APIs

Existing authenticated import, job listing, manifest, artifact and bundle endpoints accept PIO packages as well as v1/v2. Internal job responses identify PIO packages with `schema_version="pio-chatbot-faq/1"` and also expose the external `format`/`format_version`; this internal marker is never added to the portable manifest.

```text
GET /api/pio/jobs/{job_id}/intents
GET /api/pio/jobs/{job_id}/intents/{intent_key}
GET /api/pio/jobs/{job_id}/assets/{sha256}.{extension}
```

These endpoints require read authorization, like existing result endpoints. Download `intents.jsonl` through its artifact endpoint for the exact unwrapped JSONL file. Portal intent previews show escaped text/source, not executable answer HTML. V1 section and v2 recordset endpoints reject PIO jobs with HTTP 409.

Recompiling creates new keys; publication retries reuse the same package. Duplicate package IDs are rejected with HTTP 409. Whether downstream imports create new business records depends on the receiving application's import policy.

### Optional Bilingual Compilation

`translate=true` on `/compile` (CLI `--translate`) is supported only with `output_format=pio`. The document's selected source language determines direction: English `2` to Arabic `1`, or Arabic `1` to English `2`. Source-language questions are generated first, then headings, questions and visible answer text are translated using installed direct Argos model packages v1.0. Normal compilation remains source-only and does not require Argos.

The same intent key holds both language variants. Original answer HTML and source phrases are retained; target-language phrases are appended and the translated answer is added under the other language key. `counts.answers` counts each language-specific answer, and `counts.phrases` counts phrases in both languages. Intent and asset counts do not double. Image hashes and binary files are identical in both answer variants. Status and tenant/console selection remain unchanged. The portable manifest gains no translation-specific fields, so this stays format version 1.

Translation preserves HTML structure, non-linguistic attributes and image references, skips code/preformatted/explicitly non-translatable text, and applies RTL for Arabic or LTR for English in the translated answer wrapper. Readable `alt`, `title` and `aria-label` attributes are translated. It does not perform OCR or translate screenshot pixels. Translation uses bounded visible-text chunks rather than raw HTML; inline formatting can reduce linguistic context, so human review is recommended. Missing models or translation errors stop bilingual compilation, and the 500-character title/1000-character phrase limits are enforced without truncation. No partial bilingual package is published.

Every translated segment is checked for residual wrong-language prose before caching. Approved identifiers and exact label translations come from `config/translation-glossary.json` (override with `TRANSLATION_GLOSSARY_PATH`). These script/coverage checks are not a guarantee of semantic fidelity. `translation_fallback=lmstudio` (CLI `--translation-fallback lmstudio`) explicitly permits failed segments to be retried against `lm_base`/`lm_model`; fallback JSON must contain exactly a `translation` string and pass the same validation. The GUI exposes this option for bilingual output; API/CLI default to no fallback. Requested alternative-question generation uses the selected source language explicitly and fails closed for failed processed sections in bilingual mode.

#### Per-document terminology review

`POST /translation/terms` accepts multipart `file`, optional `use_ai` (default false), `lm_base` and `lm_model`. It returns the uploaded bytes' `document_sha256`, candidate objects `{text, reason, occurrences, context}` and warnings. Offline candidates are heuristic; optional model-assisted candidates must be evidenced in sampled source excerpts. **No candidate is an approval**, and failed model-assisted analysis does not disable offline/manual review. This endpoint does not compile, publish or alter the document.

`POST /compile` accepts optional `preserve_terms` (a JSON array string, default `[]`) and `terminology_document_sha256`. Non-empty names require bilingual compilation and the hash of the reviewed DOCX. The API verifies the hash and source occurrences, and the compiler verifies occurrences again in converted prose/readable attributes. CLI callers explicitly approve names with `--preserve-terms-file <UTF-8 JSON array>`. Approval is case-sensitive and document-specific. Limits: 100 names, 120 characters/10 words per name, at most 2500 JSON-escaped characters total; analysis reads at most 32 MiB of document/footnote/endnote XML with XML entities/network access disabled.

Approved exact occurrences are masked with collision-resistant per-call placeholders, including full names spanning inline text nodes. Translated output must contain exactly the expected placeholder multiset and no invented/malformed placeholders. Only validated output is restored and cached. Exempting a full name does not exempt its component words elsewhere. Names inside separately protected content remain unchanged under the existing HTML policy. No product-name-specific exception is added to the global glossary. The GUI clears suggestions/approvals on document changes and requires renewed confirmation when the names list changes.

Translation/name-analysis prompts request `/no_think`. Model response parsing uses final `content`, not `reasoning_content`, accepts a single JSON fence/finished thinking wrapper, and rejects output truncation or arbitrary prose around JSON. Fallback retries include content-free failure categories; exceptions distinguish transport/HTTP, timeout, truncation, schema/JSON, name-placeholder corruption and wrong-language prose. Error locations identify the intent and answer node/attribute without logging document snippets.

### Catalog-only Compilation Provenance

The portable v1 manifest still has exactly the fields documented above. A sibling `<package-id>.metadata.json` is **outside** the ZIP and contains `job_id`, `bundle_sha256`, `source_language` (1 or 2), `content_languages` (sorted IDs), `translation_requested` (boolean) and `translation_status` (`complete` or `not_requested`). The publisher transmits its compact JSON as the optional authenticated `X-Compilation-Metadata` import header (maximum 4096 characters). The importer verifies the job ID, exact ZIP SHA-256, field types, request/status consistency, and that **every intent** includes every declared answer/phrase language before committing the job. ZIP downloads and manifests are not modified. Publication spooling retains the bound sidecar until publication succeeds.

For user-approved names, the sidecar/header may additionally contain `terminology: {source_sha256, approved_terms, policy: "user_approved"}`. The source hash is the reviewed DOCX bytes' SHA-256; it is verified by the compiler/API at approval time (PIO intentionally does not carry that DOCX). The importer validates the audit structure, limits, hash format and approval policy and retains it in catalog metadata. `GET /api/v1/jobs/{job_id}` exposes this optional terminology audit. Sidecar and header limits remain unchanged; no new file or field is added inside PIO v1 ZIPs. Updated compiler and results-service versions must be deployed together to use this optional provenance extension.

PIO catalog responses expose `source_language`, `content_languages`, `translation_requested`, and `translation_status`. When trusted compilation provenance is supplied, legacy `language` is the selected source-language ID as a string, even for bilingual jobs. Language filters additionally match `content_languages`; the portal labels original/translated languages explicitly. For packages without provenance, available language IDs are inferred from answers/phrases, but source/request/status remain unknown (`null`/`unknown`); legacy `language` remains its existing single-phrase-language inference. Existing catalog entries have available languages backfilled from their stored intents on service startup without inventing source direction or changing artifacts.

`GET /translation/status` reports optional readiness by direction; it does not connect to a business database or download models. `setup_argos.py` is the explicit online/offline provisioning step, with pinned archive SHA-256 values in `config/argos-models.json`. Ordinary compiler health and existing result APIs do not depend on translation being installed.

### Hybrid Compilation and Processing Reports

Hybrid compilation does **not** extend the portable PIO v1 schemas. The ZIP still contains only the declared manifest, JSONL and binary assets. No source documents or provenance fields are added to intents/manifest.

Compiler API:

- `POST /hybrid/preview`: multipart optional `english_file` and `arabic_file` (at least one DOCX), optional `use_ai=false`, `lm_base`, `lm_model`. Returns `document_hashes` keyed by string language ID, document inventories/excerpts/extraction diagnostics, conservative `matches`, review-only `proposals`, and `warnings`. No translation runtime is required for extraction/automatic matching.
- `POST /compile`: `processing_mode=hybrid`, `output_format=pio`, optional language-specific files (at least one), normal product/console/PIO options, question settings, and optional `translation_fallback=lmstudio`. The single `file` slot and non-PIO output are rejected. `translate` is not needed. The CLI equivalents are `--processing-mode hybrid`, `--english-in`, `--arabic-in`; `--limit` is rejected.
- Optional `alignment_review` is the JSON string `{"document_hashes":{"1":"<sha256>","2":"<sha256>"},"matches":[{"english_id":"2:p000001","arabic_id":"1:p000002"}]}` (include only supplied document hashes). Mappings must be one-to-one and reference current source IDs. Explicit empty `matches` translates all sections separately. Without a review, only conservative automatic matches apply; AI proposals are never automatically applied. CLI uses `--alignment-file` with this object.
- Optional `preserve_terms` uses the existing explicit-approval limits and source validation. In hybrid mode, approvals require `hybrid_document_hashes` containing all current upload hashes instead of the single-document `terminology_document_sha256`. CLI source-validates `--preserve-terms-file` against the union of the originals.

A matched pair contributes one intent with independently authoritative original-language headings/answers/images and native questions. Each unpaired section contributes its own intent with source content plus translation of heading/questions/answer. Uncertain boundaries are not forced into a match. Original English labels in Arabic originals are retained; this does not relax machine-translation coverage validation. Each source section must be used exactly once. Supported HTML formatting/tables are retained, images from both originals are preserved and identical bytes share assets. Screenshot text is not translated. Empty container headings remain visible with warnings; requested question generation applies to nonempty sections.

Hybrid extraction recognizes Word heading levels 1–9 and automatic numbering; styled cached TOC entries and front matter before the first heading are explicitly counted as excluded. No-heading documents are kept whole as one source section. Unsupported/ambiguous section boundaries fail closed, rather than publishing a partial extraction. Full semantic fidelity and pixel-perfect Word formatting are not guaranteed by conversion or language validation.

Hybrid metadata is a separate exact variant of the external `.metadata.json`/`X-Compilation-Metadata` contract:

- `job_id`, `bundle_sha256`, `compilation_mode="hybrid"`;
- `source_language`: the single supplied language ID, or `null` for both originals; `source_languages`: sorted supplied IDs; `content_languages=[1,2]`;
- `translation_requested`: whether any unmatched intent required translation; `translation_status`: `complete` if so, otherwise `not_requested`;
- `source_documents`: `{lang, filename, sha256, sections_count}` per supplied document;
- `processing_report`: `{sha256, size}` binding the exact UTF-8 report bytes (maximum 8 MiB);
- `summary`: `source_sections`, `intents`, `matched_intents`, `unmatched_intents`, `failed_intents`, `all_source_sections_accounted_for`.

For a successful job, `failed_intents=0`, `intents=matched_intents+unmatched_intents`, and `source_sections=2*matched_intents+unmatched_intents`. Metadata remains within the existing 4096-character header limit. Catalog responses additionally expose `compilation_mode`, `source_languages`, `source_documents`, `summary`, and `processing_report_url`; job detail exposes `processing_report_status=available|pending`. Legacy `language` is `bilingual` when both originals were supplied, or the single source ID otherwise. Existing single-document provenance remains unchanged.

The sibling `<job-id>.processing.json` declares `format="faq-hybrid-processing/1"`, identity/bundle hash, status, document/section inventory, approved-name audit, and a per-intent `sections` array. Rows identify sources, alignment method, processing status, warnings/errors, and both answer origins. Original answers use `origin=document` and `source_section_id`; generated counterparts use `origin=translated`, `from_language`, accepted `engines` (`argos`, `local_model`, `glossary` as applicable), optional configured model, and `missing_source=document_not_supplied|no_confirmed_counterpart`. These reasons are displayed in the GUI and authenticated portal. Failed/checkpoint reports use `translation_failed` or `pending_translation` where applicable and are not publishable as complete. Engine tracking covers the section's translated title/phrases/answer and is empty if no segment needed an engine (e.g. protected content).

Results-service report endpoints:

```text
POST /api/v1/jobs/{job_id}/processing-report  # publish bearer token; raw JSON bytes
GET  /api/v1/jobs/{job_id}/processing-report  # read bearer token or authenticated portal session
```

Upload requires the imported job's declared checksum/size, matching bundle identity, exact exported intent keys, all source sections accounted for exactly once, complete origins/status, and matching metadata sources/summary. Successful upload returns HTTP 200 and is idempotent for the bound bytes. Read returns the exact JSON attachment; HTTP 404 means the report is not yet available. Import commits the ZIP before the separate report upload; until the report arrives the portal explicitly shows indicators pending, not guessed provenance. Publisher retries keep ZIP, metadata and report together and retry the report after an already-imported ZIP returns HTTP 409. Downloads never mutate the ZIP.

Legacy synchronous section generation/translation failures return HTTP 422 with `detail`, `job_id`, and the complete `processing_report`; no partial ZIP is published. A compiler timeout after inventory creation returns HTTP 504 with an interrupted report, retaining pending sections. Synchronous API failure/checkpoint reports are saved under `output/failed/<job-id>.processing.json`; CLI retains `processing_report.json` under `--out`. Extraction failures before an inventory exists cannot claim coverage. Publication retries reuse the completed ZIP/keys and all sidecars.

Fully matched compilation needs no translation runtime. Gap translation initializes lazily; explicitly enabled hybrid local-model fallback may work without Argos installed. Without an available validated translation, the gap is reported visibly. Deploy the compiler, GUI and results service together; results-service startup migrates SQLite to schema version 5 with a `compilation_snapshots` table alongside `processing_reports`, without rewriting existing artifacts. Back up the catalog before upgrading.

#### Additive source-term and recovery diagnostics

New hybrid reports may additionally include `terminology.source_grounded = {policy: "source_grounded/1", terms, warnings}`. Each term has `{text, reason, source_language, source_section_id}`; inventory IDs must resolve to the supplied hash-bound originals. Automatic evidence is bounded to 200 terms (100 characters/four words each). Evidence is limited to short labels embedded in Arabic prose, explicit name context, distinctive camel-case spelling, code/date syntax and context-bound function/operator lists; neither arbitrary English-source membership nor capitalization alone is an exemption. Existing explicit `approved_terms`/`policy: "user_approved"` remains independent and available. These are heuristic source-preservation decisions, not proof of semantic fidelity or user approval of automatic candidates.

Translated answer provenance may contain `preserved_terms` and, on failure, `error_code`. A section may include `diagnostics` with stage/language, source-section ID for questions, status/code, location and bounded attempt events (`attempt`, `code`, `max_tokens`, optional `residual_tokens`). Codes distinguish `language_validation`, `protected_term_corruption`, `invalid_model_json`, `model_truncated`, `model_timeout`, `model_unreachable`, `model_http_error`, `insufficient_questions`, `empty_model_output`, `translation_unavailable`, `field_limit`, and generic `processing_failed`; successful events use `accepted`. Only bounded rejected word tokens, not full failed responses, are retained in diagnostics. These content-derived tokens are present in the authenticated report, not normal logs. Original answers/PIO fields are unchanged; consumers should tolerate these additive report fields.

Argos can retry a failed translation chunk as smaller clauses while keeping protected terms outside the model input. Numeric validation can reject changed numeric values (`numeric_validation`). Local translation fallback normally makes at most two requests per failed segment, with a truncation-triggered maximum of three and response budget capped at 6000 tokens. Native question generation retries only incomplete/invalid sections up to three times, retaining accepted alternatives and adjusting truncated-response budgets up to 8192 tokens. Completed question JSON must be structurally valid, not a repaired/truncated fragment. Unresolved required content remains a blocker for the complete PIO v1 ZIP.

### Autonomous bilingual portal jobs

For hybrid or translated PIO uploads, set `background=true` on `POST /compile`. A valid submission returns HTTP **202** with `status="queued"`, `job_id`, and `portal_url`. The GUI selects this path automatically. Background single-document translation uses the bilingual compiler with one supplied original. Source-only GUI uploads and synchronous API callers keep their previous behaviour. Invalid uploads/options may still return a request error.

The compiler stores the job locally, reuses accepted sections on same-job restart, and retries posting finished outcomes independently of compilation. No new upload is needed for a publication outage. The authenticated portal shows progress on `/results/{job_id}`. With `read` bearer scope or portal session, `GET /api/v1/jobs/{job_id}/compilation` returns `queued`, `processing`, `publishing`, `partial`, `failed`, or `published`. A `partial` response is a downloadable JSON snapshot with the failed processing report and accepted answer text and phrases keyed by intent; a rejected counterpart is absent, never substituted or labeled as accepted. It is not a ZIP, a PIO import, or a complete results-catalog artifact. A `failed` response means no usable preview was secured. The compiler uses the `publish` scope to post snapshots; only complete bundles use normal package import.

## Version 2 Package Layout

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
