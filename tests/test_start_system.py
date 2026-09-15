import pytest

import start_system


def test_oracle_preflight_names_missing_settings(monkeypatch):
    monkeypatch.delenv("DB_DSN", raising=False)
    monkeypatch.setenv("DB_USER", "reader")
    monkeypatch.setenv("DB_PASS", "secret")

    with pytest.raises(RuntimeError, match="DB_DSN"):
        start_system._check_oracle_settings()


def test_oracle_preflight_accepts_complete_settings(monkeypatch):
    monkeypatch.setenv("DB_DSN", "db.example/service")
    monkeypatch.setenv("DB_USER", "reader")
    monkeypatch.setenv("DB_PASS", "secret")

    start_system._check_oracle_settings()
