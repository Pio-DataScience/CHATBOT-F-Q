from unittest.mock import Mock

import pytest

from src.utils import atomic


def test_atomic_replace_retries_windows_file_conflicts(monkeypatch):
    denied = PermissionError("Temporary file lock")
    denied.winerror = 5
    replace = Mock(side_effect=[denied, None])
    pause = Mock()
    monkeypatch.setattr(atomic.os, "replace", replace)
    monkeypatch.setattr(atomic.time, "sleep", pause)
    atomic.replace_with_retry("temporary", "report")
    assert replace.call_count == 2
    pause.assert_called_once()


def test_atomic_replace_leaves_persistent_windows_failure_visible(monkeypatch):
    denied = PermissionError("Persistent file lock")
    denied.winerror = 32
    replace = Mock(side_effect=denied)
    monkeypatch.setattr(atomic.os, "replace", replace)
    monkeypatch.setattr(atomic.time, "sleep", Mock())
    with pytest.raises(PermissionError):
        atomic.replace_with_retry("temporary", "report")
    assert replace.call_count == 7


def test_atomic_replace_does_not_retry_unrelated_errors(monkeypatch):
    replace = Mock(side_effect=FileNotFoundError())
    monkeypatch.setattr(atomic.os, "replace", replace)
    with pytest.raises(FileNotFoundError):
        atomic.replace_with_retry("temporary", "report")
    replace.assert_called_once()
