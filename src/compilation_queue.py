"""Durable local submission queue for autonomous bilingual compilation."""

import json
import logging
import os
import shutil
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path
from threading import Event, Thread
from time import monotonic

import requests

from src.results.compilation import JOB_ID, validate_snapshot, write_snapshot
from src.results.publisher import publish_bundle
from src.results.report import MAX_REPORT_BYTES, validate_report, write_json

logger = logging.getLogger(__name__)


def compilation_timeout():
    """Overall attempt limit in seconds; zero disables it, not HTTP timeouts."""
    value = os.getenv("COMPILATION_TIMEOUT_SECONDS", "0")
    try:
        seconds = int(value)
        if seconds < 0:
            raise ValueError
        return seconds
    except ValueError:
        raise ValueError("COMPILATION_TIMEOUT_SECONDS must be a non-negative integer") from None


def queue_path(path):
    """Keep nested checkpoint/export paths usable on Windows without a policy change."""
    path = Path(path).absolute()
    if os.name != "nt" or str(path).startswith("\\\\?\\"):
        return path
    value = str(path)
    return Path("\\\\?\\UNC\\" + value[2:] if value.startswith("\\\\") else "\\\\?\\" + value)


def post_snapshot(url, token, snapshot, *, timeout=(3, 15)):
    if not token:
        return False
    try:
        response = requests.post(f"{url}/api/v1/jobs/{snapshot['job_id']}/compilation",
                                 data=json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
                                 headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"}, timeout=timeout)
        return response.status_code == 200
    except requests.RequestException:
        return False


def _read_diagnostic(path, limit):
    try:
        with path.open("rb") as source:
            data = source.read(limit + 1)
        if len(data) <= limit:
            value = json.loads(data)
            if isinstance(value, dict):
                return value
    except (OSError, ValueError, RecursionError):
        pass
    return {}


class CompilationWorker:
    def __init__(self, project_root, service_url, token):
        self.root = Path(project_root)
        self.queue = self.root / "output" / "compilations"
        self.url, self.token = service_url, token
        self.stop = Event()
        self.thread = Thread(target=self._loop, name="bilingual-compilation", daemon=True)

    def _loop(self):
        self.queue.mkdir(parents=True, exist_ok=True)
        # Hold a separate SQLite writer lock for this worker's lifetime. It is
        # released on shutdown/crash; submissions only touch job directories.
        while not self.stop.is_set():
            try:
                with closing(sqlite3.connect(self.queue / "worker.sqlite", timeout=0.5)) as lock:
                    lock.execute("BEGIN EXCLUSIVE")
                    self._consume()
            except sqlite3.OperationalError:
                self.stop.wait(2)

    def _consume(self):
        while not self.stop.is_set():
            for request_path in sorted(self.queue.glob("*/request.json")):
                if self.stop.is_set():
                    return
                if not JOB_ID.fullmatch(request_path.parent.name):
                    continue
                try:
                    self.run_job(request_path.parent)
                except Exception:
                    logger.exception("Autonomous job %s could not advance; retained on disk", request_path.parent.name)
            self.stop.wait(5)

    def run_job(self, directory):
        directory = queue_path(directory)
        job_id = directory.name
        request = json.loads((directory / "request.json").read_text(encoding="utf-8"))
        outcome = directory / "outcome.json"
        retained = directory / "interrupted-published.json"
        resume = directory / "resume.request"
        if retained.exists():
            if not resume.exists():
                return
            outcome.unlink(missing_ok=True)
            retained.unlink(missing_ok=True)
            resume.unlink(missing_ok=True)

        def status(state, message, **extra):
            return {"job_id": job_id, "filename": request["filename"], "status": state, "message": message, **extra}

        if not outcome.exists():
            # An unfinished run, not a finished outcome, can be restarted.
            # Use a fresh per-attempt directory so even an orphaned subprocess
            # after a forced shutdown cannot overwrite the new run's outputs.
            from uuid import uuid4
            attempt = directory / f"attempt-{uuid4().hex}"
            work, jobs = attempt / "work", attempt / "jobs"
            bundle = jobs / f"{job_id}.zip"
            command = request["command"]
            command[command.index("--out") + 1] = str(work)
            command[command.index("--jobs-dir") + 1] = str(jobs)
            command.extend(["--section-checkpoints", str(directory / "accepted-sections")])
            post_snapshot(self.url, self.token, status("processing", "Processing sections and validating translations."), timeout=(2, 3))
            timed_out = False
            timeout_seconds = compilation_timeout()
            with subprocess.Popen(command, cwd=self.root) as process:
                started = monotonic()
                while process.poll() is None:
                    if self.stop.wait(5):
                        process.kill()
                        return
                    if timeout_seconds and monotonic() - started >= timeout_seconds:
                        timed_out = True
                        process.kill()
                        process.wait()
                        break
                    report_path = work / "processing_report.json"
                    if report_path.is_file():
                        try:
                            report = json.loads(report_path.read_text(encoding="utf-8"))
                            rows = report["sections"]
                        except (OSError, ValueError, KeyError):
                            continue  # The compiler may be replacing the checkpoint.
                        post_snapshot(self.url, self.token, status("processing", "Processing sections and validating translations.",
                                      progress={"processed": sum(s["status"] != "pending" for s in rows), "total": len(rows)}), timeout=(2, 3))
            preview = work / "portal-preview.json"
            if process.returncode == 0 and bundle.is_file():
                write_snapshot(outcome, {"bundle": str(bundle)})
            elif preview.is_file() and not timed_out:
                snapshot = validate_snapshot(json.loads(preview.read_text(encoding="utf-8")), job_id)
                write_snapshot(outcome, snapshot)
            else:
                failure = _read_diagnostic(work / "compilation_error.json", 65536)
                file_conflict = failure.get("code") == "windows_file_conflict"
                checkpoint = _read_diagnostic(work / "processing_report.json", MAX_REPORT_BYTES)
                diagnostics = queue_path(self.root / "output" / "failed")
                extra = {}
                if checkpoint:
                    try:
                        validate_report(checkpoint, job_id=job_id)
                        checkpoint["status"] = "interrupted"
                        checkpoint["bundle_sha256"] = None
                        rows = checkpoint["sections"]
                        extra = {"report": checkpoint, "progress": {"processed": sum(row["status"] != "pending" for row in rows), "total": len(rows)}}
                    except (ValueError, TypeError, KeyError) as exc:
                        logger.warning("Invalid checkpoint for job %s: %s", job_id, exc)
                        extra = {}
                try:
                    diagnostics.mkdir(parents=True, exist_ok=True)
                    if failure:
                        write_snapshot(diagnostics / f"{job_id}.error.json", failure)
                    if extra:
                        write_json(diagnostics / f"{job_id}.processing.json", checkpoint)
                except (OSError, ValueError) as exc:
                    logger.warning("Could not save local diagnostics for job %s: %s", job_id, exc)
                retry_marker = directory / "file-conflict-retry.json"
                if file_conflict and not retry_marker.exists():
                    write_snapshot(retry_marker, {"job_id": job_id})
                    logger.warning("Windows file conflict interrupted job %s; retrying once with the same accepted-section cache", job_id)
                    return
                if file_conflict:
                    message = "Windows denied a compiler file update even after retrying. Check the compiler output directory for file locks or permission problems."
                elif timed_out:
                    message = "The compiler reached its time limit before preparing a result."
                else:
                    message = "The compiler could not prepare a result. Check the compiler logs for this job ID."
                write_snapshot(outcome, status("failed", message, **extra))
            # Sources needed only until the compiler has a durable outcome.
            if not timed_out and json.loads(outcome.read_text(encoding="utf-8")).get("status") not in {"failed", "partial"}:
                shutil.rmtree(directory / "inputs", ignore_errors=True)

        value = json.loads(outcome.read_text(encoding="utf-8"))
        if "bundle" in value:
            if not self.token:
                return
            post_snapshot(self.url, self.token, status("publishing", "Validation passed. Uploading the complete package."))
            try:
                publish_bundle(Path(value["bundle"]), self.url, self.token, timeout=(3, 120))
            except Exception:
                logger.warning("Complete package %s retained for publication retry", job_id)
                return
        elif not post_snapshot(self.url, self.token, value):
            return
        if value.get("status") in {"failed", "partial"}:
            write_snapshot(retained, {"job_id": job_id})
            return
        shutil.rmtree(directory)
