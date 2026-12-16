# FAQ Document Processing System

This system converts DOCX manuals into versioned JSON result packages. Each document becomes an isolated job that can be viewed and downloaded from an authenticated internal results portal. `config/products.json` defines whether each product loads console options from Oracle or from the file. BANKBI and BPM both use product-specific Oracle adapters.

## Architecture

```text
Streamlit GUI :8501
    -> Compiler API :8000
        -> BANKBI console lookups in Oracle BI_DWH
        -> DOCX conversion and optional LM Studio generation :1234
        -> database-shaped complete JSON, selected image representation, source DOCX
        -> authenticated publication
    -> Results service and portal :8100
```

If publication is temporarily unavailable, completed ZIP packages remain under `output/spool/` and are retried by the next compilation. Email attachments are not required; send users the portal URL instead.

## Installation

### Optional TranslateGemma translation backend

On the GPU test server, load TranslateGemma in LM Studio and obtain the **exact** model ID (the LM Studio display may truncate it):

```powershell
(Invoke-RestMethod http://localhost:1234/v1/models).data | Select-Object id
```

Configure the compiler's `.env` separately from its question-generation model:

```dotenv
TRANSLATION_BACKEND=translategemma
TRANSLATION_BASE_URL=http://localhost:1234/v1
TRANSLATION_MODEL=<exact-model-id>
TRANSLATION_ARGOS_MODE=off
```

`off` never loads Argos; `diagnostic` runs a non-vetoing independent structural check; `fallback` tries Argos only if TranslateGemma fails. These checks do not establish semantic equivalence. Existing installations default to `argos` until explicitly configured. `--translation-backend`, `--translation-base`, `--translation-model`, and `--translation-argos-mode` provide CLI overrides; `--lm-base`/`--lm-model` remain question-generation settings. Legacy `translation_fallback=lmstudio` cannot be combined with TranslateGemma.

The adapter sends the model's native single-user translation content part with `source_lang_code`, `target_lang_code`, and `text`, and accepts final plain text, not model-generated JSON. **Confirm on the GPU server that its LM Studio GGUF chat template accepts this payload**; some OpenAI-compatible servers do not forward these native fields. This implementation does not silently substitute a generic prompt. `GET /translation/readiness` checks whether the exact model appears in `/models`, but does not verify that the translation template works. Normal source-only health and compilation do not contact either translation engine. No model is automatically downloaded.

Background submissions freeze translation settings into their durable command and checkpoint identity. A failed translated section remains a portal preview, not a complete ZIP. The native template, translation quality, GPU behavior, and bilingual outcomes must be verified on the test server before enabling this backend for production.

Python 3.11 is recommended.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.template .env
```

Update `.env` with the read-only Oracle credentials, LM Studio settings, results URLs, and the publisher token described below. Never commit `.env`.

The `.env` file is intentionally excluded from Git. When moving the system to another machine, create or transfer that machine's `.env` separately; copying or cloning only tracked repository files will not include it.

## First-Time Setup

Initialize the results catalog and create the first portal administrator:

```powershell
.\.venv\Scripts\python.exe -m results_service.cli create-admin admin
```

Create the token used by the compiler API to publish packages:

```powershell
.\.venv\Scripts\python.exe -m results_service.cli create-token compiler --scope publish
```

The token is displayed once. Put it in the local `.env` file:

```dotenv
RESULTS_PUBLISH_TOKEN=rs_replace_with_generated_token
```

Create accounts for team members as needed:

```powershell
.\.venv\Scripts\python.exe -m results_service.cli create-user username
.\.venv\Scripts\python.exe -m results_service.cli list-users
```

Account maintenance commands include `set-password`, `enable-user`, and `disable-user`. Disabling an account or resetting its password ends its existing sessions.

See [`ADMIN_COMMANDS.md`](ADMIN_COMMANDS.md) for a concise account and API token administration guide.

For a downstream system, create a read-only token:

```powershell
.\.venv\Scripts\python.exe -m results_service.cli create-token downstream-name --scope read
```

Use `list-tokens` to review token status and `revoke-token NAME` to revoke a publisher or consumer token.

## Running Locally

From CMD, start the results service, compiler API, and GUI together without PowerShell or batch scripts:

```bat
python start_system.py --local
```

The launcher automatically uses `.venv\Scripts\python.exe` when it exists. Press `Ctrl+C` once to stop all three services.

The older batch launcher remains available:

```bat
start_interface.bat
```

Local endpoints:

- Compiler GUI: `http://localhost:8501`
- Compiler API: `http://localhost:8000`
- Compiler API documentation: `http://localhost:8000/docs`
- Results portal: `http://localhost:8100/results`
- Results API documentation: `http://localhost:8100/docs`
- Results service health: `http://localhost:8100/health`

LM Studio is needed for selected AI question generation, AI review suggestions, or local-model translation fallback. Its OpenAI-compatible API defaults to `http://localhost:1234/v1`.

## Product Options

Product option ownership is configured in `config/products.json` through each product's `options_source`.

- BANKBI uses `BI_DWH.PIO_UTILITIES` and `BI_DWH.PIO_SUB_UTILITIES` through the `pio_utilities` Oracle adapter.
- BPM uses `UNI_REPOS.PIO_CONSOLE` and `UNI_REPOS.PIO_SUB_CONSOLE` through the `pio_console` Oracle adapter.
- Oracle credentials are read from `DB_DSN`, `DB_USER`, and `DB_PASS` in `.env` and are never stored in `products.json`.

For BANKBI, `PIO_UTILITIES` has the composite key `(CONSOLE_CODE, UTILITIY_CODE)`. The compiler converts it into one integer using `CONSOLE_CODE * 1000 + UTILITIY_CODE`. For example, database key `(2,2)` is compiler console `2002`. The selected `SUB_UTILITIY_CODE` is exported directly as `SUB_CONSOLE_CODE`.

For BPM, `PIO_CONSOLE.ID` is exported directly as `CONSOLE_CODE` and `PIO_SUB_CONSOLE.ID` is exported directly as `SUB_CONSOLE_CODE`. BPM console `6` currently has no sub-console rows and therefore uses `SUB_CONSOLE_CODE=0`.

Database-backed option loading and compilation fail closed when Oracle is unavailable or when a selected relationship no longer exists. There is no static fallback.

## Running On The Network

From CMD:

```bat
python start_system.py
```

The Python launcher detects the server LAN address, starts all services, opens the GUI, and configures network-accessible result links. Use `python start_system.py --help` for address, port, browser, and startup-check options. Allow inbound TCP ports `8000`, `8100`, and `8501` in the Windows firewall.

To validate dependencies and port availability without starting anything:

```bat
python start_system.py --check
```

The older PowerShell launcher remains available as `start_network.ps1`.

For production use, place the results service behind an HTTPS reverse proxy and then set:

```dotenv
RESULTS_PUBLIC_URL=https://results.internal.example
RESULTS_SECURE_COOKIES=true
```

The compiler can continue using the private server URL in `RESULTS_SERVICE_URL`.

## Result Package

Each existing v2 job is immutable and has this layout:

```text
<job-id>/
  manifest.json
  source/original.docx
  complete/result.json
  assets/<sha256>.<extension>  # present only in Assets mode when images exist
```

For the **Existing v2 results** format, `complete/result.json` is the canonical ordered result. Its root contains only `recordset`; each answer follows the `UNI_REPOS.CHATBOT_ANSWERS` shape and contains its `UNI_REPOS.USER_MANUAL_FAQ` question rows. IDs are sequential within the job. Version 2 packages do not contain section or size shards.

The v2 compilation form offers two image representations. `Assets` is the default: embedded DOCX images are deduplicated into `assets/` by SHA-256 and answer HTML uses relative paths. `Inline Base64` stores normalized `data:image/...;base64,...` sources directly in the populated answer text column and omits asset artifacts. Inline output is self-contained at the JSON-record level, but repeated images are not deduplicated and the result can be substantially larger. Remote image URLs are invalid in both modes.

The selected representation is recorded in `manifest.metadata.image_mode` as `assets` or `base64`. Version 2 manifests produced before this field was introduced remain valid and are interpreted as `assets`.

See [`RESULTS_CONTRACT.md`](RESULTS_CONTRACT.md) for the JSON and API contract.

### PIO Intent Package

Select **PIO intent package** in the compilation form to export the additional `pio-chatbot-faq` format. The DOCX upload and question-generation process is unchanged. Each heading becomes a separate intent, containing the heading and generated questions as phrases and one answer for the selected language.

```text
<package-id>.zip (contents at ZIP root)
  manifest.json
  intents.jsonl
  assets/<sha256>.<extension>  # omitted when there are no images
```

- **Intent status** defaults to `ACTIVE`; users can select `DRAFT` or `INACTIVE`.
- New PIO ZIPs open directly to `manifest.json`, `intents.jsonl` and `assets/`, with no wrapper folder. The importer still accepts older wrapped PIO packages; existing v1/v2 ZIP layouts are unchanged.
- Images are normal binary files, deduplicated by SHA-256. HTML references use `cb-asset-sha:<sha256>`; Base64 is not an output option for PIO packages.
- Package name defaults to the document filename without its extension. Version defaults to the compilation date (`YYYY.MM.DD`). Both are editable.
- Creator, country code, institution code and bank-map code are required. No tenant values are silently assigned.
- **Package database** is export metadata only: `oracle` uses schema `UNI_REPOS`; `sql_server` uses an empty schema. Existing console lookups still use Oracle. Confirm that the receiving system recognizes the selected console/sub-console codes.
- Every compilation generates new package and intent keys, including when compiling the same document again. Retrying publication preserves the already-generated keys.
- The portable package intentionally contains no original DOCX, processing metadata or numeric database IDs. Its manifest `source` describes the database/tenant, not the uploaded file. The portal offers the ZIP, JSONL and asset downloads instead of an original-DOCX download.

The receiving application's importer is responsible for assigning database IDs, attaching phrases/answers to intents and resolving asset hashes. This compiler does not write to the PIO Oracle/SQL Server tables or generate embeddings. Existing v1/v2 jobs remain readable.

### English/Arabic Translation and Coverage Validation

For PIO output, select **Document/source language**, then **Requested output languages**: **Source language only** or **English + Arabic**. Click **Compile Document**. The preview explicitly identifies the requested original and translation; selecting the document language alone does not request translation. English documents add Arabic; Arabic documents add English. Headings and generated questions are translated along with answer text and human-readable HTML attributes (`alt`, `title`, `aria-label`). The bilingual topic uses Arabic `title` and English `title_en`, and answers use language keys `"1"` and `"2"`. The selected intent status is unchanged.

Install the optional runtime and the exact v1.0 model packages once on the compiler machine:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-translation.txt
.\.venv\Scripts\python.exe setup_argos.py --download
.\.venv\Scripts\python.exe setup_argos.py --check
```

For offline deployment, copy both `.argosmodel` files named in `config/argos-models.json` to a local folder, then run:

```powershell
.\.venv\Scripts\python.exe setup_argos.py --from-dir "C:\path\to\model-files"
```

Setup checks the pinned SHA-256, direction and model version, and does not overwrite an unrelated existing model directory. Model version **1.0** is independent of the pinned Argos Python library version. By default, installed models live in `models/argos/` (Git-ignored); use `ARGOS_PACKAGES_DIR` to select another folder accessible to the compiler service. Models must be deployed separately on each machine. Review the model README/license and translation quality for your deployment.

Compilation does not download models. A lightweight readiness endpoint is available at `GET /translation/status`; missing models disable bilingual compilation without disabling source-only output. The compiler loads/tests the native model before DOCX conversion and question generation. HTML text nodes are translated in bounded chunks, while tags, links, image references, code/preformatted blocks and explicitly non-translatable content are preserved. No auxiliary sentence-splitting model is downloaded. Text inside screenshots is **not** translated, and the original binary assets are reused rather than duplicated.

The glossary in `config/translation-glossary.json` translates recurring labels such as **Add Flag → إضافة علامة** and explicitly preserves identifiers such as SMS/CIF. Set `TRANSLATION_GLOSSARY_PATH` to use a different reviewed glossary. Unchanged English prose, residual wrong-language prose and empty/non-prose replacements fail validation **per segment**, before caching or publication. These script-based checks detect coverage failures, not semantic inaccuracies or omissions; human review remains necessary.

#### Document-specific product names (no product-name registry required)

For bilingual uploads, the **Document-specific names** section lets users approve names for the current document only:

1. Upload the DOCX and click **Suggest names from this document**. Offline suggestions use trademark marks, naming context and repeated identifier-like spellings. They scan the document without a model server.
2. Optionally enable **Use local AI to suggest additional names** before clicking Suggest. This sends sampled excerpts across the document to the configured Model API URL. Suggestions include source evidence; names invented by the model are discarded. If the model is unavailable, offline/manual review remains available.
3. Review **Suggested names and evidence**, select actual names in **Names to keep unchanged**, and add any missing exact names in the multiline field. Nothing is selected or approved automatically. Do **not** approve generic words, UI actions such as Add Flag, or full sentences.
4. Check the approval box, then compile. Changing the names requires renewed approval. Changing the uploaded file clears the suggestions, names and approval.

Approved names must occur in the current document. The API binds the approval to the file's SHA-256 and the CLI also checks the converted text. Each exact occurrence (including names split by inline HTML formatting) is replaced with a unique placeholder before translation and restored afterward. Missing, changed, duplicated or invented placeholders stop publication. A word inside an approved full name is **not** exempted in unrelated prose; unknown English remains subject to the ordinary validation. Existing generic identifiers and label translations remain in the glossary, but product names are not added to a global hardcoded registry. Name detection is heuristic/model-assisted, not a guarantee that every name will be found; review and manual additions are important.

API clients can `POST /translation/terms` with multipart `file`, optional `use_ai=true`, `lm_base` and `lm_model`. The response contains `document_sha256`, `candidates` (`text`, `reason`, `occurrences`, `context`) and `warnings`—never approvals. To compile with explicitly approved names, send `preserve_terms` as a JSON array string and `terminology_document_sha256` as the SHA-256 of that same DOCX, along with `translate=true`. Stale document hashes, names absent from the source and invalid/bulk approval input are rejected before compilation. Names are limited to 100 short strings, 120 characters/10 words each, with a total JSON-escaped size of at most 2500 characters. DOCX name analysis reads at most 32 MiB of document/footnote/endnote XML and does not decode images.

For bilingual output, **Use local AI fallback for untranslated content** is enabled by default in the GUI and can be unchecked. It sends only failed segments to the configured **Model API URL / Model** (default: local LM Studio), requests a complete translation, and validates the result again. Start LM Studio's local server and load a translation-capable model before testing. No external translation provider is used unless you explicitly configure an external model endpoint. API/CLI fallback is opt-in: `translation_fallback=lmstudio` or `--translation-fallback lmstudio`, using the same model URL/name as question generation. Without fallback, a failed segment stops compilation instead of being mislabeled.

Model requests include `/no_think` for compatible Qwen runtimes. Only final `content` is parsed; separate `reasoning_content` is never used as the translation. Plain JSON, a single JSON code fence and a finished leading `<think>...</think>` wrapper are supported. Output truncation, endpoint/HTTP failures, malformed JSON, protected-name corruption and residual wrong-language prose have distinct content-free diagnostics. Retries explain the failure category to the model; they never let the model approve additional names.

Machine translations—especially financial terms and sentences split by inline formatting—require human review. Translation failures, empty translated prose or title/question length violations prevent publication of that compilation; text is not silently truncated. In bilingual mode, explicitly requested alternative-question generation also fails compilation if a processed section cannot generate valid source-language questions, rather than silently omitting them. Disable alternative-question generation if only headings/answers are required. Source-only generation retains its existing resilient behaviour. Optional translation does not change the v2 package format or add direct database uploads.

PIO v1 ZIP contents remain unchanged. The compiler writes a sibling `<job-id>.metadata.json` containing source language, available languages and translation status, bound to the ZIP's SHA-256 and job ID. Publication sends it as authenticated `X-Compilation-Metadata`; spooling/retry retains the pair. Keep the sidecar next to the ZIP when using `publish_bundle`. Restart the results service as well as the compiler/GUI to apply the catalog migration. New jobs expose `source_language`, `content_languages`, `translation_requested` and `translation_status`; bilingual jobs retain the selected source ID in legacy `language`, and language filters match either available language. Existing/imported ZIPs without provenance expose available languages and an unknown source/status rather than guessing the translation direction. Existing catalog rows are backfilled from their stored intents without changing their ZIPs.

When names are approved, catalog metadata additionally includes `terminology: {source_sha256, approved_terms, policy: "user_approved"}` for audit. Publication retries retain this audit alongside the bound ZIP. Deploy the updated results service as well as the compiler/API/GUI before using approved names; older service versions do not understand the optional terminology metadata extension. The portable ZIP/PIO manifest is still unchanged.

### Hybrid bilingual sources (PIO)

Use this mode when the English and Arabic manuals differ. Neither file needs editing, and either language document may be omitted.

1. Select **Hybrid bilingual sources**, choose the product/console, and fill in the required PIO tenant/creator fields.
2. Upload the **English original DOCX** and/or **Arabic original DOCX** in their language-specific slots.
3. Optionally click **Preview source alignment**. Review the outlines/excerpts and set or remove one-to-one topic matches. Section numbers alone never establish a match. Optional local-AI suggestions are proposals only; approve the reviewed mapping before compiling, or clear it to use conservative automatic matching.
4. Optionally review **Document-specific names** across the supplied files. Approvals and mappings are bound to both file hashes and reset when either upload changes; names are not installed in a global registry.
5. Choose whether to generate alternative questions. For matched topics, each language's questions are generated from its own original. For unmatched topics, source questions are generated first, then the heading, questions and answer are translated.
6. Compile and inspect/download the **Section source and translation report**. Original answers retain the converter-supported HTML formatting, tables and images from their respective documents. Distinct language-specific images remain distinct; identical bytes are deduplicated. English labels already in an Arabic original are retained, not retranslated.

Automatic matching uses English labels embedded in Arabic headings and parent context; ambiguous topics remain unmatched. Every recognized source section appears exactly once: a confirmed pair becomes one intent; every unpaired section becomes its own bilingual intent through fallback translation. Content embedded inside a broader section is not automatically split into paragraph-span matches. Headings at levels 1–9 and automatic Word numbering are recognized. Styled cached TOC entries are excluded; excluded front-matter node counts are explicit in each document's extraction report. A document without recognized headings is retained as one section using its filename as the title. Unsupported/ambiguous boundaries stop extraction rather than accepting a partial outline.

Automatic labels must have the same normalized significant English words; partial or extended labels require review rather than an automatic match.

Each language indicator distinguishes **original source**, **document not supplied — machine-translated**, and **no confirmed matching section in supplied document — machine-translated**. The JSON report also records translation engines, matches, source IDs, warnings, errors and coverage totals. Script/coverage validation does not prove semantic translation quality: review real model output, particularly financial terminology and screenshots (no OCR).

Translation initializes only when an unmatched section needs it. Fully matched jobs require no Argos runtime. Hybrid mode with **Use local AI fallback for untranslated content** enabled can use the configured model even if Argos is unavailable; API/CLI must explicitly opt in to `lmstudio`. Without a usable engine, failures remain visible and no partial bilingual ZIP is published. Requested question-generation failures also block publication. Empty container headings are retained and flagged, without invented answer text or questions.

#### Source-grounded Latin terms and targeted recovery

Hybrid mode now automatically protects **bounded, evidenced terms**, rather than rejecting all Latin letters in Arabic translations. Evidence includes short capitalized labels embedded in substantial Arabic prose, camel-case identifiers, explicitly introduced/trademarked Latin names, parenthesized/assigned codes, nearby function/operator lists, and date-format notation. This is local to the uploaded originals: there is no hardcoded product-name registry. An English paragraph is **not** a whitelist of its words; arbitrary English sentences, capitalization alone, and long English passages inside an Arabic file do not grant an exemption. Ambiguous terms can still be explicitly approved using **Document-specific names**.

Original answers are unchanged. Generated native Arabic questions may retain source identifiers with normalized case/Unicode, but still require Arabic prose and reject introduced foreign terms or English sentence runs. For translations, the selected source terms are masked/restored using the same exact-occurrence/placeholder checks as approved names, including across inline formatting. Their components are not independently exempted unless separately evidenced. The source-term evidence is included in `terminology.source_grounded` in the processing report; each translated counterpart lists its actually `preserved_terms` and a nonblocking warning. The GUI shows **Source-grounded terms retained in translations**, and portal labels identify retained terms. Review these heuristic selections and translation meaning before production use.

Recovery remains bounded and does not skip required content:

- Local translation fallback normally allows two attempts. Truncation enables a third attempt and increases the response budget from 1500 to at most 6000 tokens. Truncated output is never repaired into an accepted answer. Already accepted text segments stay cached within that compilation.
- Native question generation keeps accepted alternatives and requests corrections only for an incomplete/invalid section, for up to three attempts. Truncation increases its bounded budget; invalid JSON and wrong-language questions get explicit corrective instructions. Transport failures use the client's existing bounded transport retry, rather than repeatedly restarting the document.
- Downloaded reports include per-section `diagnostics`: stage/language, stable error `code`, status, attempt outcomes/budgets, and translation location. Rejected foreign words are recorded as a small bounded `residual_tokens` list in the report, not ordinary logs; full rejected model responses are not retained. Report files therefore contain document-derived terms and should be handled as sensitive source material.

Before falling back to LM Studio, Argos retries a rejected text chunk using smaller sentence/clause boundaries and keeps protected terms outside those model calls. Simple approved acronyms can keep their source plural form (for example `PDFs`), and automatic single-word labels no longer mask part of a different title such as `Legal Fees`. Numeric checks compare the numbers in source and translated prose, including common Arabic digit forms. These checks are safeguards, not proof of semantic accuracy.

#### Background compilation and portal results

The GUI submits translated single-document and hybrid jobs in the background. Click **Open job in the results portal** after the upload is accepted. There is no required approval step. The portal shows queued/processing/publishing status, then one of two outcomes for extracted content:

- **Complete:** all requested content passed validation. Open or download the usual PIO ZIP.
- **Available content — bilingual package incomplete:** view original answers, accepted questions and complete accepted translation counterparts. Missing counterparts are marked **Translation unavailable**. The preview and diagnostics can be downloaded as JSON, but are not a PIO package. The preview shows answer text, not original formatting or screenshots; those remain in complete packages.

If you want Argos-only translation, uncheck **Use local AI fallback for untranslated content**. Question generation can still use LM Studio separately. Invalid uploads can still be rejected up front; a failure before usable content can be recovered appears as a failed job in the portal. If the results service is offline, the link can be temporarily unavailable until the compiler can post the job status.

The compiler stores queued uploads and accepted-section checkpoints under `output/compilations/` until it can post the final outcome. If the compiler restarts during a job, it can reuse accepted questions and translations from that same job; a new upload starts a new job. Publication retries retain the completed output and do not rerun the models. Keep this queue on persistent storage and configure `RESULTS_PUBLISH_TOKEN` so the compiler can deliver results to the authenticated portal.

Background compilation has no overall time limit by default. Set `COMPILATION_TIMEOUT_SECONDS` on the compiler process to a positive integer to limit each attempt, or `0` for no limit. This does not disable individual model or publication request timeouts. Interrupted and partial jobs retain their inputs and accepted-section checkpoints under `output/compilations/<job-id>/`. To resume that same job after the status has been posted, create an empty file named `resume.request` in that directory; the worker will reuse compatible checkpoints. Preserve this directory as it contains source documents. Successfully published jobs are cleaned up as before; retained jobs need an explicit retention policy. Older jobs already cleaned up cannot be resumed this way.

TranslateGemma language failures include up to eight bounded residual words in the authenticated processing report; numeric failures include only source and translated number counts, not the values. Reports may contain sensitive document terms and should be access-controlled. Counts alone cannot establish which numeric value changed.

For English-to-Arabic hybrid translation, if the configured question model is available, residual English is eligible for an automatic contextual check only when each bounded phrase exactly matches the current source segment. The separately configured question model receives the source, translation and phrases and must explicitly classify all of them as names, identifiers or interface/item labels. Invalid or ambiguous responses fail closed; numbers and placeholders remain validated. Accepted phrases appear in `preserved_terms`, but model classification is not a guarantee of semantic correctness. This check sends document text to the configured question-model endpoint, which must be trusted. If no question model is configured, this check is disabled. Compiler logs provide cumulative TranslateGemma call counts, input characters, short calls, model time, cache hits, name checks and recovery calls; they do not include the document text.

On Windows, atomic checkpoint writes retry briefly when a file is locked. If a write still fails with a Windows access/sharing conflict, the worker retries compilation once with the same job ID and accepted-section cache. If the job cannot complete, the portal shows a failed job, with a **Download interrupted processing report** link when a checkpoint was saved. The compiler also keeps available diagnostics in `output/failed/<job-id>.processing.json` and `output/failed/<job-id>.error.json`. An interrupted report can contain pending intents; it is not a result package.

#### Progress and LM Studio logs

Both **Single document** and **Hybrid bilingual sources** log the question batch's language, planned items/initial model calls, current item/total, running successful/failed counts, success rate, recovered sections, model-call count, and a final summary with elapsed time. Strict early failures also print a stopped summary with remaining items. Hybrid mode additionally prints a union-of-sources plan, per-language question batch totals, and running/final intent totals for originals plus translated gaps.

Counts intentionally distinguish three levels: an **item/intent** is counted once after processing, a **model call** is a generation/validation attempt (including corrective retries), and an **HTTP attempt** is a request to LM Studio (including client-level retries). A recovered item is successful, not a failed item. Initial request counts are estimates before retries; translation model-call totals cannot be predicted exactly because Argos, protected terms and caches can bypass LM Studio. Question batches report HTTP-attempt deltas when using the real LM client; cumulative client totals can span both language batches.

LM Studio payload logs include HTTP status, finish reason, character count, token usage when returned by the server, response budget and timing. Structured JSON/fallback requests retain categorized failure codes and also log cumulative fallback segment success/failure rates and retry recoveries. A received/complete payload is **not** automatically an accepted question or translation: language/JSON/placeholder validation may still reject it. These added INFO logs show metadata/counts, not complete payloads or document snippets; existing DEBUG diagnostics should still be treated as sensitive. Restart the compiler API to load logging changes.

Successful hybrid jobs keep three files together outside the strict PIO v1 ZIP: `<job>.zip`, `<job>.metadata.json`, and `<job>.processing.json`. Publication first imports the ZIP, then uploads the checksum-bound report. If report publication fails, the portal marks indicators pending and the compiler retries the report even when the ZIP was already imported. Legacy synchronous clients can still use `retry_results.py` for their spool. In synchronous hybrid compilation, failed sections still return HTTP 422 with `job_id` and `processing_report`; a timeout after inventory creation returns HTTP 504. Those reports are retained under `output/failed/`.

**Deploy/restart all three services together.** Back up the results catalog first. Results-service startup migrates SQLite in place to schema version **5**, adding compilation status/preview storage alongside existing report storage. Existing packages/ZIPs remain unchanged.

Hybrid API clients send multipart `POST /hybrid/preview` with optional `english_file`/`arabic_file`, `use_ai`, `lm_base`, and `lm_model`. To compile, send `POST /compile` with `processing_mode=hybrid`, `output_format=pio`, the same language-specific file slots and normal product/PIO settings. Do not use the single `file` slot. Optional `alignment_review` is a JSON string containing `{document_hashes, matches}`; matches contain only `english_id`/`arabic_id`. Optional `preserve_terms` approvals require `hybrid_document_hashes` (a JSON object keyed by language ID) matching all supplied files. `translate=true` is unnecessary: hybrid output is always bilingual. See [`RESULTS_CONTRACT.md`](RESULTS_CONTRACT.md) for report endpoints and provenance fields.

## Team Workflow

1. An operator uploads a DOCX through the compiler GUI.
2. The GUI returns a job ID and a portal link when publication completes.
3. Any authenticated user can open the results catalog, filter jobs, inspect ordered answers and questions, and download individual artifacts or the complete ZIP.
4. Automated consumers use a read token and the catalog `/api/v1` endpoints plus the v2 recordset endpoints.
5. Only administrators can delete jobs. Jobs are retained until explicitly deleted.

## CLI Export

The converter can generate a local job package without the web interface:

```powershell
.\.venv\Scripts\python.exe main.py --in backup\EN_doc.docx --out output\work\manual --jobs-dir output\jobs --product BANKBI --lang 2 --console 2002 --sub-console 32 --answers-to OTH --image-mode assets --gen-questions --lm-model qwen/qwen3-8b
```

Use `--image-mode base64` when the consumer needs images embedded directly in each answer record.

Omit `--gen-questions` to export headings and answers without generated alternatives.

For a PIO package (tenant values below are examples; replace them with your actual scope):

```powershell
.\.venv\Scripts\python.exe main.py --in backup\EN_doc.docx --out output\work\pio --jobs-dir output\jobs --product BANKBI --lang 2 --console 2002 --sub-console 32 --answers-to OTH --output-format pio --package-database oracle --created-by "Your name" --country-code 400 --inst-code 1 --bank-map-code CAP --intent-status ACTIVE
```

Use `--package-name` and `--package-version` to override the filename/date defaults, or `--package-database sql_server` for an empty schema. PIO always outputs binary assets, even if an API/CLI caller also sends `image_mode=base64`.

Append `--translate` to the PIO command to include the other language using the installed Argos models. API callers send `translate=true` with `output_format=pio`; use `background=true` for asynchronous portal results. Translation is rejected for v2 output. Legacy synchronous requests still return errors for unavailable models or failed content and do not publish a partial result.

For local-model recovery of failed segments, also append:

```powershell
--translation-fallback lmstudio --lm-base http://localhost:1234/v1 --lm-model qwen/qwen3-8b
```

For explicitly approved document names, create a UTF-8 JSON array file (for example `["YourProduct Collections®"]`) and append `--preserve-terms-file path\to\approved-names.json`. These names are source-validated, not installed globally. Keep the generated `.metadata.json` alongside its ZIP when publishing so the approval audit survives retries.

Hybrid example (replace tenant/console values with your actual selection):

```powershell
.\.venv\Scripts\python.exe main.py --processing-mode hybrid --english-in "english.docx" --arabic-in "arabic.docx" --out output\work\hybrid --jobs-dir output\jobs --product BANKBI --console 2002 --sub-console 32 --output-format pio --created-by "Your name" --country-code 400 --inst-code 1 --bank-map-code CAP --translation-fallback lmstudio --lm-base http://localhost:1234/v1 --lm-model qwen/qwen3-8b
```

Omit either input flag for a single-original hybrid job. Add `--gen-questions` for native alternative questions and `--alignment-file reviewed-alignment.json` for an explicitly reviewed, hash-bound mapping from the preview. `--limit` is rejected in hybrid mode so sections cannot be silently skipped. CLI diagnostics remain in the selected `--out` folder, including `processing_report.json` on section failures. Keep both generated sidecars alongside the ZIP when publishing/retrying.

## Verification

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m compileall -q main.py interface_api.py interface_gui.py src results_service
.\.venv\Scripts\python.exe -m pip check
```

## Backup

Back up the complete directory configured by `RESULTS_STORAGE_DIR` while the service is stopped. It contains the SQLite catalog, imported job directories, and downloadable bundles. The default is `results_data/`.

## Troubleshooting

- A compiler `/health` response of `503` means product configuration or its Oracle lookup is unavailable; it is not a DOCX parser error. Check the JSON response with `Invoke-RestMethod http://127.0.0.1:8000/health` and review `logs/api_<date>.log` for the underlying safe error.
- A result marked **Pending** is safely stored under `output/spool/`. Confirm the results service is reachable and `RESULTS_PUBLISH_TOKEN` is correct, then run another compilation to trigger retries.
- Pending bundles can also be retried directly with `.\.venv\Scripts\python.exe retry_results.py`.
- If portal login is unavailable, create or list accounts with `python -m results_service.cli`.
- If product console options do not load, validate `config/products.json`, verify `DB_DSN`, `DB_USER`, and `DB_PASS`, and confirm that the Oracle user can read the configured tables.
- If AI alternatives fail, verify LM Studio is running and the selected model is loaded. Source-only single-document jobs retain the heading; bilingual/hybrid jobs fail visibly instead of publishing missing requested questions.
