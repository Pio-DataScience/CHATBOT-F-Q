"""FastAPI backend for FAQ document compilation and result publication."""

import logging
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from datetime import datetime
from pathlib import Path

import oracledb
from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from src.results.publisher import (
    PublicationError,
    publish_bundle,
    retry_spool,
    spool_bundle,
)


PROJECT_ROOT = Path(__file__).resolve().parent
load_dotenv(PROJECT_ROOT / ".env")

log_dir = PROJECT_ROOT / "logs"
log_dir.mkdir(exist_ok=True)
log_filename = f"api_{datetime.now().strftime('%Y-%m-%d')}.log"
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    handlers=[
        logging.FileHandler(log_dir / log_filename, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
logger = logging.getLogger(__name__)

app = FastAPI(title="FAQ Compilation API", version="1.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

DB_DSN = os.getenv("DB_DSN", "192.168.30.43:1521/OPENBI2")
DB_USER = os.getenv("DB_USER", "UNI_REPOS")
DB_PASS = os.getenv("DB_PASS", "UNI_REPOS")
RESULTS_SERVICE_URL = os.getenv("RESULTS_SERVICE_URL", "http://localhost:8100").rstrip("/")
RESULTS_PUBLIC_URL = os.getenv("RESULTS_PUBLIC_URL", RESULTS_SERVICE_URL).rstrip("/")
RESULTS_PUBLISH_TOKEN = os.getenv("RESULTS_PUBLISH_TOKEN", "")
MAX_DOCX_BYTES = int(os.getenv("MAX_DOCX_BYTES", str(100 * 1024 * 1024)))
UPLOAD_CHUNK_BYTES = 1024 * 1024


def get_db_connection():
    """Create and return an Oracle connection for lookup and health endpoints."""
    try:
        return oracledb.connect(user=DB_USER, password=DB_PASS, dsn=DB_DSN)
    except Exception as exc:
        logger.error("Database connection failed: %s", exc)
        raise HTTPException(status_code=500, detail="Database connection failed") from exc


@app.get("/")
async def root():
    return {
        "message": "FAQ Compilation API",
        "endpoints": {
            "console_options": "/options/console",
            "subconsole_options": "/options/subconsole/{console_id}",
            "compile_document": "/compile",
        },
    }


@app.get("/options/console")
async def get_console_options():
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT ID, DESC_ENG, DESC_NAT
            FROM UNI_REPOS.PIO_CONSOLE
            ORDER BY ID
            """
        )
        results = [
            {"id": row[0], "desc_eng": row[1], "desc_nat": row[2]}
            for row in cursor
        ]
        cursor.close()
        logger.info("Retrieved %d console options", len(results))
        return {"consoles": results}
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Error fetching console options: %s", exc)
        raise HTTPException(status_code=500, detail="Error fetching console options") from exc
    finally:
        if conn:
            conn.close()


@app.get("/options/subconsole/{console_id}")
async def get_subconsole_options(console_id: int):
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT ID, DESC_ENG, DESC_NAT
            FROM UNI_REPOS.PIO_SUB_CONSOLE
            WHERE CONSOLE_ID = :console_id
            ORDER BY ID
            """,
            {"console_id": console_id},
        )
        results = [
            {"id": row[0], "desc_eng": row[1], "desc_nat": row[2]}
            for row in cursor
        ]
        cursor.close()
        logger.info(
            "Retrieved %d subconsole options for console %d",
            len(results),
            console_id,
        )
        return {"subconsoles": results}
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Error fetching subconsole options: %s", exc)
        raise HTTPException(status_code=500, detail="Error fetching subconsole options") from exc
    finally:
        if conn:
            conn.close()


@app.post("/compile")
async def compile_document(
    file: UploadFile = File(...),
    console_id: int = Form(...),
    sub_console_id: int = Form(...),
    country: int = Form(...),
    inst: int = Form(...),
    lang: int = Form(...),
    answers_to: str = Form(...),
    bank_map: str = Form(default=""),
    gen_questions: bool = Form(default=False),
    lm_base: str = Form(default="http://localhost:1234/v1"),
    lm_model: str = Form(default=""),
    qmin: int = Form(default=3),
    qmax: int = Form(default=8),
    q_max_words: int = Form(default=12),
):
    """Compile an uploaded DOCX and publish or spool its exported result."""
    temp_dir = None
    work_dir = None
    job_dir = None
    bundle_path = None
    artifacts_secured = False
    try:
        safe_filename = Path((file.filename or "").replace("\\", "/")).name
        if not safe_filename or Path(safe_filename).suffix.lower() != ".docx":
            raise HTTPException(status_code=400, detail="Only DOCX files are supported")
        if qmin <= 0 or qmax <= 0 or q_max_words <= 0:
            raise HTTPException(status_code=400, detail="Question settings must be positive")
        if qmin > qmax:
            raise HTTPException(status_code=400, detail="qmin must not exceed qmax")
        if answers_to not in {"AR", "OTH"}:
            raise HTTPException(status_code=400, detail="answers_to must be AR or OTH")

        job_id = uuid.uuid4().hex
        temp_dir = Path(tempfile.mkdtemp(prefix=f"faq-{job_id}-"))
        source_path = temp_dir / safe_filename
        size = 0
        with source_path.open("wb") as target:
            while chunk := await file.read(UPLOAD_CHUNK_BYTES):
                size += len(chunk)
                if size > MAX_DOCX_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail=f"DOCX exceeds the {MAX_DOCX_BYTES // (1024 * 1024)} MiB limit",
                    )
                target.write(chunk)
        logger.info("Received DOCX for job %s (%d bytes)", job_id, size)

        work_dir = PROJECT_ROOT / "output" / "work" / job_id
        jobs_dir = PROJECT_ROOT / "output" / "jobs"
        job_dir = jobs_dir / job_id
        command = [
            sys.executable,
            str(PROJECT_ROOT / "main.py"),
            "--in",
            str(source_path),
            "--out",
            str(work_dir),
            "--mode",
            "concat",
            "--job-id",
            job_id,
            "--jobs-dir",
            str(jobs_dir),
            "--country",
            str(country),
            "--inst",
            str(inst),
            "--lang",
            str(lang),
            "--console",
            str(console_id),
            "--sub-console",
            str(sub_console_id),
            "--bank-map",
            bank_map,
            "--answers-to",
            answers_to,
            "--lm-base",
            lm_base,
            "--lm-model",
            lm_model,
            "--qmin",
            str(qmin),
            "--qmax",
            str(qmax),
            "--q-max-words",
            str(q_max_words),
        ]
        if gen_questions:
            command.append("--gen-questions")

        logger.info("Starting compilation for job %s", job_id)
        result = subprocess.run(command, cwd=PROJECT_ROOT, timeout=3600)
        if result.returncode != 0:
            logger.error("Compilation failed for job %s with code %d", job_id, result.returncode)
            raise HTTPException(status_code=500, detail="Document compilation failed")

        bundle_path = jobs_dir / f"{job_id}.zip"
        if not bundle_path.is_file():
            raise HTTPException(status_code=500, detail="Compilation did not produce a result bundle")

        spool_dir = PROJECT_ROOT / "output" / "spool"
        publication_status = "pending"
        message = "Compilation completed; publication is queued for retry."
        if RESULTS_PUBLISH_TOKEN:
            retry_statuses = retry_spool(
                spool_dir, RESULTS_SERVICE_URL, RESULTS_PUBLISH_TOKEN
            )
            if retry_statuses:
                logger.info("Retried %d pending result bundles", len(retry_statuses))
            try:
                publish_bundle(
                    bundle_path, RESULTS_SERVICE_URL, RESULTS_PUBLISH_TOKEN
                )
                publication_status = "published"
                message = "Document compiled and published successfully."
                artifacts_secured = True
            except PublicationError as exc:
                logger.warning("Publication failed for job %s: %s", job_id, exc)
                try:
                    spool_bundle(bundle_path, spool_dir)
                    artifacts_secured = True
                except OSError as spool_exc:
                    logger.error("Could not spool job %s: %s", job_id, spool_exc)
                    raise HTTPException(
                        status_code=500,
                        detail="Compilation succeeded, but publication could not be queued",
                    ) from spool_exc
        else:
            logger.info("Publication token is not configured; spooling job %s", job_id)
            try:
                spool_bundle(bundle_path, spool_dir)
                artifacts_secured = True
            except OSError as exc:
                logger.error("Could not spool job %s: %s", job_id, exc)
                raise HTTPException(
                    status_code=500,
                    detail="Compilation succeeded, but publication could not be queued",
                ) from exc

        response = {
            "status": "success",
            "message": message,
            "job_id": job_id,
            "publication_status": publication_status,
        }
        if publication_status == "published":
            response["portal_url"] = f"{RESULTS_PUBLIC_URL}/results/{job_id}"
        return response
    except HTTPException:
        raise
    except subprocess.TimeoutExpired as exc:
        logger.error("Compilation timed out")
        raise HTTPException(status_code=504, detail="Compilation timed out") from exc
    except Exception as exc:
        logger.exception("Compilation error")
        raise HTTPException(status_code=500, detail="Compilation error") from exc
    finally:
        try:
            await file.close()
        except Exception as exc:
            logger.warning("Could not close uploaded file: %s", exc)
        if temp_dir is not None:
            shutil.rmtree(temp_dir, ignore_errors=True)
        if work_dir is not None:
            shutil.rmtree(work_dir, ignore_errors=True)
        if artifacts_secured:
            if job_dir is not None:
                shutil.rmtree(job_dir, ignore_errors=True)
            if bundle_path is not None:
                bundle_path.unlink(missing_ok=True)


@app.get("/health")
async def health_check():
    """Verify API and Oracle lookup connectivity."""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT 1 FROM DUAL")
        cursor.fetchone()
        cursor.close()
        conn.close()
        return {"status": "healthy", "database": "connected"}
    except Exception as exc:
        return JSONResponse(
            status_code=503,
            content={
                "status": "unhealthy",
                "database": "disconnected",
                "error": str(exc),
            },
        )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("interface_api:app", host="0.0.0.0", port=8000, reload=False)
