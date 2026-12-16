import pytest
from unittest.mock import patch

from src.compilation_queue import CompilationWorker, compilation_timeout
from src.results.compilation import write_snapshot


def test_timeout_defaults_to_unlimited(monkeypatch):
    monkeypatch.delenv("COMPILATION_TIMEOUT_SECONDS", raising=False)
    assert compilation_timeout() == 0


def test_timeout_is_configurable(monkeypatch):
    monkeypatch.setenv("COMPILATION_TIMEOUT_SECONDS", "7200")
    assert compilation_timeout() == 7200


@pytest.mark.parametrize("value", ["-1", "abc", "1.5"])
def test_invalid_timeout_fails_closed(monkeypatch, value):
    monkeypatch.setenv("COMPILATION_TIMEOUT_SECONDS", value)
    with pytest.raises(ValueError):
        compilation_timeout()


def test_retained_job_waits_for_explicit_resume(tmp_path):
    job_id = "a" * 32
    worker = CompilationWorker(tmp_path, "http://results.test", "token")
    directory = worker.queue / job_id
    directory.mkdir(parents=True)
    write_snapshot(directory / "request.json", {"filename": "manual.docx", "command": ["compiler", "--out", "old", "--jobs-dir", "old"]})
    write_snapshot(directory / "outcome.json", {"job_id": job_id, "status": "failed"})
    write_snapshot(directory / "interrupted-published.json", {"job_id": job_id})
    (directory / "accepted-sections").mkdir()
    with patch("src.compilation_queue.subprocess.Popen", side_effect=RuntimeError("started")) as run, patch("src.compilation_queue.post_snapshot", return_value=True):
        worker.run_job(directory)
        run.assert_not_called()
        (directory / "resume.request").touch()
        with pytest.raises(RuntimeError, match="started"):
            worker.run_job(directory)
        assert "--section-checkpoints" in run.call_args.args[0]
        assert (directory / "accepted-sections").exists()
        assert not (directory / "outcome.json").exists()
