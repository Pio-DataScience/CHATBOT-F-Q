# FAQ Document Processing System

This system converts DOCX manuals into versioned JSON result packages. Each document becomes an isolated job that can be viewed and downloaded from an authenticated internal results portal. `config/products.json` defines whether each product loads console options from Oracle or from the file. BANKBI and BPM both use product-specific Oracle adapters.

## Architecture

```text
Streamlit GUI :8501
    -> Compiler API :8000
        -> BANKBI console lookups in Oracle BI_DWH
        -> DOCX conversion and optional LM Studio generation :1234
        -> database-shaped complete JSON, deduplicated assets, source DOCX
        -> authenticated publication
    -> Results service and portal :8100
```

If publication is temporarily unavailable, completed ZIP packages remain under `output/spool/` and are retried by the next compilation. Email attachments are not required; send users the portal URL instead.

## Installation

Python 3.11 is recommended.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.template .env
```

Update `.env` with the read-only Oracle credentials, LM Studio settings, results URLs, and the publisher token described below. Never commit `.env`.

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

LM Studio is required only when AI question generation is selected. Its OpenAI-compatible API defaults to `http://localhost:1234/v1`.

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

Each job is immutable and has this layout:

```text
<job-id>/
  manifest.json
  source/original.docx
  complete/result.json
  assets/<sha256>.<extension>
```

`complete/result.json` is the canonical ordered result. Its root contains only `recordset`; each answer follows the `UNI_REPOS.CHATBOT_ANSWERS` shape and contains its `UNI_REPOS.USER_MANUAL_FAQ` question rows. IDs are sequential within the job. Version 2 packages do not contain section or size shards.

The manifest lists every artifact with its byte size and SHA-256 checksum. Embedded DOCX images are deduplicated into `assets/` and referenced by relative path from answer HTML. Packages remain self-contained and do not permit inline or remote answer images.

See [`RESULTS_CONTRACT.md`](RESULTS_CONTRACT.md) for the JSON and API contract.

## Team Workflow

1. An operator uploads a DOCX through the compiler GUI.
2. The GUI returns a job ID and a portal link when publication completes.
3. Any authenticated user can open the results catalog, filter jobs, inspect ordered answers and questions, and download individual artifacts or the complete ZIP.
4. Automated consumers use a read token and the catalog `/api/v1` endpoints plus the v2 recordset endpoints.
5. Only administrators can delete jobs. Jobs are retained until explicitly deleted.

## CLI Export

The converter can generate a local job package without the web interface:

```powershell
.\.venv\Scripts\python.exe main.py --in backup\EN_doc.docx --out output\work\manual --jobs-dir output\jobs --product BANKBI --lang 2 --console 2002 --sub-console 32 --answers-to OTH --gen-questions --lm-model qwen/qwen3-8b
```

Omit `--gen-questions` to export headings and answers without generated alternatives.

## Verification

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m compileall -q main.py interface_api.py interface_gui.py src results_service
.\.venv\Scripts\python.exe -m pip check
```

## Backup

Back up the complete directory configured by `RESULTS_STORAGE_DIR` while the service is stopped. It contains the SQLite catalog, imported job directories, and downloadable bundles. The default is `results_data/`.

## Troubleshooting

- A result marked **Pending** is safely stored under `output/spool/`. Confirm the results service is reachable and `RESULTS_PUBLISH_TOKEN` is correct, then run another compilation to trigger retries.
- Pending bundles can also be retried directly with `.\.venv\Scripts\python.exe retry_results.py`.
- If portal login is unavailable, create or list accounts with `python -m results_service.cli`.
- If product console options do not load, validate `config/products.json`, verify `DB_DSN`, `DB_USER`, and `DB_PASS`, and confirm that the Oracle user can read the configured tables.
- If AI alternatives fail, verify LM Studio is running and the selected model is loaded. The job still contains the original heading question.
